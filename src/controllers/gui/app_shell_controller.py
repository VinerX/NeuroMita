from __future__ import annotations
from core.error_utils import format_exception

import base64
import os
import re
import uuid
from typing import Any, Callable

from PyQt6.QtCore import QTimer

from core.events import Events, get_event_bus
from domain.conversation_message_ids import ConversationMessageIds
from core.services import services, use
from main_logger import logger
from services.contracts import (
    AudioStateService,
    CaptureService,
    CharacterRegistry,
    GameLinkService,
    LocalVoiceService,
    ModelStateService,
    PlayerMessageSource,
    SettingsService,
    SpeechService,
    TelegramService,
)
from services.unity_sessions import UnitySessions
from utils import getTranslationVariant as _

from .async_runner import dispatch_to_gui, run_async


class AppShellController:
    """Application coordinator for the main Qt shell.

    The shell view owns widgets and rendering only. This controller owns every
    backend request that used to leak through ``AppWindowBase``.
    """

    def __init__(
        self,
        view: Any,
        presentation: Any,
        *,
        close_pages: Callable[[], None] | None = None,
    ) -> None:
        self._view = view
        self._presentation = presentation
        self._close_pages = close_pages
        self._event_bus = get_event_bus()
        self._main_controller = None
        self._backend_error = ""
        self._closed = False
        self._history_cleared_subscription = self._event_bus.subscribe(
            Events.Character.HISTORY_CLEARED, self._on_character_history_cleared, weak=False,
        )

    @property
    def backend_ready(self) -> bool:
        return (
            not self._closed
            and self._main_controller is not None
            and not self.is_closing
        )

    @property
    def backend_error(self) -> str:
        return self._backend_error

    @property
    def is_closing(self) -> bool:
        return bool(getattr(self._main_controller, "_closing_started", False))

    def attach_backend(self, controller: Any) -> None:
        if self._closed:
            raise RuntimeError("GUI shell is already closed")
        self._main_controller = controller
        self._backend_error = ""
        self._presentation.app.attach_backend(controller)
        history_signal = getattr(self._view, "load_chat_history_signal", None)
        if history_signal is not None:
            QTimer.singleShot(0, history_signal.emit)

    def detach_backend(self) -> None:
        self._main_controller = None
        self._presentation.app.detach_backend()

    def backend_failed(self, error: BaseException | str) -> None:
        message = format_exception(error)
        if not isinstance(error, str):
            message = f"Backend startup failed: {format_exception(error)}"
        self._main_controller = None
        self._backend_error = message
        self._presentation.app.mark_failed(message)

    def close_application(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._history_cleared_subscription.close()
        controller = self._main_controller
        try:
            close_pages = self._close_pages
            self._close_pages = None
            if close_pages is not None:
                try:
                    close_pages()
                except Exception:
                    logger.exception("Failed to close page presentation models")
            if controller is not None:
                controller.close_app()
            else:
                self._event_bus.emit(Events.Capture.STOP_SCREEN_CAPTURE)
                self._event_bus.emit(Events.Capture.STOP_CAMERA_CAPTURE)
                self._event_bus.emit(Events.Audio.DELETE_SOUND_FILES)
                self._event_bus.emit(Events.Server.STOP_SERVER)
        finally:
            self._main_controller = None
            self._presentation.app.detach_backend()

    def load_history(self, *, request_id: str = "", character_id: str = "") -> None:
        self._event_bus.emit(
            Events.Model.LOAD_HISTORY,
            {
                "request_id": str(request_id or ""),
                "character_id": str(character_id or ""),
            },
        )

    def load_more_history(self, *, character_id: str = "") -> None:
        self._event_bus.emit(
            Events.Model.LOAD_MORE_HISTORY,
            {
                "character_id": str(character_id or ""),
            },
        )

    def clear_chat(self) -> None:
        self._view.render_chat_cleared()
        self._event_bus.emit(Events.Chat.CLEAR_CHAT)

    def _on_character_history_cleared(self, event) -> None:
        data = event.data or {}
        character_id = str(data.get("character_id") or "").strip()

        def apply():
            if self._closed:
                return
            if not data.get("all_characters") and character_id != self.current_character_id():
                return
            self.clear_chat()
            self._view.update_debug_info()

        dispatch_to_gui(self._view, apply)

    @staticmethod
    def _dedupe_images(image_list):
        seen = set()
        result = []
        for image in image_list or []:
            if isinstance(image, (bytes, bytearray)):
                key = bytes(image)
                if key in seen:
                    continue
                seen.add(key)
            result.append(image)
        return result

    @staticmethod
    def _merge_text(
        explicit_text: str, entry_text: str, *, merge_with_entry: bool
    ) -> tuple[str, bool]:
        explicit = str(explicit_text or "").strip()
        draft = str(entry_text or "").strip()
        if not merge_with_entry or not draft:
            return explicit, False
        if not explicit:
            return draft, True
        return f"{explicit}\n{draft}", True

    def _chat_history_only(self) -> bool:
        if getattr(self._view, "chat_history_only", False) is True:
            return True
        sessions = services().get_optional(UnitySessions)
        return sessions is not None and sessions.active_requires_exact_actor_memory()

    def voice_autosend_ready(self) -> bool:
        """Можно ли прямо сейчас отправить накопленный в поле ввода голос."""
        if not self.backend_ready or self._chat_history_only():
            return False
        audio = services().get_optional(AudioStateService)
        return not (audio and audio.is_waiting_answer())

    def cancel_active_generations(self) -> None:
        if not self._chat_history_only():
            self._event_bus.emit(Events.Chat.CANCEL_ACTIVE_GENERATIONS)

    def send_message(
        self,
        *,
        system_input: str = "",
        image_data: list[bytes] | None = None,
        user_input: str | None = None,
        trace_id: str | None = None,
        merge_input_from_entry: bool = False,
    ) -> bool:
        if not self.backend_ready:
            self._view.show_send_error(
                self._backend_error
                or _(
                    "Backend ещё запускается. Повторите отправку после завершения инициализации.",
                    "The backend is still starting. Retry after initialization completes.",
                )
            )
            return False

        if self._chat_history_only():
            return False

        from_entry = user_input is None
        clear_entry_after_send = False
        entry_text = self._view.user_input_text()
        if from_entry:
            user_input = entry_text
            clear_entry_after_send = bool(user_input)
        else:
            user_input, clear_entry_after_send = self._merge_text(
                user_input,
                entry_text,
                merge_with_entry=merge_input_from_entry,
            )

        settings = use(SettingsService)
        staged_images = self._view.staged_images_snapshot()
        character_id = self.current_character_id()
        if from_entry and self._handle_stage_command(user_input, character_id):
            if getattr(self._view, "user_entry", None) is not None:
                self._view.user_entry.clear()
            return True
        auto_screen = bool(settings.get("AUTO_ATTACH_IMAGES", False))
        auto_camera = bool(settings.get("ENABLE_CAMERA_CAPTURE", False))

        def finish(frames: tuple[list[Any], list[Any]]) -> None:
            screen_frames, camera_frames = frames
            self._finish_send_message(
                user_input=str(user_input or ""),
                system_input=str(system_input or ""),
                explicit_image_data=list(image_data or []),
                screen_frames=screen_frames,
                camera_frames=camera_frames,
                staged_image_data=staged_images,
                character_id=character_id,
                trace_id=trace_id,
                from_entry=from_entry,
                clear_entry_after_send=clear_entry_after_send,
            )

        if not (auto_screen or auto_camera):
            finish(([], []))
            return True

        self.capture_frames(
            auto_screen=auto_screen,
            auto_camera=auto_camera,
            screen_limit=int(settings.get("SCREEN_CAPTURE_HISTORY_LIMIT", 1) or 1),
            camera_limit=int(settings.get("CAMERA_CAPTURE_HISTORY_LIMIT", 1) or 1),
            on_ready=finish,
        )
        return True

    _STAGE_COMMAND_RE = re.compile(r"^/stage(?:\s+(.*))?$", re.IGNORECASE)

    def _emit_stage_event(self, text: str, character_id: str) -> None:
        self._event_bus.emit(Events.GUI.UPDATE_CHAT_UI, {
            "role": "event",
            "response": str(text or ""),
            "character_id": str(character_id or ""),
            "message_id": f"stage-{uuid.uuid4().hex}",
            "is_initial": False,
        })

    def _handle_stage_command(self, user_input: str, character_id: str) -> bool:
        match = self._STAGE_COMMAND_RE.match(str(user_input or "").strip())
        if match is None:
            return False

        from services.mita_stages import get_mita_stage_service

        service = get_mita_stage_service()
        character = use(CharacterRegistry).current()
        output = service.handle_command(character, str(match.group(1) or ""))
        self._emit_stage_event(output, character_id)
        return True

    def _finish_send_message(
        self,
        *,
        user_input: str,
        system_input: str,
        explicit_image_data: list[Any],
        screen_frames: list[Any],
        camera_frames: list[Any],
        staged_image_data: list[Any],
        character_id: str,
        trace_id: str | None = None,
        from_entry: bool,
        clear_entry_after_send: bool,
    ) -> None:
        if self._chat_history_only():
            return
        settings = use(SettingsService)
        current_image_data = list(screen_frames)
        all_image_data = (
            list(explicit_image_data)
            + current_image_data
            + list(staged_image_data)
            + list(camera_frames)
        )
        if not bool(settings.get("ENABLE_IMAGE_ANALYSIS", True)):
            all_image_data = []
        all_image_data = self._dedupe_images(all_image_data)

        if not user_input and not system_input and not all_image_data:
            return

        req_id = uuid.uuid4().hex
        user_message_id = ConversationMessageIds.incoming(req_id)
        image_content = []
        if all_image_data:
            image_content = [
                {
                    "type": "image_url",
                    "image_url": {
                        "url": f"data:image/jpeg;base64,{base64.b64encode(image).decode('utf-8')}"
                    },
                }
                for image in all_image_data
            ]
            if not user_input:
                label = _(
                    "<\u0418\u0437\u043e\u0431\u0440\u0430\u0436\u0435\u043d\u0438\u044f>",
                    "<Images>",
                )
                if (
                    staged_image_data
                    and not current_image_data
                    and not explicit_image_data
                ):
                    label = _(
                        "<\u041f\u0440\u0438\u043a\u0440\u0435\u043f\u043b\u0435\u043d\u043d\u044b\u0435 \u0438\u0437\u043e\u0431\u0440\u0430\u0436\u0435\u043d\u0438\u044f>",
                        "<Attached Images>",
                    )
                    if len(all_image_data) == 1:
                        label = _("<Прикрепленное изображение>", "<Attached Image>")
                elif (
                    current_image_data or explicit_image_data
                ) and not staged_image_data:
                    label = _(
                        "<\u0418\u0437\u043e\u0431\u0440\u0430\u0436\u0435\u043d\u0438\u0435 \u044d\u043a\u0440\u0430\u043d\u0430>",
                        "<Screen Image>",
                    )
                image_content.insert(0, {"type": "text", "content": label + "\n"})

        self._view.render_outgoing_message(
            user_input=user_input,
            image_content=image_content,
            message_id=user_message_id,
            clear_entry=bool(from_entry or clear_entry_after_send),
        )
        self._event_bus.emit(
            Events.Chat.SEND_MESSAGE,
            {
                "user_input": user_input,
                "system_input": system_input,
                "image_data": all_image_data,
                "character_id": character_id,
                "sender": "Player",
                "player_message_source": PlayerMessageSource.APPLICATION.value,
                "req_id": req_id,
                "images_shown": bool(all_image_data),
                "trace_id": trace_id,
            },
        )
        self._view.show_thinking_now()
        if staged_image_data:
            self._event_bus.emit(Events.Chat.CLEAR_STAGED_IMAGES)
            self._view.clear_staged_images_view()

    def current_character_id(self) -> str:
        return str(use(CharacterRegistry).current_id() or "")

    def save_setting(self, key: str, value: Any) -> None:
        use(SettingsService).update(str(key), value)

    def capture_frames(
        self,
        *,
        auto_screen: bool,
        auto_camera: bool,
        screen_limit: int,
        camera_limit: int,
        on_ready: Callable[[tuple[list[Any], list[Any]]], None],
    ) -> None:
        def worker() -> tuple[list[Any], list[Any]]:
            capture = services().get_optional(CaptureService)
            if capture is None:
                return [], []
            screen_frames = (
                list(capture.capture_screen(screen_limit) or []) if auto_screen else []
            )
            camera_frames = (
                list(capture.camera_frames(camera_limit) or []) if auto_camera else []
            )
            return screen_frames, camera_frames

        run_async(self._view, worker, on_ready, name="app-send-capture")

    def request_debug_info(self, on_ready: Callable[[str], None]) -> None:
        def worker() -> str:
            model = services().get_optional(ModelStateService)
            return str(
                model.debug_info() if model is not None else "Debug info not available"
            )

        run_async(self._view, worker, on_ready, name="app-debug-info")

    def request_token_stats(self, on_ready: Callable[[dict[str, Any]], None]) -> None:
        def worker() -> dict[str, Any]:
            model = services().get_optional(ModelStateService)
            return dict(model.token_stats() or {}) if model is not None else {}

        run_async(self._view, worker, on_ready, name="app-token-stats")

    def request_status(self, on_ready: Callable[[dict[str, Any]], None]) -> None:
        def worker() -> dict[str, Any]:
            settings = use(SettingsService)
            use_voice = bool(settings.get("USE_VOICEOVER", False))
            method = str(settings.get("VOICEOVER_METHOD", "Local") or "Local")
            model_id = str(settings.get("NM_CURRENT_VOICEOVER", "") or "")
            local_voice = services().get_optional(LocalVoiceService)
            telegram = services().get_optional(TelegramService)
            speech = services().get_optional(SpeechService)
            capture = services().get_optional(CaptureService)
            voice_initialized = bool(
                local_voice is not None
                and use_voice
                and method == "Local"
                and model_id
                and local_voice.check_initialized(model_id)
            )
            from managers.rag.readiness import rag_readiness

            if method == "API":
                from services.contracts import RemoteVoiceService

                remote = services().get_optional(RemoteVoiceService)
                from services.contracts import CharacterRegistry

                registry = services().get_optional(CharacterRegistry)
                character_id = registry.current_id() if registry else None
                voice_initialized = bool(
                    use_voice
                    and remote
                    and remote.status(character_id=character_id).verified
                )

            rag = rag_readiness()
            return {
                "game_connected": bool(use(GameLinkService).is_connected()),
                "silero_connected": bool(telegram and telegram.is_silero_connected()),
                "mic_active": bool(speech and speech.mic_active()),
                "screen_capture_active": bool(
                    capture and capture.screen_capture_active()
                ),
                "camera_capture_active": bool(
                    capture and capture.camera_capture_active()
                ),
                "rag_enabled": bool(settings.get("RAG_ENABLED", False)),
                # Настройка говорит «включён», а плашка обязана говорить «работает»:
                # модели RAG поднимаются уже после старта.
                "rag_state": rag.state,
                "rag_embeddings": rag.embeddings,
                "rag_reranker": rag.reranker,
                "use_voice": use_voice,
                "method": method,
                "voice_initialized": voice_initialized,
            }

        run_async(self._view, worker, on_ready, name="app-status-colors")

    def insert_debug_message(
        self, *, text: str, character_id: str, as_user: bool
    ) -> None:
        self._event_bus.emit(
            Events.Chat.INSERT_SYSTEM_MESSAGE,
            {
                "text": str(text),
                "character_id": str(character_id),
                "as_user": bool(as_user),
            },
        )

    def save_snapshot(self, character_id: str) -> None:
        self._event_bus.emit(
            Events.Chat.SAVE_SNAPSHOT, {"character_id": str(character_id)}
        )

    def load_snapshot(self, *, file_path: str, character_id: str) -> None:
        self._event_bus.emit(
            Events.Chat.LOAD_SNAPSHOT,
            {"file_path": str(file_path), "character_id": str(character_id)},
        )

    @staticmethod
    def snapshot_start_directory(character_id: str) -> str:
        histories_root = os.environ.get(
            "NEUROMITA_HISTORIES_DIR",
            os.path.join(os.getcwd(), "Histories"),
        )
        candidate = (
            os.path.join(histories_root, str(character_id), "Saved")
            if str(character_id or "").strip()
            else histories_root
        )
        if os.path.isdir(candidate):
            return candidate
        if os.path.isdir(histories_root):
            return histories_root
        return "."

    def voice_model_state(self, model_id: str) -> tuple[bool, bool]:
        local_voice = services().get_optional(LocalVoiceService)
        if local_voice is None:
            return False, False
        normalized = str(model_id or "")
        return bool(local_voice.is_installed(normalized)), bool(
            local_voice.check_initialized(normalized)
        )
