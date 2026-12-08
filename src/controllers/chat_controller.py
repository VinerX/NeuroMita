from core.error_utils import format_exception
# src/controllers/chat_controller.py
import os
import tempfile
import base64
import threading
import uuid
import datetime
from dataclasses import replace
from typing import Any

from main_logger import logger
from utils import getTranslationVariant as _
from handlers.llm_providers.base import StreamChannel
from core.cancellation import CancellationToken, OperationCancelledError
from core.events import Event, EventDelivery, Events, get_event_bus
from domain.conversation_message_ids import ConversationMessageIds
from domain.roleplay import roleplay_spoken_text
from core.executors import Pools, PoolSaturated, executors
from core.services import use
from managers.task_manager import TaskStatus
from managers.unity_retry_store import UnityRetryStore
from core.request_policy import RequestPolicy, resolve_policy
from core.performance_trace import get_trace, perf_mark, perf_mark_once, performance_traces
from core.trace_context import trace_scope
from services.contracts import (
    CharacterRegistry,
    ChatGenerationRequest,
    ChatGenerationResult,
    ChatService,
    GenerationService,
    GenerationActivityService,
    GameLinkService,
    PlayerMessageSource,
    TaskService,
    parse_dialogue_turn_context,
    parse_player_message_source,
    DialogueRuntimeSource,
)
from services.interim_tool_speech import supports_interim_tool_speech
from services.llm_stream import LLMStreamEvent, LLMStreamEventType
from services.dialogue_runtime_state import get_dialogue_runtime_state_service
from services.stream_presentation import TextDeltaCoalescer
from services.conversation_timeline import ConversationTimeline
from services.unity_sessions import HardcoreActorMemory, UnitySessions
from domain.timeline.errors import InvalidTimelineOperation
from domain.timeline.models import TimelineTurn
from core.services import services
from schemas.structured_response import RESPONSE_PROTOCOL_VERSION


class StructuredJsonStreamFilter:
    """
    Streaming-time filter for structured JSON responses.

    When the model returns a JSON object (structured output), the raw stream
    contains JSON syntax rather than readable text.  This filter extracts the
    values of the ``"text"`` keys (segment texts, → канал "content") and of the
    top-level ``"reasoning"`` key (→ канал "reasoning"), emitting them in order
    and discarding all JSON scaffolding.

    Разведение по каналам важно для локальных моделей: при json_schema-грамматике
    (LM Studio + Gemma 4) нативный reasoning_content подавляется, и мысли модель
    кладёт прямо в поле ``reasoning`` JSON-ответа. Без этого фильтра они бы либо
    утекли в текст, либо не показались в окне размышлений вовсе.

    Activated lazily: call feed() with the first chunk; if it starts with ``{``
    the filter enters JSON mode automatically.
    """

    # (канал, ключ) — ищем ближайший из ключей при сканировании.
    _KEYS = (("reasoning", '"reasoning"'), ("content", '"text"'))

    def __init__(self):
        self._buf = ""
        self._state = "SCANNING"   # SCANNING | EXPECT_COLON | EXPECT_QUOTE | IN_VALUE
        self._escape_next = False
        self._json_mode = False    # set True once we see the leading {
        self._pending_channel = "content"
        self._current_channel = "content"

    def is_json_mode(self) -> bool:
        return self._json_mode

    def feed(self, chunk: str) -> list[tuple[str, str]]:
        """Вернуть список (channel, text): channel — "content" или "reasoning".

        Если поток не JSON — весь чанк отдаётся как ("content", chunk) без изменений.
        """
        self._buf += str(chunk)
        out: list[tuple[str, str]] = []

        def emit(channel: str, text: str) -> None:
            if not text:
                return
            if out and out[-1][0] == channel:
                out[-1] = (channel, out[-1][1] + text)
            else:
                out.append((channel, text))

        # Detect JSON mode on the very first non-empty feed.
        # Some models wrap JSON in a markdown code fence (```json\n{...}\n```).
        # Strip that prefix before checking for the leading '{'.
        if not self._json_mode:
            stripped = self._buf.lstrip()
            if not stripped:
                return out
            # Skip optional ```json / ``` fence header
            if stripped.startswith("```"):
                newline = stripped.find("\n")
                if newline == -1:
                    # Haven't received the newline yet — wait for more data
                    return out
                stripped = stripped[newline + 1:].lstrip()
                if not stripped:
                    return out
            if stripped[0] == "{":
                # Advance _buf to the actual '{' so the parser starts correctly
                self._buf = stripped
                self._json_mode = True
            else:
                # Not JSON — pass through unchanged
                emit("content", self._buf)
                self._buf = ""
                return out

        max_key = max(len(key) for _, key in self._KEYS)
        while self._buf:
            if self._state == "SCANNING":
                best_pos = -1
                best_channel = "content"
                best_key = ""
                for channel, key in self._KEYS:
                    pos = self._buf.find(key)
                    if pos != -1 and (best_pos == -1 or pos < best_pos):
                        best_pos = pos
                        best_channel = channel
                        best_key = key
                if best_pos == -1:
                    keep = max_key - 1
                    if len(self._buf) > keep:
                        self._buf = self._buf[-keep:]
                    break
                self._buf = self._buf[best_pos + len(best_key):]
                self._pending_channel = best_channel
                self._state = "EXPECT_COLON"

            elif self._state == "EXPECT_COLON":
                c = self._buf[0]
                if c in " \t\n\r":
                    self._buf = self._buf[1:]
                elif c == ":":
                    self._buf = self._buf[1:]
                    self._state = "EXPECT_QUOTE"
                else:
                    self._state = "SCANNING"

            elif self._state == "EXPECT_QUOTE":
                c = self._buf[0]
                if c in " \t\n\r":
                    self._buf = self._buf[1:]
                elif c == '"':
                    self._buf = self._buf[1:]
                    self._state = "IN_VALUE"
                    self._escape_next = False
                    self._current_channel = self._pending_channel
                else:
                    self._state = "SCANNING"

            elif self._state == "IN_VALUE":
                c = self._buf[0]
                self._buf = self._buf[1:]
                if self._escape_next:
                    self._escape_next = False
                    if c == "n":
                        emit(self._current_channel, "\n")
                    elif c == "t":
                        emit(self._current_channel, "\t")
                    elif c in ('"', "\\", "/"):
                        emit(self._current_channel, c)
                    elif c == "u":
                        if len(self._buf) >= 4:
                            try:
                                emit(self._current_channel, chr(int(self._buf[:4], 16)))
                            except ValueError:
                                emit(self._current_channel, "\\u" + self._buf[:4])
                            self._buf = self._buf[4:]
                        else:
                            # Not enough chars yet — restore state and wait for next chunk
                            self._buf = "u" + self._buf
                            self._escape_next = True
                            break
                elif c == "\\":
                    self._escape_next = True
                elif c == '"':
                    self._state = "SCANNING"
                    # Пробел-разделитель между текстами сегментов (не для reasoning —
                    # оно одно). last content-кусок мог оканчиваться не пробелом.
                    if self._current_channel == "content":
                        emit("content", " ")
                else:
                    emit(self._current_channel, c)
        return out

    def flush_visible(self) -> list[tuple[str, str]]:
        out: list[tuple[str, str]] = []
        if self._state == "IN_VALUE":
            tail = self._buf
            self._buf = ""
            self._state = "SCANNING"
            if tail:
                out.append((self._current_channel, tail))
        else:
            self._buf = ""
        return out


