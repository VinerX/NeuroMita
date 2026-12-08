from __future__ import annotations
from core.error_utils import format_exception

from typing import Any, Callable
import uuid

from PyQt6.QtCore import QTimer

from controllers.gui.intent_view_model import IntentViewModel
from core.events import Events, get_event_bus
from core.services import services, use
from managers.prompt_catalogue_manager import list_prompt_sets
from services.contracts import (
    ApiPresetService,
    CaptureService,
    CharacterRegistry,
    GenerationActivityService,
    SettingsService,
    ASRCaptureState,
    SpeechService,
)
from services.unity_sessions import UnitySessions
from ui.widgets.chat_panel_presentation import (
    ChatModeSelected,
    ChatRefreshHardcore,
    ChatCaptureScreenRequested,
    ChatClearStagedRequested,
    ChatImagesStaged,
    ChatInputChanged,
    ChatMicrophoneToggled,
    ChatOpenHistoryRequested,
    ChatPanelActivated,
    ChatPanelState,
    ChatShowError,
    ChatStageFilesRequested,
    ChatStageImageRequested,
    ChatStagedCleared,
)
from utils import _
from ui.mvvm import immutable_payload


class ChatPanelViewModel(IntentViewModel[ChatPanelState]):
    def __init__(self, *, host: Any, backend_ready: Callable[[], bool], parent=None) -> None:
        super().__init__(ChatPanelState(), parent)
        self._host = host
        self._backend_ready = backend_ready
        self._settings = use(SettingsService)
        self._bus = get_event_bus()
        self._capture_session = f"desktop:{uuid.uuid4().hex}"
        self._capture_generation = 0
        self._capture_requested = False
        self._capture_timer = QTimer(self)
        self._capture_timer.setInterval(800)
        self._capture_timer.timeout.connect(self._refresh_capture)
        self._capture_timer.start()
        self._hardcore_revision = None
        self._history_mode_explicit = False
        self._capture_timer.timeout.connect(self._refresh_hardcore_view)
        self.track_subscription(self._bus.subscribe(
            Events.Speech.ASR_CAPTURE_CHANGED, self._on_capture_changed, weak=False,
        ))
        for event_name in (
            Events.Character.CURRENT_CHANGED,
            Events.Character.DATA_RELOADED,
            Events.Character.HISTORY_CLEARED,
            Events.ApiPresets.PRESET_SAVED,
            Events.ApiPresets.PRESET_DELETED,
            Events.ApiPresets.PRESET_IMPORTED,
        ):
            self.track_subscription(
                self._bus.subscribe(event_name, self._on_dependency_changed, weak=False)
            )
        self.track_subscription(
            self._bus.subscribe(
                Events.Dialogue.RUNTIME_STATE_CHANGED,
                self._on_runtime_state_changed,
                weak=False,
            )
        )
        self.track_subscription(
            self._bus.subscribe(
                Events.Chat.GENERATION_ACTIVITY_CHANGED,
                self._on_generation_activity_changed,
                weak=False,
            )
        )
        self.track_subscription(
            self._settings.subscribe(
                self._on_setting_changed,
                keys=("AUTO_ATTACH_IMAGES", "ENABLE_CAMERA_CAPTURE", "LAST_API_PRESET_ID",
                      "MIC_ACTIVE", "ASR_INPUT_MODE"),
            )
        )

    def dispatch(self, intent: Any) -> None:
        if isinstance(intent, ChatPanelActivated):
            self._refresh_capture()
            self.refresh()
            self._refresh_hardcore_view()
            return
        if isinstance(intent, ChatModeSelected):
            self._history_mode_explicit = True
            self._set_hardcore_view(intent.hardcore, self.state.hardcore_active)
            self._refresh_hardcore_view()
            return
        if isinstance(intent, ChatRefreshHardcore):
            self._refresh_hardcore_view()
            return
        if self.state.read_only:
            return
        if isinstance(intent, ChatMicrophoneToggled):
            self._toggle_microphone()
            return
        if isinstance(intent, ChatInputChanged):
            self._apply_input(intent.has_text, intent.staged_count)
            return
        if isinstance(intent, ChatOpenHistoryRequested):
            self._open_history(intent.character_id)
            return
        if isinstance(intent, ChatStageFilesRequested):
            self._stage_files(intent.paths)
            return
        if isinstance(intent, ChatStageImageRequested):
            self._stage_images((bytes(intent.image_data),))
            return
        if isinstance(intent, ChatClearStagedRequested):
            self._bus.emit(Events.Chat.CLEAR_STAGED_IMAGES)
            self.update_state(staged_count=0, can_send=self._calculate_can_send(self.state.has_text, 0))
            self.emit_effect(ChatStagedCleared())
            return
        if isinstance(intent, ChatCaptureScreenRequested):
            self._capture_screen()

    def _set_hardcore_view(self, selected: bool, active: bool) -> None:
        if (selected, active) == (self.state.hardcore_selected, self.state.hardcore_active):
            return
        entering_read_only = (selected or active) and not self.state.read_only
        if entering_read_only:
            self._capture_requested = False
            speech = services().get_optional(SpeechService)
            if speech is not None:
                speech.release_radio_capture(self._capture_session)
        self._hardcore_revision = None
        self.update_state(hardcore_selected=selected, hardcore_active=active, history_messages=())

    def history_setting(self, key: str, default=None):
        return self._settings.get(key, default)

    def _refresh_hardcore_view(self) -> None:
        selected = self.state.hardcore_selected
        character_id = self.state.character_id
        revision = self._hardcore_revision

        def worker():
            sessions = services().get_optional(UnitySessions)
            if sessions is None:
                return False, None, ()
            return sessions.desktop_chat_view(hardcore=selected, character_id=character_id, known_revision=revision)

        def applied(result):
            active, new_revision, messages = result
            if selected != self.state.hardcore_selected or character_id != self.state.character_id:
                return
            preferred = selected if self._history_mode_explicit else active
            self._set_hardcore_view(preferred, active)
            if preferred != selected:
                self._refresh_hardcore_view()
                return
            if self.state.read_only and messages is not None:
                self._hardcore_revision = new_revision
                frozen = immutable_payload(messages)
                if frozen != self.state.history_messages:
                    self.update_state(history_messages=frozen)

        self.run_coalesced("desktop-hardcore-view", worker, applied)

    def refresh(self) -> None:
        def worker() -> tuple[str, tuple[str, str] | None, bool, int]:
            character_id = str(use(CharacterRegistry).current_id() or "")
            activity = services().get_optional(GenerationActivityService)
            active_count = activity.active_generation_count() if activity is not None else 0
            return (
                character_id,
                self._block_reason(character_id),
                bool(self._backend_ready()),
                active_count,
            )

        def applied(payload: tuple[str, tuple[str, str] | None, bool, int]) -> None:
            character_id, reason, backend_ready, active_count = payload
            warning, category = reason if reason is not None else ("", "api")
            if character_id != self.state.character_id:
                self._hardcore_revision = None
                self.update_state(history_messages=())
            self.update_state(
                character_id=character_id,
                blocked=reason is not None,
                warning=warning,
                settings_category=category,
                backend_ready=backend_ready,
                active_generation_count=max(0, int(active_count)),
                can_send=self._calculate_can_send(
                    self.state.has_text,
                    self.state.staged_count,
                    backend_ready=backend_ready,
                    blocked=reason is not None,
                ),
                revision=self.state.revision + 1,
            )

        self.run_coalesced("chat-composer-state", worker, applied)

    def _apply_input(self, has_text: bool, staged_count: int) -> None:
        count = max(0, int(staged_count))
        self.update_state(
            has_text=bool(has_text),
            staged_count=count,
            can_send=self._calculate_can_send(bool(has_text), count),
        )

    def _calculate_can_send(
        self,
        has_text: bool,
        staged_count: int,
        *,
        backend_ready: bool | None = None,
        blocked: bool | None = None,
    ) -> bool:
        ready = self.state.backend_ready if backend_ready is None else bool(backend_ready)
        is_blocked = self.state.blocked if blocked is None else bool(blocked)
        auto_images = bool(
            self._settings.get("AUTO_ATTACH_IMAGES", False)
            or self._settings.get("ENABLE_CAMERA_CAPTURE", False)
        )
        return bool(ready and not is_blocked and (has_text or staged_count > 0 or auto_images))

    def _block_reason(self, character_id: str) -> tuple[str, str] | None:
        try:
            presets = use(ApiPresetService)
            meta = presets.list_meta() or {}
            custom = meta.get("custom") or []
            has_selected = presets.current_id() is not None
            if not custom and not has_selected:
                return (
                    _(
                        "Нельзя отправлять сообщения: не настроен API-пресет. "
                        "Создайте или выберите пресет в настройках.",
                        "Can't send messages: no API preset configured. "
                        "Create or select a preset in settings.",
                    ),
                    "api",
                )
        except Exception:
            pass
        try:
            if character_id and not list_prompt_sets("Prompts", character_id):
                return (
                    _(
                        "Нельзя отправлять сообщения: у персонажа нет набора промптов "
                        "(папка Prompts). Восстановите промпты.",
                        "Can't send messages: character has no prompt set "
                        "(Prompts folder). Restore prompts.",
                    ),
                    "characters",
                )
        except Exception:
            pass
        return None

    def _open_history(self, character_id: str) -> None:
        cid = str(character_id or self.state.character_id).strip()
        if not cid:
            return
        try:
            from controllers.gui.character_settings_logic import open_db_viewer

            open_db_viewer(self._host, character_id=cid)
        except Exception as exc:
            self.emit_effect(ChatShowError("History", format_exception(exc)))

    _MAX_STAGED_FILE_BYTES = 32 * 1024 * 1024
    _MAX_STAGED_TOTAL_BYTES = 64 * 1024 * 1024
    _MAX_STAGED_FILES = 8
    _ALLOWED_IMAGE_SUFFIXES = frozenset(
        {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif"}
    )

    def _stage_files(self, paths: tuple[str, ...]) -> None:
        normalized = tuple(str(path) for path in paths if str(path).strip())
        if not normalized:
            return

        def worker() -> tuple[bytes, ...]:
            import os
            from pathlib import Path

            images: list[bytes] = []
            if len(normalized) > self._MAX_STAGED_FILES:
                raise ValueError(
                    _(
                        "Слишком много вложений: {count}, максимум {limit}",
                        "Too many attachments: {count}, maximum {limit}",
                    ).format(count=len(normalized), limit=self._MAX_STAGED_FILES)
                )

            total_size = 0
            for path in normalized:
                suffix = Path(path).suffix.lower()
                if suffix not in self._ALLOWED_IMAGE_SUFFIXES:
                    raise ValueError(
                        _(
                            "Неподдерживаемый тип изображения: {name}",
                            "Unsupported image type: {name}",
                        ).format(name=os.path.basename(path))
                    )
                size = os.path.getsize(path)
                if size > self._MAX_STAGED_FILE_BYTES:
                    raise ValueError(
                        _(
                            "Файл слишком большой для вложения: {name} ({size:.1f} МБ, лимит {limit} МБ)",
                            "File is too large to attach: {name} ({size:.1f} MB, limit {limit} MB)",
                        ).format(
                            name=os.path.basename(path),
                            size=size / (1024 * 1024),
                            limit=self._MAX_STAGED_FILE_BYTES // (1024 * 1024),
                        )
                    )
                total_size += size
                if total_size > self._MAX_STAGED_TOTAL_BYTES:
                    raise ValueError(
                        _(
                            "Суммарный размер вложений превышает {limit} МБ",
                            "Total attachment size exceeds {limit} MB",
                        ).format(
                            limit=self._MAX_STAGED_TOTAL_BYTES // (1024 * 1024)
                        )
                    )
                with open(path, "rb") as stream:
                    payload = stream.read(self._MAX_STAGED_FILE_BYTES + 1)
                if len(payload) != size:
                    raise ValueError(
                        _(
                            "Файл изменился во время чтения: {name}",
                            "File changed while being read: {name}",
                        ).format(name=os.path.basename(path))
                    )
                images.append(payload)
            return tuple(images)

        self.run_exclusive(
            "chat-stage-files",
            worker,
            self._stage_images,
            lambda error: self.emit_effect(ChatShowError("Images", format_exception(error))),
        )

    def _stage_images(self, images: tuple[bytes, ...]) -> None:
        if self.state.read_only:
            return
        normalized = tuple(bytes(item) for item in images if item)
        if not normalized:
            return
        for image in normalized:
            self._bus.emit(Events.Chat.STAGE_IMAGE, {"image_data": image})
        count = self.state.staged_count + len(normalized)
        self.update_state(staged_count=count, can_send=self._calculate_can_send(self.state.has_text, count))
        self.emit_effect(ChatImagesStaged(normalized))

    def _capture_screen(self) -> None:
        def worker() -> tuple[bytes, ...]:
            capture = services().get_optional(CaptureService)
            if capture is None:
                return ()
            frames = list(capture.capture_screen(1) or [])
            if not frames:
                return ()
            return tuple(bytes(frame) for frame in frames if frame)

        def applied(images: tuple[bytes, ...]) -> None:
            if not images:
                self.emit_effect(
                    ChatShowError(
                        _("Ошибка", "Error"),
                        _(
                            "Не удалось захватить экран. Убедитесь, что обработка изображений включена в настройках.",
                            "Failed to capture the screen. Make sure image analysis is enabled in settings.",
                        ),
                    )
                )
                return
            self._stage_images(images)

        self.run_exclusive("chat-screen-capture", worker, applied)

    def _on_dependency_changed(self, event: Any) -> None:
        self._post_ui(self.refresh)

    def _on_runtime_state_changed(self, event: Any) -> None:
        snapshot = getattr(event, "data", None)
        self._post_ui(lambda: self.update_state(dialogue_snapshot=snapshot))

    def _on_generation_activity_changed(self, event: Any) -> None:
        data = getattr(event, "data", None) or {}
        active_count = max(0, int(data.get("active_count", 0) or 0))
        self._post_ui(lambda: self.update_state(active_generation_count=active_count))

    def _on_setting_changed(self, change: Any) -> None:
        if change.key in ("MIC_ACTIVE", "ASR_INPUT_MODE"):
            self._post_ui(self._refresh_capture)
        else:
            self._post_ui(self.refresh)

    def _toggle_microphone(self) -> None:
        speech = services().get_optional(SpeechService)
        if speech is None:
            return
        capture = speech.capture_state()
        if capture.mode != "radio":
            return
        active = not (capture.active and capture.session_id == self._capture_session)
        self._capture_generation += 1
        self._capture_requested = speech.set_radio_capture(
            active=active, session_id=self._capture_session, generation=self._capture_generation,
        ) and active
        self._apply_capture_state(speech.capture_state())

    def _refresh_capture(self) -> None:
        if self.is_closed:
            return
        speech = services().get_optional(SpeechService)
        capture = speech.capture_state() if speech is not None else ASRCaptureState()
        if self._capture_requested:
            if (capture.ready and capture.active and capture.permitted
                    and capture.mode == "radio" and capture.session_id == self._capture_session):
                self._capture_generation += 1
                self._capture_requested = speech.set_radio_capture(
                    active=True, session_id=self._capture_session, generation=self._capture_generation, renew=True,
                )
                capture = speech.capture_state()
            else:
                self._capture_requested = False
        if capture != self.state.capture:
            self._apply_capture_state(capture)

    def _apply_capture_state(self, capture: ASRCaptureState) -> None:
        self.update_state(capture=capture, capture_owned=capture.session_id == self._capture_session)

    def _on_capture_changed(self, event: Any) -> None:
        capture = getattr(event, "data", None)
        if isinstance(capture, ASRCaptureState):
            self._post_ui(lambda: self._apply_capture_state(capture))

    def close(self) -> None:
        if self.is_closed:
            return
        self._capture_timer.stop()
        speech = services().get_optional(SpeechService)
        if speech is not None:
            speech.release_radio_capture(self._capture_session)
        super().close()
