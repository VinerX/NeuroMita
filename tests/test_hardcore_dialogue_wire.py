from __future__ import annotations

from collections import defaultdict
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from core.events import Events
from core.services import services
from core.state_barrier import StateBarrier
from game_connections.server import ChatServerNew
from infrastructure.timeline.restoration import SQLiteRestorationJournal
from infrastructure.timeline.sqlite import SQLiteTimelineRepository
from infrastructure.timeline.unity_sessions import SQLiteUnitySessions
from managers.task_manager import TaskManager, TaskStatus
from services.contracts import SettingsService, TaskService
from services.session_restoration import SessionRestoration
from services.timeline_runtime import SessionTimelineRuntime
from services.unity_sessions import HardcoreActorMemory, UnitySessions
from test_unity_sessions import Cell


class CaptureWriter:
    def __init__(self):
        self.packets = []
        self.pending = b""

    def write(self, data):
        self.pending += data
        while b"\n" in self.pending:
            line, self.pending = self.pending.split(b"\n", 1)
            self.packets.append(json.loads(line))

    async def drain(self):
        pass


class HardcoreDialogueWireTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        db = Path(temp.name) / "game.db"
        repo = SQLiteTimelineRepository(db)
        runtime = SessionTimelineRuntime(repo, repo)
        journal = SQLiteRestorationJournal(lambda: sqlite3.connect(db))
        restoration = SessionRestoration(runtime, (Cell(),), journal)
        restoration.recover()
        self.sessions = UnitySessions(restoration, SQLiteUnitySessions(lambda: sqlite3.connect(db)))
        self.tasks = TaskManager()
        task_port = Mock(spec=TaskService)
        for key in ("create_task", "get_task", "update_task_status"):
            getattr(task_port, key).side_effect = getattr(self.tasks, key)
        for typ, value in ((StateBarrier, runtime.state), (UnitySessions, self.sessions), (TaskService, task_port)):
            registration = services().register_owned(typ, value, replace=True)
            self.addCleanup(registration.close)

        self.server = ChatServerNew()
        self.server.event_bus = Mock()
        self.server.client_tasks = defaultdict(set)
        self.game = CaptureWriter()
        self.server.active_connections["game-main"] = self.game
        hello = await self.request({"action": "hello", "client_role": "game"})
        self.assertTrue(hello["owns_player_input"])
        start = await self.timeline("prepare", operation_id="hardcore-test", kind="hardcore_new",
            expected_branch_id=runtime.selection.branch_id,
            snapshot={"snapshot_id": "sandbox", "sha256": "a" * 64, "version": 1, "scene": "KindHouse"},
            initial_world={"snapshot_id": "pristine", "sha256": "b" * 64, "version": 1, "scene": "KindHouse"})
        self.assertTrue(start["ok"], start)
        run = (await self.timeline("commit", operation_id="hardcore-test"))["body"]
        self.assertTrue((await self.timeline("ack", operation_id="hardcore-test"))["ok"])
        self.run_id = run["target_session_id"]
        self.branch_id = run["target_branch_id"]

    async def request(self, packet, client_id="game-main"):
        writer = self.server.active_connections[client_id]
        count = len(writer.packets)
        await self.server.process_request(packet, client_id)
        self.assertEqual(len(writer.packets), count + 1, writer.packets[count:])
        return writer.packets[-1]

    async def timeline(self, command, **values):
        return await self.request(dict(action="timeline", command=command, protocol_version=1, **values))

    async def bind(self, actor_id):
        response = await self.timeline("hardcore_actor_bind", session_id=self.run_id,
            expected_branch_id=self.branch_id, actor_id=actor_id, template_id="Kind")
        self.assertTrue(response["ok"], response)
        body = response["body"]
        return HardcoreActorMemory(body["session_id"], body["branch_id"], body["actor_id"],
                                   body["template_id"], body["epoch"])

    @staticmethod
    def turn_request(scope, request_id):
        return {"action": "create_task", "type": "answer", "character": scope.template_id,
                "sender": "Player", "participants": [], "req_id": request_id,
                "data": {"message": "a private player line"},
                "context": {"hardcore_actor_memory": scope.to_wire(),
                    "world_state": "wrong same-type actor private context",
                    "dialogue": {"speaker_actor_id": "Player", "responder_actor_id": scope.actor_id,
                        "participants": [{"actor_id": scope.actor_id, "character_id": scope.template_id}]}}}

    async def start_turn(self, scope, request_id):
        update = await self.request(self.turn_request(scope, request_id))
        self.assertEqual(update["status"], "PENDING", update)
        self.assertEqual(update["body"]["data"]["hardcore_actor_memory"], scope.to_wire())
        event, chat = self.server.event_bus.emit.call_args.args
        self.assertEqual(event, Events.Chat.SEND_MESSAGE)
        self.assertEqual(chat["character_id"], scope.owner_id)
        self.assertEqual(chat["hardcore_actor_memory"], scope.to_wire())
        self.assertEqual(chat["game_state"], {})
        self.assertEqual(chat["participants"], [])
        return update["uid"]

    async def test_real_wire_same_template_death_replay_and_speech_only_delivery(self):
        a, b = await self.bind("kind-a"), await self.bind("kind-b")
        first, second = await self.start_turn(a, "turn-a"), await self.start_turn(b, "turn-b")
        self.assertNotEqual(a.owner_id, b.owner_id)
        self.assertEqual(self.tasks.get_task(first).data["character"], a.owner_id)
        self.assertEqual(self.tasks.get_task(second).data["character"], b.owner_id)
        self.assertNotIn("unity_retry_message_id", self.tasks.get_task(first).data)
        old = self.tasks.update_task_status(first, TaskStatus.SUCCESS,
            {"response": "A late reply", "voiceover_path": "private-A.ogg", "memory_add": ["private"]})
        sibling = self.tasks.update_task_status(second, TaskStatus.SUCCESS,
            {"response": "B stays current", "voiceover_path": "owned-B.ogg", "segments": [{"intents": ["rogue"]}],
             "memory_add": ["internal"], "command": "must not run"})
        death = dict(session_id=self.run_id, expected_branch_id=self.branch_id, actor_id=a.actor_id,
                     template_id=a.template_id, operation_id="death-1")
        receipt = await self.timeline("hardcore_actor_death", **death)
        self.assertTrue(receipt["ok"], receipt)
        self.assertEqual(await self.timeline("hardcore_actor_death", **death), receipt)
        revived = await self.bind(a.actor_id)
        self.assertEqual(revived.epoch, a.epoch + 1)
        self.assertEqual(await self.bind(b.actor_id), b)
        self.assertEqual((await self.request(self.turn_request(a, "stale-input")))["status"], "ABORTED")
        revived_uid = await self.start_turn(revived, "revived-actor")
        self.assertNotEqual(self.tasks.get_task(revived_uid).data["character"], a.owner_id)
        self.assertFalse(await self.server.send_task_update("game-main", old))
        cancellation = self.game.packets[-1]
        self.assertEqual(cancellation["status"], "CANCELLED", cancellation)
        self.assertEqual(cancellation["body"]["result"], {})
        self.assertNotIn("A late reply", str(cancellation))
        self.assertTrue(await self.server.send_task_update("game-main", sibling))
        self.assertEqual(self.game.packets[-1]["body"]["result"],
                         {"response": "B stays current", "voiceover_path": "owned-B.ogg", "response_protocol_version": 3})
        self.assertEqual(self.game.packets[-1]["body"]["data"]["character"], "Kind")
        self.assertEqual((await self.request({"action": "get_task_status", "task_uid": first}))["type"], "error")
        self.assertEqual((await self.request({"action": "get_task_status", "task_uid": second}))["result"],
                         {"response": "B stays current", "voiceover_path": "owned-B.ogg", "response_protocol_version": 3})
        for task_uid in (first, second):
            response = await self.request({"action": "action_receipt", "character": "Kind", "data": {
                "task_uid": task_uid, "receipts": [{"field": "intents", "status": "executed"}]}})
            self.assertEqual(response, {"type": "error", "error": "Action receipt is unavailable"})

    async def test_direct_preview_disables_voice_without_admitting_group_or_legacy_turns(self):
        self.sessions.direct_text_preview = True
        actor = await self.bind("kind-a")
        task = self.tasks.get_task(await self.start_turn(actor, "text-only"))
        self.assertIs(task.data["policy"]["allow_voiceover"], False)
        grouped = self.turn_request(actor, "no-groups")
        grouped["participants"] = ["kind-b"]
        self.assertEqual((await self.request(grouped))["status"], "ABORTED")

    async def test_exact_gameplay_turn_includes_voice_and_only_validated_game_channels(self):
        self.sessions.direct_text_preview = True
        actor = await self.bind("kind-a")
        request = self.turn_request(actor, "gameplay-turn")
        request["context"]["exact_gameplay_context"] = "You are in the hall."
        update = await self.request(request)
        self.assertEqual(update["status"], "PENDING")
        task = self.tasks.get_task(update["uid"])
        self.assertIs(task.data["policy"]["allow_voiceover"], True)
        self.assertIs(task.data["hardcore_gameplay"], True)
        event = self.server.event_bus.emit.call_args.args[1]
        self.assertEqual(event["system_input"], "You are in the hall.")
        self.assertEqual(event["character_id"], actor.owner_id)
        self.assertEqual(event["game_state"], {"hardcore_gameplay": True})
        segment = {"text": "I'll walk there.", "intents": [{"type": "actor.walk_to_target",
                   "payload": {"target": "room:Hall"}}]}
        self.tasks.update_task_status(task.uid, TaskStatus.SUCCESS, {
            "response": "I'll walk there.", "voiceover_path": "owned.ogg",
            "control_plane_trusted": True, "memory_add": ["private"],
            "segments": [{**segment, "target": "Kind", "commands": ["ignored"]}],
        })
        result = (await self.request({"action": "get_task_status", "task_uid": task.uid}))["result"]
        self.assertEqual(result["segments"], [segment])
        self.assertEqual(result["voiceover_path"], "owned.ogg")
        self.assertNotIn("memory_add", result)

    async def test_exact_reaction_uses_normal_policy_and_private_owner(self):
        settings = Mock(spec=SettingsService)
        settings.get.side_effect = lambda key, default=None: True
        registration = services().register_owned(SettingsService, settings, replace=True)
        self.addCleanup(registration.close)
        actor = await self.bind("kind-a")
        for level in (1, 2):
            request = self.turn_request(actor, f"react-{level}")
            request["type"] = "react"
            request["context"]["exact_gameplay_context"] = "Private actor context"
            request["data"] = {"react_level": level, "reason_content": "A loud noise",
                               "observers": ["Kind"]}
            update = await self.request(request)
            self.assertEqual(update["status"], "PENDING", update)
            self.assertEqual(update["body"]["data"]["event_type"], "react")
            task = self.tasks.get_task(update["uid"])
            self.assertEqual(task.data["character"], actor.owner_id)
            self.assertEqual(task.data["policy"]["react_level"], level)
            self.assertEqual(task.data["policy"]["allow_voiceover"], level == 2)
            event = self.server.event_bus.emit.call_args.args[1]
            self.assertEqual(event["event_type"], "react")
            self.assertIn("A loud noise", event["system_input"])
            self.assertEqual(event["participants"], [])

    async def test_provider_failure_wire_does_not_expose_details(self):
        actor = await self.bind("kind-a")
        uid = await self.start_turn(actor, "provider-failure")
        failed = self.tasks.update_task_status(uid, TaskStatus.FAILED_ON_GENERATION,
            {"error_details": {"hardcore_provider_failure": True, "message": "private secret"}})
        self.assertTrue(await self.server.send_task_update("game-main", failed))
        self.assertEqual(self.game.packets[-1]["body"]["result"], {"hardcore_provider_failure": True})

    async def test_bad_stamp_foreign_game_and_canonical_turn_never_generate(self):
        a = await self.bind("kind-a")
        self.server.active_connections["desktop"] = CaptureWriter()
        await self.request({"action": "hello", "client_role": "desktop"}, "desktop")
        invalid = [
            (self.turn_request(a, "wrong-client"), "desktop"),
            ({**self.turn_request(a, "wrong-type"), "character": "Cappie"}, "game-main"),
            ({**self.turn_request(a, "canonical"), "context": {}}, "game-main"),
            (self.turn_request(HardcoreActorMemory(a.session_id, "foreign-branch", a.actor_id, "Kind", 0),
                               "wrong-branch"), "game-main"),
            (self.turn_request(HardcoreActorMemory(a.session_id, a.branch_id, a.actor_id, "Kind", 1),
                               "not-yet-this-epoch"), "game-main"),
        ]
        for request, client in invalid:
            self.assertEqual((await self.request(request, client))["status"], "ABORTED", request)
        self.server.event_bus.emit.assert_not_called()
        self.assertEqual(self.server.client_tasks["game-main"], set())


if __name__ == "__main__":
    unittest.main()