class ChatController(ChatService, GenerationActivityService):
    def __init__(self, settings):
        self.settings = settings
        self.event_bus = get_event_bus()
        self.dialogue_runtime_state = get_dialogue_runtime_state_service()

        # Реестр охватывает UI, игру и фоновые запросы, включая ожидающие очередь.
        # Токен нужен не только для статуса, но и для отмены конкретного HTTP-стрима.
        self._inflight_lock = threading.Lock()
        self._active_generations: dict[str, tuple[CancellationToken, str]] = {}
        self._player_message_source_lock = threading.Lock()
        self._last_player_message_source = PlayerMessageSource.NONE

        self.staged_images = []
        self._owned_staged_images = set()
        # Последний UI-запрос пользователя — для «отправить снова», когда
        # генерация упала и ход не попал в историю (write_turn не вызывался).
        self._last_ui_request: dict | None = None
        self._ui_requests_by_message_id: dict[str, dict] = {}
        UnityRetryStore.recover_interrupted_attempts()
        self._subscribe_to_events()

    @property
    def llm_processing(self) -> bool:
        with self._inflight_lock:
            return bool(self._active_generations)

    def active_generation_count(self, character_id: str | None = None) -> int:
        with self._inflight_lock:
            if character_id is not None:
                normalized_id = str(character_id or "")
                return sum(
                    1 for _token, active_character_id in self._active_generations.values()
                    if active_character_id == normalized_id
                )
            return len(self._active_generations)

    def reply(
        self,
        *,
        character_id: str,
        message_id: str,
        user_input: str = "",
        system_input: str = "",
        sender: str = "Player",
        participants: list[str] | None = None,
    ) -> bool:
        target_message_id = str(message_id or "").strip()
        if not target_message_id:
            raise ValueError("ChatAPI.reply requires a non-empty message_id")
        timeline = services().get_optional(ConversationTimeline)
        if timeline is not None:
            target = timeline.resolve_message(target_message_id)
            if not timeline.runtime.timeline.knows(character_id, target.event_id):
                raise ValueError("ChatAPI.reply target is unknown to the character")
            target_message_id = target.payload.to_dict().get("message_id") or target.event_id
        return self._submit_semantic_turn(
            character_id=character_id,
            user_input=user_input,
            system_input=system_input,
            event_type="chat",
            sender=sender,
            participants=participants,
            origin_message_id=target_message_id,
            policy=resolve_policy(model_event_type="chat"),
        )

    def react(
        self,
        *,
        character_id: str,
        instruction: str = "",
        event_id: str | None = None,
        visible: bool = True,
        sender: str = "Player",
        participants: list[str] | None = None,
    ) -> bool:
        instruction = str(instruction or "").strip()
        if not instruction and not event_id:
            raise ValueError("ChatAPI.react requires an event_id or a non-empty instruction")
        if event_id:
            timeline = use(ConversationTimeline)
            event = timeline.runtime.timeline.event(event_id)
            if not timeline.runtime.timeline.knows(character_id, event_id):
                raise ValueError("ChatAPI.react target is unknown to the character")
            if not instruction:
                payload = event.payload.to_dict()
                instruction = str(payload.get("description") or payload.get("name") or event.kind.value)
        if not bool(self.settings.get("REACT_ENABLED", True)):
            return False

        react_level = 2 if visible else 1
        level_key = "REACT_L2_ENABLED" if visible else "REACT_L1_ENABLED"
        level_default = visible
        if not bool(self.settings.get(level_key, level_default)):
            return False

        return self._submit_semantic_turn(
            character_id=character_id,
            system_input=instruction,
            event_type="react",
            sender=sender,
            participants=participants,
            policy=resolve_policy(model_event_type="react", react_level=react_level),
            timeline_event_id=event_id,
        )

    def initiate(
        self,
        *,
        character_id: str,
        instruction: str,
        sender: str = "System",
        participants: list[str] | None = None,
    ) -> bool:
        return self._submit_semantic_turn(
            character_id=character_id,
            system_input=str(instruction or ""),
            event_type="chat",
            sender=sender,
            participants=participants,
            policy=resolve_policy(model_event_type="chat"),
            timeline_initiate=True,
        )

    def _submit_semantic_turn(
        self,
        *,
        character_id: str,
        user_input: str = "",
        system_input: str = "",
        event_type: str,
        sender: str,
        participants: list[str] | None,
        origin_message_id: str | None = None,
        policy: RequestPolicy,
        timeline_event_id: str | None = None,
        timeline_initiate: bool = False,
    ) -> bool:
        data = {
            "character_id": str(character_id or ""),
            "user_input": str(user_input or ""),
            "system_input": str(system_input or ""),
            "event_type": str(event_type or "chat"),
            "sender": str(sender or "Player"),
            "participants": list(participants or []),
            "origin_message_id": origin_message_id,
            "policy": policy.to_dict(),
        }
        trace_id = self._ensure_perf_trace(data)
        self._submit_request(
            user_input=data["user_input"],
            system_input=data["system_input"],
            image_data=[],
            image_source="",
            task_uid=None,
            event_type=data["event_type"],
            character_id=data["character_id"],
            sender=data["sender"],
            participants=self._normalize_participants(data["participants"]),
            req_id=None,
            origin_message_id=origin_message_id,
            policy=data["policy"],
            images_shown=False,
            game_state=None,
            dialogue=None,
            dialogue_source=None,
            player_message_source=PlayerMessageSource.NONE,
            previous_player_message_source=PlayerMessageSource.NONE,
            gm_instruction_override=None,
            trace_id=trace_id,
            timeline_event_id=timeline_event_id,
            timeline_initiate=timeline_initiate,
        )
        return True

    def _register_generation(self, operation_id: str, token: CancellationToken, character_id: str) -> None:
        with self._inflight_lock:
            normalized_id = str(character_id or "")
            self._active_generations[operation_id] = (token, normalized_id)
            active_count = len(self._active_generations)
            character_active_count = sum(
                1 for _token, active_character_id in self._active_generations.values()
                if active_character_id == normalized_id
            )
        self._emit_generation_activity(active_count, normalized_id, character_active_count)

    def _finish_generation(self, operation_id: str) -> None:
        with self._inflight_lock:
            _token, character_id = self._active_generations.pop(operation_id, (None, ""))
            active_count = len(self._active_generations)
            character_active_count = sum(
                1 for _token, active_character_id in self._active_generations.values()
                if active_character_id == character_id
            )
        self._emit_generation_activity(active_count, character_id, character_active_count)

    def _emit_generation_activity(self, active_count: int, character_id: str = "", character_active_count: int = 0) -> None:
        self.event_bus.emit(
            Events.Chat.GENERATION_ACTIVITY_CHANGED,
            {
                "active_count": active_count,
                "generating": active_count > 0,
                "character_id": character_id,
                "character_active_count": character_active_count,
            },
        )

    def _on_cancel_active_generations(self, event: Event) -> int:
        with self._inflight_lock:
            tokens = tuple(token for token, _character_id in self._active_generations.values())
        for token in tokens:
            token.cancel("Cancelled by user")
        return len(tokens)

    def _subscribe_to_events(self):
        self.event_bus.subscribe(Events.Chat.SEND_MESSAGE, self._on_send_message, weak=False)
        self.event_bus.subscribe(
            Events.Chat.CANCEL_ACTIVE_GENERATIONS,
            self._on_cancel_active_generations,
            weak=False,
        )
        self.event_bus.subscribe("send_periodic_image_request", self._on_send_periodic_image_request, weak=False)
        self.event_bus.subscribe(Events.Chat.CLEAR_CHAT, self._on_clear_chat, weak=False)

        self.event_bus.subscribe(Events.Chat.STAGE_IMAGE, self._on_stage_image, weak=False)
        self.event_bus.subscribe(Events.Chat.CLEAR_STAGED_IMAGES, self._on_clear_staged_images, weak=False)

        self.event_bus.subscribe(Events.Chat.DELETE_MESSAGE, self._on_delete_message, weak=False)
        self.event_bus.subscribe(Events.Chat.DELETE_MESSAGES_FROM, self._on_delete_messages_from, weak=False)
        self.event_bus.subscribe(Events.Chat.REGENERATE, self._on_regenerate, weak=False)
        self.event_bus.subscribe(Events.Chat.REGENERATE_FROM, self._on_regenerate_from, weak=False)
        self.event_bus.subscribe(Events.Chat.RETRY_LAST, self._on_retry_last, weak=False)
        self.event_bus.subscribe(Events.Chat.INSERT_SYSTEM_MESSAGE, self._on_insert_system_message, weak=False)
        self.event_bus.subscribe(Events.Chat.SAVE_SNAPSHOT, self._on_save_snapshot, weak=False)
        self.event_bus.subscribe(Events.Chat.LOAD_SNAPSHOT, self._on_load_snapshot, weak=False)

    def _normalize_character_id(self, data: dict) -> str | None:
        if not isinstance(data, dict):
            return None
        return data.get("character_id") or data.get("char_id") or data.get("character") or None

    def _normalize_sender(self, data: dict) -> str:
        if not isinstance(data, dict):
            return "Player"
        return str(data.get("sender") or data.get("from") or "Player")

    def _resolve_player_message_source_transition(
        self,
        raw_source: object,
    ) -> tuple[PlayerMessageSource, PlayerMessageSource]:
        """Return (current, previous-if-changed) for an explicit Player turn.

        Background events do not carry a source and therefore cannot move the
        transport state. The first explicit source establishes the baseline
        without producing a synthetic "changed" marker.
        """
        current = parse_player_message_source(raw_source)
        if current is PlayerMessageSource.NONE:
            return current, PlayerMessageSource.NONE

        with self._player_message_source_lock:
            previous = self._last_player_message_source
            self._last_player_message_source = current

        if previous is PlayerMessageSource.NONE or previous is current:
            return current, PlayerMessageSource.NONE
        return current, previous

    def _normalize_participants(self, value: Any) -> list[str]:
        if not value:
            return []
        if isinstance(value, str):
            parts = [p.strip() for p in value.split(",")]
            value = [p for p in parts if p]

        if not isinstance(value, list):
            return []

        out: list[str] = []
        seen = set()
        for x in value:
            s = str(x or "").strip()
            if not s:
                continue
            if s.lower() == "player":
                s = "Player"
            if s in seen:
                continue
            out.append(s)
            seen.add(s)
        return out

    def _resolve_character_name(self, character_id: str | None) -> str:
        if not character_id:
            return ""
        return use(CharacterRegistry).display_name_of(str(character_id))

    def _run_request(
        self,
        user_input: str,
        system_input: str = "",
        image_data: list[bytes] | None = None,
        image_source: str = "",
        task_uid: str | None = None,
        event_type: str | None = None,
        character_id: str | None = None,
        sender: str = "Player",
        participants: list[str] | None = None,
        req_id: str | None = None,
        origin_message_id: str | None = None,
        policy: dict | None = None,
        images_shown: bool = False,
        game_state: dict | None = None,
        dialogue: Any = None,
        dialogue_source: DialogueRuntimeSource | str | None = None,
        player_message_source: PlayerMessageSource | str | None = None,
        previous_player_message_source: PlayerMessageSource | str | None = None,
        gm_instruction_override: str | None = None,
        trace_id: str | None = None,
        operation_id: str = "",
        cancellation: CancellationToken | None = None,
        timeline_event_id: str | None = None,
        timeline_initiate: bool = False,
        timeline_turn: TimelineTurn | None = None,
        hardcore_actor_memory: dict | None = None,
    ):
        """Полный путь одного запроса. Выполняется в пуле GENERATION.

        Раньше это была корутина, внутри которой стоял блокирующий sync EventBus RPC —
        то есть на всё время генерации замирал весь asyncio-loop (озвучка, сервер
        игры, telegram), а вызывающий поток шины стоял на fut.result(600).
        """
        eff_policy = None
        req_id = str(req_id or uuid.uuid4().hex)
        timeline_event_id = timeline_event_id or (game_state or {}).get("_timeline_event_id")
        dialogue = parse_dialogue_turn_context(dialogue)
        player_message_source = parse_player_message_source(player_message_source)
        previous_player_message_source = parse_player_message_source(previous_player_message_source)
        runtime_source = dialogue_source or DialogueRuntimeSource.UNITY
        if not isinstance(runtime_source, DialogueRuntimeSource):
            try:
                runtime_source = DialogueRuntimeSource(str(runtime_source).strip().lower())
            except ValueError:
                runtime_source = DialogueRuntimeSource.NONE
        surface_character_ids = self._normalize_participants(list(participants or []))
        normalized_character_id = str(character_id or "").strip()
        if normalized_character_id and not any(
            item.casefold() == normalized_character_id.casefold()
            for item in surface_character_ids
        ):
            surface_character_ids.append(normalized_character_id)
        trace_status = "ok"
        trace_error_stage = ""
        trace_error_type = ""
        voiceover_pending = False
        perf_mark(trace_id, "generation.worker_started")
        stream_id = str(task_uid or req_id or f"stream:{uuid.uuid4().hex}")
        stream_started = False
        stream_thinking_started = False
        stream_assistant_started = False
        stream_finished = False
        stream_current_role = None
        presentation_lock = threading.RLock()
        stream_coalescer = None
        try:
            if cancellation is not None:
                cancellation.raise_if_cancelled()
            sessions = services().get_optional(UnitySessions)
            exact_scope = None
            if hardcore_actor_memory is not None:
                exact_scope = HardcoreActorMemory.from_wire(hardcore_actor_memory)
                if sessions is None or exact_scope.owner_id != character_id or not task_uid:
                    raise InvalidTimelineOperation("Exact model task identity is not verified")
                sessions.assert_actor_memory(exact_scope)
            elif sessions is not None and sessions.active_requires_exact_actor_memory():
                raise InvalidTimelineOperation("An active Hardcore turn needs a verified actor memory stamp")
            elif dialogue is not None and dialogue.conversation_id:
                self.dialogue_runtime_state.update_from_context(dialogue, runtime_source)
            effective_event_type = str(event_type or "chat")
            normalized_event_type = effective_event_type.strip().lower()
            if normalized_event_type in {"game_master_observe", "game_master_command"}:
                eff_policy = resolve_policy(model_event_type=normalized_event_type)
            else:
                eff_policy = (
                    RequestPolicy.from_dict(policy)
                    if isinstance(policy, dict)
                    else resolve_policy(model_event_type=effective_event_type)
                )

            if exact_scope is not None:
                eff_policy = replace(eff_policy, allow_streaming=False, echo_to_ui=False)

            if task_uid:
                self.event_bus.emit(Events.Task.UPDATE_TASK_STATUS, {
                    "uid": task_uid,
                    "status": TaskStatus.PENDING
                })

            is_streaming = bool(self.settings.get("ENABLE_STREAMING", False)) and eff_policy.allow_streaming and eff_policy.echo_to_ui

            show_think_in_gui = bool(self.settings.get("SHOW_THINK_IN_GUI", False))
            effective_character_name = self._resolve_character_name(character_id)

            def append_stream_chunk(text: str) -> None:
                if not text:
                    return
                with presentation_lock:
                    role = stream_current_role or "assistant"
                    self.event_bus.emit(Events.GUI.APPEND_STREAM_CHUNK_UI, {
                        "stream_id": stream_id,
                        "chunk": text,
                        "role": role,
                        "character_id": character_id or "",
                        "surface_character_ids": surface_character_ids,
                    }, delivery=EventDelivery.ORDERED)

            stream_coalescer = TextDeltaCoalescer(append_stream_chunk) if is_streaming else None

            def on_think_chunk(think_chunk: str):
                nonlocal stream_current_role, stream_started, stream_thinking_started
                if not think_chunk:
                    return
                if stream_coalescer is None:
                    return
                if stream_current_role != "think":
                    stream_coalescer.flush()
                with presentation_lock:
                    if stream_current_role != "think":
                        self.event_bus.emit(Events.GUI.PREPARE_STREAM_UI, {
                            "stream_id": stream_id,
                            "character_id": character_id or "",
                            "character_name": effective_character_name,
                            "speaker_name": effective_character_name,
                            "role": "think",
                            "surface_character_ids": surface_character_ids,
                        }, delivery=EventDelivery.ORDERED)
                        stream_current_role = "think"
                        stream_started = True
                    stream_thinking_started = True
                stream_coalescer.push(think_chunk)

            stream_json_filter = StructuredJsonStreamFilter() if is_streaming else None

            def _emit_visible_assistant(text: str):
                nonlocal stream_current_role, stream_started, stream_assistant_started
                if not text:
                    return
                perf_mark_once(trace_id, "response.first_visible_text")
                if stream_coalescer is None:
                    return
                if stream_current_role != "assistant":
                    stream_coalescer.flush()
                with presentation_lock:
                    if stream_current_role != "assistant":
                        self.event_bus.emit(Events.GUI.PREPARE_STREAM_UI, {
                            "stream_id": stream_id,
                            "character_id": character_id or "",
                            "character_name": effective_character_name,
                            "speaker_name": effective_character_name,
                            "role": "assistant",
                            "surface_character_ids": surface_character_ids,
                        }, delivery=EventDelivery.ORDERED)
                        stream_current_role = "assistant"
                        stream_started = True
                    stream_assistant_started = True
                stream_coalescer.push(text)

            def flush_stream_output() -> None:
                if stream_coalescer is not None:
                    stream_coalescer.flush()

            def _route_filtered(pieces) -> None:
                # Фильтр разводит JSON-поток на каналы: reasoning → окно размышлений
                # (если включено), content → основной пузырь ответа.
                for channel, piece in pieces:
                    if channel == "reasoning":
                        if show_think_in_gui:
                            on_think_chunk(piece)
                    else:
                        _emit_visible_assistant(piece)

            def stream_event_handler(event: LLMStreamEvent):
                perf_mark_once(trace_id, "response.first_stream_event", kind=str(getattr(event, "type", "unknown")))
                if not eff_policy.echo_to_ui:
                    return
                if event.type is LLMStreamEventType.REASONING_DELTA:
                    if show_think_in_gui:
                        on_think_chunk(event.text)
                    return
                if event.type is not LLMStreamEventType.TEXT_DELTA:
                    return
                visible = event.text
                if not visible:
                    return
                if stream_json_filter is not None:
                    _route_filtered(stream_json_filter.feed(visible))
                else:
                    _emit_visible_assistant(visible)

            if image_data:
                prepared: list[bytes] = []
                for img in image_data:
                    if isinstance(img, bytes):
                        prepared.append(img)
                    elif isinstance(img, str):
                        try:
                            b64 = img.split(",", 1)[-1]
                            prepared.append(base64.b64decode(b64))
                        except Exception:
                            continue
                image_data = prepared if prepared else None

            from core.tv_observation import normalize_tv_observation, tv_observation_part, format_tv_observation
            tv_observation = normalize_tv_observation((game_state or {}).get("tv_observation"))
            displayed_system_input = system_input
            if tv_observation:
                displayed_system_input = (system_input or "").replace(format_tv_observation(tv_observation), "").strip()
                if effective_event_type == "react":
                    displayed_system_input = ""
            if displayed_system_input and eff_policy.echo_to_ui and image_source != "mita_camera":
                system_message_id = ConversationMessageIds.system()
                ch = self._get_character_ref(character_id)
                if ch and hasattr(ch, "history_manager"):
                    ch.history_manager.append_message({
                        "role": "system",
                        "content": displayed_system_input,
                        "message_id": system_message_id,
                        "time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    })
                self.event_bus.emit(Events.GUI.UPDATE_CHAT_UI, {
                    "role": "system",
                    "response": displayed_system_input,
                    "is_initial": False,
                    "emotion": "",
                    "character_id": character_id or "",
                    "message_id": system_message_id,
                    "surface_character_ids": surface_character_ids,
                }, delivery=EventDelivery.ORDERED)

            if (image_data or tv_observation) and eff_policy.echo_to_ui and not images_shown:
                img_display_role = "assistant" if image_source == "mita_camera" else "user"
                img_content = [
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/jpeg;base64,{base64.b64encode(img).decode('utf-8')}"},
                        "display_role": img_display_role,
                    }
                    for img in (image_data or [])
                ]
                self.event_bus.emit(Events.GUI.UPDATE_CHAT_UI, {
                    "role": img_display_role,
                    "response": ([tv_observation_part(tv_observation)] if tv_observation else []) + img_content,
                    "is_initial": False,
                    "emotion": "",
                    "character_id": character_id or "",
                    "message_id": ConversationMessageIds.incoming(req_id) if req_id else "",
                    "surface_character_ids": surface_character_ids,
                }, delivery=EventDelivery.ORDERED)

            result: ChatGenerationResult | None = use(GenerationService).generate_chat(
                ChatGenerationRequest(
                    character_id=character_id,
                    user_input=user_input,
                    system_input=system_input,
                    image_data=list(image_data or []),
                    image_source=image_source,
                    stream_event_callback=stream_event_handler if is_streaming else None,
                    event_type=effective_event_type,
                    sender=sender,
                    participants=list(participants or []),
                    req_id=req_id,
                    origin_message_id=origin_message_id,
                    timeline_event_id=timeline_event_id,
                    timeline_initiate=timeline_initiate,
                    timeline_turn=timeline_turn,
                    hardcore_actor_memory=hardcore_actor_memory,
                    task_uid=task_uid,
                    trace_id=trace_id,
                    cancellation=cancellation,
                    policy=eff_policy,
                    game_state=dict(game_state or {}),
                    dialogue=parse_dialogue_turn_context(dialogue),
                    player_message_source=player_message_source,
                    previous_player_message_source=previous_player_message_source,
                    gm_instruction_override=gm_instruction_override,
                )
            )

            if cancellation is not None:
                cancellation.raise_if_cancelled()

            if exact_scope is not None:
                sessions.assert_actor_memory(exact_scope)
            if result is None:
                trace_status = "error"
                trace_error_stage = "generation"
                if task_uid:
                    self.event_bus.emit(Events.Task.UPDATE_TASK_STATUS, {
                        "uid": task_uid,
                        "status": TaskStatus.FAILED_ON_GENERATION,
                        "error": "Failed to generate response"
                    })
                return None

            response_text = result.text
            voice_profile = result.voice_profile
            effective_character_id = result.character_id or character_id
            think_text = result.think
            structured_data = result.structured
            assistant_message_id = result.message_id
            sample_id = getattr(result, "sample_id", "") or ""
            context_snapshot_id = getattr(result, "context_snapshot_id", "") or ""
            structured_parse_level = getattr(result, "structured_parse_level", "") or ""
            control_plane_trusted = bool(getattr(result, "control_plane_trusted", False))
            perf_mark(trace_id, "response.generated", chars=len(response_text or ""))
            trace = get_trace(trace_id)
            if trace is not None:
                trace.set_attribute("response_chars", len(response_text or ""))

            # GameMaster may comment on a dialogue, but never participates in the
            # Mita-to-Mita turn queue. Unity consumes only the semantic GM intents.
            if str(effective_character_id or "").strip() == "GameMaster":
                raw_system_input = str(system_input or "").strip()
                configured_task = str(
                    gm_instruction_override
                    if gm_instruction_override is not None
                    else self.settings.get("GM_SMALL_PROMPT", "")
                ).strip()
                has_explicit_test_task = "[INSTRUCTION]" in raw_system_input
                if (
                    not isinstance(structured_data, dict)
                    and (configured_task or has_explicit_test_task)
                ):
                    structured_data = {"segments": []}
                    control_plane_trusted = True

                if isinstance(structured_data, dict):
                    structured_data = dict(structured_data)
                    # A task configured by the user is trusted control-plane input.
                    # Prefer an explicit test instruction, otherwise use the live GM task.
                    raw_system_input = str(system_input or "").strip()
                    if "[INSTRUCTION]" in raw_system_input:
                        explicit_instruction = raw_system_input.replace(
                            "[INSTRUCTION]",
                            "",
                        ).replace(
                            "[/INSTRUCTION]",
                            "",
                        ).strip()
                    else:
                        explicit_instruction = str(
                            gm_instruction_override
                            if gm_instruction_override is not None
                            else self.settings.get("GM_SMALL_PROMPT", "")
                        ).strip()
                    has_actionable_directive = False
                    segments = structured_data.get("segments", [])
                    if not isinstance(segments, list):
                        segments = []
                        structured_data["segments"] = segments
                    if explicit_instruction and not control_plane_trusted:
                        segments = []
                        structured_data["segments"] = segments
                    for segment in segments:
                        if not isinstance(segment, dict):
                            continue
                        intents = segment.get("intents", [])
                        if not isinstance(intents, list):
                            intents = []
                        valid_intents = []
                        for intent in intents:
                            if not isinstance(intent, dict):
                                continue
                            intent_type = str(intent.get("type") or "").strip()
                            payload = intent.get("payload")
                            payload = dict(payload) if isinstance(payload, dict) else {}
                            if intent_type == "dialogue.send_system_message":
                                # Gemini occasionally emits an empty personal intent.
                                # It is not executable and must not poison an otherwise
                                # valid GameMaster turn.
                                if not str(payload.get("character") or "").strip() or not str(payload.get("message") or "").strip():
                                    continue
                                has_actionable_directive = True
                            if intent_type == "dialogue.broadcast_system_message":
                                if explicit_instruction and not str(payload.get("message") or "").strip():
                                    payload["message"] = explicit_instruction
                                has_actionable_directive = (
                                    has_actionable_directive
                                    or bool(str(payload.get("message") or "").strip())
                                )
                            valid_intents.append({**intent, "type": intent_type, "payload": payload})
                        segment["intents"] = valid_intents
                    if explicit_instruction and not has_actionable_directive:
                        # Explicit tester/GM instructions are authoritative. The
                        # model may omit the action despite selecting narration;
                        # preserve the scene directive as a deterministic fallback.
                        carrier = next((item for item in segments if isinstance(item, dict)), None)
                        if carrier is None:
                            carrier = {"text": " ", "intents": []}
                            segments.append(carrier)
                        carrier.setdefault("intents", []).append({
                            "type": "dialogue.broadcast_system_message",
                            "payload": {"message": explicit_instruction},
                        })
            structured_game_master_result = (
                str(effective_character_id or "").strip() == "GameMaster"
                and isinstance(structured_data, dict)
            )
            if structured_game_master_result and not str(response_text or "").strip():
                response_text = ""
            exact_nonverbal_result = (
                exact_scope is not None and (game_state or {}).get("hardcore_gameplay") is True
                and control_plane_trusted and isinstance(structured_data, dict)
                and any(isinstance(segment, dict) and any(segment.get(key) for key in
                    ("intents", "emotions", "animations", "idle_animations"))
                    for segment in (structured_data.get("segments") or []))
            )
            if not response_text and not structured_game_master_result and not exact_nonverbal_result:
                generation_error = str(getattr(result, "error", "") or "Empty response")
                error_details = getattr(result, "error_details", None)
                if task_uid:
                    task_result = {"error_details": error_details} if error_details else None
                    self.event_bus.emit(Events.Task.UPDATE_TASK_STATUS, {
                        "uid": task_uid,
                        "status": TaskStatus.FAILED_ON_GENERATION,
                        "result": task_result,
                        "error": generation_error,
                    })
                trace_status = "error"
                trace_error_stage = "generation.empty_response"
                if eff_policy.echo_to_ui:
                    failed_event = {
                        "error": generation_error,
                        "message_id": ConversationMessageIds.incoming(req_id) if req_id else "",
                        "character_id": str(character_id or ""),
                    }
                    if error_details:
                        failed_event["error_details"] = error_details
                    self.event_bus.emit(Events.Model.ON_FAILED_RESPONSE, failed_event)
                return None

            task_response_text = " " if (structured_game_master_result or exact_nonverbal_result) and not response_text else response_text
            exact_gameplay = exact_scope is not None and (game_state or {}).get("hardcore_gameplay") is True
            task_structured_data = structured_data if exact_scope is None or exact_gameplay else None
            if exact_scope is not None and not exact_gameplay:
                control_plane_trusted = False
                structured_parse_level = ""
            if exact_scope is None and task_uid and not supports_interim_tool_speech(task_uid) and getattr(result, "tool_preludes", ()):
                task_response_text, task_structured_data = self._compose_unity_tool_reply(
                    task_response_text,
                    structured_data,
                    result.tool_preludes,
                )
                logger.info(
                    "[ChatController] Unity task %s: included %d historical tool opener(s) "
                    "in final text and voice.",
                    task_uid, len(result.tool_preludes),
                )
            effective_character_name = self._resolve_character_name(
                exact_scope.template_id if exact_scope is not None else effective_character_id,
            )

            if is_streaming and eff_policy.echo_to_ui:
                # Мы НЕ вызываем PREPARE_STREAM_UI здесь, так как он будет вызван
                # динамически в stream_event_handler при получении первой дельты
                # (либо для think, либо для assistant).
                pass

            # Flush any held-back tail from stream filters
            if is_streaming and eff_policy.echo_to_ui:
                if stream_json_filter is not None:
                    _route_filtered(stream_json_filter.flush_visible())
                flush_stream_output()

            voice_text = task_response_text
            if getattr(result, "roleplay_enabled", False):
                voice_text = roleplay_spoken_text(voice_text)

            if exact_scope is not None:
                sessions.assert_actor_memory(exact_scope)
            if (response_text and voice_text and self.settings.get("USE_VOICEOVER") and eff_policy.allow_voiceover
                    and not (isinstance(voice_profile, dict) and voice_profile.get("voice_enabled") is False)):
                if isinstance(voice_profile, dict):
                    is_game_master = (voice_profile.get("character_id") == "GameMaster")
                    if (not is_game_master) or bool(self.settings.get("GM_VOICE", False)):
                        # Carry the complete response into TTS. A fast voice result
                        # must not depend on an earlier VOICING event being processed.
                        voice_task_result = (
                            self._build_task_result(
                                task_response_text, task_structured_data,
                                structured_parse_level=structured_parse_level,
                                control_plane_trusted=control_plane_trusted,
                            )
                            if task_uid else None
                        )
                        if task_uid:
                            self.event_bus.emit(Events.Task.UPDATE_TASK_STATUS, {
                                "uid": task_uid,
                                "status": TaskStatus.VOICING,
                                "result": voice_task_result,
                            })

                        speaker = voice_profile.get("silero_command", "")
                        if self.settings.get("AUDIO_BOT") == "@CrazyMitaAIbot":
                            speaker = voice_profile.get("miku_tts_name", "Player")

                        perf_mark(trace_id, "tts.requested")
                        self.event_bus.emit(Events.Audio.VOICEOVER_REQUESTED, {
                            "text": voice_text,
                            "speaker": speaker,
                            "task_uid": task_uid,
                            "task_result": voice_task_result,
                            "character_id": effective_character_id,
                            "voice_profile": voice_profile,
                            **({"hardcore_actor_memory": hardcore_actor_memory} if exact_scope is not None else {}),
                            "message_id": assistant_message_id,
                            "trace_id": trace_id,
                        })
                        voiceover_pending = True
                    else:
                        if task_uid:
                            self.event_bus.emit(Events.Task.UPDATE_TASK_STATUS, {
                                "uid": task_uid,
                                "status": TaskStatus.SUCCESS,
                                "result": self._build_task_result(task_response_text, task_structured_data, structured_parse_level=structured_parse_level, control_plane_trusted=control_plane_trusted)
                            })
                else:
                    if task_uid:
                        self.event_bus.emit(Events.Task.UPDATE_TASK_STATUS, {
                            "uid": task_uid,
                            "status": TaskStatus.SUCCESS,
                            "result": self._build_task_result(task_response_text, task_structured_data, structured_parse_level=structured_parse_level, control_plane_trusted=control_plane_trusted)
                        })
            else:
                if task_uid:
                    self.event_bus.emit(Events.Task.UPDATE_TASK_STATUS, {
                        "uid": task_uid,
                        "status": TaskStatus.SUCCESS,
                        "result": self._build_task_result(task_response_text, task_structured_data, structured_parse_level=structured_parse_level, control_plane_trusted=control_plane_trusted)
                    })

            if is_streaming and eff_policy.echo_to_ui:
                if show_think_in_gui and think_text and not stream_thinking_started:
                    on_think_chunk(think_text.strip())
                if not stream_assistant_started and response_text:
                    _emit_visible_assistant(response_text)
                flush_stream_output()

                # message_id рождается только при записи в историю — то есть уже
                # после того, как пузырь показан. Без него у стримингового
                # сообщения не к чему привязать контекстное меню.
                finish_payload = {
                    "stream_id": stream_id,
                    "message_id": assistant_message_id or "",
                    "character_id": effective_character_id or "",
                    "sample_id": sample_id or "",
                    "context_snapshot_id": context_snapshot_id or "",
                    "surface_character_ids": surface_character_ids,
                }
                if structured_data:
                    finish_payload["structured_data"] = structured_data
                perf_mark(trace_id, "response.ui_complete")
                self.event_bus.emit(Events.GUI.FINISH_STREAM_UI, finish_payload, delivery=EventDelivery.ORDERED)
                stream_finished = True
                # При стриминге весь текст (think и assistant) уже выведен
                # в UI в реальном времени. Повторный UPDATE_CHAT_UI не нужен.
            elif (not is_streaming) and eff_policy.echo_to_ui:
                perf_mark_once(trace_id, "response.first_visible_text")
                # Для не-стриминга отправляем think перед основным ответом
                if show_think_in_gui and think_text:
                    self.event_bus.emit(Events.GUI.UPDATE_CHAT_UI, {
                        "role": "think",
                        "response": [
                            {"type": "meta", "speaker": effective_character_name or ""},
                            {"type": "text", "text": think_text.strip()},
                        ],
                        "is_initial": False,
                        "emotion": "",
                        "character_id": effective_character_id or "",
                        "character_name": effective_character_name or "",
                        "speaker_name": effective_character_name or "",
                        "message_id": assistant_message_id or "",
                        "surface_character_ids": surface_character_ids,
                    }, delivery=EventDelivery.ORDERED)
                self.event_bus.emit(Events.GUI.UPDATE_CHAT_UI, {
                    "role": "assistant",
                    "response": response_text if response_text is not None else "...",
                    "is_initial": False,
                    "emotion": "",
                    "character_id": effective_character_id or "",
                    "character_name": effective_character_name or "",
                    "speaker_name": effective_character_name or "",
                    "structured_data": structured_data,
                    "message_id": assistant_message_id,
                    "sample_id": sample_id or "",
                    "context_snapshot_id": context_snapshot_id or "",
                    "surface_character_ids": surface_character_ids,
                }, delivery=EventDelivery.ORDERED)
                perf_mark(trace_id, "response.ui_complete")
            self.event_bus.emit(Events.GUI.UPDATE_STATUS)
            self.event_bus.emit(Events.GUI.UPDATE_DEBUG_INFO)
            self.event_bus.emit(Events.GUI.UPDATE_TOKEN_COUNT)

            return response_text

        except OperationCancelledError:
            trace_status = "cancelled"
            trace_error_stage = "generation.cancelled"
            trace_error_type = "OperationCancelledError"
            if task_uid:
                self.event_bus.emit(Events.Task.UPDATE_TASK_STATUS, {
                    "uid": task_uid,
                    "status": TaskStatus.CANCELLED,
                    "error": "Cancelled by user",
                })
            return None
        except Exception as e:
            trace_status = "error"
            trace_error_stage = "generation"
            trace_error_type = type(e).__name__
            logger.error(f"Ошибка в обработке запроса: {format_exception(e)}", exc_info=True)
            if task_uid:
                self.event_bus.emit(Events.Task.UPDATE_TASK_STATUS, {
                    "uid": task_uid,
                    "status": TaskStatus.FAILED_ON_GENERATION,
                    "error": format_exception(e)
                })
            if eff_policy and eff_policy.echo_to_ui:
                self.event_bus.emit(Events.Model.ON_FAILED_RESPONSE, {
                    "error": f"Ошибка: {format_exception(e)[:50]}...",
                    "message_id": ConversationMessageIds.incoming(req_id) if req_id else "",
                    "character_id": str(character_id or ""),
                })
            return None
        finally:
            if stream_coalescer is not None:
                stream_coalescer.close(flush=True)
            if stream_started and not stream_finished:
                try:
                    self.event_bus.emit(
                        Events.GUI.FINISH_STREAM_UI,
                        {
                            "stream_id": stream_id,
                            "character_id": character_id or "",
                            "aborted": True,
                        },
                        delivery=EventDelivery.ORDERED,
                    )
                except Exception:
                    pass
            self._finish_generation(operation_id)
            if trace_id and not voiceover_pending:
                performance_traces().finish(
                    trace_id,
                    trace_status,
                    error_stage=trace_error_stage,
                    error_type=trace_error_type,
                )

    def _submit_request(self, **kwargs) -> None:
        """Ставит запрос в пул генераций. Переполнение — явный отказ, а не рост очереди."""
        task_uid = kwargs.get("task_uid")
        trace_id = kwargs.get("trace_id")
        with trace_scope(trace_id):
            conversation_timeline = services().get_optional(ConversationTimeline)
            sessions = services().get_optional(UnitySessions)
            if conversation_timeline is not None and (kwargs.get("hardcore_actor_memory") is not None
                    or sessions is None or not sessions.active_requires_exact_actor_memory()):
                game_state = kwargs.get("game_state") or {}
                consumed = game_state.get("_timeline_event_ids") or ()
                kwargs["timeline_turn"] = conversation_timeline.runtime.capture(
                    character_id=str(kwargs.get("character_id") or ""),
                    consumed_event_ids=tuple(str(item) for item in consumed if item),
                )
            operation_id = str(trace_id or uuid.uuid4().hex)
            cancellation = CancellationToken()
            kwargs["operation_id"] = operation_id
            kwargs["cancellation"] = cancellation
            self._register_generation(operation_id, cancellation, str(kwargs.get("character_id") or ""))
            perf_mark(trace_id, "generation.enqueued")
            try:
                executors().try_submit(Pools.GENERATION, self._run_request, **kwargs)
            except PoolSaturated:
                self._finish_generation(operation_id)
                performance_traces().finish(trace_id, "rejected", error_stage="generation.pool", error_type="PoolSaturated")
                logger.warning("Очередь генераций переполнена — запрос отклонён.")
                if task_uid:
                    self.event_bus.emit(Events.Task.UPDATE_TASK_STATUS, {
                        "uid": task_uid,
                        "status": TaskStatus.FAILED_ON_GENERATION,
                        "error": "Generation queue is full",
                    })
                req_id = str(kwargs.get("req_id") or "").strip()
                self.event_bus.emit(Events.Model.ON_FAILED_RESPONSE, {
                    "error": "Слишком много запросов одновременно. Подождите ответа.",
                    "message_id": ConversationMessageIds.incoming(req_id) if req_id else "",
                    "character_id": str(kwargs.get("character_id") or ""),
                })

    def _ensure_perf_trace(self, data: dict) -> str:
        trace_id = str(data.get("trace_id") or "").strip() or None
        if trace_id and get_trace(trace_id) is not None:
            return trace_id
        trace = performance_traces().start(
            source=self._resolve_perf_source(data),
            trace_id=trace_id,
            attributes={
                "event_type": str(data.get("event_type") or "chat"),
                "character_id": str(self._normalize_character_id(data) or ""),
                "req_id": str(data.get("req_id") or ""),
                "task_uid": str(data.get("task_uid") or ""),
                "streaming": bool(self.settings.get("ENABLE_STREAMING", False)),
                "voice_method": str(self.settings.get("VOICEOVER_METHOD", "") or ""),
                "input_chars": len(str(data.get("user_input") or "")),
                "image_count": len(data.get("image_data") or []) if isinstance(data.get("image_data"), list) else 0,
            },
        )
        return trace.trace_id

    @staticmethod
    def _resolve_perf_source(data: dict) -> str:
        event_type = str(data.get("event_type") or "chat")
        if event_type in {"idle", "periodic", "camera", "camera_snapshot_result"}:
            return event_type
        image_source = str(data.get("image_source") or "").strip().lower()
        if image_source == "mita_camera":
            return "camera"
        return "desktop"

    def _on_send_message(self, event: Event):
        data = event.data or {}
        image_data = data.get("image_data", [])
        trace_id = self._ensure_perf_trace(data)
        sessions = services().get_optional(UnitySessions)
        exact_mode = data.get("hardcore_actor_memory") is not None or (
            sessions is not None and sessions.active_requires_exact_actor_memory()
        )
        if exact_mode or "previous_player_message_source" in data:
            player_message_source = parse_player_message_source(data.get("player_message_source"))
            previous_player_message_source = parse_player_message_source(
                data.get("previous_player_message_source")
            )
        else:
            player_message_source, previous_player_message_source = (
                self._resolve_player_message_source_transition(
                    data.get("player_message_source")
                )
            )

        # Запоминаем ручную отправку пользователя (без task_uid — это не игровой/
        # телеграм-ход), чтобы кнопка «отправить снова» на упавшем пузыре могла
        # повторить ровно тот же запрос. Копия — чтобы вызывающий не менял её потом.
        req_id = str(data.get("req_id") or "").strip()
        retry_message_id = str(data.get("unity_retry_message_id") or "")
        if retry_message_id and not exact_mode:
            current_source = player_message_source.value
            previous_source = previous_player_message_source.value
            if not UnityRetryStore.update_request_context(
                str(self._normalize_character_id(data) or ""),
                retry_message_id,
                player_message_source=current_source,
                previous_player_message_source=previous_source,
            ):
                logger.error("Could not persist Unity retry source context %s", retry_message_id)
        if (
            req_id and not exact_mode
            and not data.get("task_uid")
            and str(data.get("event_type") or "chat") == "chat"
        ):
            self._last_ui_request = dict(data)
            message_id = ConversationMessageIds.incoming(req_id)
            self._ui_requests_by_message_id[message_id] = dict(data)
            while len(self._ui_requests_by_message_id) > 256:
                self._ui_requests_by_message_id.pop(next(iter(self._ui_requests_by_message_id)))

        if image_data:
            self.event_bus.emit(Events.Capture.UPDATE_LAST_IMAGE_REQUEST_TIME)

        self._submit_request(
            user_input=data.get("user_input", ""),
            system_input=data.get("system_input", ""),
            image_data=image_data,
            image_source=data.get("image_source", ""),
            task_uid=data.get("task_uid"),
            event_type=str(data.get("event_type") or "chat"),
            character_id=self._normalize_character_id(data),
            sender=self._normalize_sender(data),
            participants=self._normalize_participants(data.get("participants")),
            req_id=data.get("req_id"),
            origin_message_id=data.get("origin_message_id"),
            policy=data.get("policy"),
            images_shown=bool(data.get("images_shown", False)),
            game_state=data.get("game_state"),
            dialogue=data.get("dialogue"),
            dialogue_source=data.get("dialogue_source"),
            player_message_source=player_message_source,
            previous_player_message_source=previous_player_message_source,
            gm_instruction_override=data.get("gm_instruction_override"),
            hardcore_actor_memory=data.get("hardcore_actor_memory"),
            trace_id=trace_id,
        )

    @staticmethod
    def _compose_unity_tool_reply(
        final_text: str,
        structured_data: dict | None,
        tool_preludes: tuple[str, ...],
    ) -> tuple[str, dict | None]:
        """Deliver every spoken tool opener with the final Unity task.

        The game has one terminal response per task. Intermediate voice clips
        are not individually deliverable in that protocol; combining the
        transcript and TTS at completion preserves order and avoids an early
        SUCCESS that would consume the task before its final text arrives.
        """
        openers = [
            str(text).strip()
            for text in (tool_preludes or ())
            if str(text).strip()
        ]
        if not openers:
            return final_text, structured_data

        combined_text = "\n".join([*openers, str(final_text or "")])
        if not isinstance(structured_data, dict):
            return combined_text, structured_data

        combined_data = dict(structured_data)
        segments = structured_data.get("segments")
        if isinstance(segments, list) and segments:
            # Copy the list, not the segment dictionaries: final intents and
            # their target speakers still belong to the final LLM response.
            combined_data["segments"] = [
                *({"text": text} for text in openers),
                *segments,
            ]
        else:
            combined_data["segments"] = [{"text": combined_text}]
        return combined_text, combined_data

    @staticmethod
    def _build_task_result(
        response_text: str,
        structured_data: dict | None = None,
        *,
        structured_parse_level: str = "",
        control_plane_trusted: bool = False,
    ) -> dict:
        """Build the response contract; addressees live only on individual segments."""
        result = {
            "response_protocol_version": RESPONSE_PROTOCOL_VERSION,
            "response": response_text,
        }
        if structured_data:
            result["segments"] = structured_data.get("segments", [])
            result["attitude_change"] = structured_data.get("attitude_change", 0)
            result["boredom_change"] = structured_data.get("boredom_change", 0)
            result["stress_change"] = structured_data.get("stress_change", 0)
            result["memory_add"] = structured_data.get("memory_add", [])
            result["memory_update"] = structured_data.get("memory_update", [])
            result["memory_delete"] = structured_data.get("memory_delete", [])
            result["memory_merge"] = structured_data.get("memory_merge", [])
            result["reminder_add"] = structured_data.get("reminder_add", [])
            result["reminder_delete"] = structured_data.get("reminder_delete", [])
            result["timer_add"] = structured_data.get("timer_add", [])
            result["structured_parse_level"] = structured_parse_level
            result["control_plane_trusted"] = bool(control_plane_trusted)
        return result

    def _on_get_llm_processing_status(self, event: Event):
        return self.llm_processing

    def _on_send_periodic_image_request(self, event: Event):
        data = event.data or {}
        trace_id = self._ensure_perf_trace(data)

        if data.get("image_data"):
            self.event_bus.emit(Events.Capture.UPDATE_LAST_IMAGE_REQUEST_TIME)

        self._submit_request(
            user_input=data.get("user_input", ""),
            system_input=data.get("system_input", ""),
            image_data=data.get("image_data", []),
            image_source=data.get("image_source", ""),
            task_uid=data.get("task_uid"),
            event_type=data.get("event_type"),
            character_id=self._normalize_character_id(data),
            sender=self._normalize_sender(data),
            participants=self._normalize_participants(data.get("participants")),
            policy=data.get("policy"),
            game_state=data.get("game_state"),
            dialogue=data.get("dialogue"),
            trace_id=trace_id,
        )

    def _on_clear_chat(self, event: Event):
        pass

    def stage_image_bytes(self, img_bytes: bytes) -> int:
        fd, tmp_path = tempfile.mkstemp(suffix=".png", prefix="nm_clip_")
        os.close(fd)
        with open(tmp_path, "wb") as f:
            f.write(img_bytes)

        self.staged_images.append(tmp_path)
        self._owned_staged_images.add(tmp_path)
        logger.info(f"Clipboard image staged: {tmp_path}")
        return len(self.staged_images)

    def clear_staged_images(self):
        for tmp_path in list(self._owned_staged_images):
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except Exception as e:
                logger.warning(f"Failed to delete staged temp image {tmp_path}: {format_exception(e)}")
            finally:
                self._owned_staged_images.discard(tmp_path)
        self.staged_images.clear()

    def _on_stage_image(self, event: Event):
        image_data = (event.data or {}).get("image_data")
        if image_data:
            if isinstance(image_data, bytes):
                self.stage_image_bytes(image_data)
            elif isinstance(image_data, str):
                self.staged_images.append(image_data)

    def _on_clear_staged_images(self, event: Event):
        self.clear_staged_images()

    # ── Debug panel helpers ──────────────────────────────────────────────────

    def _get_character_ref(self, character_id: str):
        if not character_id:
            return None
        return use(CharacterRegistry).get(str(character_id))

    def _get_current_character_id(self) -> str:
        return use(CharacterRegistry).current_id()

    def _on_delete_message(self, event: Event):
        data = event.data or {}
        message_id = data.get("message_id", "")
        character_id = data.get("character_id", "") or self._get_current_character_id()
        if not message_id:
            return
        character = self._get_character_ref(character_id)
        if character is None:
            logger.warning(f"[ChatController] DELETE_MESSAGE: персонаж '{character_id}' не найден")
            return
        deleted = character.history_manager.delete_message(message_id)
        retry_deleted = UnityRetryStore.remove(character_id, message_id)
        requests = getattr(self, "_ui_requests_by_message_id", {})
        request = requests.get(message_id)
        local_deleted = bool(request and str(request.get("character_id") or character_id) == character_id)
        if deleted or retry_deleted or local_deleted:
            requests.pop(message_id, None)
            self.event_bus.emit(Events.GUI.RELOAD_CHAT_HISTORY, {
                "deleted_message_id": message_id,
                "character_id": character_id,
            })
            logger.info(f"[ChatController] Удалено сообщение {message_id}")
        else:
            logger.warning(f"[ChatController] Сообщение {message_id} не найдено")

    def _on_delete_messages_from(self, event: Event):
        data = event.data or {}
        message_id = data.get("message_id", "")
        character_id = data.get("character_id", "") or self._get_current_character_id()
        edit_mode = bool(data.get("edit_mode", False))
        if not message_id:
            return
        character = self._get_character_ref(character_id)
        if character is None:
            logger.warning(f"[ChatController] DELETE_MESSAGES_FROM: персонаж '{character_id}' не найден")
            return

        if edit_mode:
            # Find the message text before deleting
            history_data = character.history_manager.load_history()
            messages = history_data.get("messages", [])
            target_msg = next((m for m in messages if m.get("message_id") == message_id), None)
            if target_msg:
                content = target_msg.get("content", "")
                text = content if isinstance(content, str) else ""
                if isinstance(content, list):
                    for item in content:
                        if isinstance(item, dict) and item.get("type") == "text":
                            text = item.get("text") or item.get("content", "")
                            break
                character.history_manager.delete_messages_from(message_id)
                self.event_bus.emit(Events.GUI.RELOAD_CHAT_HISTORY)
                self.event_bus.emit(Events.GUI.INSERT_TEXT_TO_INPUT, text)
        else:
            character.history_manager.delete_messages_from(message_id)
            self.event_bus.emit(Events.GUI.RELOAD_CHAT_HISTORY)

    def _on_retry_last(self, event: Event):
        """Повторно отправить выбранный упавший запрос пользователя.

        Пузырь пользователя уже нарисован (эхо делает app_shell при исходной
        отправке), а в историю ход не попал — поэтому просто пере-отправляем
        сохранённый запрос. Дубля пузыря не будет: путь SEND_MESSAGE сам эхо не
        рисует, а image-пузыри защищены флагом images_shown из исходной отправки.
        """
        data = event.data if isinstance(event.data, dict) else {}
        message_id = str(data.get("message_id") or "")
        character_id = str(data.get("character_id") or "")
        request = self._ui_requests_by_message_id.get(message_id) if message_id else None
        if message_id and request is None:
            executors().submit(
                Pools.IO,
                self._retry_unity_request,
                character_id,
                message_id,
            )
            return
        if not message_id:
            # Совместимость со старым вызовом без id: тогда доступен только
            # прежний сценарий «повторить последний запрос».
            request = self._last_ui_request
        if not request:
            logger.warning("[ChatController] RETRY_LAST: нет сохранённого запроса для повтора")
            if message_id:
                self.event_bus.emit(Events.Model.ON_FAILED_RESPONSE, {
                    "error": "Исходные данные запроса недоступны, повторить его нельзя.",
                    "message_id": message_id,
                    "character_id": character_id,
                })
            return
        if message_id:
            self.event_bus.emit(Events.GUI.CLEAR_CHAT_MESSAGE_ERROR, {
                "message_id": message_id,
                "character_id": str(data.get("character_id") or request.get("character_id") or ""),
            })
        self.event_bus.emit(Events.Chat.SEND_MESSAGE, dict(request))

    def _retry_unity_request(self, character_id: str, message_id: str) -> None:
        task = None
        claimed = None
        try:
            claimed = UnityRetryStore.claim(character_id, message_id)
            if claimed is None:
                existing = UnityRetryStore.get(character_id, message_id)
                if existing is None:
                    self._show_unity_retry_error(
                        "Данные Unity-запроса не сохранены или устарели; повтор невозможен.",
                        message_id,
                        character_id,
                    )
                elif existing.get("status") == "unretryable":
                    self._show_unity_retry_error(
                        str(existing.get("error") or "Повреждены данные исходного запроса."),
                        message_id,
                        character_id,
                    )
                elif existing.get("status") in UnityRetryStore.RETRYABLE_STATUSES:
                    self._show_unity_retry_error(
                        "Не удалось сохранить состояние повтора. Попробуйте ещё раз.",
                        message_id,
                        character_id,
                    )
                return

            prior_status = str(claimed.get("claimed_from_status") or "needs_generation")
            owner = str(use(GameLinkService).player_turn_owner() or "")
            if not owner:
                self._release_unity_retry_claim(
                    character_id,
                    message_id,
                    prior_status,
                    "Подключите игру, чтобы повторить запрос.",
                )
                self._show_unity_retry_error("Подключите игру, чтобы повторить запрос.", message_id, character_id)
                return

            stored_task_data = dict(claimed.get("task_data") or {})
            stored_task_data["client_id"] = owner
            stored_task_data["unity_retry_message_id"] = message_id
            task_type = str(claimed.get("task_type") or "chat")
            task = use(TaskService).create_task(task_type, stored_task_data)
            if task is None or not getattr(task, "uid", None):
                raise RuntimeError("Не удалось создать игровую задачу для повтора")
            if not UnityRetryStore.set_active_task(character_id, message_id, task.uid):
                raise RuntimeError("Не удалось связать повтор с новой игровой задачей")
            self.event_bus.emit(Events.GUI.CLEAR_CHAT_MESSAGE_ERROR, {
                "message_id": message_id,
                "character_id": character_id,
            })

            if prior_status == "generated_pending_delivery":
                result = claimed.get("result")
                if not isinstance(result, dict):
                    raise RuntimeError("Сохранённый ответ повреждён; повторная генерация отключена")
                if use(TaskService).update_task_status(task.uid, TaskStatus.SUCCESS, result=result) is None:
                    raise RuntimeError("Не удалось создать задачу доставки сохранённого ответа")
                return

            self.event_bus.emit(Events.Server.SEND_TASK_UPDATE, {"task": task})

            request = dict(claimed.get("request") or {})
            request["task_uid"] = task.uid
            request["client_id"] = owner
            request["unity_retry_message_id"] = message_id
            request["images_shown"] = True
            request["event_type"] = "chat"
            self.event_bus.emit(Events.Chat.SEND_MESSAGE, request)
        except Exception as exc:
            if task is not None and getattr(task, "uid", None):
                try:
                    use(TaskService).update_task_status(
                        task.uid,
                        TaskStatus.ABORTED,
                        error=str(exc),
                    )
                except Exception:
                    logger.exception("Failed to abort orphan Unity retry task %s", task.uid)
            self._release_unity_retry_claim(
                character_id,
                message_id,
                str((claimed or {}).get("claimed_from_status") or "needs_generation"),
                str(exc),
            )
            logger.exception("Failed to retry Unity request %s", message_id)
            self._show_unity_retry_error(str(exc), message_id, character_id)

    @staticmethod
    def _release_unity_retry_claim(
        character_id: str,
        message_id: str,
        prior_status: str,
        error: str,
    ) -> None:
        released_status = (
            "generated_pending_delivery"
            if prior_status == "generated_pending_delivery"
            else "needs_generation"
        )
        if not UnityRetryStore.transition(
            character_id,
            message_id,
            expected_statuses={"generating", "delivery_retrying"},
            status=released_status,
            error=error,
            task_uid="",
        ):
            logger.error("Could not release Unity retry claim %s", message_id)

    def _show_unity_retry_error(self, error: str, message_id: str, character_id: str) -> None:
        self.event_bus.emit(Events.Model.ON_FAILED_RESPONSE, {
            "error": error,
            "message_id": message_id,
            "character_id": character_id,
        })

    def _on_regenerate(self, event: Event):
        data = event.data or {}
        character_id = data.get("character_id", "") or self._get_current_character_id()
        character = self._get_character_ref(character_id)
        if character is None:
            logger.warning(f"[ChatController] REGENERATE: персонаж '{character_id}' не найден")
            return

        history_data = character.history_manager.load_history()
        messages = history_data.get("messages", [])

        # Find last assistant message
        last_assistant_idx = None
        for i in range(len(messages) - 1, -1, -1):
            if messages[i].get("role") == "assistant":
                last_assistant_idx = i
                break

        if last_assistant_idx is None:
            logger.warning("[ChatController] REGENERATE: нет assistant-сообщения в истории")
            return

        # Find the preceding user message
        last_user_idx = None
        last_user_text = ""
        for i in range(last_assistant_idx - 1, -1, -1):
            if messages[i].get("role") == "user":
                last_user_idx = i
                content = messages[i].get("content", "")
                if isinstance(content, str):
                    last_user_text = content
                elif isinstance(content, list):
                    for item in content:
                        if isinstance(item, dict) and item.get("type") == "text":
                            last_user_text = item.get("text") or item.get("content", "")
                            break
                break

        # Detect if the preceding user message is actually a system-as-user message
        # (stored with [Системное]: prefix). In that case keep it and just regenerate.
        _SYS_PREFIX = "[Системное]:"
        _is_sys_as_user = False
        if last_user_idx is not None:
            _raw = last_user_text
            if isinstance(_raw, str) and _raw.lstrip().startswith(_SYS_PREFIX):
                _is_sys_as_user = True

        if _is_sys_as_user:
            # Keep the system-as-user message, only remove the assistant response
            assistant = messages[last_assistant_idx]
            message_id = str(assistant.get("message_id") or "")
            if message_id:
                character.history_manager.delete_messages_from(message_id)
            else:
                character.history_manager.delete_messages_from_row(assistant.get("_history_row_id"))
            widgets_to_remove = self._count_widgets_for_slice(messages[last_assistant_idx:])
            self.event_bus.emit(Events.GUI.REMOVE_LAST_CHAT_WIDGETS, {"count": widgets_to_remove})
            self.event_bus.emit(Events.Chat.SEND_MESSAGE, {
                "user_input": " ",
                "character_id": character_id,
            })
            return

        # Remove both the user and assistant messages to avoid duplication on re-send
        cut_idx = last_user_idx if last_user_idx is not None else last_assistant_idx
        cut_message = messages[cut_idx]
        message_id = str(cut_message.get("message_id") or "")
        if message_id:
            character.history_manager.delete_messages_from(message_id)
        else:
            character.history_manager.delete_messages_from_row(cut_message.get("_history_row_id"))

        widgets_to_remove = self._count_widgets_for_slice(messages[cut_idx:])
        self.event_bus.emit(Events.GUI.REMOVE_LAST_CHAT_WIDGETS, {"count": widgets_to_remove})

        if last_user_text:
            self.event_bus.emit(Events.Chat.SEND_MESSAGE, {
                "user_input": last_user_text,
                "character_id": character_id,
            })

    def _count_widgets_for_slice(self, messages_slice: list) -> int:
        """Count how many chat display widgets will be rendered for a list of history messages.

        This accounts for extra widgets created per message:
        - StructuredOutputPanel (+1) when an assistant message has structured_data and
          SHOW_STRUCTURED_IN_GUI is not off.
        - Multiple target-group bubbles when segments have consecutive different targets.
        - ImageWidget (+1 each) for image_url items in message content.
        """
        show_structured = self.settings.get("SHOW_STRUCTURED_IN_GUI", "Выкл")
        struct_on = show_structured not in ("Выкл", "Off", "", False, None)

        count = 0
        for msg in messages_slice:
            role = msg.get("role", "")
            content = msg.get("content", "")
            structured_data = msg.get("structured_data")

            if role == "structured":
                # Separate "structured" role entries in history (legacy)
                if struct_on:
                    count += 1
                continue

            # Count main message bubbles
            if role == "assistant" and isinstance(structured_data, dict):
                segments = structured_data.get("segments") or []
                if segments:
                    # Replicate _group_segments_by_target logic to count target groups
                    n_groups = 1
                    cur_target = segments[0].get("target") or "Player"
                    for seg in segments[1:]:
                        t = seg.get("target") or "Player"
                        if t != cur_target:
                            n_groups += 1
                            cur_target = t
                    if n_groups > 1:
                        count += n_groups
                    else:
                        count += 1
                else:
                    count += 1
            else:
                count += 1

            # Structured panel is an extra widget after the last bubble
            if role == "assistant" and structured_data and struct_on:
                count += 1

            # Image widgets
            if isinstance(content, list):
                for item in content:
                    if isinstance(item, dict) and item.get("type") == "image_url":
                        if item.get("image_url", {}).get("url", ""):
                            count += 1

        return count

    def _on_regenerate_from(self, event: Event):
        """Delete everything after (and including) the message after the target, then re-send it."""
        data = event.data or {}
        message_id = data.get("message_id", "")
        character_id = data.get("character_id", "") or self._get_current_character_id()
        if not message_id:
            return
        character = self._get_character_ref(character_id)
        if character is None:
            logger.warning(f"[ChatController] REGENERATE_FROM: персонаж '{character_id}' не найден")
            return

        history_data = character.history_manager.load_history()
        messages = history_data.get("messages", [])

        # Find the target message index
        target_idx = next((i for i, m in enumerate(messages) if m.get("message_id") == message_id), None)
        if target_idx is None:
            logger.warning(f"[ChatController] REGENERATE_FROM: сообщение {message_id} не найдено")
            return

        target_msg = messages[target_idx]
        target_role = target_msg.get("role", "user")

        # Detect user messages stored with [Системное]: prefix (as_user mode)
        # and treat them like system messages for regeneration purposes.
        _SYS_PREFIX = "[Системное]:"
        if target_role == "user":
            _raw = target_msg.get("content", "")
            if isinstance(_raw, list):
                for _it in _raw:
                    if isinstance(_it, dict) and _it.get("type") == "text":
                        _raw = _it.get("text") or _it.get("content", "")
                        break
            if isinstance(_raw, str) and _raw.lstrip().startswith(_SYS_PREFIX):
                target_role = "system"

        if target_role == "user":
            # Extract user text, cut history before this message, re-send
            content = target_msg.get("content", "")
            if isinstance(content, str):
                user_text = content
            else:
                user_text = ""
                if isinstance(content, list):
                    for item in content:
                        if isinstance(item, dict) and item.get("type") == "text":
                            user_text = item.get("text") or item.get("content", "")
                            break

            # Cut history: remove user message + everything after
            message_id = str(target_msg.get("message_id") or "")
            if message_id:
                character.history_manager.delete_messages_from(message_id)
            else:
                character.history_manager.delete_messages_from_row(target_msg.get("_history_row_id"))

            # Widgets removed = everything from target_idx to end of current display
            widgets_to_remove = self._count_widgets_for_slice(messages[target_idx:])
            self.event_bus.emit(Events.GUI.REMOVE_LAST_CHAT_WIDGETS, {"count": widgets_to_remove})

            if user_text:
                self.event_bus.emit(Events.Chat.SEND_MESSAGE, {
                    "user_input": user_text,
                    "character_id": character_id,
                })

        elif target_role == "assistant":
            # Find the preceding user message and re-send from there
            preceding_user_idx = None
            preceding_user_text = ""
            for i in range(target_idx - 1, -1, -1):
                if messages[i].get("role") == "user":
                    preceding_user_idx = i
                    content = messages[i].get("content", "")
                    if isinstance(content, str):
                        preceding_user_text = content
                    elif isinstance(content, list):
                        for item in content:
                            if isinstance(item, dict) and item.get("type") == "text":
                                preceding_user_text = item.get("text") or item.get("content", "")
                                break
                    break

            cut_idx = preceding_user_idx if preceding_user_idx is not None else target_idx
            cut_message = messages[cut_idx]
            cut_message_id = str(cut_message.get("message_id") or "")
            if cut_message_id:
                character.history_manager.delete_messages_from(cut_message_id)
            else:
                character.history_manager.delete_messages_from_row(cut_message.get("_history_row_id"))

            widgets_to_remove = self._count_widgets_for_slice(messages[cut_idx:])
            self.event_bus.emit(Events.GUI.REMOVE_LAST_CHAT_WIDGETS, {"count": widgets_to_remove})

            if preceding_user_text:
                self.event_bus.emit(Events.Chat.SEND_MESSAGE, {
                    "user_input": preceding_user_text,
                    "character_id": character_id,
                })

        elif target_role == "system":
            # Keep the system message, delete everything after, trigger generation
            message_id = str(target_msg.get("message_id") or "")
            if message_id:
                character.history_manager.delete_messages_after(message_id)
            else:
                character.history_manager.delete_messages_from_row(
                    target_msg.get("_history_row_id"),
                    include_target=False,
                )

            widgets_to_remove = self._count_widgets_for_slice(messages[target_idx + 1:])
            if widgets_to_remove > 0:
                self.event_bus.emit(Events.GUI.REMOVE_LAST_CHAT_WIDGETS, {"count": widgets_to_remove})

            # If the system message is stored as role=user (as_user / [Системное]: mode),
            # the conversation already ends on a user turn — sending " " would create a
            # second consecutive user message which confuses Gemini.  Use empty string so
            # prompt_controller skips adding an extra user turn and the LLM responds
            # directly to the [Системное] message.
            trigger_input = "" if target_msg.get("role") == "user" else " "
            self.event_bus.emit(Events.Chat.SEND_MESSAGE, {
                "user_input": trigger_input,
                "character_id": character_id,
            })

    def _on_insert_system_message(self, event: Event):
        import uuid
        import datetime
        data = event.data or {}
        text = str(data.get("text", "")).strip()
        character_id = data.get("character_id", "") or self._get_current_character_id()
        if not text:
            return
        character = self._get_character_ref(character_id)
        if character is None:
            logger.warning(f"[ChatController] INSERT_SYSTEM_MESSAGE: персонаж '{character_id}' не найден")
            return
        as_user = bool(data.get("as_user", False))
        logger.info(f"[ChatController] INSERT_SYSTEM_MESSAGE: as_user={as_user}, text={text[:50]}")
        if as_user:
            role = "user"
            content = f"[Системное]: {text}"
            logger.info(f"[ChatController] Сохраняем как role='user' с префиксом: {content[:60]}")
        else:
            role = "system"
            content = text
            logger.info(f"[ChatController] Сохраняем как role='system': {content[:60]}")
        message = {
            "role": role,
            "content": content,
            "message_id": ConversationMessageIds.system(),
            "time": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        character.history_manager.append_message(message)
        logger.info(f"[ChatController] Сообщение сохранено, эмитим RELOAD_CHAT_HISTORY")
        self.event_bus.emit(Events.GUI.RELOAD_CHAT_HISTORY)
        # Trigger generation so Mita responds to the system message.
        # A single space is used instead of "" so that:
        # 1. prompt_controller adds a proper user turn (required by Gemini API)
        # 2. Gemini provider doesn't corrupt the last assistant message
        # The space is filtered from future history by _has_visible_user_text().
        self.event_bus.emit(Events.Chat.SEND_MESSAGE, {
            "user_input": " ",
            "character_id": character_id,
        })

    def _on_save_snapshot(self, event: Event):
        data = event.data or {}
        character_id = data.get("character_id", "") or self._get_current_character_id()
        character = self._get_character_ref(character_id)
        if character is None:
            logger.warning(f"[ChatController] SAVE_SNAPSHOT: персонаж '{character_id}' не найден")
            return
        saved_path = character.history_manager.save_history_separate()
        if saved_path:
            logger.info(f"[ChatController] Snapshot сохранён: {saved_path}")
            self.event_bus.emit(Events.GUI.SHOW_INFO_MESSAGE, {
                "title": "Snapshot",
                "message": f"Snapshot сохранён:\n{saved_path}",
            })
        else:
            logger.warning(f"[ChatController] SAVE_SNAPSHOT: не удалось сохранить для {character_id}")

    def _on_load_snapshot(self, event: Event):
        import json
        data = event.data or {}
        file_path = data.get("file_path", "")
        character_id = data.get("character_id", "") or self._get_current_character_id()
        if not file_path:
            return
        character = self._get_character_ref(character_id)
        if character is None:
            logger.warning(f"[ChatController] LOAD_SNAPSHOT: персонаж '{character_id}' не найден")
            return
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                snapshot_data = json.load(f)
            # Поддержка старого формата: список сообщений без обёртки
            if isinstance(snapshot_data, list):
                snapshot_data = {"messages": snapshot_data, "variables": {}}
            character.history_manager.save_history(snapshot_data)
            self.event_bus.emit(Events.GUI.RELOAD_CHAT_HISTORY)
            logger.info(f"[ChatController] Snapshot загружен из {file_path}")
        except Exception as e:
            logger.error(f"[ChatController] Ошибка загрузки snapshot: {format_exception(e)}", exc_info=True)
            self.event_bus.emit(Events.GUI.SHOW_ERROR_MESSAGE, {
                "title": "Snapshot",
                "message": _("Не удалось загрузить snapshot.", "Failed to load snapshot."),
            })
