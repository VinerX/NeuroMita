"""Loopback-only real Python protocol fixture; no model, voice, or live profile."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import nullcontext
from contextvars import ContextVar
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import tempfile
import uuid

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))


CONTROL = re.compile(r"control-request-([0-9a-f]{32})\.json")
TOKEN = re.compile(r"[a-zA-Z0-9_-]{16,128}")
FIXTURE = "neuromita-ironman-loopback-v1"


def write_atomic(path: Path, payload: dict) -> None:
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        temporary.write_text(json.dumps(payload, ensure_ascii=True) + "\n", encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def validate_root(candidate: Path) -> Path:
    base = Path(tempfile.gettempdir()).resolve()
    root = candidate.resolve()
    if root == base or base not in root.parents:
        raise ValueError("fixture root must be a dedicated directory below the system temporary directory")
    root.mkdir(exist_ok=True, parents=True)
    return root


def setup_state(root: Path, token: str, reuse: bool) -> Path:
    state = root / "python-state"
    if state.is_symlink():
        raise ValueError("fixture state must not be a symlink")
    anchor = state / "fixture-origin.json"
    expected = {"fixture": FIXTURE, "token": token}
    if reuse:
        if not state.is_dir() or state.is_symlink() or anchor.is_symlink() or not anchor.is_file():
            raise ValueError("no prior fixture state with that token")
        if json.loads(anchor.read_text(encoding="utf-8")) != expected:
            raise ValueError("refusing to reuse another profile")
        if any((state / filename).is_symlink() for filename in ("sqlite.db", "python-marker.json")):
            raise ValueError("fixture state files must not be symlinks")
    else:
        state.mkdir(exist_ok=False)
        write_atomic(anchor, expected)
    return state


def run_backend(root: Path, state: Path, token: str) -> None:
    from core.services import services
    from core.state_barrier import StateBarrier
    from domain.timeline import JsonDocument
    from game_connections.server import ChatServerNew
    from infrastructure.timeline.restoration import SQLiteRestorationJournal
    from infrastructure.timeline.sqlite import SQLiteTimelineRepository
    from infrastructure.timeline.unity_sessions import SQLiteUnitySessions
    from services.session_restoration import SessionRestoration
    from services.timeline_runtime import SessionTimelineRuntime
    from services.unity_sessions import UnitySessions


    class MarkerParticipant:
        """Durably records one backend-only value through the real restoration journal."""
        key, version = "fixture_python_marker", 1

        def __init__(self, path: Path):
            self.path = path

        def paused(self):
            return nullcontext()

        def capture(self):
            document = json.loads(self.path.read_text(encoding="utf-8")) if self.path.is_file() else {"value": ""}
            return JsonDocument(document)

        def initial_state(self):
            return JsonDocument({"value": ""})

        def validate(self, document):
            data = document.to_dict()
            if set(data) != {"value"} or not isinstance(data["value"], str) or len(data["value"]) > 256:
                raise ValueError("Invalid fixture marker")

        def apply(self, document, *, branch_id):
            self.validate(document)
            write_atomic(self.path, document.to_dict())


    class FixtureSessions(UnitySessions):
        def hardcore_readiness(self):
            result = super().hardcore_readiness()
            result["capabilities"].update(exact_dialogue=True, exact_rag=True, exact_tts=True)
            result["provider"] = {"state": "ready", "evidence": "configured_turn", "revision": "fixture-only"}
            result["memory_state"] = "ready"
            result["fixture_only"] = True
            return result


    class FixtureServer(ChatServerNew):
        def __init__(self, token: str):
            super().__init__(host="127.0.0.1", port=0)
            self.token = token
            self.online = True
            self.authenticated: set[str] = set()
            self.current_request = ContextVar("fixture_request", default=None)
            self.ack_to_drop: tuple[str, str | None] | None = None
            self.dropped_acks: list[dict] = []
            self.set_settings_provider(lambda: {})

        async def handle_client(self, reader, writer):
            if not self.online:
                writer.close()
                await writer.wait_closed()
                return
            await super().handle_client(reader, writer)

        def _forget_client_state(self, client_id):
            self.authenticated.discard(client_id)
            super()._forget_client_state(client_id)

        async def process_request(self, request, client_id):
            if client_id not in self.authenticated:
                if (not self.online or not isinstance(request, dict) or request.get("action") != "hello"
                        or request.get("client_role") != "game"
                        or request.get("ironman_fixture_token") != self.token):
                    writer = self._writer_for(client_id)
                    if writer is not None:
                        writer.close()
                    return
                self.authenticated.add(client_id)

            # The real game handshake, settings and timeline actions run normally.
            # This fixture never allows an accidental model/audio request.
            if isinstance(request, dict) and request.get("action") not in {"hello", "get_settings", "timeline"}:
                writer = self._writer_for(client_id)
                if writer is not None:
                    await self.send_json(writer, {"type": "error", "code": "ironman_fixture_unsupported",
                                                  "error": "The fixture supports only hello, settings and the timeline"})
                return
            marker = self.current_request.set(request if isinstance(request, dict) else {})
            try:
                await super().process_request(request, client_id)
            finally:
                self.current_request.reset(marker)

        async def send_json(self, writer, data, *, guard=None):
            request = self.current_request.get()
            if (self.ack_to_drop is not None and request is not None and data.get("type") == "timeline_result"
                    and data.get("ok") is True):
                operation, exact_operation_id = self.ack_to_drop
                if (request.get("command") == operation
                        and (exact_operation_id is None or request.get("operation_id") == exact_operation_id)):
                    self.ack_to_drop = None
                    self.dropped_acks.append({"command": operation, "operation_id": request["operation_id"]})
                    self.set_offline()
                    return False
            if data.get("type") == "hello_ack" and request is not None and request.get("action") == "hello":
                data = dict(data, ironman_fixture_token=self.token)
            return await super().send_json(writer, data, guard=guard)

        def set_offline(self):
            self.online = False
            self.disconnect_games()

        def disconnect_games(self):
            for writer in self._writers_snapshot():
                writer.close()


    class Fixture:
        def __init__(self, root: Path, state: Path, token: str):
            self.root, self.state, self.token = root, state, token
            db = state / "sqlite.db"

            def connect():
                return sqlite3.connect(db, timeout=15)

            repo = SQLiteTimelineRepository(db)
            self.runtime = SessionTimelineRuntime(repo, repo)
            self.marker = MarkerParticipant(state / "python-marker.json")
            restoration = SessionRestoration(self.runtime, (self.marker,), SQLiteRestorationJournal(connect))
            restoration.recover()
            self.sessions = FixtureSessions(restoration, SQLiteUnitySessions(connect))
            self.owned_services = [
                services().register_owned(StateBarrier, self.runtime.state, replace=True),
                services().register_owned(UnitySessions, self.sessions, replace=True),
            ]
            self.server = FixtureServer(token)

        def inspect(self, data: dict):
            active = self.runtime.repository.get_branch(self.runtime.selection.branch_id)
            rows = []
            for session_id in sorted({branch.session_id for branch in self.runtime.repository.list_branches()}):
                rows.extend({
                    "session_id": session_id, "actor_id": actor, "death_id": death, "previous_epoch": epoch,
                    "epoch": epoch + 1 if event is not None else epoch, "reset_event_id": event,
                } for actor, death, epoch, event in self.sessions.store.actor_death_events(session_id))
            pending = self.sessions.store.pending(self.runtime.workspace_name)
            operation_id = data.get("operation_id")
            operation = self.sessions.store.operation(operation_id) if isinstance(operation_id, str) else None
            policy = self.sessions.store.hardcore_policy(active.session_id)
            return {
                "branch_id": active.branch_id, "session_id": active.session_id,
                "mode": "hardcore" if policy else "sandbox", "ended": bool(policy and policy["ended_event_id"]),
                "head_sequence": active.head_sequence, "marker": self.marker.capture().to_dict()["value"],
                "pending": pending.get("operation_id") if pending else None,
                "operation_state": operation.get("state") if operation else None,
                "reset_receipts": rows, "unique_death_count": sum(row["reset_event_id"] is not None for row in rows),
                "online": self.server.online, "dropped_acks": self.server.dropped_acks,
            }

        async def control(self, data: dict):
            command = data.get("command")
            if command == "inspect":
                return await asyncio.to_thread(self.inspect, data)
            if command == "seed_marker":
                state = JsonDocument({"value": data.get("value")})

                def seed():
                    with self.runtime.state.access():
                        self.marker.apply(state, branch_id=self.runtime.selection.branch_id)

                await asyncio.to_thread(seed)
            elif command in {"drop_next_ack", "drop_next_actor_death_ack"}:
                operation = "ack" if command == "drop_next_ack" else "hardcore_actor_death"
                identity = data.get("operation_id")
                if identity is not None and (not isinstance(identity, str)
                        or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", identity)):
                    raise ValueError("Invalid operation_id")
                self.server.ack_to_drop = (operation, identity)
            elif command == "offline":
                self.server.set_offline()
            elif command == "online":
                self.server.online = True
            elif command == "disconnect":
                self.server.disconnect_games()
            elif command != "stop":
                raise ValueError("Unknown fixture command")
            return {"online": self.server.online}

        async def run(self):
            self.server._loop = asyncio.get_running_loop()
            serve = asyncio.create_task(self.server.start_async())
            try:
                for _ in range(500):
                    if self.server.running:
                        break
                    if serve.done():
                        await serve
                        raise RuntimeError("The fixture server stopped before listening")
                    await asyncio.sleep(.01)
                else:
                    raise TimeoutError("The fixture server was not ready")
                port = self.server.server.sockets[0].getsockname()[1]
                metadata = {
                    "event": "ready", "fixture": FIXTURE, "host": "127.0.0.1", "port": port,
                    "pid": os.getpid(), "parent_pid": os.getppid(), "token": self.token, "fixture_token": self.token, "nonce": self.token,
                }
                write_atomic(self.root / "fixture-ready.json", metadata)
                print(json.dumps(metadata), flush=True)
                while not serve.done():
                    for request in sorted(self.root.glob("control-request-*.json")):
                        name = CONTROL.fullmatch(request.name)
                        if name is None or request.is_symlink() or not request.is_file():
                            continue
                        response = self.root / f"control-response-{name[1]}.json"
                        if response.exists() or response.is_symlink():
                            continue
                        command = None
                        try:
                            if request.stat().st_size > 8192:
                                raise ValueError("Control request is too large")
                            data = json.loads(request.read_text(encoding="utf-8-sig"))
                            if not isinstance(data, dict):
                                raise ValueError("Control request must be an object")
                            command = data.get("command")
                            details = await self.control(data)
                            body = {"event": "control", "command": command, "ok": True, **details}
                        except Exception as exc:
                            body = {"event": "control", "command": command, "ok": False, "error": str(exc)}
                        write_atomic(response, body)
                        if command == "stop" and body["ok"]:
                            return
                    await asyncio.sleep(.03)
                await serve
            finally:
                await self.server._async_stop()
                serve.cancel()
                await asyncio.gather(serve, return_exceptions=True)
                for registration in reversed(self.owned_services):
                    registration.close()


    asyncio.run(Fixture(root, state, token).run())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--token")
    parser.add_argument("--reuse", action="store_true", help="reuse just this fixture's prior state, with its exact token")
    args = parser.parse_args()
    if args.reuse and not args.token:
        parser.error("--reuse requires the original --token")
    token = args.token or uuid.uuid4().hex
    if not TOKEN.fullmatch(token):
        parser.error("--token must use 16-128 ASCII letters, numbers, underscores, or hyphens")
    root = validate_root(args.root)
    state = setup_state(root, token, args.reuse)
    # Resolve all application defaults only after establishing our isolated
    # fixture root. Never inherit a profile or credentials path from the game.
    for key in list(os.environ):
        if key.startswith("NEUROMITA_"):
            del os.environ[key]
    os.environ.update({
        "NEUROMITA_BASE_DIR": str(state), "NEUROMITA_LOG_PATH": str(state / "fixture-runtime.log"),
        "NEUROMITA_HISTORIES_DIR": str(state / "Histories"), "NEUROMITA_PROMPTS_DIR": str(state / "Prompts"),
        "NEUROMITA_DATABASE_PATH": str(state / "sqlite.db"),
    })
    os.chdir(state)
    run_backend(root, state, token)


if __name__ == "__main__":
    main()
