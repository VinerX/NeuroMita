from __future__ import annotations

from contextlib import closing
import json

from domain.timeline import TimelineConflict


class SQLiteUnitySessions:
    def __init__(self, connection_factory):
        self._factory = connection_factory
        with closing(self._factory()) as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS timeline_unity_operations (
                    operation_id TEXT PRIMARY KEY, workspace TEXT NOT NULL,
                    pending INTEGER NOT NULL, document TEXT NOT NULL);
                CREATE UNIQUE INDEX IF NOT EXISTS timeline_unity_one_pending
                    ON timeline_unity_operations(workspace) WHERE pending=1;
                CREATE TABLE IF NOT EXISTS timeline_unity_checkpoints (
                    checkpoint_id TEXT PRIMARY KEY, branch_id TEXT NOT NULL,
                    sequence INTEGER NOT NULL, document TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS timeline_unity_names (
                    identity TEXT PRIMARY KEY, name TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS timeline_unity_legacy (
                    save_id TEXT PRIMARY KEY, branch_id TEXT NOT NULL UNIQUE);
                CREATE TABLE IF NOT EXISTS timeline_unity_hardcore (
                    session_id TEXT PRIMARY KEY,
                    workspace TEXT NOT NULL,
                    ended_event_id TEXT);
                CREATE UNIQUE INDEX IF NOT EXISTS timeline_unity_one_open_hardcore
                    ON timeline_unity_hardcore(workspace) WHERE ended_event_id IS NULL;
                CREATE TABLE IF NOT EXISTS timeline_unity_actor_memory (
                    session_id TEXT NOT NULL, actor_id TEXT NOT NULL, template_id TEXT NOT NULL,
                    epoch INTEGER NOT NULL, pending_death_id TEXT,
                    PRIMARY KEY (session_id, actor_id));
                CREATE TABLE IF NOT EXISTS timeline_unity_actor_deaths (
                    session_id TEXT NOT NULL, actor_id TEXT NOT NULL, death_id TEXT NOT NULL,
                    previous_epoch INTEGER NOT NULL, reset_event_id TEXT,
                    PRIMARY KEY (session_id, death_id));
            """)
            conn.commit()

    def hardcore_policy(self, session_id):
        if not session_id:
            return None
        with closing(self._factory()) as conn:
            row = conn.execute("SELECT workspace, ended_event_id FROM timeline_unity_hardcore WHERE session_id=?",
                               (session_id,)).fetchone()
            return {"workspace": row[0], "ended_event_id": row[1]} if row else None

    def open_hardcore(self, workspace):
        with closing(self._factory()) as conn:
            row = conn.execute("SELECT session_id FROM timeline_unity_hardcore"
                               " WHERE workspace=? AND ended_event_id IS NULL", (workspace,)).fetchone()
            return row[0] if row else None

    def register_hardcore(self, session_id, workspace):
        with closing(self._factory()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT workspace, ended_event_id FROM timeline_unity_hardcore WHERE session_id=?",
                               (session_id,)).fetchone()
            if row and row != (workspace, None):
                raise TimelineConflict("That Ironman run is already closed or belongs to another workspace")
            current = conn.execute("SELECT session_id FROM timeline_unity_hardcore"
                                   " WHERE workspace=? AND ended_event_id IS NULL", (workspace,)).fetchone()
            if current and current[0] != session_id:
                raise TimelineConflict("There is already an open Ironman run in this workspace")
            conn.execute("INSERT OR IGNORE INTO timeline_unity_hardcore VALUES (?, ?, NULL)", (session_id, workspace))
            conn.commit()

    def close_hardcore(self, session_id, workspace, event_id):
        """Keep a permanent marker; release only the matching run's open slot."""
        with closing(self._factory()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT workspace, ended_event_id FROM timeline_unity_hardcore WHERE session_id=?",
                               (session_id,)).fetchone()
            if row is None:
                return False
            if row[0] != workspace or row[1] not in {None, event_id}:
                raise TimelineConflict("That Ironman run was already closed by a different event")
            conn.execute("UPDATE timeline_unity_hardcore SET ended_event_id=? WHERE session_id=?", (event_id, session_id))
            conn.commit()
            return True

    @staticmethod
    def _actor_memory(conn, session_id, actor_id):
        row = conn.execute("SELECT template_id, epoch, pending_death_id FROM timeline_unity_actor_memory"
                           " WHERE session_id=? AND actor_id=?", (session_id, actor_id)).fetchone()
        return dict(zip(("template_id", "epoch", "pending_death_id"), row)) if row else None

    @staticmethod
    def _actor_death(conn, session_id, death_id):
        row = conn.execute("SELECT actor_id, previous_epoch, reset_event_id FROM timeline_unity_actor_deaths"
                           " WHERE session_id=? AND death_id=?", (session_id, death_id)).fetchone()
        return dict(zip(("actor_id", "previous_epoch", "reset_event_id"), row)) if row else None

    def exact_actor_storage_ready(self, session_id):
        if not session_id:
            return False
        # Query the real ownership/receipt tables without touching any actor data.
        with closing(self._factory()) as conn:
            conn.execute("SELECT 1 FROM timeline_unity_actor_memory WHERE session_id=? LIMIT 1",
                         (session_id,)).fetchone()
            conn.execute("SELECT 1 FROM timeline_unity_actor_deaths WHERE session_id=? LIMIT 1",
                         (session_id,)).fetchone()
        return True

    def actor_memory(self, session_id, actor_id):
        with closing(self._factory()) as conn:
            return self._actor_memory(conn, session_id, actor_id)

    def actor_memory_bindings(self, session_id):
        with closing(self._factory()) as conn:
            return conn.execute("SELECT actor_id, epoch FROM timeline_unity_actor_memory WHERE session_id=?",
                                (session_id,)).fetchall()

    def actor_memory_view(self, session_id):
        with closing(self._factory()) as conn:
            return conn.execute(
                "SELECT actor_id, template_id, epoch FROM timeline_unity_actor_memory "
                "WHERE session_id=? AND pending_death_id IS NULL ORDER BY actor_id",
                (session_id,),
            ).fetchall()

    def bind_actor_memory(self, session_id, actor_id, template_id):
        with closing(self._factory()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            existing = self._actor_memory(conn, session_id, actor_id)
            if existing and existing["template_id"] != template_id:
                raise TimelineConflict("That Ironman actor already has a different character template")
            if existing is None:
                conn.execute("INSERT INTO timeline_unity_actor_memory VALUES (?, ?, ?, 0, NULL)",
                             (session_id, actor_id, template_id))
                existing = self._actor_memory(conn, session_id, actor_id)
            conn.commit()
            return existing

    def actor_death(self, session_id, death_id):
        with closing(self._factory()) as conn:
            return self._actor_death(conn, session_id, death_id)

    def has_pending_actor_deaths(self, session_id):
        with closing(self._factory()) as conn:
            return conn.execute("SELECT 1 FROM timeline_unity_actor_memory WHERE session_id=?"
                                " AND pending_death_id IS NOT NULL LIMIT 1", (session_id,)).fetchone() is not None

    def actor_death_events(self, session_id):
        with closing(self._factory()) as conn:
            return conn.execute("SELECT actor_id, death_id, previous_epoch, reset_event_id"
                                " FROM timeline_unity_actor_deaths WHERE session_id=?", (session_id,)).fetchall()

    def prepare_actor_death(self, session_id, actor_id, death_id):
        with closing(self._factory()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            prior = self._actor_death(conn, session_id, death_id)
            if prior:
                if prior["actor_id"] != actor_id:
                    raise TimelineConflict("That death identity already belongs to another actor")
                return prior
            memory = self._actor_memory(conn, session_id, actor_id)
            if memory is None:
                raise TimelineConflict("No exact memory binding exists for this actor")
            if memory["pending_death_id"] is not None:
                raise TimelineConflict("Recover the actor's pending death before another reset")
            conn.execute("INSERT INTO timeline_unity_actor_deaths VALUES (?, ?, ?, ?, NULL)",
                         (session_id, actor_id, death_id, memory["epoch"]))
            conn.execute("UPDATE timeline_unity_actor_memory SET pending_death_id=?"
                         " WHERE session_id=? AND actor_id=?", (death_id, session_id, actor_id))
            conn.commit()
            return self._actor_death(conn, session_id, death_id)

    def complete_actor_death(self, session_id, actor_id, death_id, reset_event_id, retired_owner):
        with closing(self._factory()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            prior = self._actor_death(conn, session_id, death_id)
            if not prior or prior["actor_id"] != actor_id:
                raise TimelineConflict("No such death is pending for this exact actor")
            if prior["reset_event_id"]:
                if prior["reset_event_id"] != reset_event_id:
                    raise TimelineConflict("That death was already acknowledged by another event")
                return prior
            updated = conn.execute("UPDATE timeline_unity_actor_memory SET epoch=epoch+1, pending_death_id=NULL"
                                   " WHERE session_id=? AND actor_id=? AND epoch=? AND pending_death_id=?",
                                   (session_id, actor_id, prior["previous_epoch"], death_id)).rowcount
            if updated != 1:
                raise TimelineConflict("Actor memory changed before the recorded death was acknowledged")
            # The normal memory index and the Unity ledger use the same local
            # database. Mark only acquired rows of the proved generation.
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='memories'").fetchone():
                conn.execute("UPDATE memories SET is_deleted=1 WHERE character_id=?"
                             " AND is_deleted=0 AND type IS NOT 'seed_lore'", (retired_owner,))
            conn.execute("UPDATE timeline_unity_actor_deaths SET reset_event_id=?"
                         " WHERE session_id=? AND death_id=?", (reset_event_id, session_id, death_id))
            conn.commit()
            return self._actor_death(conn, session_id, death_id)

    def operation(self, operation_id):
        with closing(self._factory()) as conn:
            row = conn.execute("SELECT document FROM timeline_unity_operations WHERE operation_id=?",
                               (operation_id,)).fetchone()
            return json.loads(row[0]) if row else None

    def hardcore_source_branches(self, workspace, session_id):
        """Most recent completed transitions into this run, read-only."""
        with closing(self._factory()) as conn:
            rows = conn.execute(
                "SELECT document FROM timeline_unity_operations WHERE workspace=? AND pending=0 ORDER BY rowid DESC",
                (workspace,),
            )
            result = []
            for (document,) in rows:
                operation = json.loads(document)
                if (operation.get("state") == "complete" and operation.get("target_session_id") == session_id
                        and operation.get("kind") in {"hardcore_new", "resume"}):
                    source = operation.get("source_branch_id")
                    if source and source not in result:
                        result.append(source)
            return tuple(result)

    def pending(self, workspace):
        with closing(self._factory()) as conn:
            row = conn.execute("SELECT document FROM timeline_unity_operations WHERE workspace=? AND pending=1",
                               (workspace,)).fetchone()
            return json.loads(row[0]) if row else None

    def put_operation(self, operation):
        pending = operation["state"] not in {"complete", "aborted"}
        with closing(self._factory()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            other = conn.execute("SELECT operation_id FROM timeline_unity_operations WHERE workspace=? AND pending=1",
                                 (operation["workspace"],)).fetchone()
            if other and other[0] != operation["operation_id"]:
                raise TimelineConflict("Another Unity transition requires recovery")
            conn.execute("INSERT INTO timeline_unity_operations VALUES (?, ?, ?, ?) ON CONFLICT(operation_id) "
                         "DO UPDATE SET pending=excluded.pending, document=excluded.document",
                         (operation["operation_id"], operation["workspace"], int(pending),
                          json.dumps(operation, sort_keys=True)))
            conn.commit()

    def put_checkpoint(self, checkpoint):
        document = json.dumps(checkpoint, sort_keys=True)
        with closing(self._factory()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT document FROM timeline_unity_checkpoints WHERE checkpoint_id=?",
                               (checkpoint["checkpoint_id"],)).fetchone()
            if row and row[0] != document:
                raise TimelineConflict("Checkpoint already binds another Unity snapshot")
            conn.execute("INSERT OR IGNORE INTO timeline_unity_checkpoints VALUES (?, ?, ?, ?)",
                         (checkpoint["checkpoint_id"], checkpoint["branch_id"], checkpoint["sequence"], document))
            conn.commit()

    def checkpoints(self, branch_id):
        with closing(self._factory()) as conn:
            return [json.loads(row[0]) for row in conn.execute(
                "SELECT document FROM timeline_unity_checkpoints WHERE branch_id=? ORDER BY sequence DESC",
                (branch_id,))]

    def names(self):
        with closing(self._factory()) as conn:
            return dict(conn.execute("SELECT identity, name FROM timeline_unity_names"))

    def rename(self, identity, name):
        with closing(self._factory()) as conn:
            conn.execute("INSERT INTO timeline_unity_names VALUES (?, ?) ON CONFLICT(identity) DO UPDATE SET name=excluded.name",
                         (identity, name))
            conn.commit()

    def bind_legacy(self, save_id, branch_id):
        with closing(self._factory()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT branch_id FROM timeline_unity_legacy WHERE save_id=?", (save_id,)).fetchone()
            if row and row[0] != branch_id:
                raise TimelineConflict("Legacy save is already bound to another timeline")
            conn.execute("INSERT OR IGNORE INTO timeline_unity_legacy VALUES (?, ?)", (save_id, branch_id))
            conn.commit()

    def legacy_save_id_for_branch(self, branch_id):
        with closing(self._factory()) as conn:
            row = conn.execute("SELECT save_id FROM timeline_unity_legacy WHERE branch_id=?",
                               (branch_id,)).fetchone()
            return row[0] if row else None

    def legacy_branch(self, save_id):
        with closing(self._factory()) as conn:
            row = conn.execute("SELECT branch_id FROM timeline_unity_legacy WHERE save_id=?", (save_id,)).fetchone()
            return row[0] if row else None
