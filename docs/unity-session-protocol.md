# Joint Unity sessions (protocol 1)

Unity owns immutable world files. Python owns timeline identities, events and full
Python snapshots. `action=timeline` uses the existing game socket and returns
`type=timeline_result`, `req_id`, `ok`, `protocol_version` and `body` (or a safe
error message). Every request includes `protocol_version=1` and `command`.

`catalog` returns retained branches, editable session/branch names, the active
branch, joint checkpoints and any pending operation. `rename` accepts `identity`
and `name`; names never become filesystem paths.

1. Unity suspends input, old outputs and world writes, captures and verifies an
   immutable file, and durably journals its operation before sending `prepare`.
2. `prepare` accepts `operation_id`, `expected_branch_id`, `kind` (`checkpoint`,
   `fork`, `resume`, `new_session`) and a `snapshot` descriptor. The descriptor
   has exactly `snapshot_id`, `sha256`, `version=1`, and `scene`. Optional fields
   are `target_branch_id`, `checkpoint_id`, `name`, `label`, `legacy_save_id`.
   Python captures its full source checkpoint and suspends state admission.
   Optional `runtime_events` maps known character identities to their buffered
   string events. These are published through the existing Unity ingress under
   exclusive state ownership before capture, with stable retry receipts.
   The response contains the source and target checkpoint/Unity descriptors.
3. Unity validates and applies the target world while remaining suspended.
4. `commit` with the operation identity applies Python state through the existing
   restoration journal. Fork/new-session identities derive deterministically from
   that operation. Resume restores the existing branch and never creates a fork.
5. Unity saves the acknowledged active binding locally, then sends `ack`.
   Python only reopens admission after that acknowledgment is durable. Unity then
   completes its journal and releases gameplay.

`status` reconciles an uncertain response. Repeated identical operations retain
their result; changed intent under an old identity conflicts. `abort` is allowed
before application and restores source state. After application, recovery must
finish the recorded target. A disconnect never silently means success or abort.
One pending operation owns the workspace. Startup retains the pending authority
and closes state admission until Unity reconciles it. There is deliberately no
timeout that automatically releases an uncertain two-process transition.

The optional legacy binding preserves physical save IDs and labels `default`'s
session as `РџРµСЃРѕС‡РЅРёС†Р°`; it does not move or delete history or Unity save files.
New sessions currently inherit the current mutable state with an independent
conversation timeline. A pristine-new-game policy requires a separate explicit
initial snapshot; it is not represented as a fake reset here.

`reconnect` reopens a retained local Unity snapshot after application restart.
It accepts the usual operation identity, `expected_branch_id` and `snapshot`.
With `kind=resume` it restores both processes to the matching joint checkpoint
without another branch. If later semantic events exist, this is rejected before
admission; `kind=fork` explicitly retains that future and restores a child instead.
Ordinary application restoration cannot bypass a pending joint operation.

Only checkpoints with a retained Unity descriptor are offered for joint restore.
Old Python-only checkpoints remain valid for their existing callers. No participant
manifest is silently changed. Resume rejects a snapshot preceding later semantic
events, preventing old mutable state from being mixed with a newer history.

Focused verification: `test_unity_sessions.py` (15 tests),
`test_session_restoration.py` (20 tests), `test_timeline_architecture.py` (2 tests).
These checks do not constitute Unity Play Mode or a live two-process test.
The complete `test_*timeline*.py` selection passes 79/79 in the project's existing
`.venv`; system Python lacks several dependencies required by that wider suite.

## Hardcore development foundation (optional protocol 1 capability)

A server that understands this extension adds hardcore_version: 1 to the
catalog, and returns game_mode (sandbox by default) and game_over on branch
rows. Older protocol 1 clients can still use their Sandbox operations.

- prepare with kind=hardcore_new requires an initial_world descriptor
  distinct from the ordinary source descriptor. The client owns its authored
  pristine world; this server builds its initial Python snapshot from the
  existing participants' declared defaults, including read-only seeded canon
  but not acquired history, memory, or temporary state. It never resets the
  source in place. The normal commit and acknowledgment are required. IDs
  derive from the operation identity and the ledger admits one open run.
- A Hardcore run cannot fork or initialize a derived story. Resume/reconnect
  may use only the newest joint checkpoint, and a finished run cannot resume.
  The same restrictions apply through the application restoration API.
- hardcore_end requires operation_id (durable terminal event identity),
  expected_branch_id, and session_id. It applies only to the exact active
  Hardcore run; retransmission returns the original receipt without changing a
  later run. It persists a terminal marker, invalidates the current state ticket,
  and closes gameplay admission, including after process restart. A mode
  transition is still allowed to leave the terminal run. It must reference
  the exact previous archive descriptor; it may not append a new checkpoint
  or events to the finished branch. The separate pristine world includes
  its new operation identity even if authored defaults are otherwise identical.
- This is not a trusted client anti-cheat protocol. It does not erase memory by
  CharacterType, and does not yet expose per-actor irreversible memory loss.

There is no menu exposure of this foundation yet. Tests use temporary databases.


### Exact-actor identity foundation (not model-turn admission)

