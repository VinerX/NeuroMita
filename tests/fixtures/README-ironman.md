# Ironman Unity protocol fixture

This starts the real Python loopback TCP server and timeline/storage handlers
against a fresh, isolated SQLite database. It substitutes one deterministic
Python-only restoration participant and marks readiness **for fixture testing
only**. It does not initialize the application, use any production profile,
make model requests, generate voice, or prove provider readiness.

```powershell
$root = Join-Path $env:TEMP ("neuromita-ironman-fixture-" + [Guid]::NewGuid().ToString("N"))
$token = [Guid]::NewGuid().ToString("N")
python -u tests/fixtures/ironman_tcp_fixture.py --root $root --token $token
```

The runner uses no stdin and stays active until a `stop` command, or process
termination. `fixture-ready.json` publishes `host`, the ephemeral `port`,
`pid`, and `token` after the listener is available. The first client frame
must be the normal game hello plus `"ironman_fixture_token":"<token>"`; the
authenticated hello acknowledgment echoes it. Keep the token and fixture directory
private to the local test. Reuse an existing fixture database only by providing
`--reuse` with that exact token after the previous instance has exited.

To control from Unity or a script, atomically rename a UTF-8 JSON request to
`control-request-<lowercase 32-digit hex GUID>.json` directly under the fixture
root. Wait for the matching `control-response-<GUID>.json`; existing response
files make a request idempotent and must not be overwritten.

- `{"command":"seed_marker","value":"sandbox sentinel"}`: changes Python's
  participant independently of Unity; useful before the Sandbox is archived.
- `{"command":"inspect"}`: returns active mode, branch/session IDs, marker,
  pending operation, `reset_receipts`, `unique_death_count` and dropped ACKs.
  Optionally include `operation_id` for its journal state.
- `{"command":"offline"}` closes current clients and rejects new handshakes
  without losing the loopback port. `online` allows handshakes again.
- `drop_next_ack` and `drop_next_actor_death_ack` with optional
  `operation_id` suppress the successful response **after** real storage
  settles it, then go offline. Re-enable `online` and retry the same ID.
- `disconnect` closes current clients without blocking their next hello;
  `stop` acknowledges the command and shuts down the process.

Run the fixture contract tests with:

```powershell
python -m unittest discover -s tests -p test_ironman_tcp_fixture.py
```
