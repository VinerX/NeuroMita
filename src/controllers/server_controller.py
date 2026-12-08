from core.error_utils import format_exception
# File: src/controllers/server_controller.py
import ipaddress
import os
import threading
from concurrent.futures import Future
from typing import Dict, Any, Optional, Tuple
from collections import deque
from main_logger import logger
from core.events import get_event_bus, Events, Event
from core.services import use
from core.executors import Pools, executors
from domain.dialogue_identity import DialogueActorKind
from services.contracts import CharacterRegistry, SettingsService, TaskService

from managers.task_manager import TaskStatus
from managers.unity_retry_store import UnityRetryStore
from game_connections.shared_image_transfer import ensure_shared_transfer_dirs


class ServerEchoSuppressor:
    def __init__(self, max_out_ids_per_speaker: int = 200, max_seen_in_ids: int = 500):
        self._out_ids: dict[Tuple[str, str], deque[str]] = {}
        self._out_text: dict[Tuple[str, str], str] = {}
        self._seen_in_ids: dict[str, deque[str]] = {}
        self._max_out_ids = int(max_out_ids_per_speaker)
        self._max_seen_in = int(max_seen_in_ids)
        self._lock = threading.RLock()

    def register_outgoing(self, client_id: str, speaker: str, message_id: str, text: str):
        client_id = str(client_id or "")
        speaker = str(speaker or "")
        message_id = str(message_id or "")
        text = str(text or "")

        if not client_id or not speaker or not message_id:
            return

        key = (client_id, speaker)
        with self._lock:
            dq = self._out_ids.get(key)
            if dq is None:
                dq = deque(maxlen=self._max_out_ids)
                self._out_ids[key] = dq

            dq.append(message_id)
            if text.strip():
                self._out_text[key] = text.strip()

    def _seen_in(self, client_id: str) -> deque[str]:
        client_id = str(client_id or "")
        with self._lock:
            dq = self._seen_in_ids.get(client_id)
            if dq is None:
                dq = deque(maxlen=self._max_seen_in)
                self._seen_in_ids[client_id] = dq
            return dq

    def forget_client(self, client_id: str) -> None:
        client_id = str(client_id or "")
        if not client_id:
            return
        with self._lock:
            self._seen_in_ids.pop(client_id, None)
            for mapping in (self._out_ids, self._out_text):
                stale = [key for key in mapping if key[0] == client_id]
                for key in stale:
                    mapping.pop(key, None)

    def should_echo_incoming(
        self,
        *,
        client_id: str,
        sender: str,
        sender_kind: DialogueActorKind,
        text: str,
        incoming_message_id: Optional[str] = None,
        origin_message_id: Optional[str] = None,
    ) -> bool:
        client_id = str(client_id or "")
        sender = str(sender or "")
        text = str(text or "")

        if not client_id:
            return True

        with self._lock:
            if incoming_message_id:
                seen = self._seen_in(client_id)
                if incoming_message_id in seen:
                    return False
                seen.append(incoming_message_id)

            if sender_kind is DialogueActorKind.PLAYER:
                return True

            if origin_message_id:
                key = (client_id, sender)
                dq = self._out_ids.get(key)
                if dq and origin_message_id in dq:
                    return False

            key = (client_id, sender)
            last = self._out_text.get(key, "")
            if last and last == text.strip():
                return False

            return True


def _is_loopback_host(host: str) -> bool:
    normalized = str(host or "").strip().strip("[]")
    if normalized.casefold() == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


