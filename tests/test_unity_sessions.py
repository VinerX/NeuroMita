from contextlib import nullcontext
from hashlib import sha256
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from core.state_barrier import StateUnavailable
from domain.timeline import EventKind, JsonDocument, TimelineConflict, InvalidTimelineOperation
from services.session_timeline import SessionTimeline
from infrastructure.timeline.sqlite import SQLiteTimelineRepository
from infrastructure.timeline.restoration import SQLiteRestorationJournal
from infrastructure.timeline.unity_sessions import SQLiteUnitySessions
from services.timeline_runtime import SessionTimelineRuntime
from services.session_restoration import SessionRestoration
from services.unity_sessions import UnitySessions


class Cell:
    key, version = "state", 1
    value = "original"
    def paused(self): return nullcontext()
    def capture(self): return JsonDocument({"value": self.value})
    def initial_state(self): return JsonDocument({"value": "pristine"})
    def validate(self, state):
        if set(state.to_dict()) != {"value"}: raise ValueError("Invalid cell")
    def apply(self, state, *, branch_id):
        self.value = state.to_dict()["value"]
        if self.value in getattr(self, "fail_values", set()):
            raise RuntimeError("Injected participant failure")


class UnitySessionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "world.db"
        self.cell = Cell()
        self.restart()

    def restart(self):
        repo = SQLiteTimelineRepository(self.path)
        self.runtime = SessionTimelineRuntime(repo, repo)
        restoration = SessionRestoration(self.runtime, (self.cell,),
            SQLiteRestorationJournal(lambda: sqlite3.connect(self.path)))
        restoration.recover()
        self.store = SQLiteUnitySessions(lambda: sqlite3.connect(self.path))
        self.service = UnitySessions(restoration, self.store)

    def call(self, command, **values):
        with self.runtime.state.bind(self.runtime.state.current_ticket()):
            return self.service.handle(dict(protocol_version=1, command=command, **values))

    def prepare(self, identity, kind="checkpoint", **values):
        snapshot = values.pop("snapshot", dict(
            snapshot_id="world_" + identity, sha256="a" * 64, version=1, scene="CappieHouse"))
        return self.call("prepare", operation_id=identity, kind=kind, snapshot=snapshot,
                         expected_branch_id=self.runtime.selection.branch_id, **values)

    def finish(self, identity):
        operation = self.call("commit", operation_id=identity)
        self.call("ack", operation_id=identity)
        return operation

    def prepare_hardcore(self, identity, **values):
        return self.prepare(identity, "hardcore_new", **values, initial_world={
            "snapshot_id": "initial_" + identity,
            "sha256": sha256(("pristine:" + identity).encode()).hexdigest(),
            "version": 1, "scene": "CappieHouse",
        })

    def menu_source(self, operation_id, snapshot=None):
        branch = self.runtime.timeline.branch
        if snapshot is None:
            snapshot = self.store.checkpoints(branch.branch_id)[0]["snapshot"]
        return dict(snapshot=snapshot, source_kind="confirmed_menu_archive",
                    source_operation_id=operation_id, expected_source_session_id=branch.session_id)

    def test_desktop_switches_history_without_switching_active_run(self):
        sandbox = self.runtime.timeline.branch
        self.runtime.timeline.publish(EventKind.PLAYER_MESSAGE,
            {"content": [{"type": "text", "text": "Sandbox message"}]},
            actor_id="Player", observers=("Kind",), key="sandbox-chat")
        self.prepare_hardcore("history-switch")
        run = self.finish("history-switch")
        actor = self.service.bind_actor_memory(run["target_session_id"], run["target_branch_id"], "exact_a", "Kind")
        self.runtime.timeline.publish(EventKind.CHARACTER_MESSAGE,
            {"content": "Hardcore message"}, actor_id=actor.owner_id, observers=(actor.owner_id,), key="hardcore-chat")
        selection = self.runtime.selection
        active, revision, messages = self.service.desktop_chat_view(hardcore=False, character_id="Kind")
        self.assertTrue(active)
        self.assertEqual(messages[0]["content"], [{"type": "text", "text": "Sandbox message"}])
        self.assertEqual(self.service.desktop_chat_view(hardcore=False, character_id="Kind", known_revision=revision),
                         (True, revision, None))
        _, _, messages = self.service.desktop_chat_view(hardcore=True)
        self.assertEqual([item["content"] for item in messages], ["Hardcore message"])
        self.assertEqual(self.runtime.selection, selection)
        self.assertNotEqual(sandbox.branch_id, selection.branch_id)

    def test_confirmed_menu_archive_reuses_ack_without_appending_to_source(self):
        sandbox = self.runtime.timeline.branch
        self.cell.value = "Sandbox data on disk"
        self.prepare("save-from-game")
        self.finish("save-from-game")
        archived = self.store.checkpoints(sandbox.branch_id)[0]
        head = self.runtime.repository.get_branch(sandbox.branch_id).head_sequence
        request = self.menu_source("save-from-game")
        first = self.prepare_hardcore("iron-menu", **request)
        self.assertEqual(first["source"], archived)
        self.assertEqual(first["state"], "prepared")
        self.assertEqual(self.runtime.timeline.branch.head_sequence, head)
        with self.assertRaises(StateUnavailable):
            self.runtime.capture()
        self.restart()
        self.assertEqual(self.prepare_hardcore("iron-menu", **request), first)
        hardcore = self.finish("iron-menu")
        self.assertEqual(self.cell.value, "pristine")
        self.assertEqual(self.runtime.repository.get_branch(sandbox.branch_id).head_sequence, head)
        self.assertEqual(self.store.checkpoints(sandbox.branch_id), [archived])
        self.assertEqual(self.runtime.selection.branch_id, hardcore["target_branch_id"])

        # A newly-created run only embeds the descriptor in the ACK; the
        # validated checkpoint must derive from that same operation.
        self.prepare("leave-from-menu", "resume", target_branch_id=sandbox.branch_id,
                     **self.menu_source("iron-menu"))
        self.finish("leave-from-menu")
        self.assertEqual(self.cell.value, "Sandbox data on disk")

    def test_confirmed_menu_archive_rejects_stale_unacked_and_wrong_identity(self):
        self.prepare("first")
        self.finish("first")
        old = self.store.checkpoints(self.runtime.selection.branch_id)[0]["snapshot"]
        self.prepare("second")
        self.finish("second")
        with self.assertRaises(TimelineConflict):
            self.prepare_hardcore("stale", **self.menu_source("first", old))
        with self.assertRaises(TimelineConflict):
            self.prepare_hardcore("wrong-ack", **self.menu_source("first"))
        wrong_run = dict(self.menu_source("second"), expected_source_session_id="another-session")
        with self.assertRaises(TimelineConflict):
            self.prepare_hardcore("wrong-run", **wrong_run)
        with self.assertRaises(InvalidTimelineOperation):
            self.prepare_hardcore("legacy-import", legacy_save_id="default", **self.menu_source("second"))
        with self.assertRaises(InvalidTimelineOperation):
            self.prepare_hardcore("event-injection", runtime_events={"Kind": ["Injected"]}, **self.menu_source("second"))

        self.prepare("yet-unacked")
        self.call("commit", operation_id="yet-unacked")
        with self.assertRaises(TimelineConflict):
            self.prepare_hardcore("unack", **self.menu_source("yet-unacked"))
        self.call("ack", operation_id="yet-unacked")
        self.assertEqual(self.prepare_hardcore("after-ack", **self.menu_source("yet-unacked"))["state"], "prepared")

    def test_confirmed_menu_archive_preserves_later_events_and_python_only_changes(self):
        self.prepare("checkpoint")
        self.finish("checkpoint")
        request = self.menu_source("checkpoint")
        self.cell.value = "unsaved Python participant"
        with self.assertRaisesRegex(InvalidTimelineOperation, "differs from current Python state"):
            self.prepare_hardcore("changed-participant", **request)
        self.assertIsNone(self.store.pending("desktop"))
        self.assertFalse(self.runtime.state.poisoned)
        self.assertEqual(self.cell.value, "unsaved Python participant")
        self.cell.value = "original"
        self.runtime.timeline.publish(EventKind.SESSION_NOTE, {"content": "later fact"}, key="later-fact")
        with self.assertRaisesRegex(InvalidTimelineOperation, "precedes later source events"):
            self.prepare_hardcore("newer-event", **request)
        self.assertIsNone(self.store.pending("desktop"))
        self.assertFalse(self.runtime.state.poisoned)

    def test_unopened_sandbox_menu_is_a_marker_preserving_python_source(self):
        sandbox = self.runtime.timeline.branch
        self.cell.value = "Existing Python-only Sandbox data"
        self.runtime.timeline.publish(EventKind.SESSION_NOTE, {"content": "Python-only fact"}, key="before")
        marker = {"snapshot_id": "unopened", "sha256": sha256(b"unopened sandbox marker").hexdigest(),
                  "version": 1, "scene": "SceneMenu"}
        with self.assertRaises(InvalidTimelineOperation):
            self.prepare("untyped-menu", snapshot=marker)
        with self.assertRaises(TimelineConflict):
            self.prepare_hardcore("unknown-session", snapshot=marker, source_kind="unopened_sandbox")
        self.prepare_hardcore("from-unopened", snapshot=marker, source_kind="unopened_sandbox",
                              expected_source_session_id=sandbox.session_id)
        self.assertEqual(self.store.checkpoints(sandbox.branch_id)[0]["snapshot"], marker)
        self.assertIsNone(self.store.legacy_save_id_for_branch(sandbox.branch_id))
        self.finish("from-unopened")
        self.assertEqual(self.cell.value, "pristine")
        to_menu = self.prepare("back-from-hc", "resume", target_branch_id=sandbox.branch_id,
                               **self.menu_source("from-unopened"))
        self.assertEqual(to_menu["target"]["snapshot"]["scene"], "SceneMenu")
        self.finish("back-from-hc")
        self.assertEqual(self.cell.value, "Existing Python-only Sandbox data")
        self.assertEqual(self.runtime.selection.branch_id, sandbox.branch_id)
        self.assertTrue(any(event.kind is EventKind.SESSION_NOTE for event in self.runtime.timeline.events()))

    def test_unopened_marker_cannot_replace_any_legacy_binding_or_joint_artifact(self):
        branch = self.runtime.selection.branch_id
        marker = {"snapshot_id": "unopened", "sha256": "a" * 64, "version": 1, "scene": "SceneMenu"}
        with self.assertRaises(InvalidTimelineOperation):
            self.prepare_hardcore("wrong-scene", snapshot=dict(marker, scene="KindHouse"), source_kind="unopened_sandbox")
        self.store.bind_legacy("non-default-legacy", branch)
        with self.assertRaises(TimelineConflict):
            self.prepare_hardcore("legacy-already-bound", snapshot=marker, source_kind="unopened_sandbox")
        self.assertIsNone(self.store.pending("desktop"))

    def test_ironman_initializes_from_pristine_state_and_preserves_sandbox_across_roundtrip(self):
        sandbox = self.runtime.selection.branch_id
        self.cell.value = "private sandbox only"
        operation = self.prepare_hardcore("iron-start")
        self.assertNotEqual(operation["target"]["snapshot"], operation["source_snapshot"])
        self.assertEqual(self.cell.value, "private sandbox only", "Preparing must not clear current state")
        self.restart()
        run = self.finish("iron-start")
        hardcore = run["target_branch_id"]
        self.assertEqual(self.cell.value, "pristine")
        self.assertNotEqual(hardcore, sandbox)
        self.assertEqual(self.store.open_hardcore("desktop"), run["target_session_id"])
        catalog = {row["branch_id"]: row for row in self.call("catalog")["branches"]}
        self.assertEqual(catalog[sandbox]["game_mode"], "sandbox")
        self.assertEqual(catalog[hardcore]["game_mode"], "hardcore")

        self.cell.value = "private ironman only"
        self.prepare("iron-exit", "resume", target_branch_id=sandbox)
        self.finish("iron-exit")
        self.assertEqual(self.cell.value, "private sandbox only")
        self.cell.value = "sandbox progressed"
        self.prepare("iron-back", "resume", target_branch_id=hardcore)
        self.finish("iron-back")
        self.assertEqual(self.cell.value, "private ironman only")
        self.assertEqual(self.runtime.selection.branch_id, hardcore)

    def test_ironman_rejects_fork_old_reconnect_and_direct_restore_paths(self):
        self.prepare_hardcore("iron-start")
        run = self.finish("iron-start")
        hardcore = run["target_branch_id"]
        first = self.store.checkpoints(hardcore)[0]
        self.prepare("iron-latest")
        self.finish("iron-latest")
        with self.assertRaises(InvalidTimelineOperation):
            self.prepare("fork-no", "fork")
        with self.assertRaises(InvalidTimelineOperation):
            self.prepare("inherit-no", "new_session")
        with self.assertRaises(InvalidTimelineOperation):
            self.call("reconnect", operation_id="old-no", expected_branch_id=hardcore,
                      kind="resume", snapshot=first["snapshot"])
        with self.assertRaises(InvalidTimelineOperation):
            self.runtime.restore(first["checkpoint_id"])
        with self.assertRaises(InvalidTimelineOperation):
            self.runtime.restoration.resume_branch(hardcore, first["checkpoint_id"])
        with self.assertRaises(InvalidTimelineOperation):
            self.runtime.start_session(inherit_current=True)
        self.assertIsNone(self.store.pending("desktop"))
        self.assertFalse(self.runtime.state.poisoned)
        self.assertEqual(self.runtime.selection.branch_id, hardcore)

    def test_ironman_requires_distinct_clean_snapshot_and_one_unfinished_run(self):
        with self.assertRaises(InvalidTimelineOperation):
            self.prepare("missing", "hardcore_new")
        with self.assertRaises(InvalidTimelineOperation):
            self.prepare("not-pristine", "hardcore_new", initial_world={
                "snapshot_id": "world_not-pristine", "sha256": "a" * 64, "version": 1, "scene": "CappieHouse",
            })
        original = self.runtime.selection.branch_id
        self.prepare_hardcore("iron-first")
        keep = self.finish("iron-first")
        self.prepare("iron-switch-out", "resume", target_branch_id=original)
        self.finish("iron-switch-out")
        with self.assertRaises(InvalidTimelineOperation):
            self.prepare_hardcore("iron-duplicate")
        self.assertEqual(self.store.open_hardcore("desktop"), keep["target_session_id"])

    def test_failed_ironman_initialization_can_abort_without_reusing_identity(self):
        self.cell.value = "private sandbox"
        self.cell.fail_values = {"pristine"}
        bad = self.prepare_hardcore("iron-failed")
        with self.assertRaises(RuntimeError):
            self.call("commit", operation_id="iron-failed")
        self.assertIsNotNone(self.store.hardcore_policy(bad["target_session_id"]))
        self.call("abort", operation_id="iron-failed")
        self.assertIsNone(self.store.open_hardcore("desktop"))
        self.assertEqual(self.cell.value, "private sandbox")
        self.assertEqual(self.store.hardcore_policy(bad["target_session_id"])["ended_event_id"], "aborted:iron-failed")
        self.cell.fail_values = set()
        self.prepare_hardcore("iron-next")
        good = self.finish("iron-next")
        self.assertNotEqual(good["target_session_id"], bad["target_session_id"])

    def test_final_ironman_death_is_durable_and_new_run_has_new_identity(self):
        original = self.runtime.selection.branch_id
        self.prepare_hardcore("iron-start")
        run = self.finish("iron-start")
        hardcore = run["target_branch_id"]
        old_session = run["target_session_id"]
        def end(identity):
            return self.call("hardcore_end", operation_id=identity, expected_branch_id=hardcore, session_id=old_session)
        receipt = end("death-one")
        self.assertEqual(self.store.hardcore_policy(old_session)["ended_event_id"], "death-one")
        self.assertIsNone(self.store.open_hardcore("desktop"))
        with self.assertRaises(StateUnavailable):
            self.runtime.capture()
        self.restart()
        self.assertEqual(end("death-one"), receipt)
        with self.assertRaises(TimelineConflict):
            end("other-death")
        with self.assertRaises(StateUnavailable):
            self.runtime.capture()
        with self.assertRaises(InvalidTimelineOperation):
            self.prepare("resave-dead")
        archive = self.store.checkpoints(hardcore)[0]
        archived_head = self.runtime.timeline.branch.head_sequence
        with self.assertRaises(TimelineConflict):
            self.prepare("made-up-dead-source", "resume", target_branch_id=original)
        self.prepare("iron-exit", "resume", target_branch_id=original, snapshot=archive["snapshot"])
        self.assertEqual(self.store.pending("desktop")["terminal_archive"], archive)
        self.assertEqual(self.runtime.timeline.branch.head_sequence, archived_head)
        self.call("abort", operation_id="iron-exit")
        with self.assertRaises(StateUnavailable):
            self.runtime.capture()
        self.prepare_hardcore("iron-second", snapshot=archive["snapshot"])
        new_run = self.finish("iron-second")
        self.assertEqual(self.runtime.repository.get_branch(hardcore).head_sequence, archived_head)
        self.assertEqual(self.store.checkpoints(hardcore)[0], archive)
        self.assertNotEqual(new_run["target_session_id"], old_session)
        self.assertEqual(self.cell.value, "pristine")
        self.runtime.capture()
        with self.assertRaises(InvalidTimelineOperation):
            self.prepare("reload-ended", "resume", target_branch_id=hardcore)
        self.assertEqual(end("death-one"), receipt, "Delayed resend must not affect the new game")

    def test_closed_ironman_can_switch_to_sandbox_without_copying_any_closed_state(self):
        sandbox = self.runtime.selection.branch_id
        self.cell.value = "sandbox data"
        self.prepare_hardcore("iron-start")
        run = self.finish("iron-start")
        closed = run["target_branch_id"]
        self.cell.value = "private ironman data"
        self.call("hardcore_end", operation_id="death-one", expected_branch_id=closed,
                  session_id=run["target_session_id"])
        archive = self.store.checkpoints(closed)[0]
        archived_head = self.runtime.repository.get_branch(closed).head_sequence

        self.prepare("back-to-sandbox", "resume", target_branch_id=sandbox, snapshot=archive["snapshot"])
        self.restart()
        self.finish("back-to-sandbox")

        self.assertEqual(self.runtime.selection.branch_id, sandbox)
        self.assertEqual(self.cell.value, "sandbox data")
        self.assertEqual(self.runtime.repository.get_branch(closed).head_sequence, archived_head)
        self.assertEqual(self.store.checkpoints(closed), [archive])

    def test_ironman_actor_memory_rotates_exactly_one_of_two_same_template_actors(self):
        sandbox = self.runtime.timeline.branch
        self.runtime.timeline.publish(EventKind.SESSION_NOTE, {"content": "sandbox private"},
                                      observers=("Kind",), key="sandbox-private")
        with self.assertRaises(InvalidTimelineOperation):
            self.service.bind_actor_memory(sandbox.session_id, sandbox.branch_id, "instance_a", "Kind")
        self.prepare_hardcore("own-ironman")
        run = self.finish("own-ironman")
        session, branch = run["target_session_id"], run["target_branch_id"]
        self.assertEqual(self.call("catalog")["hardcore_actor_identity_version"], 1)
        expected = {"session_id": session, "expected_branch_id": branch, "template_id": "Kind"}
        first = self.call("hardcore_actor_bind", **expected, actor_id="instance_a")
        second = self.call("hardcore_actor_bind", **expected, actor_id="instance_b")
        self.assertEqual(first, {"session_id": session, "branch_id": branch, "template_id": "Kind",
                                 "actor_id": "instance_a", "epoch": 0})
        self.assertEqual(second["actor_id"], "instance_b")
        a = self.service.bind_actor_memory(session, branch, "instance_a", "Kind")
        b = self.service.bind_actor_memory(session, branch, "instance_b", "Kind")
        self.assertNotEqual(a.owner_id, b.owner_id)
        self.assertNotIn("Kind", (a.owner_id, b.owner_id))
        with self.assertRaises(TimelineConflict):
            self.service.bind_actor_memory(session, branch, "instance_a", "Cappie")
        with self.assertRaises(TimelineConflict):
            self.service.reset_actor_memory(session, branch, "unknown_actor", "death-unknown")

        shared = self.runtime.timeline.publish(EventKind.SESSION_NOTE, {"content": "joint fact"},
                                               observers=(a.owner_id, b.owner_id), key="observed-shared")
        private_a = self.runtime.timeline.publish(EventKind.SESSION_NOTE, {"content": "actor a private"},
                                                  observers=(a.owner_id,), key="observed-private-a")
        private_b = self.runtime.timeline.publish(EventKind.SESSION_NOTE, {"content": "actor b private"},
                                                  observers=(b.owner_id,), key="observed-private-b")
        old_response = self.runtime.capture(character_id=a.owner_id)
        other_response = self.runtime.capture(character_id=b.owner_id)
        before = self.runtime.repository.context_epoch(branch, a.owner_id)
        receipt = self.service.reset_actor_memory(session, branch, "instance_a", "death-a")
        self.assertEqual(receipt["previous_epoch"], 0)
        self.assertEqual(receipt["epoch"], 1)
        self.assertGreater(self.runtime.repository.context_epoch(branch, a.owner_id), before)
        replacement = self.service.bind_actor_memory(session, branch, "instance_a", "Kind")
        self.assertNotEqual(replacement.owner_id, a.owner_id)
        self.assertEqual(self.service.bind_actor_memory(session, branch, "instance_b", "Kind"), b)

        with self.assertRaises(TimelineConflict):
            self.service.assert_actor_memory(a)
        with self.assertRaises(TimelineConflict), self.runtime.turn_scope(old_response):
            self.fail("A response that captured the old owner must not get to deliver or record")
        self.service.assert_actor_memory(b)
        with self.runtime.turn_scope(other_response):
            self.assertTrue(self.runtime.timeline.knows(b.owner_id, shared.event_id))
            self.assertTrue(self.runtime.timeline.knows(b.owner_id, private_b.event_id))
            self.assertFalse(self.runtime.timeline.knows(b.owner_id, private_a.event_id))

        self.assertFalse(self.runtime.timeline.knows(a.owner_id, shared.event_id))
        self.assertFalse(self.runtime.timeline.knows(replacement.owner_id, shared.event_id))
        self.assertFalse(self.runtime.timeline.knows(replacement.owner_id, private_a.event_id))
        original = SessionTimeline(self.runtime.repository, sandbox.branch_id)
        self.assertEqual([x.event.payload.to_dict()["content"] for x in original.character_view("Kind")],
                         ["sandbox private"])
        self.assertEqual(receipt, self.service.reset_actor_memory(session, branch, "instance_a", "death-a"))
        with self.assertRaises(TimelineConflict):
            self.service.reset_actor_memory(session, branch, "instance_b", "death-a")

    def test_ironman_exact_actor_memory_crash_resume_and_never_switches_a_sandbox_owner(self):
        sandbox = self.runtime.timeline.branch
        self.prepare_hardcore("iron-start")
        run = self.finish("iron-start")
        session, branch = run["target_session_id"], run["target_branch_id"]
        a = self.service.bind_actor_memory(session, branch, "exact_a", "Kind")
        b = self.service.bind_actor_memory(session, branch, "exact_b", "Kind")
        with patch.object(self.store, "complete_actor_death", side_effect=RuntimeError("crash after timeline write")):
            with self.assertRaisesRegex(RuntimeError, "crash"):
                self.service.reset_actor_memory(session, branch, "exact_a", "death-a")
        reset_event = self.runtime.timeline.event(self.runtime.timeline.event_id("ironman-death:death-a"))
        self.restart()
        with self.assertRaises(TimelineConflict):
            self.service.bind_actor_memory(session, branch, "exact_a", "Kind")
        self.service.assert_actor_memory(b)
        ack = self.service.reset_actor_memory(session, branch, "exact_a", "death-a")
        self.assertEqual(ack["reset_event_id"], reset_event.event_id)
        self.assertEqual(ack, self.service.reset_actor_memory(session, branch, "exact_a", "death-a"))
        new_a = self.service.bind_actor_memory(session, branch, "exact_a", "Kind")

        self.prepare("go-sandbox", "resume", target_branch_id=sandbox.branch_id)
        self.finish("go-sandbox")
        with self.assertRaises(TimelineConflict):
            self.service.assert_actor_memory(new_a)
        with self.assertRaises(InvalidTimelineOperation):
            self.service.reset_actor_memory(sandbox.session_id, sandbox.branch_id, "exact_a", "forged")
        self.assertEqual(ack, self.service.reset_actor_memory(session, branch, "exact_a", "death-a"))
        self.prepare("go-ironman", "resume", target_branch_id=branch)
        self.finish("go-ironman")
        self.assertEqual(self.service.bind_actor_memory(session, branch, "exact_a", "Kind"), new_a)
        self.assertNotEqual(a.owner_id, new_a.owner_id)
        self.assertEqual(self.service.bind_actor_memory(session, branch, "exact_b", "Kind"), b)

    def test_game_death_wire_acknowledges_exact_unspoken_actor_and_deduplicates_before_revive(self):
        self.prepare_hardcore("iron-start")
        run = self.finish("iron-start")
        session, branch = run["target_session_id"], run["target_branch_id"]
        preexisting = self.service.bind_actor_memory(session, branch, "other_kind", "Kind")
        args = dict(operation_id="actor-death", session_id=session, expected_branch_id=branch,
                    actor_id="never_spoken_kind", template_id="Kind")
        receipt = self.call("hardcore_actor_death", **args)
        self.assertEqual(self.call("catalog")["hardcore_actor_reset_version"], 1)
        self.assertEqual(receipt["session_id"], session)
        self.assertEqual(receipt["branch_id"], branch)
        self.assertEqual(receipt["actor_id"], "never_spoken_kind")
        self.assertEqual(receipt["template_id"], "Kind")
        self.assertEqual(receipt["death_id"], "actor-death")
        self.assertEqual((receipt["previous_epoch"], receipt["epoch"]), (0, 1))
        self.service.assert_actor_memory(preexisting)
        self.restart()
        self.assertEqual(self.call("hardcore_actor_death", **args), receipt)
        with self.assertRaises(TimelineConflict):
            self.call("hardcore_actor_death", **dict(args, actor_id="other_kind"))
        with self.assertRaises(TimelineConflict):
            self.call("hardcore_actor_death", **dict(args, template_id="Crazy"))
        self.assertEqual(self.service.bind_actor_memory(session, branch, "never_spoken_kind", "Kind").epoch, 1)
        self.service.assert_actor_memory(preexisting)

    def test_reconnect_after_exact_pending_death_does_not_restore_its_old_epoch(self):
        self.prepare_hardcore("iron-start")
        run = self.finish("iron-start")
        session, branch = run["target_session_id"], run["target_branch_id"]
        snapshot = self.store.checkpoints(branch)[0]["snapshot"]
        old = self.service.bind_actor_memory(session, branch, "exact_a", "Kind")
        args = dict(operation_id="actor-death", session_id=session, expected_branch_id=branch,
                    actor_id="exact_a", template_id="Kind")
        with patch.object(self.store, "complete_actor_death", side_effect=RuntimeError("crash after reset event")):
            with self.assertRaises(RuntimeError):
                self.call("hardcore_actor_death", **args)
        self.restart()
        self.call("reconnect", operation_id="reconnect-actor-death", expected_branch_id=branch,
                  kind="resume", snapshot=snapshot)
        self.finish("reconnect-actor-death")
        with self.assertRaises(TimelineConflict):
            self.service.assert_actor_memory(old)
        receipt = self.call("hardcore_actor_death", **args)
        self.assertEqual(receipt["epoch"], 1)
        self.assertEqual(self.service.bind_actor_memory(session, branch, "exact_a", "Kind").epoch, 1)

        self.runtime.timeline.publish(EventKind.CONTEXT_RESET, observers=("Kind",), key="unrelated-reset")
        with self.assertRaises(InvalidTimelineOperation):
            self.call("reconnect", operation_id="unproven", expected_branch_id=branch,
                      kind="resume", snapshot=snapshot)

    def test_reconnect_keeps_later_exact_dialogue_and_rejects_an_unbound_recipient(self):
        self.prepare_hardcore("iron-start")
        run = self.finish("iron-start")
        session, branch = run["target_session_id"], run["target_branch_id"]
        snapshot = self.store.checkpoints(branch)[0]["snapshot"]
        actor = self.service.bind_actor_memory(session, branch, "exact_a", "Kind")
        message = self.runtime.timeline.publish(EventKind.CHARACTER_MESSAGE, {"content": "Persisted reply"},
                                                actor_id=actor.owner_id, observers=(actor.owner_id,), key="exact-reply")
        self.restart()
        self.call("reconnect", operation_id="resume-exact-dialogue", expected_branch_id=branch,
                  kind="resume", snapshot=snapshot)
        self.finish("resume-exact-dialogue")
        self.assertEqual(self.runtime.timeline.event(message.event_id), message)
        self.service.assert_actor_memory(actor)

        active, revision, messages = self.service.desktop_chat_view(hardcore=True)
        self.assertTrue(active)
        self.assertEqual((messages[0]["speaker"], messages[0]["content"]), ("Kind", "Persisted reply"))
        self.assertEqual(self.service.desktop_chat_view(hardcore=True, known_revision=revision), (True, revision, None))

        other = "hc_actor_" + "a" * 64 + "_0"
        self.runtime.timeline.publish(EventKind.CHARACTER_MESSAGE, {"content": "Wrong actor"},
                                      actor_id=other, observers=(other,), key="unknown-owner")
        with self.assertRaises(InvalidTimelineOperation):
            self.call("reconnect", operation_id="unproven-actor", expected_branch_id=branch,
                      kind="resume", snapshot=snapshot)

    def test_direct_preview_only_reports_exact_text_and_admits_without_provider_evidence(self):
        normal = self.call("hardcore_readiness")
        self.assertIs(normal["capabilities"]["exact_single_owner_text_preview"], False)
        self.assertEqual(normal["memory_state"], "unknown")
        self.service.direct_text_preview = True
        preview = self.call("hardcore_readiness")
        self.assertIs(preview["capabilities"]["exact_single_owner_text_preview"], True)
        self.assertIs(preview["capabilities"]["exact_player_gameplay"], True)
        for capability in ("exact_dialogue", "exact_rag", "exact_tts"):
            self.assertIs(preview["capabilities"][capability], False)
        self.assertEqual(preview["memory_state"], "ready")
        self.assertEqual(preview["provider"]["state"], "unknown")
        self.prepare_hardcore("without-provider-proof")
        pending = self.call("hardcore_readiness")
        self.assertEqual(pending["memory_state"], "unknown")
        self.assertTrue(pending["critical_pending"])
        run = self.finish("without-provider-proof")
        now = self.call("hardcore_readiness")
        self.assertEqual(now["active_session_id"], run["target_session_id"])
        self.assertEqual(now["memory_state"], "ready")

    def test_readiness_contract_tracks_active_scope_and_unfinished_actor_reset(self):
        initial = self.call("hardcore_readiness")
        self.assertEqual(initial["active_mode"], "sandbox")
        self.assertIs(initial["capabilities"]["exact_dialogue"], False)
        self.assertIs(initial["capabilities"]["exact_rag"], False)
        self.assertIs(initial["capabilities"]["exact_tts"], False)
        self.assertEqual(initial["provider"]["state"], "unknown")
        self.prepare_hardcore("iron-start")
        self.assertTrue(self.call("hardcore_readiness")["critical_pending"])
        run = self.finish("iron-start")
        branch, session = run["target_branch_id"], run["target_session_id"]
        self.assertFalse(self.call("hardcore_readiness")["critical_pending"])
        self.assertEqual(self.call("hardcore_readiness")["active_session_id"], session)
        self.service.bind_actor_memory(session, branch, "kind_a", "Kind")
        self.store.prepare_actor_death(session, "kind_a", "death_id")
        self.restart()
        self.assertTrue(self.call("hardcore_readiness")["critical_pending"])
        self.call("hardcore_actor_death", operation_id="death_id", expected_branch_id=branch,
                  session_id=session, actor_id="kind_a", template_id="Kind")
        recovered = self.call("hardcore_readiness")
        self.assertFalse(recovered["critical_pending"])
        self.assertEqual(recovered["active_branch_id"], branch)
        self.assertEqual(recovered["active_session_id"], session)

    def test_checkpoint_suspends_admission_until_ack(self):
        self.prepare("save", legacy_save_id="default")
        with self.assertRaises(StateUnavailable): self.runtime.capture()
        self.call("commit", operation_id="save")
        with self.assertRaises(StateUnavailable): self.runtime.capture()
        self.call("ack", operation_id="save")
        self.runtime.capture()
        self.assertEqual(self.call("catalog")["branches"][0]["session_name"], "Песочница")

    def test_repeated_fork_resume_a_b_a_preserves_branch_identity_and_state(self):
        root = self.runtime.selection.branch_id
        self.prepare("fork", "fork", name="Другой мир")
        child = self.finish("fork")["target_branch_id"]
        self.cell.value = "child"
        self.prepare("to-root", "resume", target_branch_id=root)
        self.finish("to-root")
        self.assertEqual(self.cell.value, "original")
        self.cell.value = "root"
        self.prepare("to-child", "resume", target_branch_id=child)
        self.finish("to-child")
        self.assertEqual(self.cell.value, "child")
        self.assertEqual(len(self.runtime.repository.list_branches()), 2)

    def test_restart_after_prepare_keeps_admission_closed_and_can_abort(self):
        self.prepare("save")
        self.restart()
        with self.assertRaises(StateUnavailable): self.runtime.capture()
        self.call("abort", operation_id="save")
        self.runtime.capture()

    def test_restart_after_python_commit_reconciles_without_second_fork(self):
        self.prepare("fork", "fork")
        committed = self.call("commit", operation_id="fork")
        self.restart()
        self.assertEqual(self.call("status", operation_id="fork")["state"], "committed")
        self.assertEqual(self.call("commit", operation_id="fork"), committed)
        self.call("ack", operation_id="fork")
        self.assertEqual(len(self.runtime.repository.list_branches()), 2)

    def test_receipt_rejects_changed_snapshot_and_parallel_operation(self):
        self.prepare("save")
        with self.assertRaises(TimelineConflict): self.prepare("save", label="different")
        with self.assertRaises(TimelineConflict): self.prepare("other")
        self.finish("save")
        self.assertEqual(self.call("commit", operation_id="save")["state"], "complete")

    def test_reject_corruption_and_unknown_target_before_suspending(self):
        with self.assertRaises(InvalidTimelineOperation):
            self.call("prepare", operation_id="bad", kind="checkpoint", expected_branch_id=self.runtime.selection.branch_id,
                      snapshot=dict(snapshot_id="../escape", sha256="x", version=1, scene="test"))
        with self.assertRaises(InvalidTimelineOperation): self.prepare("bad-target", "resume", target_branch_id="missing")
        self.assertFalse(self.runtime.state.poisoned)
        self.assertIsNone(self.store.pending("desktop"))

    def test_new_session_has_independent_identity_and_keeps_original(self):
        initial = self.runtime.timeline.branch.session_id
        self.prepare("new", "new_session", name="История")
        self.finish("new")
        self.assertNotEqual(self.runtime.timeline.branch.session_id, initial)
        self.assertEqual(len(self.runtime.repository.list_branches()), 2)

    def test_applied_transition_cannot_be_aborted(self):
        self.prepare("fork", "fork")
        self.call("commit", operation_id="fork")
        with self.assertRaises(TimelineConflict): self.call("abort", operation_id="fork")

    def test_reconnect_restores_python_state_with_the_saved_world(self):
        prepared = self.prepare("save")
        self.finish("save")
        self.cell.value = "unsaved"
        self.call("reconnect", operation_id="reload", expected_branch_id=self.runtime.selection.branch_id,
                  snapshot=prepared["target"]["snapshot"])
        self.finish("reload")
        self.assertEqual(self.cell.value, "original")
        self.assertEqual(len(self.runtime.repository.list_branches()), 1)

    def test_reconnect_rejects_old_world_and_allows_explicit_fork_preserving_future(self):
        prepared = self.prepare("save")
        self.finish("save")
        self.runtime.timeline.join("A", key="joined-after-save")
        values = dict(expected_branch_id=self.runtime.selection.branch_id, snapshot=prepared["target"]["snapshot"])
        with self.assertRaises(InvalidTimelineOperation): self.call("reconnect", operation_id="reload", **values)
        self.assertIsNone(self.store.pending("desktop"))
        self.call("reconnect", operation_id="reload-fork", kind="fork", **values)
        self.finish("reload-fork")
        self.assertEqual(len(self.runtime.repository.list_branches()), 2)

    def test_other_application_restore_cannot_bypass_the_joint_transition(self):
        prepared = self.prepare("save")
        with self.assertRaises(StateUnavailable): self.runtime.checkpoint()
        with self.assertRaises(StateUnavailable): self.runtime.restore(prepared["source"]["checkpoint_id"])
        with self.assertRaises(StateUnavailable): self.runtime.start_session(inherit_current=True)
        self.finish("save")

    def test_commit_retains_the_prepared_mutable_state_for_new_sessions_and_checkpoints(self):
        self.prepare("save")
        self.cell.value = "advanced-outside-the-barrier"
        self.finish("save")
        self.assertEqual(self.cell.value, "original")
        self.prepare("new", "new_session")
        self.cell.value = "advanced-again"
        self.finish("new")
        self.assertEqual(self.cell.value, "original")

    def test_new_session_retry_resumes_its_initialized_world_after_journal_admission_failure(self):
        self.prepare("new", "new_session")
        with patch.object(self.service.restoration.journal, "begin", side_effect=RuntimeError("journal unavailable")):
            with self.assertRaises(RuntimeError): self.call("commit", operation_id="new")
        self.assertEqual(self.call("status", operation_id="new")["state"], "prepared")
        self.finish("new")
        self.assertEqual(len(self.runtime.repository.list_branches()), 2)

    def test_compensated_apply_failure_can_be_cancelled_without_unblocking_an_inconsistent_world(self):
        root = self.runtime.selection.branch_id
        self.prepare("fork", "fork")
        child = self.finish("fork")["target_branch_id"]
        self.cell.value = "child"
        self.prepare("to-root", "resume", target_branch_id=root)
        self.finish("to-root")
        self.prepare("to-child", "resume", target_branch_id=child)
        self.cell.fail_values = {"child"}
        with self.assertRaises(RuntimeError): self.call("commit", operation_id="to-child")
        self.assertEqual(self.call("status", operation_id="to-child")["state"], "prepared")
        self.assertEqual(self.cell.value, "original")
        with self.assertRaises(StateUnavailable): self.runtime.capture()
        self.call("abort", operation_id="to-child")
        self.assertEqual(self.runtime.selection.branch_id, root)
        self.runtime.capture()

    def test_pending_world_events_are_recorded_once_before_the_joint_checkpoint(self):
        operation = self.prepare("events", runtime_events={"A": ["Player opened the door."]})
        source = self.runtime.timeline
        events = tuple(source.events())
        world = [event for event in events if event.kind.value == "UnityEvent"]
        self.assertEqual(len(world), 1)
        self.assertLess(world[0].sequence, operation["source"]["sequence"])
        self.assertEqual(world[0].observers, frozenset({"A"}))
        self.prepare("events", runtime_events={"A": ["Player opened the door."]})
        self.finish("events")
        self.assertEqual(sum(event.kind.value == "UnityEvent" for event in source.events()), 1)




class ActorIdentityWireTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_current_game_input_owner_can_enter_binding_handler(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, Mock
        from game_connections.handlers.actions.timeline import TimelineAction

        timeline = Mock()
        timeline.handle.return_value = {"actor_id": "Kind_exact_a", "epoch": 0}
        request = {"req_id": "binding", "command": "hardcore_actor_bind"}
        for role, owns_input, expected in (("desktop", False, False), ("", False, False),
                                            ("game", False, False), ("game", True, True)):
            wire = AsyncMock()
            context = SimpleNamespace(client_role=role, client_id="game-connection", writer=object(),
                server=SimpleNamespace(send_json=wire, owns_player_input=Mock(return_value=owns_input)))
            with patch("game_connections.handlers.actions.timeline.use", return_value=timeline):
                await TimelineAction().handle(request, context)
            response = wire.await_args.args[1]
            self.assertEqual(response["ok"], expected)
            self.assertEqual(response["req_id"], "binding")
        timeline.handle.assert_called_once_with(request)
        timeline.reset_mock()
        request = {"req_id": "reset", "command": "hardcore_actor_death"}
        for role, owns_input, expected in (("desktop", False, False), ("", False, False),
                                            ("game", False, False), ("game", True, True)):
            wire = AsyncMock()
            context = SimpleNamespace(client_role=role, client_id="game-connection", writer=object(),
                server=SimpleNamespace(send_json=wire, owns_player_input=Mock(return_value=owns_input)))
            with patch("game_connections.handlers.actions.timeline.use", return_value=timeline):
                await TimelineAction().handle(request, context)
            self.assertEqual(wire.await_args.args[1]["ok"], expected)
        timeline.handle.assert_called_once_with(request)

    async def test_unscoped_hardcore_task_is_rejected_before_canonical_ingress(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, Mock
        from game_connections.handlers.actions.create_task import CreateTaskAction

        sessions = Mock()
        sessions.active_requires_exact_actor_memory.return_value = True
        server = SimpleNamespace(_send_aborted_update=AsyncMock())
        context = SimpleNamespace(client_id="game-connection", client_role="game", server=server, event_bus=Mock())
        with (patch("game_connections.handlers.actions.create_task.services") as registry,
              patch("game_connections.handlers.actions.create_task.use",
                    side_effect=AssertionError("Canonical ingress was reached"))):
            registry.return_value.get_optional.return_value = sessions
            await CreateTaskAction().handle({"character": "Kind", "req_id": "unscoped"}, context)
        server._send_aborted_update.assert_awaited_once_with("game-connection", "answer", "Kind",
            reason="Missing exact Hardcore actor identity", req_id="unscoped")
        context.event_bus.emit.assert_not_called()



if __name__ == "__main__": unittest.main()
