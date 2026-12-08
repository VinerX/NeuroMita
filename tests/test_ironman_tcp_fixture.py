"""Exercise the process fixture using real loopback TCP and atomic file controls."""
from __future__ import annotations

import json
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "ironman_tcp_fixture.py"


class IronmanTcpFixtureTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix="nm-ironman-tcp-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.token = uuid.uuid4().hex
        self.process = None
        self.addCleanup(self.stop)
        self.launch()

    def await_file(self, path, seconds=30):
        end = time.monotonic() + seconds
        while not path.exists() and self.process.poll() is None and time.monotonic() < end:
            time.sleep(.025)
        if not path.exists():
            log = (self.root / "process.log").read_text(encoding="utf-8", errors="replace")
            self.fail(f"Timed out waiting for {path.name}: {log[-5000:]}")
        return json.loads(path.read_text(encoding="utf-8"))

    def launch(self, *, reuse=False):
        ready = self.root / "fixture-ready.json"
        ready.unlink(missing_ok=True)
        args = [sys.executable, "-u", str(FIXTURE), "--root", str(self.root), "--token", self.token]
        if reuse:
            args.append("--reuse")
        with (self.root / "process.log").open("ab") as log:
            self.process = subprocess.Popen(args, stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        self.ready = self.await_file(ready)
        self.assertEqual(self.ready["token"], self.token)
        self.assertEqual(self.ready["host"], "127.0.0.1")
        self.assertNotEqual(self.ready["port"], 12345)

    def stop(self):
        if self.process is not None and self.process.poll() is None:
            try:
                self.control("stop")
                self.process.wait(timeout=8)
            finally:
                if self.process.poll() is None:
                    self.process.kill()
                    self.process.wait(timeout=5)

    def control(self, command, **more):
        ident = uuid.uuid4().hex
        pending = self.root / f".tmp-{ident}.json"
        pending.write_text(json.dumps(dict(command=command, **more)), encoding="utf-8")
        pending.replace(self.root / f"control-request-{ident}.json")
        result = self.await_file(self.root / f"control-response-{ident}.json", 12)
        self.assertTrue(result["ok"], result)
        return result

    def connect(self, token=None):
        client = socket.create_connection((self.ready["host"], self.ready["port"]), timeout=8)
        client.settimeout(8)
        self.addCleanup(client.close)
        reader = client.makefile("rb")
        self.addCleanup(reader.close)
        hello = self.packet(client, reader, action="hello", client_role="game",
                            ironman_fixture_token=token if token is not None else self.token)
        return client, reader, hello

    @staticmethod
    def packet(client, reader, **packet):
        client.sendall(json.dumps(packet).encode() + b"\n")
        response = reader.readline()
        return json.loads(response) if response else None

    def timeline(self, client, reader, command, eof=False, **more):
        reply = self.packet(client, reader, action="timeline", req_id=uuid.uuid4().hex, command=command,
                            protocol_version=1, **more)
        if eof:
            self.assertIsNone(reply, reply)
        else:
            self.assertTrue(reply and reply["ok"], reply)
            return reply["body"]

    @staticmethod
    def descriptor(identity, scene, digest):
        return dict(snapshot_id=identity, scene=scene, sha256=digest * 64, version=1)

    def start_run(self, client, reader, identity):
        before = self.control("inspect")
        operation = self.timeline(client, reader, "prepare", kind="hardcore_new", operation_id=identity,
            expected_branch_id=before["branch_id"], expected_source_session_id=before["session_id"],
            source_kind="unopened_sandbox", snapshot=self.descriptor("unopened", "SceneMenu", "a"),
            initial_world=self.descriptor("pristine", "KindHouse", "b"))
        self.timeline(client, reader, "commit", operation_id=identity)
        return before, operation

    def test_authentication_offline_then_online_and_clean_fixture_stop(self):
        self.assertIsNone(self.connect("wrong-token")[-1])
        self.assertTrue(self.connect()[-1]["owns_player_input"])
        self.assertFalse(self.control("offline")["online"])
        self.assertIsNone(self.connect()[-1])
        self.assertTrue(self.control("online")["online"])
        client, reader, reply = self.connect()
        self.assertEqual(reply["ironman_fixture_token"], self.token)
        self.assertTrue(self.timeline(client, reader, "hardcore_readiness")["fixture_only"])
        self.assertEqual(self.control("inspect")["mode"], "sandbox")

    def test_only_unsupported_fixture_action_gets_expected_diagnostic_code(self):
        client, reader, _ = self.connect()
        refused = self.packet(client, reader, action="create_task")
        self.assertEqual(refused["type"], "error")
        self.assertEqual(refused["code"], "ironman_fixture_unsupported")
        conflict = self.packet(client, reader, action="timeline", req_id="bad-receipt", command="ack",
                               operation_id="missing-operation", protocol_version=1)
        self.assertEqual(conflict["type"], "timeline_result")
        self.assertFalse(conflict["ok"])
        self.assertNotEqual(conflict.get("code"), "ironman_fixture_unsupported")

    def test_dropped_ack_is_committed_and_marker_recovers_on_mode_round_trip(self):
        self.control("seed_marker", value="only stored by Python")
        client, reader, _ = self.connect()
        sandbox, run = self.start_run(client, reader, "start")
        self.control("drop_next_ack", operation_id="start")
        self.timeline(client, reader, "ack", eof=True, operation_id="start")
        inspect = self.control("inspect", operation_id="start")
        self.assertEqual(inspect["operation_state"], "complete")
        self.assertIsNone(inspect["pending"])
        self.assertEqual(inspect["dropped_acks"], [{"command": "ack", "operation_id": "start"}])
        self.assertEqual(inspect["mode"], "hardcore")
        self.assertEqual(inspect["marker"], "")

        # A new process with the same fixture token keeps the actual SQLite receipt.
        self.stop()
        self.launch(reuse=True)
        client, reader, _ = self.connect()
        ack = self.timeline(client, reader, "ack", operation_id="start")
        self.assertEqual(ack["state"], "complete")
        self.timeline(client, reader, "prepare", kind="resume", operation_id="back", source_kind="confirmed_menu_archive",
            source_operation_id="start", expected_branch_id=run["target_branch_id"],
            expected_source_session_id=run["target_session_id"], target_branch_id=sandbox["branch_id"],
            snapshot=run["target"]["snapshot"])
        self.timeline(client, reader, "commit", operation_id="back")
        self.timeline(client, reader, "ack", operation_id="back")
        inspect = self.control("inspect")
        self.assertEqual(inspect["mode"], "sandbox")
        self.assertEqual(inspect["marker"], "only stored by Python")

    def test_death_ack_loss_retries_the_exact_receipt_without_affecting_sibling(self):
        client, reader, _ = self.connect()
        _, run = self.start_run(client, reader, "start")
        self.timeline(client, reader, "ack", operation_id="start")
        common = dict(session_id=run["target_session_id"], expected_branch_id=run["target_branch_id"], template_id="Kind")
        self.timeline(client, reader, "hardcore_actor_bind", operation_id="bind-a", actor_id="kind-a", **common)
        sibling = self.timeline(client, reader, "hardcore_actor_bind", operation_id="bind-b", actor_id="kind-b", **common)
        self.control("drop_next_actor_death_ack", operation_id="death-a")
        self.timeline(client, reader, "hardcore_actor_death", eof=True, operation_id="death-a", actor_id="kind-a", **common)
        state = self.control("inspect")
        self.assertFalse(state["online"])
        self.assertEqual(state["unique_death_count"], 1)
        self.assertEqual(state["reset_receipts"][0]["actor_id"], "kind-a")
        self.control("online")
        client, reader, _ = self.connect()
        receipt = self.timeline(client, reader, "hardcore_actor_death", operation_id="death-a", actor_id="kind-a", **common)
        self.assertEqual(receipt["reset_event_id"], state["reset_receipts"][0]["reset_event_id"])
        self.assertEqual(receipt["epoch"], 1)
        rebound = self.timeline(client, reader, "hardcore_actor_bind", operation_id="bind-b-again", actor_id="kind-b", **common)
        self.assertEqual(rebound["epoch"], sibling["epoch"])
        self.assertEqual(self.control("inspect")["unique_death_count"], 1)