class ServerController:
    def __init__(self, game_link):
        self.event_bus = get_event_bus()
        self.game_link = game_link
        self.game_link.attach_probe(self._probe_connection)
        attach_owner = getattr(self.game_link, "attach_owner_probe", None)
        if callable(attach_owner):
            attach_owner(self._player_turn_owner)
        self.server = None
        self.running = False
        self.ConnectedToGame = False
        self._destroyed = False

        self.settings_to_send = [
            "IGNORE_GAME_REQUESTS",
            "GAME_BLOCK_LEVEL",
            "MIC_INSTANT_SENT",
            "ASR_INPUT_MODE",
            "MIC_ACTIVE",
            "MIC_MUTE_WHILE_SPEAKING",
            "MITA_DIALOGUE_AUTO",
            "DIALOGUE_AUTO_ROUNDS",
            "DIALOGUE_MAX_CHAIN_TURNS",
            "DIALOGUE_MAX_CONTINUES",
            "GM_ON",
            "GM_REPEAT",
            "CHARACTER",
            "WORLD_HIERARCHY_TREE",
            "BEAT_SYNC_ENABLED",
            "BEAT_SYNC_STREAMING",
            "BEAT_SYNC_CHUNK_SECONDS",
            "BEAT_SYNC_MIN_CONFIDENCE",
            "BEAT_SYNC_AUTO_INSTALL",
            "BEAT_SYNC_USE_FILE_TRANSFER",
            # Mita head-camera (FrameRecorder)
            "MITA_CAMERA_ENABLED",
            "MITA_CAMERA_CONTINUOUS",
            "MITA_CAMERA_ON_DEMAND",
            "MITA_CAMERA_INTERVAL",
            "MITA_CAMERA_MAX_FRAMES",
            "MITA_CAMERA_FRAMES_TO_SEND",
            "MITA_CAMERA_JPEG_QUALITY",
            "MITA_CAMERA_USE_FILE_TRANSFER",
            # Image transport: "shared_files" | "socket" | "auto"
            "ENABLE_IMAGE_ANALYSIS",
            "IMAGE_TRANSPORT_MODE",
        ]

        self.echo_suppressor = ServerEchoSuppressor()
        self.settings = use(SettingsService)
        self._settings_subscription = self.settings.subscribe(
            self._on_setting_changed,
            keys=set(self.settings_to_send) | {"GM_VOICE"},
        )

        self._subscribe_to_events()
        self._init_server()

    def _subscribe_to_events(self):
        eb = self.event_bus

        eb.subscribe(Events.Server.STOP_SERVER, self._on_stop_server, weak=False)
        eb.subscribe(Events.Server.LOAD_SERVER_SETTINGS, self._on_load_server_settings, weak=False)

        eb.subscribe(Events.Server.ECHO_CHAT_MESSAGE_REQUESTED, self._on_echo_chat_message_requested, weak=False)

        eb.subscribe(Events.Task.TASK_STATUS_CHANGED, self._on_task_status_changed, weak=False)
        eb.subscribe(Events.Server.SEND_TASK_UPDATE, self._on_send_task_update, weak=False)
        eb.subscribe(Events.Server.SEND_DIALOGUE_INTERIM, self._on_send_dialogue_interim, weak=False)

        eb.subscribe(Events.Server.SEND_ASR_TEXT, self._on_send_asr_text, weak=False)
        eb.subscribe(Events.Server.SEND_ASR_CAPTURE_STATE, self._on_send_asr_capture_state, weak=False)
        eb.subscribe(Events.Server.SEND_STAGE_UI, self._on_send_stage_ui, weak=False)
        eb.subscribe(Events.Character.CURRENT_CHANGED, self._on_stage_context_changed, weak=False)
        eb.subscribe(Events.Character.DATA_RELOADED, self._on_stage_context_changed, weak=False)

    def _unsubscribe_from_events(self):
        if self.event_bus and not self._destroyed:
            eb = self.event_bus
            eb.unsubscribe(Events.Server.STOP_SERVER, self._on_stop_server)
            eb.unsubscribe(Events.Server.LOAD_SERVER_SETTINGS, self._on_load_server_settings)

            eb.unsubscribe(Events.Server.ECHO_CHAT_MESSAGE_REQUESTED, self._on_echo_chat_message_requested)

            eb.unsubscribe(Events.Task.TASK_STATUS_CHANGED, self._on_task_status_changed)
            eb.unsubscribe(Events.Server.SEND_TASK_UPDATE, self._on_send_task_update)
            eb.unsubscribe(Events.Server.SEND_DIALOGUE_INTERIM, self._on_send_dialogue_interim)

            eb.unsubscribe(Events.Server.SEND_ASR_TEXT, self._on_send_asr_text)
            eb.unsubscribe(Events.Server.SEND_ASR_CAPTURE_STATE, self._on_send_asr_capture_state)
            eb.unsubscribe(Events.Server.SEND_STAGE_UI, self._on_send_stage_ui)
            eb.unsubscribe(Events.Character.CURRENT_CHANGED, self._on_stage_context_changed)
            eb.unsubscribe(Events.Character.DATA_RELOADED, self._on_stage_context_changed)

    def _init_server(self):
        from game_connections.server import ChatServerNew

        host = str(
            os.environ.get("NEUROMITA_SERVER_HOST")
            or self._get_setting("SERVER_HOST", "127.0.0.1")
            or "127.0.0.1"
        ).strip()
        raw_port = os.environ.get("NEUROMITA_SERVER_PORT")
        if raw_port in (None, ""):
            raw_port = self._get_setting("SERVER_PORT", 12345)
        try:
            port = int(raw_port)
        except (TypeError, ValueError):
            logger.warning(f"Invalid SERVER_PORT={raw_port!r}; using 12345")
            port = 12345
        if not 1 <= port <= 65535:
            logger.warning(f"SERVER_PORT out of range: {port}; using 12345")
            port = 12345

        if not _is_loopback_host(host):
            logger.warning(
                f"Server is binding to non-loopback address {host}:{port}. "
                "The game protocol has no network authentication; expose it only "
                "on a trusted network or behind an authenticated tunnel."
            )

        self.server = ChatServerNew(host=host, port=port)
        try:
            transfer_dirs = ensure_shared_transfer_dirs()
            logger.info(f"Shared image transfer root: {transfer_dirs['root']}")
        except Exception as e:
            logger.warning(f"Failed to prepare shared image transfer directories: {format_exception(e)}")
        logger.info("Using new API server")

        def _conn_cb(client_connected: bool, client_id: str | None):
            self.update_game_connection(client_connected, client_id)

        self.server.set_connection_callback(_conn_cb)
        self.server.set_settings_provider(self._prepare_loaded_settings_body)

        self._apply_initial_settings()
        self.start_server()

    def _apply_initial_settings(self):
        try:
            ignore_game_requests_value = self._get_setting('IGNORE_GAME_REQUESTS', False)
            self.server.set_ignore_game_requests(bool(ignore_game_requests_value))
        except Exception:
            self.server.set_ignore_game_requests(False)

        try:
            game_block_level_value = self._get_setting('GAME_BLOCK_LEVEL', 'Idle events')
            self.server.set_game_block_level(str(game_block_level_value))
        except Exception:
            self.server.set_game_block_level('Idle events')

        try:
            game_master_voice_value = self._get_setting('GM_VOICE', False)
            self.server.set_game_master_voice(bool(game_master_voice_value))
        except Exception:
            self.server.set_game_master_voice(False)

    def start_server(self):
        if self.running:
            return True
        if not self.server:
            return False

        started = bool(self.server.start(timeout=5.0))
        self.running = started
        if started:
            logger.info("Server started")
            return True

        error = getattr(self.server, "startup_error", None)
        logger.error(f"Server failed to start: {error or 'startup timeout'}")
        return False

    def stop_server(self):
        if not self.server:
            self.running = False
            return

        logger.info("Stopping server...")
        self.running = False

        try:
            self.server.stop()
        except Exception as e:
            logger.error(f"Error while stopping server: {format_exception(e)}", exc_info=True)

        try:
            self.ConnectedToGame = False
            if self.event_bus:
                self.event_bus.emit(Events.GUI.UPDATE_STATUS_COLORS)
        except Exception:
            pass

        logger.info("Server stopped")

    def destroy(self):
        if self._destroyed:
            return

        logger.info("Destroying ServerController...")
        subscription = self._settings_subscription
        self._settings_subscription = None
        if subscription is not None:
            subscription.close()
        self._unsubscribe_from_events()
        self.stop_server()
        self._destroyed = True

        try:
            from managers.task_manager import get_task_manager
            task_manager = get_task_manager()
            task_manager.clear_all_tasks()
        except Exception as e:
            logger.error(f"Error while cleaning up task manager: {format_exception(e)}")

        self.server = None
        self.event_bus = None

    def update_game_connection(self, client_connected, client_id: str | None = None):
        if self._destroyed or not self.event_bus:
            return

        has_game_connection = getattr(self.server, "has_game_connection", None) if self.server else None
        if callable(has_game_connection):
            self.ConnectedToGame = bool(has_game_connection())
        else:
            self.ConnectedToGame = bool(client_connected)
        self.game_link.set_connected(self.ConnectedToGame)
        if not self.ConnectedToGame:
            self.game_link.set_unity_target_character_id("")

        self.event_bus.emit(Events.GUI.UPDATE_STATUS_COLORS)

        if bool(client_connected) and client_id and self.server:
            try:
                body = self._prepare_loaded_settings_body()
                self.server.schedule_send_loaded_settings(client_id, body)
            except Exception as exc:
                logger.warning(f"Failed to send initial settings to {client_id}: {format_exception(exc)}")
            self._broadcast_stage_ui(force=True)
        elif not bool(client_connected) and client_id:
            self.echo_suppressor.forget_client(client_id)
            self.event_bus.emit(
                Events.Server.CLIENT_DISCONNECTED, {"client_id": str(client_id)}
            )

    def _probe_connection(self) -> Optional[bool]:
        """Живое состояние соединений сервера; None — если сказать нечего."""
        if self._destroyed:
            return None
        srv = self.server
        has_game_connection = getattr(srv, "has_game_connection", None) if srv else None
        if callable(has_game_connection):
            return bool(has_game_connection())
        return None

    def _player_turn_owner(self) -> str:
        if self._destroyed or not self.server:
            return ""
        try:
            return str(self.server.primary_client_id() or "")
        except Exception:
            return ""

    def _on_stop_server(self, event: Event):
        if self._destroyed:
            return
        self.stop_server()

    def _on_get_chat_server(self, event: Event):
        if self._destroyed:
            return None
        return self.server

    def _on_setting_changed(self, change):
        if self._destroyed or not self.server:
            return

        key = change.key
        value = change.value

        if key == 'IGNORE_GAME_REQUESTS':
            self.server.set_ignore_game_requests(bool(value))
        elif key == 'GAME_BLOCK_LEVEL':
            self.server.set_game_block_level(str(value))
        elif key == 'GM_VOICE':
            self.server.set_game_master_voice(bool(value))
        elif key == 'BEAT_SYNC_ENABLED' and bool(value):
            try:
                import asyncio
                from game_connections.services.beat_service import get_beat_service

                if self.server and self.server.can_schedule():
                    asyncio.run_coroutine_threadsafe(
                        get_beat_service().warmup(auto_install=False),
                        self.server._loop,
                    )
            except Exception as e:
                logger.warning(f"Beat sync warmup failed: {format_exception(e)}")

        if key in self.settings_to_send:
            try:
                body = self._prepare_loaded_settings_body()
                self.server.schedule_broadcast_loaded_settings(body)
            except Exception as e:
                logger.warning(f"Failed to push updated settings to clients ({key}): {format_exception(e)}")

    def _on_load_server_settings(self, event: Event):
        if self._destroyed or not self.server:
            return
        try:
            body = self._prepare_loaded_settings_body()
            self.server.schedule_broadcast_loaded_settings(body)
        except Exception as e:
            logger.warning(f"LOAD_SERVER_SETTINGS broadcast failed: {format_exception(e)}")

    def _on_send_stage_ui(self, event: Event):
        if self._destroyed or not self.server:
            return
        data = event.data if isinstance(event.data, dict) else {}
        payload = data.get("payload")
        if not isinstance(payload, dict):
            return
        character_id = str(data.get("character_id") or "")
        if character_id:
            try:
                current_id = str(use(CharacterRegistry).current_id() or "")
            except Exception:
                current_id = character_id
            if current_id and current_id != character_id:
                return
        self.server.schedule_broadcast_json(payload)

    def _on_stage_context_changed(self, event: Event):
        data = event.data if isinstance(event.data, dict) else {}
        character_id = str(data.get("character_id") or "")
        try:
            current_id = str(use(CharacterRegistry).current_id() or "")
        except Exception:
            current_id = ""
        if character_id and current_id and character_id != current_id:
            return
        self._broadcast_stage_ui(force=True)

    def _broadcast_stage_ui(self, *, force: bool = False) -> None:
        if self._destroyed or not self.server:
            return
        try:
            character = use(CharacterRegistry).current()
        except Exception:
            character = None
        if character is None:
            payload = {"type": "stage_ui", "stage_ui": {"visible": False}}
        else:
            from services.mita_stages import get_mita_stage_service
            payload = get_mita_stage_service().ui_payload(character)
        self.server.schedule_broadcast_json(payload)

    def _get_character_stats(self, character_id: str) -> Dict[str, float]:
        cid = str(character_id or "").strip()
        if not cid:
            return {"attitude": 60.0, "boredom": 10.0, "stress": 5.0}

        try:
            values = use(CharacterRegistry).stats_of(cid)
            return {
                "attitude": float(values.get("attitude", 60.0)),
                "boredom": float(values.get("boredom", 10.0)),
                "stress": float(values.get("stress", 5.0)),
            }
        except Exception:
            pass

        return {"attitude": 60.0, "boredom": 10.0, "stress": 5.0}

    def _collect_characters_stats(self) -> Dict[str, Dict[str, float]]:
        out: Dict[str, Dict[str, float]] = {}

        all_ids = use(CharacterRegistry).all_ids()

        for cid in all_ids:
            s = str(cid or "").strip()
            if not s:
                continue
            out[s] = self._get_character_stats(s)

        return out

    def _prepare_loaded_settings_body(self) -> Dict[str, Any]:
        settings = {}
        for setting in self.settings_to_send:
            if setting == "GM_ON":
                settings[str(setting)] = False
                continue
            if setting == 'BEAT_SYNC_USE_FILE_TRANSFER':
                settings[str(setting)] = True
                continue
            if setting == 'BEAT_SYNC_AUTO_INSTALL':
                settings[str(setting)] = False
                continue
            defaults = {
                "ENABLE_IMAGE_ANALYSIS": True,
                "ASR_INPUT_MODE": "radio",
                "MIC_ACTIVE": False,
                "MIC_MUTE_WHILE_SPEAKING": False,
                "MITA_DIALOGUE_AUTO": True,
                "DIALOGUE_AUTO_ROUNDS": 1,
                "DIALOGUE_MAX_CHAIN_TURNS": 24,
            }
            default = defaults.get(setting)
            settings[str(setting)] = self._get_setting(setting, default)

        characters_stats = self._collect_characters_stats()

        from handlers.asr_input_gate import normalize_input_mode
        settings["ASR_INPUT_MODE"] = normalize_input_mode(settings.get("ASR_INPUT_MODE"))

        transport_raw = str(settings.get("IMAGE_TRANSPORT_MODE") or "auto").strip().lower()
        if transport_raw not in ("shared_files", "socket", "auto"):
            transport_raw = "auto"
        settings["IMAGE_TRANSPORT_MODE"] = transport_raw

        shared_transfer: Dict[str, Any] = {}
        try:
            dirs = ensure_shared_transfer_dirs()
            shared_transfer = {
                "protocol": "shared_files_v1",
                "root": str(dirs["root"]),
                "images_dir": str(dirs["images"]),
                "manifests_dir": str(dirs["manifests"]),
                "mode": transport_raw,
            }
        except Exception as e:
            logger.warning(f"Failed to describe shared image transfer settings: {format_exception(e)}")

        body = {"settings": settings, "characters_stats": characters_stats, "settings_revision": int(getattr(self.settings, "revision", 0) or 0)}
        if shared_transfer:
            body["shared_image_transfer"] = shared_transfer
        return body

    def _get_setting(self, key: str, default=None):
        return use(SettingsService).get(key, default)

    def _on_task_status_changed(self, event: Event):
        data = event.data or {}
        task = data.get("task")
        if not task or not getattr(task, "data", None):
            return

        if "hardcore_actor_memory" in task.data:
            # No type-global stats, legacy echo cache, or retry writes. The
            # transport verifies the original connection and actor at enqueue.
            client_id = str(task.data.get("client_id") or "")
            if client_id and self.server:
                self.server.schedule_send_task_update(client_id, task)
            return

        try:
            if self.server:
                self.server.on_task_status_changed(task)
        except Exception:
            pass

        try:
            character_id = str(task.data.get("character") or "")
            if character_id:
                stats = self._get_character_stats(character_id)

                try:
                    task.data["character_stats"] = stats
                except Exception:
                    pass

                if task.status == TaskStatus.SUCCESS:
                    try:
                        if task.result is None or not isinstance(task.result, dict):
                            task.result = {}
                        task.result["character_stats"] = stats
                    except Exception:
                        pass
        except Exception:
            pass

        try:
            client_id = str(task.data.get("client_id") or "")
            speaker = str(task.data.get("character") or "")
            if client_id and speaker and task.status == TaskStatus.SUCCESS:
                result = getattr(task, "result", None) or {}
                text = result.get("response") if isinstance(result, dict) else ""
                message_id = str(getattr(task, "uid", "") or "")
                if message_id:
                    self.echo_suppressor.register_outgoing(client_id, speaker, message_id, str(text or ""))
        except Exception:
            pass

        retry_message_id = str(task.data.get("unity_retry_message_id") or "")
        character_id = str(task.data.get("character") or "")
        task_uid = str(getattr(task, "uid", "") or "")
        task_result = getattr(task, "result", None)
        if retry_message_id and task.status in (TaskStatus.VOICING, TaskStatus.SUCCESS):
            next_status = (
                "generated_pending_voiceover"
                if task.status == TaskStatus.VOICING
                else "generated_pending_delivery"
            )
            if not UnityRetryStore.transition(
                character_id,
                retry_message_id,
                expected_statuses={
                    "generating",
                    "delivery_retrying",
                    "generated_pending_voiceover",
                    "generated_pending_delivery",
                },
                status=next_status,
                task_uid=task_uid,
                expected_task_uid=task_uid,
                result=task_result if isinstance(task_result, dict) else {},
            ):
                logger.error("Could not persist generated Unity answer %s", retry_message_id)
                if UnityRetryStore.is_superseded_attempt(
                    character_id, retry_message_id, task_uid
                ):
                    return
        elif retry_message_id and task.status == TaskStatus.FAILED_ON_VOICEOVER:
            voiceover_error = str(
                getattr(task, "error", "")
                or "Не удалось озвучить ответ; сохранённый текст можно отправить в игру."
            )
            if not UnityRetryStore.mark_voiceover_failed(
                character_id,
                retry_message_id,
                task_uid,
                voiceover_error,
            ):
                logger.error("Could not retain generated answer after voiceover failure %s", retry_message_id)
            else:
                self.event_bus.emit(Events.Model.ON_FAILED_RESPONSE, {
                    "error": voiceover_error,
                    "message_id": retry_message_id,
                    "character_id": character_id,
                })
        if retry_message_id and task.status in (
            TaskStatus.FAILED_ON_GENERATION,
            TaskStatus.FAILED,
            TaskStatus.CANCELLED,
            TaskStatus.ABORTED,
        ):
            executors().submit(
                Pools.IO,
                UnityRetryStore.finish_failed_attempt,
                character_id,
                retry_message_id,
                task_uid,
                str(getattr(task, "error", "") or "Не удалось получить ответ."),
            )

        try:
            client_id = str(task.data.get("client_id") or "")
            if client_id and self.server:
                delivery = self.server.schedule_send_task_update(client_id, task)
                if retry_message_id and task.status in (
                    TaskStatus.SUCCESS,
                    TaskStatus.FAILED_ON_VOICEOVER,
                    TaskStatus.VOICING,
                ):
                    if delivery is not None:
                        delivery.add_done_callback(
                            lambda result, char=character_id, mid=retry_message_id, uid=task_uid, status=task.status:
                                executors().submit(
                                    Pools.IO,
                                    self._finalize_unity_retry_delivery
                                    if status in (TaskStatus.SUCCESS, TaskStatus.FAILED_ON_VOICEOVER)
                                    else self._finalize_unity_voiceover_delivery,
                                    char,
                                    mid,
                                    uid,
                                    result,
                                )
                        )
                    else:
                        executors().submit(
                            Pools.IO,
                            self._mark_unity_retry_delivery_failed,
                            character_id,
                            retry_message_id,
                            str(getattr(task, "uid", "") or ""),
                            "Ответ готов, но не удалось отправить его в игру.",
                        )
            elif retry_message_id and task.status in (
                TaskStatus.SUCCESS,
                TaskStatus.FAILED_ON_VOICEOVER,
                TaskStatus.VOICING,
            ):
                executors().submit(
                    Pools.IO,
                    self._mark_unity_retry_delivery_failed,
                    character_id,
                    retry_message_id,
                    str(getattr(task, "uid", "") or ""),
                    "Игровое подключение недоступно для доставки ответа.",
                )
        except Exception as exc:
            if retry_message_id and task.status in (
                TaskStatus.SUCCESS,
                TaskStatus.FAILED_ON_VOICEOVER,
                TaskStatus.VOICING,
            ):
                executors().submit(
                    Pools.IO,
                    self._mark_unity_retry_delivery_failed,
                    character_id,
                    retry_message_id,
                    str(getattr(task, "uid", "") or ""),
                    str(exc) or "Не удалось отправить ответ в игру.",
                )

    def _finalize_unity_retry_delivery(
        self,
        character_id: str,
        message_id: str,
        task_uid: str,
        delivery: Future,
    ) -> None:
        try:
            sent = bool(delivery.result())
        except Exception:
            sent = False
        if sent:
            if not UnityRetryStore.complete_delivery(character_id, message_id, task_uid):
                logger.error("Could not finalize Unity delivery %s", message_id)
        else:
            self._mark_unity_retry_delivery_failed(
                character_id,
                message_id,
                task_uid,
                "Ответ готов, но не удалось отправить его в игру.",
            )

    def _finalize_unity_voiceover_delivery(
        self,
        character_id: str,
        message_id: str,
        task_uid: str,
        delivery: Future,
    ) -> None:
        try:
            sent = bool(delivery.result())
        except Exception:
            sent = False
        if not sent:
            self._mark_unity_retry_delivery_failed(
                character_id,
                message_id,
                task_uid,
                "Не удалось доставить ответ в игру.",
            )

    def _mark_unity_retry_delivery_failed(
        self,
        character_id: str,
        message_id: str,
        task_uid: str,
        error: str,
    ) -> None:
        if not UnityRetryStore.mark_delivery_failed(
            character_id,
            message_id,
            task_uid,
            error,
        ):
            logger.error("Could not retain Unity result for later delivery %s", message_id)
            return
        self.event_bus.emit(Events.Model.ON_FAILED_RESPONSE, {
            "error": error,
            "message_id": message_id,
            "character_id": character_id,
        })

    def _on_send_dialogue_interim(self, event: Event):
        """Push one tool opener without changing the parent task status.

        Both phases are tied to the exact task/client that opted in. No intents
        or final response fields travel through this presentation-only channel.
        """
        data = event.data or {}
        uid = str(data.get("uid") or "")
        opener_id = str(data.get("opener_id") or "")
        phase = str(data.get("phase") or "")
        text = str(data.get("text") or "").strip()
        if not uid or not opener_id.startswith(uid + ":") or not text:
            return
        if phase not in ("pending", "ready") or not self.server:
            return
        task = use(TaskService).get_task(uid)
        if not task or not isinstance(task.data, dict):
            return
        if "hardcore_actor_memory" in task.data or task.data.get("interim_tool_speech") is not True:
            return
        client_id = str(task.data.get("client_id") or "")
        if not client_id:
            return
        payload = {
            "type": "dialogue_interim",
            "uid": uid,
            "opener_id": opener_id,
            "phase": phase,
            "text": text,
        }
        if phase == "ready":
            payload["voiceover_path"] = str(data.get("voiceover_path") or "")
        self.server.schedule_send_json(client_id, payload)

    def _on_send_task_update(self, event: Event):
        task = (event.data or {}).get('task')
        if not task or not getattr(task, "data", None):
            return
        client_id = str(task.data.get("client_id") or "")
        if client_id and self.server:
            self.server.schedule_send_task_update(client_id, task)

    def _on_send_asr_text(self, event: Event):
        data = event.data or {}
        text = str(data.get("text") or "").strip()
        if not text:
            return

        if not self.server:
            self._report_asr_undelivered(data)
            return

        # Адресат выбран там же, где решался владелец хода; пустой client_id —
        # событие от старого кода, тогда берём активную сессию.
        client_id = str(data.get("client_id") or "") or self.server.primary_client_id()
        if not client_id:
            self._report_asr_undelivered(data)
            return

        try:
            future = self.server.schedule_send_asr_text(
                client_id=client_id,
                text=text,
                utterance_id=str(data.get("id") or ""),
                engine=str(data.get("engine") or ""),
                ts=data.get("ts", None),
                final=bool(data.get("final", True)),
                **{key: data[key] for key in ("capture_id", "press_generation", "revision", "autosend", "delay_sec") if key in data},
            )
        except Exception as exc:
            logger.warning(f"Не удалось отправить asr_text в игру: {format_exception(exc)}")
            self._report_asr_undelivered(data)
            return

        def _on_sent(fut) -> None:
            try:
                delivered = bool(fut.result())
            except Exception:
                delivered = False
            if not delivered:
                self._report_asr_undelivered(data)

        future.add_done_callback(_on_sent)

    def _on_send_asr_capture_state(self, event: Event):
        data = event.data or {}
        if self.server and data.get("client_id"):
            self.server.schedule_send_asr_capture_state(data)

    def _report_asr_undelivered(self, data: dict) -> None:
        """Фраза не доехала до мода — её обязан подобрать десктоп-чат."""
        if not data.get("final", True) or self._destroyed or not self.event_bus:
            return
        logger.info("asr_text не доставлен в игру — возвращаю фразу в десктоп-чат")
        self.event_bus.emit(Events.Server.ASR_TEXT_UNDELIVERED, dict(data))

    def _on_echo_chat_message_requested(self, event: Event):
        if self._destroyed:
            return

        p = event.data or {}
        client_id = str(p.get("client_id") or "")
        sender = str(p.get("sender") or "Player")
        sender_kind = p.get("sender_kind")
        text = str(p.get("text") or "")
        incoming_message_id = p.get("message_id")
        origin_message_id = p.get("origin_message_id")
        presentation_message_id = str(p.get("presentation_message_id") or "")
        character_id = str(p.get("character_id") or "")
        surface_character_ids = [
            str(item or "").strip()
            for item in (p.get("participants") or [])
            if str(item or "").strip()
        ]

        if not text.strip() or sender_kind is not DialogueActorKind.PLAYER:
            return

        if not self.echo_suppressor.should_echo_incoming(
            client_id=client_id,
            sender=sender,
            sender_kind=sender_kind,
            text=text,
            incoming_message_id=str(incoming_message_id) if incoming_message_id else None,
            origin_message_id=str(origin_message_id) if origin_message_id else None,
        ):
            return

        ui_payload = {
            "role": "user",
            "response": text,
            "is_initial": False,
            "emotion": "",
            "speaker_name": "",
            "message_id": presentation_message_id,
            "character_id": character_id,
        }
        if surface_character_ids:
            ui_payload["surface_character_ids"] = list(dict.fromkeys(surface_character_ids))
        self.event_bus.emit(Events.GUI.UPDATE_CHAT_UI, ui_payload)
