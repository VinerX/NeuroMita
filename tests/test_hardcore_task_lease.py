from __future__ import annotations

import asyncio
from contextlib import contextmanager, ExitStack
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from core.cancellation import CancellationToken
from core.events import Events
from domain.timeline.errors import TimelineConflict
from managers.task_manager import Task, TaskStatus
from services.contracts import GameLinkService, TaskService
from services.unity_sessions import HardcoreActorMemory, UnitySessions


class HardcoreTaskLeaseTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.scope = HardcoreActorMemory("run", "branch", "mita_a", "Kind", 0)
        self.task = Task("uid", TaskStatus.SUCCESS, "chat", {
            "hardcore_actor_memory": self.scope.to_wire(),
            "character": self.scope.owner_id, "client_id": "game1", "client_role": "game",
            "req_id": "request1", "secret_local_data": "local",
        }, 12, 12, {"response": "speech", "intents": ["should not leave"]})
        self.current = True
        self.player = "game1"
        self.responses = []
        self.game = SimpleNamespace(player_turn_owner=lambda: self.player)
        self.task_service = SimpleNamespace(get_task=lambda uid: self.task if uid == "uid" else None)
        self.sessions = SimpleNamespace(actor_memory_access=self.actor_access,
            active_requires_exact_actor_memory=lambda: True)
        self.server = SimpleNamespace(owns_player_input=lambda cid: cid == self.player,
            send_json=self.send_json, send_error=AsyncMock())
        self.ctx = SimpleNamespace(writer=object(), client_id="game1", client_role="game", server=self.server)
        self.modules = ExitStack()
        self.addCleanup(self.modules.close)
        for module in ("services.hardcore_task_lease", "game_connections.handlers.actions.get_task_status",
                       "game_connections.handlers.actions.action_receipt", "controllers.audio_controller"):
            self.modules.enter_context(patch(f"{module}.services", return_value=SimpleNamespace(
                get_optional=lambda key: {GameLinkService: self.game, TaskService: self.task_service,
                                           UnitySessions: self.sessions}.get(key))))

    @contextmanager
    def actor_access(self, scope, *, wait):
        self.assertEqual(scope, self.scope)
        if not self.current:
            raise TimelineConflict("memory epoch retired")
        yield

    async def send_json(self, _writer, payload, *, guard):
        with guard():
            self.responses.append(payload)
        return True

    async def test_poll_delivers_only_speech_to_original_active_connection(self):
        from game_connections.handlers.actions.get_task_status import GetTaskStatusAction
        action = GetTaskStatusAction()
        with patch("game_connections.handlers.actions.get_task_status.use", return_value=self.task_service):
            await action.handle({"task_uid": "uid"}, self.ctx)
            self.assertEqual(self.responses[0]["result"], {"response": "speech", "response_protocol_version": 3})
            self.assertNotIn("secret_local_data", self.responses[0]["data"])
            self.ctx.client_id = "game2"
            self.player = "game2"
            await action.handle({"task_uid": "uid"}, self.ctx)
            self.ctx.client_id = "game1"
            await action.handle({"task_uid": "uid"}, self.ctx)
        self.assertEqual(len(self.responses), 1)
        self.assertEqual(self.server.send_error.await_count, 2)

    async def test_poll_rechecks_exact_stamp_at_byte_enqueue(self):
        from game_connections.handlers.actions.get_task_status import GetTaskStatusAction
        async def late_send(writer, payload, *, guard):
            self.current = False
            return await self.send_json(writer, payload, guard=guard)
        self.server.send_json = late_send
        with patch("game_connections.handlers.actions.get_task_status.use", return_value=self.task_service):
            await GetTaskStatusAction().handle({"task_uid": "uid"}, self.ctx)
        self.assertEqual(self.responses, [])
        self.server.send_error.assert_awaited_once()

    async def test_first_slice_rejects_all_action_receipts_without_writing(self):
        from game_connections.handlers.actions.action_receipt import ActionReceiptAction
        request = {"character": "Kind", "data": {"turn_uid": "uid", "receipts": [{"field": "move"}]}}
        with patch("game_connections.handlers.actions.action_receipt.get_character_resource_manager") as resources:
            await ActionReceiptAction().handle(request, self.ctx)
            self.current = False
            await ActionReceiptAction().handle(request, self.ctx)
        resources.assert_not_called()
        self.assertEqual(self.server.send_error.await_count, 2)

    def audio(self):
        from controllers.audio_controller import AudioController
        controller = object.__new__(AudioController)
        controller.event_bus = Mock()
        controller.waiting_answer = True
        return controller

    async def tts(self, controller, provider):
        self.task.status = TaskStatus.VOICING
        with patch("controllers.audio_controller.use", return_value=provider):
            await controller._synthesize_hardcore_voice(
                scope=self.scope, client_id="game1", task_uid="uid", method="API", speaker="a",
                text="speech", voice_text="speech", voice_profile=None, task_result={"response": "speech"},
                state_lease=None, cancellation=CancellationToken(),
            )

    async def test_stale_before_tts_never_calls_provider(self):
        controller = self.audio()
        self.current = False
        provider = SimpleNamespace(synthesize=AsyncMock(return_value="old.wav"))
        await self.tts(controller, provider)
        provider.synthesize.assert_not_awaited()
        controller.event_bus.emit.assert_not_called()

    async def test_death_while_tts_awaits_discards_audio_without_any_publish(self):
        controller = self.audio()
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp, "old.wav")
            path.write_bytes(b"fixture")
            started, release = asyncio.Event(), asyncio.Event()
            async def synthesize(*_args, **_kwargs):
                started.set()
                await release.wait()
                return str(path)
            operation = asyncio.create_task(self.tts(controller, SimpleNamespace(synthesize=synthesize)))
            await started.wait()
            self.current = False
            release.set()
            await operation
            self.assertFalse(path.exists())
        controller.event_bus.emit.assert_not_called()

    async def test_current_voice_uses_template_for_provider_and_exact_uid_for_publish(self):
        controller = self.audio()
        provider = SimpleNamespace(synthesize=AsyncMock(return_value="voice.wav"))
        await self.tts(controller, provider)
        provider.synthesize.assert_awaited_once_with("speech", character_id="Kind")
        action, payload = controller.event_bus.emit.call_args.args
        self.assertEqual(action, Events.Task.UPDATE_TASK_STATUS)
        self.assertEqual(payload["uid"], "uid")
        self.assertEqual(payload["result"], {"response": "speech", "voiceover_path": "voice.wav"})


    async def test_cancelled_original_task_cannot_publish_audio_after_await(self):
        controller = self.audio()
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp, "old.wav")
            path.write_bytes(b"fixture")
            async def synthesize(*_args, **_kwargs):
                self.task.status = TaskStatus.CANCELLED
                return str(path)
            await self.tts(controller, SimpleNamespace(synthesize=synthesize))
            self.assertFalse(path.exists())
        controller.event_bus.emit.assert_not_called()