The development backend can bind a private memory owner to an immutable
`(session, instance, template)` on the exact active Hardcore branch. Its
storage key derives from the run, instance, and memory epoch, never the
template name. A death reserves `(run, instance, death)`, then appends the
normal `CharacterContextReset` only for the old owner, and finally advances
the recorded epoch. A repeated delivery returns the same committed receipt.
A crash after either durable write is retried using that exact event, not a
second reset. A reserved actor cannot start another turn until this settles.
The game-only `hardcore_actor_bind` request checks the active branch and
returns `session_id`, `branch_id`, `actor_id`, `template_id`, and the numeric
`epoch`. The paired `hardcore_actor_death` command sends the same identity
with the saved `operation_id` as death ID, receiving its exact reset event and
adjacent old/new epochs. These paths advertise `hardcore_actor_identity_version: 1`
and `hardcore_actor_reset_version: 1`, not model-turn admission. A respawn only
consumes the receipt for its own pending death. Reconnect may preserve an
already journaled exact reset after the latest joint snapshot (or retry its
pending receipt); other later dialogue, world, or reset events still block
an unsafe restore. The unscoped task path stays closed in Hardcore;
Sandbox uses its existing path unchanged.

An exact owner can materialize its normal character class with shared read-only
prompt/template/voice data and separate history, memory, working state, stat
variables, and graph identity. Guarded resources reject the retired owner
before access. The production conversation pipeline is not connected to this
owner yet: do not advertise model capability or enable the Hardcore selector
until task ingestion, asynchronous TTS, RAG and delivery validate the same
lease end-to-end. The home revival gate verifies the storage reset receipt;
it does not authorize any type-only model request.


### Backend-agnostic Hardcore readiness, version 1

Use the existing game hello handshake and timeline request
`command=hardcore_readiness` with `protocol_version=1`. Its body has
`contract_version=1`, boolean `capabilities` (`joint_sessions`,
`actor_identity`, `actor_memory_reset`, `exact_dialogue`, `exact_rag`,
`exact_tts`), `active_session_id`, `active_branch_id`, `active_mode`,
`active_game_over`, `critical_pending` and `memory_state`. The latter
must be `ready` to play. The game transport's hello ID is not a timeline
session ID. Entering a prepared new run does not require that future ID;
running simulation requires both returned timeline IDs to match its committed
local run and no critical operation left in Unity or the backend.

Provider evidence uses `provider.state` (`unknown`, `ready`, `degraded`,
`unavailable`), an opaque `revision`, `evidence`, `age_ms`, `reason_code`
and `sustained`. Python currently watches real user-authored text turns
using the configured default/fallback preset chain. Other presets, utility
requests and background generations do not certify the default. It runs no
provider request for this command. A lone timeout/rate limit is ambiguous;
three distinct terminal failures across at least 30 seconds give sustained
failure, and fresh verified success clears it. A model list or an auth-cache
flag is not proof of working generation. On a replacement preset/connection
the client no longer accepts the old proof. The Rust backend can implement the
same fields; an unrecognized or partial backend is not eligible. Python does
not advertise exact dialogue/RAG/voice readiness in this development build.


### Staged exact-player dialogue (not a readiness capability)

For the isolated single-actor player speech route, the game sends the usual
"create_task" action with type "answer", sender "Player", canonical template in
"character", a unique request ID, and the player's line in "data.message".
The trusted scope at "context.hardcore_actor_memory" contains "session_id",
"branch_id", "actor_instance_id", "character_id" (template only), and integer
"epoch" from "hardcore_actor_bind" (starting at 0). "context.dialogue" names
"speaker_actor_id": "Player" and "responder_actor_id": the exact actor, with a
single matching participant ("actor_id", "character_id"). No runtime snapshot,
images, observers, typed/inline action plan, or legacy type retry is accepted for
this staged path. It does not write into canonical Sandbox character resources.

The server returns the original scope in "body.data.hardcore_actor_memory",
uses canonical "character" solely as presentation metadata, and exposes only
"response", "voiceover_path", and the normal response format version in a speech result. Task polling is scoped to the
original game connection; after the owner epoch changes, any arriving push is at
most a data-free cancellation, not the older speech, control plan, or audio.
Unity must also invalidate the response locally during death, before receiving
the backend reset acknowledgement. This is intentionally not general Hardcore
dialogue, and does not permit the launcher to report exact dialogue, full RAG,
or TTS as ready.

### Switching from SceneMenu

- For `prepare` with `kind: hardcore_new` or `resume`, an active saved
  mode may submit `source_kind: confirmed_menu_archive`,
  `expected_source_session_id`, `source_operation_id`, and the existing
  `snapshot` descriptor. The source operation must be acknowledged and
  identify the exact latest checkpoint for this run, branch and descriptor.
  A completed run continues using its separate terminal-archive policy.
- Preparation verifies under the restoration barrier that no later semantic
  events (apart from the existing verified exact actor reset overlay) or
  differing live Python participant state would be lost. It parks the source
  in the existing journal without creating another joint checkpoint, or
  reapplying the source on cancel. If validation fails, save from the current
  gameplay world rather than inventing a menu checkpoint.
- On the first `hardcore_new` from an unopened Unity Sandbox, the client can
  send `source_kind: unopened_sandbox` and a dedicated `snapshot` marker with
  `scene: SceneMenu`. The current Python Sandbox must have no joint archive
  or legacy binding. Python preserves its own existing state and events in
  a normal checkpoint; the marker is not a gameplay world or legacy import,
  and restoring it returns Unity to its unopened Sandbox menu.
- Neither menu source accepts a legacy save binding or buffered runtime events.
