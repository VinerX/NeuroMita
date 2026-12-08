from core.voice_failure import VoiceFailure, VoiceFailureCode, classify_voice_failure
from core.error_utils import format_exception
import os
import glob
from typing import Optional
from contextlib import contextmanager, ExitStack

from handlers.audio_handler import AudioHandler
from main_logger import logger
from presets.local_voice_models import LOCAL_VOICE_MODELS
from core.events import get_event_bus, Events, Event
from core.performance_trace import perf_mark, perf_span, performance_traces
from core.services import services, use
from core.cancellation import CancellationToken, OperationCancelledError
from core.state_barrier import StateLease, StateUnavailable, state_job, state_operation
from services.timeline_runtime import SessionTimelineRuntime
from services.hardcore_task_lease import actor_memory_access, require_task_actor_memory, task_actor_memory
from services.unity_sessions import UnitySessions
from services.contracts import (
    AudioStateService,
    GameLinkService,
    LocalVoiceService,
    RemoteVoiceService,
    LoopService,
    TelegramService,
    TaskService,
)
from managers.task_manager import TaskStatus
from utils import process_text_to_voice


class AudioController(AudioStateService):
    """
    Агрегатор озвучки.
    Получает на вход уже определённый speaker и voice_profile (если есть),
    не делает повторных запросов персонажа в рамках одного запроса.
    """

    @staticmethod
    def _desktop_task(task_uid: str) -> bool:
        tasks = services().get_optional(TaskService)
        task = tasks.get_task(task_uid) if tasks is not None and task_uid else None
        return task is not None and task.data.get("client_role") == "desktop"

    def __init__(self, main_controller):
        self.main_controller = main_controller
        self.settings = main_controller.settings
        self.event_bus = get_event_bus()

        self.voiceover_method = self.settings.get("VOICEOVER_METHOD", "Local")
        self.current_local_voice_id = self.settings.get("NM_CURRENT_VOICEOVER", None)
        self.last_voice_model_selected = None
        if self.current_local_voice_id:
            for model_info in LOCAL_VOICE_MODELS:
                if model_info["id"] == self.current_local_voice_id:
                    self.last_voice_model_selected = model_info
                    break

        self.textSpeaker = "/speaker Mita"
        self.textSpeakerMiku = "/set_person CrazyMita"

        self.id_sound = -1
        self.waiting_answer = False

        self._subscribe_to_events()

    def _emit_interim_ready(self, interim_tool: dict | None, audio_path: str = "") -> None:
        """Send a tool opener to Unity without modifying the parent task status."""
        if not isinstance(interim_tool, dict):
            return
        self.event_bus.emit(Events.Server.SEND_DIALOGUE_INTERIM, {
            **interim_tool, "phase": "ready",
            "voiceover_path": str(audio_path or ""),
        })

    def _subscribe_to_events(self):
        eb = self.event_bus
        eb.subscribe(
            Events.Audio.VOICEOVER_REQUESTED, self._on_voiceover_requested, weak=False
        )
        eb.subscribe(
            Events.Audio.DELETE_SOUND_FILES, self._on_delete_sound_files, weak=False
        )
        eb.subscribe(
            Events.Audio.SET_WAITING_ANSWER, self._on_set_waiting_answer, weak=False
        )

    @state_operation(wait=True)
    def _set_mita_speaking(self, active: bool):
        """Сообщить, что Мита начала/закончила говорить (открытое окно)."""
        try:
            self.event_bus.emit(
                Events.Audio.MITA_SPEAKING_WINDOW, {"active": bool(active)}
            )
        except Exception:
            pass

    def is_waiting_answer(self) -> bool:
        lease = getattr(self, "_waiting_lease", None)
        return bool(getattr(self, "waiting_answer", False)) and (lease is None or lease.current)

    def _cancel_voice_scope(self, token):
        if getattr(self, "_active_voice_token", None) is token:
            self.waiting_answer = False
            self._active_voice_token = None
            self._waiting_lease = None
            self._set_mita_speaking(False)
            self.event_bus.emit(Events.GUI.HIDE_MITA_VOICING)

    def _voice_scope_current(self, lease, cancellation):
        return ((lease is None or lease.current) and (cancellation is None or not cancellation.cancelled)
                and getattr(self, "_active_voice_token", cancellation) is cancellation)

    @staticmethod
    def _require_voice_scope(lease, cancellation):
        if lease is not None:
            lease.require_current()
        if cancellation is not None:
            cancellation.raise_if_cancelled()

    @staticmethod
    @contextmanager
    def _hardcore_voice_access(scope, client_id, task_uid):
        with actor_memory_access(scope, wait=False):
            if scope is not None:
                game = services().get_optional(GameLinkService)
                if game is None or game.player_turn_owner() != client_id:
                    raise StateUnavailable("Hardcore voice owner changed")
                tasks = services().get_optional(TaskService)
                task = tasks.get_task(task_uid) if tasks is not None and task_uid else None
                if (task is None or task_actor_memory(task) != scope or task.data.get("client_id") != client_id
                        or task.status not in (TaskStatus.PENDING, TaskStatus.VOICING)):
                    raise StateUnavailable("Hardcore voice task no longer accepts audio")
            yield

    async def _run_voice_scope(self, operation, character_id, cancellation, scope=None, client_id=None, task_uid=None):
        runtime = services().get_optional(SessionTimelineRuntime)
        try:
            with ExitStack() as stack:
                # The timeline registration is for cancellation only. It must
                # never renew the original task's actor-memory epoch.
                with self._hardcore_voice_access(scope, client_id, task_uid):
                    if runtime is not None:
                        turn = runtime.capture(character_id=scope.owner_id if scope else str(character_id or ""))
                        stack.enter_context(runtime.turn_scope(turn, cancellation=cancellation))
                    elif scope is not None:
                        raise StateUnavailable("Hardcore voice timeline is unavailable")
                await operation
        except StateUnavailable:
            if scope is None:
                raise
            if cancellation is not None:
                cancellation.cancel("Hardcore voice admission expired")
        finally:
            operation.close()

    def _on_get_waiting_answer(self, event: Event):
        return self.is_waiting_answer()

    @state_operation(wait=True)
    def _on_set_waiting_answer(self, event: Event):
        self.waiting_answer = (event.data or {}).get("waiting", False)
        self._waiting_lease = StateLease.capture() if self.waiting_answer else None

    def get_speaker_text(self):
        if self.settings.get("AUDIO_BOT") == "@CrazyMitaAIbot":
            return self.textSpeakerMiku
        return self.textSpeaker

    @staticmethod
    def _with_generated_task_result(task_result: Optional[dict], update: dict) -> dict:
        """Preserve the structured reply even if TTS finishes before VOICING is handled."""
        return {**(task_result if isinstance(task_result, dict) else {}), **update}

    @state_operation(wait=True)
    def _update_task_failed_voiceover(
        self, task_uid: str, error: BaseException | str | VoiceFailure,
        task_result: Optional[dict] = None,
    ):
        failure = classify_voice_failure(error)
        diagnostic = format_exception(error) if isinstance(error, BaseException) else str(error)
        self.event_bus.emit(
            Events.Task.UPDATE_TASK_STATUS,
            {
                "uid": task_uid,
                "status": TaskStatus.FAILED_ON_VOICEOVER,
                "error": diagnostic,
                "result": self._with_generated_task_result(
                    task_result, {"error_details": failure.to_dict()}
                ),
            },
        )

    @staticmethod
    def _voice_status_name(voice_profile, speaker: str) -> str:
        if isinstance(voice_profile, dict):
            for key in ("display_name", "short_name", "character_id"):
                value = str(voice_profile.get(key) or "").strip()
                if value:
                    return value
        speaker = str(speaker or "").strip()
        return speaker.lstrip("/") if speaker else ""

    @state_operation(wait=True)
    def _emit_show_voicing(self, voice_profile, speaker, message_id=None):
        """Показывает статус «Озвучивает…». Вызывать в момент фактического
        старта воспроизведения, а не при приёме запроса на синтез. message_id —
        чтобы подсветить конкретный пузырь, который сейчас озвучивается."""
        self.event_bus.emit(
            Events.GUI.SHOW_MITA_VOICING,
            {
                "character_name": self._voice_status_name(voice_profile, speaker),
                "icon_names": ["fa6s.volume-high"],
                "message_id": message_id,
            },
        )

    @state_job
    @state_operation(wait=True)
    def _on_voiceover_requested(self, event: Event):
        lease = StateLease.capture()
        if lease is not None:
            lease.require_current()
        data = event.data or {}
        text = data.get("text", "")
        task_uid = data.get("task_uid")
        message_id = data.get("message_id")
        trace_id = str(data.get("trace_id") or "").strip() or None
        task_result = data.get("task_result")
        interim_tool = data.get("interim_tool") if isinstance(data.get("interim_tool"), dict) else None
        perf_mark(trace_id, "tts.controller_received")

        scope = None
        client_id = None
        lookup_uid = task_uid or (interim_tool or {}).get("uid")
        tasks = services().get_optional(TaskService) if lookup_uid else None
        task = tasks.get_task(lookup_uid) if tasks is not None else None
        sessions = services().get_optional(UnitySessions)
        try:
            scope = require_task_actor_memory(task)
            if scope is None and (data.get("hardcore_actor_memory") is not None or (
                    sessions is not None and sessions.active_requires_exact_actor_memory())):
                raise StateUnavailable("Hardcore voice needs its original exact task")
            if scope is not None:
                client_id = task.data["client_id"]
                if (not task_uid or interim_tool is not None or
                        data.get("character_id") not in (None, "", scope.owner_id)):
                    return  # Interim/tool speech is not admitted for Hardcore.
                with self._hardcore_voice_access(scope, client_id, task_uid):
                    pass
        except StateUnavailable:
            return

        character_id = data.get("character_id")
        voice_profile = data.get("voice_profile")
        if not character_id and isinstance(voice_profile, dict):
            character_id = voice_profile.get("character_id")

        speaker = data.get("speaker")
        if not speaker:
            if isinstance(voice_profile, dict):
                if self.settings.get("AUDIO_BOT") == "@CrazyMitaAIbot":
                    speaker = voice_profile.get("miku_tts_name")
                else:
                    speaker = voice_profile.get("silero_command")
            speaker = speaker or self.get_speaker_text()

        if not text:
            (
                performance_traces().finish(trace_id, "error", error_stage="tts.empty")
                if trace_id
                else None
            )
            return

        original_text = text
        text_for_voice = process_text_to_voice(text)

        loop_service = use(LoopService)
        if not loop_service.is_running():
            logger.error("Ошибка: Цикл событий не готов.")
            try:
                with self._hardcore_voice_access(scope, client_id, task_uid):
                    if task_uid:
                        self._update_task_failed_voiceover(
                            task_uid, VoiceFailure(VoiceFailureCode.RUNTIME_UNAVAILABLE),
                            task_result=task_result,
                        )
                    self._emit_interim_ready(interim_tool)
            except StateUnavailable:
                pass
            self.waiting_answer = False
            (
                performance_traces().finish(trace_id, "error", error_stage="tts")
                if trace_id
                else None
            )
            return

        self.waiting_answer = True
        cancellation = CancellationToken()
        cancellation.add_cancel_callback(lambda: self._cancel_voice_scope(cancellation))
        self._active_voice_token = cancellation
        self._waiting_lease = lease
        self.voiceover_method = self.settings.get("VOICEOVER_METHOD", "Local")

        if scope is not None:
            method = self.voiceover_method
            operation = self._synthesize_hardcore_voice(
                scope=scope, client_id=client_id, task_uid=task_uid, method=method,
                speaker=speaker, text=original_text, voice_text=text_for_voice,
                voice_profile=voice_profile, task_result=task_result,
                state_lease=lease, cancellation=cancellation, trace_id=trace_id,
            )
            try:
                loop_service.run(self._run_voice_scope(operation, scope.owner_id, cancellation, scope, client_id, task_uid))
            except Exception:
                operation.close()
                cancellation.cancel("Hardcore voice could not start")
            return

        try:
            if self.voiceover_method == "TG":
                logger.info(f"Используем Telegram (Silero/Miku) для озвучки: {speaker}")
                loop_service.run(self._run_voice_scope(
                    self.run_send_and_receive(
                        text_for_voice,
                        original_text,
                        speaker,
                        task_uid,
                        message_id=message_id,
                        trace_id=trace_id,
                        task_result=task_result,
                        state_lease=lease, cancellation=cancellation,
                        interim_tool=interim_tool,
                    ), character_id, cancellation,
                ))

            elif self.voiceover_method in {"Local", "API"}:
                loop_service.run(self._run_voice_scope(
                    self._synthesize_and_deliver(
                        text_for_voice,
                        original_text,
                        task_uid,
                        character_id=character_id,
                        voice_profile=voice_profile,
                        message_id=message_id,
                        trace_id=trace_id,
                        task_result=task_result,
                        method=self.voiceover_method,
                        state_lease=lease, cancellation=cancellation,
                        interim_tool=interim_tool,
                    ), character_id, cancellation,
                ))

            else:
                logger.warning(f"Неизвестный метод озвучки: {self.voiceover_method}")
                if task_uid:
                    self._update_task_failed_voiceover(
                        task_uid, VoiceFailure(VoiceFailureCode.CONFIGURATION),
                        task_result=task_result,
                    )
                self._emit_interim_ready(interim_tool)
                self.waiting_answer = False
                (
                    performance_traces().finish(
                        trace_id, "error", error_stage="tts.method"
                    )
                    if trace_id
                    else None
                )
                return

            logger.info("Запрос озвучки принят")
            # #11: индикатор «Озвучивает…». Раньше показывался прямо здесь —
            # то есть на время СИНТЕЗА (а он не мгновенный), из-за чего статус и
            # блокировка ASR срабатывали раньше фактической озвучки. Теперь
            # показ переехал к моменту старта воспроизведения (см. корутины ниже).
        except Exception as e:
            (
                performance_traces().finish(
                    trace_id,
                    "error",
                    error_stage="tts.request",
                    error_type=type(e).__name__,
                )
                if trace_id
                else None
            )
            logger.error(
                f"Ошибка при отправке текста на озвучку: {format_exception(e)}"
            )
            if task_uid:
                self._update_task_failed_voiceover(task_uid, e, task_result=task_result)
            self._emit_interim_ready(interim_tool)
            self.waiting_answer = False

    async def _synthesize_hardcore_voice(
        self, *, scope, client_id, task_uid, method, speaker, text, voice_text, voice_profile,
        task_result, state_lease, cancellation, trace_id=None,
    ):
        result_path = None
        published = False
        try:
            self._require_voice_scope(state_lease, cancellation)
            with self._hardcore_voice_access(scope, client_id, task_uid):
                pass
            with perf_span(trace_id, "tts.synthesis", method=method.lower()):
                if method == "TG":
                    result_path = await use(TelegramService).send_voice(voice_text, speaker, 0)
                    if not result_path or not os.path.isfile(result_path) or os.path.getsize(result_path) == 0:
                        raise RuntimeError("Telegram voiceover did not produce an audio file")
                elif method == "API":
                    result_path = await use(RemoteVoiceService).synthesize(text, character_id=scope.template_id)
                elif method == "Local":
                    result_path = await use(LocalVoiceService).synthesize(
                        voice_text, character_id=scope.template_id, voice_profile=voice_profile,
                    )
                else:
                    raise RuntimeError("Unsupported voice method")
            self._require_voice_scope(state_lease, cancellation)
            with self._hardcore_voice_access(scope, client_id, task_uid):
                if not result_path:
                    raise RuntimeError("Voiceover did not produce an audio file")
                self.event_bus.emit(Events.Task.UPDATE_TASK_STATUS, {
                    "uid": task_uid, "status": TaskStatus.SUCCESS,
                    "result": self._with_generated_task_result(task_result, {"voiceover_path": result_path}),
                })
                published = True
        except (StateUnavailable, OperationCancelledError):
            pass
        except Exception as error:
            try:
                self._require_voice_scope(state_lease, cancellation)
                with self._hardcore_voice_access(scope, client_id, task_uid):
                    self._update_task_failed_voiceover(task_uid, error, task_result=task_result)
            except (StateUnavailable, OperationCancelledError):
                pass
        finally:
            if result_path and not published:
                try:
                    os.remove(result_path)
                except FileNotFoundError:
                    pass
                except OSError:
                    logger.warning("[Voice] Failed to remove undelivered Hardcore audio file")
            if self._voice_scope_current(state_lease, cancellation):
                self.waiting_answer = False

    async def run_send_and_receive(
        self,
        voice_text,
        original_text,
        speaker_command,
        task_uid=None,
        message_id=None,
        trace_id=None,
        task_result=None,
        state_lease=None,
        cancellation=None,
        interim_tool=None,
    ):
        state_lease = state_lease or StateLease.capture()
        logger.info("Попытка получить фразу (Telegram)")

        logger.notify(f"Отправка на озвучку в Telegram текста: {voice_text[:50]}...")

        trace_status = "ok"
        trace_error_stage = ""
        trace_error_type = ""
        try:
            self._require_voice_scope(state_lease, cancellation)
            with perf_span(trace_id, "tts.telegram", method="telegram"):
                voiceover_path = await use(TelegramService).send_voice(
                    voice_text, speaker_command, 0
                )
            self._require_voice_scope(state_lease, cancellation)
            if not voiceover_path or not os.path.isfile(voiceover_path) or os.path.getsize(voiceover_path) == 0:
                raise RuntimeError("Telegram voiceover did not produce an audio file")
            if voiceover_path:
                perf_mark(trace_id, "tts.ready")
            logger.notify(voiceover_path)

            # Синтез завершён, файл получен — только теперь показываем «Озвучивает…».
            if interim_tool is None:
                self._emit_show_voicing(None, speaker_command, message_id)
            else:
                self._emit_interim_ready(interim_tool, voiceover_path)

            if task_uid:
                self.event_bus.emit(
                    Events.Task.UPDATE_TASK_STATUS,
                    {
                        "uid": task_uid,
                        "status": TaskStatus.SUCCESS,
                        "result": self._with_generated_task_result(
                            task_result, {"voiceover_path": voiceover_path}
                        ),
                    },
                )
        except (StateUnavailable, OperationCancelledError):
            trace_status = "cancelled"
            trace_error_stage = "session"
        except Exception as e:
            trace_status = "error"
            trace_error_stage = "tts.telegram"
            trace_error_type = type(e).__name__
            logger.error(
                f"Ошибка при получении озвучки через Telegram: {format_exception(e)}"
            )
            if task_uid:
                self._update_task_failed_voiceover(task_uid, e, task_result=task_result)
            self._emit_interim_ready(interim_tool)
        finally:
            if self._voice_scope_current(state_lease, cancellation):
                self.waiting_answer = False
            if trace_id:
                performance_traces().finish(
                    trace_id,
                    trace_status,
                    error_stage=trace_error_stage,
                    error_type=trace_error_type,
                )
            if self._voice_scope_current(state_lease, cancellation):
                self.event_bus.emit(Events.GUI.HIDE_MITA_VOICING)

        logger.info("Завершение получения фразы (Telegram)")

    async def _synthesize_and_deliver(
        self,
        voice_text: str,
        original_text: str,
        task_uid: Optional[str],
        character_id: Optional[str] = None,
        voice_profile: Optional[dict] = None,
        message_id: Optional[str] = None,
        trace_id: Optional[str] = None,
        method: str = "Local",
        task_result: Optional[dict] = None,
        state_lease=None,
        cancellation=None,
        interim_tool=None,
    ):
        state_lease = state_lease or StateLease.capture()
        trace_status = "ok"
        trace_error_stage = ""
        trace_error_type = ""
        result_path = None
        delivered_to_game = False
        try:
            self._require_voice_scope(state_lease, cancellation)
            with perf_span(trace_id, "tts.synthesis", method=method.lower()):
                if method == "API":
                    result_path = await use(RemoteVoiceService).synthesize(
                        original_text, character_id=character_id
                    )
                else:
                    result_path = await use(LocalVoiceService).synthesize(
                        voice_text,
                        character_id=character_id,
                        voice_profile=voice_profile,
                    )
            self._require_voice_scope(state_lease, cancellation)
            if result_path:
                perf_mark(trace_id, "tts.ready")

            if task_uid:
                self.event_bus.emit(
                    Events.Task.UPDATE_TASK_STATUS,
                    {
                        "uid": task_uid,
                        "status": TaskStatus.SUCCESS,
                        "result": self._with_generated_task_result(
                            task_result, {"voiceover_path": result_path}
                        ),
                    },
                )

            self._emit_interim_ready(interim_tool, result_path)

            # Звук уезжает в игру вместе с task_update — но только если задача
            # вообще есть. Ответ, начатый из десктоп-чата при подключённой игре,
            # задачи не имеет, и раньше его озвучка терялась: локальное
            # воспроизведение пропускалось, а SET_PATCH_TO_SOUND_FILE никто не
            # слушает. Решает наличие task_uid, а не сам факт связи.
            delivered_to_game = (
                (bool(task_uid) and (self._desktop_task(task_uid) or use(GameLinkService).is_connected()))
                or interim_tool is not None
            )

            if delivered_to_game:
                # Unity reports actual playback; TTS readiness is not speech.
                if interim_tool is None:
                    self._emit_show_voicing(voice_profile, character_id, message_id)
            elif self.settings.get("VOICEOVER_LOCAL_CHAT"):
                # Воспроизведение идёт в нашем процессе — точно знаем начало и
                # конец, поэтому держим окно «Мита говорит» открытым на всю
                # длительность play (см. SpeechController: ASR в это время
                # не засчитывает распознанное). Статус и блокировку ASR включаем
                # ровно перед стартом play, а не после синтеза.
                self._emit_show_voicing(voice_profile, character_id, message_id)
                self._set_mita_speaking(True)
                try:
                    perf_mark(trace_id, "audio.playback_started")
                    try:
                        with perf_span(trace_id, "audio.playback"):
                            await AudioHandler.handle_voice_file(
                                result_path,
                                (
                                    self.settings.get("LOCAL_VOICE_DELETE_AUDIO", True)
                                    if os.environ.get(
                                        "ENABLE_VOICE_DELETE_CHECKBOX", "0"
                                    )
                                    == "1"
                                    else True
                                ),
                                volume=self._local_playback_volume(),
                                raise_errors=method == "API",
                                **({"state_lease": state_lease} if state_lease is not None else {}),
                                **({"cancellation": cancellation} if cancellation is not None else {}),
                            )
                    except Exception as playback_error:
                        trace_error_stage = "audio.playback"
                        trace_error_type = type(playback_error).__name__
                        raise
                    perf_mark(trace_id, "audio.playback_complete")
                finally:
                    if self._voice_scope_current(state_lease, cancellation):
                        self._set_mita_speaking(False)
            else:
                logger.info("Озвучка в локальном чате отключена.")

        except (StateUnavailable, OperationCancelledError):
            trace_status = "cancelled"
            trace_error_stage = "session"
        except Exception as e:
            trace_status = "error"
            trace_error_stage = trace_error_stage or f"tts.{method.lower()}"
            trace_error_type = trace_error_type or type(e).__name__
            error_description = format_exception(e)
            logger.error("Ошибка озвучки (%s): %s", method, error_description)
            if task_uid:
                self._update_task_failed_voiceover(task_uid, e, task_result=task_result)
            self._emit_interim_ready(interim_tool)
        finally:
            if method == "API" and result_path and not delivered_to_game:
                try:
                    os.remove(result_path)
                except FileNotFoundError:
                    pass
                except OSError:
                    logger.warning("[RemoteVoice] Failed to remove audio file")
            if method == "API" and self._voice_scope_current(state_lease, cancellation):
                self.event_bus.emit(Events.GUI.VOICEOVER_REFRESH)
            if self._voice_scope_current(state_lease, cancellation):
                self.waiting_answer = False
            if trace_id:
                performance_traces().finish(
                    trace_id,
                    trace_status,
                    error_stage=trace_error_stage,
                    error_type=trace_error_type,
                )
            if self._voice_scope_current(state_lease, cancellation):
                self.event_bus.emit(Events.GUI.HIDE_MITA_VOICING)

    def _local_playback_volume(self) -> int:
        """Громкость воспроизведения озвучки в питоне (в процентах, 0..200)."""
        try:
            vol = int(self.settings.get("VOICEOVER_LOCAL_VOLUME", 100))
        except (TypeError, ValueError):
            vol = 100
        return max(0, min(200, vol))

    @staticmethod
    def delete_all_sound_files():
        for pattern in ["*.wav", "*.mp3"]:
            files = glob.glob(pattern)
            for file in files:
                try:
                    os.remove(file)
                    logger.info(f"Удален файл: {file}")
                except Exception as e:
                    logger.info(
                        f"Ошибка при удалении файла {file}: {format_exception(e)}"
                    )

    def _on_delete_sound_files(self, event: Event):
        self.delete_all_sound_files()
