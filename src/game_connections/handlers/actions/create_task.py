from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Dict, List, Optional

from core.events import Events
from core.services import services, use
from services.unity_timeline import UnityTimelineIngress, unity_event_visible_to
from services.unity_sessions import HardcoreActorMemory, UnitySessions
from domain.timeline import InvalidTimelineOperation, TimelineConflict
from core.state_barrier import StateUnavailable
from services.contracts import CharacterRegistry, GameLinkService, PlayerMessageSource, SettingsService, TaskService
from domain.dialogue_identity import DialogueActorKind
from domain.conversation_message_ids import ConversationMessageIds
from services.dialogue_identity_resolver import DialogueIdentityResolver
from core.request_policy import resolve_policy
from managers.task_manager import TaskStatus
from managers.unity_retry_store import UnityRetryStore
from game_connections.handlers.registry import RequestContext
from game_connections.shared_image_transfer import collect_context_images

logger = logging.getLogger(__name__)


def should_update_unity_dialogue_target(event_type: str, speaker) -> bool:
    return (
        str(event_type or "").strip().lower() == "answer"
        and getattr(speaker, "kind", None) is DialogueActorKind.PLAYER
    )


def _collect_context_images(context: dict) -> List:
    """Backward-compatible shim kept for existing call sites."""
    return list(collect_context_images(context))


def _has_context_images(context: dict) -> bool:
    return bool((context.get("image_base64_list") or []) or (context.get("image_paths") or []))


def _should_label_as_mita_camera(event_type: str, context: dict) -> bool:
    """
    Unity6 continuous FrameRecorder currently attaches frames without an explicit
    `mita_camera` flag in the payload. For ordinary answer/react turns, attached
    images therefore come from Mita's POV unless a dedicated image event is used.
    """
    if not _has_context_images(context):
        return False
    if str(context.get("image_source") or "").strip().lower() == "tv_observer":
        return False
    if str(context.get("image_source") or "").strip().lower() == "mita_camera":
        return True
    if context.get("mita_camera", False):
        return True
    if event_type in ("camera_snapshot_result", "easel_drawing", "tv_reaction"):
        return False
    return event_type in ("answer", "react")


def _normalise_reaction_events(data: Dict[str, Any]) -> List[Dict[str, Any]]:
    raw_events = data.get("reaction_events")
    if not isinstance(raw_events, (list, tuple)):
        return []

    events: List[Dict[str, Any]] = []
    for raw in raw_events[:24]:
        if not isinstance(raw, dict):
            continue

        reason = str(raw.get("reason_content") or raw.get("reason") or "").strip()
        if not reason:
            continue

        reason_type = str(raw.get("reason_type") or "Generic").strip() or "Generic"
        try:
            duration = max(0.0, float(raw.get("duration") or 0.0))
        except (TypeError, ValueError):
            duration = 0.0
        try:
            count = max(1, min(1000, int(raw.get("count") or 1)))
        except (TypeError, ValueError):
            count = 1

        events.append({
            "reason_type": reason_type,
            "reason_content": reason,
            "duration": duration,
            "count": count,
        })

    return events


def _visible_runtime_events(raw: Any, character_id: str) -> Any:
    if isinstance(raw, (list, tuple)):
        return [event for event in raw if unity_event_visible_to(event, character_id)]
    return raw if unity_event_visible_to(raw, character_id) else []


def build_game_state_payload(
    context: Dict[str, Any],
    character_id: str,
    dialogue: Any = None,
) -> Dict[str, Any]:
    """Project the Unity snapshot onto the fields the prompt knows about.

    The snapshot is a union of everything Unity sends; this projection is what
    stops stray keys from reaching the prompt. Every field Unity starts sending
    for the prompt must be listed here or it silently disappears.
    """
    dialogue_world_id = (
        str(dialogue.get("world_id") or "").strip()
        if isinstance(dialogue, dict)
        else ""
    )
    # New Unity clients send explicit worldPlayer/worldMita fields. The
    # world_id fallbacks keep Python compatible while Unity is migrated.
    world_player = str(
        context.get("worldPlayer")
        or context.get("world_id")
        or dialogue_world_id
        or ""
    ).strip()
    world_mita = str(
        context.get("worldMita")
        or context.get("world_id")
        or dialogue_world_id
        or world_player
        or ""
    ).strip()

    try:
        contract_version = int(context.get("prompt_contract_version") or 0)
    except (TypeError, ValueError):
        contract_version = 0

    return {
        "distance": float(str(context.get("distance", "0")).replace(",", ".")),
        "roomPlayer": int(context.get("roomPlayer", 0)),
        "roomMita": int(context.get("roomMita", 0)),
        "nearObjects": context.get("hierarchy", ""),
        "world_state": context.get("world_state", ""),
        "worldPlayer": world_player,
        "worldMita": world_mita,
        "runtime_rules": context.get("runtime_rules", ""),
        "runtime_static_catalog": context.get("runtime_static_catalog", ""),
        "runtime_capabilities": context.get("runtime_capabilities", ""),
        "intent_rules": context.get("intent_rules", ""),
        "cognitive_effects": context.get("cognitive_effects", []),
        "cognitive_effect_changes": context.get("cognitive_effect_changes", []),
        "cognitive_effect_aftermath": context.get("cognitive_effect_aftermath", []),
        "runtime_events": _visible_runtime_events(context.get("runtime_events", []), character_id),
        "tv_observation": context.get("tv_observation", {}),
        "novel": context.get("novel", {}) if character_id == "TwoD" else {},
        # The game owns the skill catalog: it ships the entries together with
        # the snapshot, so the prompt can render the catalog without keeping
        # its own copy of the authored text.
        "skills_catalog": context.get("skills_catalog", []),
        "skills_catalog_revision": context.get("skills_catalog_revision", ""),
        "skills_scope": context.get("skills_scope", ""),
        # A runtime that defers mechanic instructions into skills says so here;
        # without the marker the payload is the old, self-contained contract.
        "prompt_contract_version": contract_version,
        "scene_mechanics": context.get("scene_mechanics", []),
    }


def _build_react_prompt(
    data: Dict[str, Any], *, character_id: str = "",
) -> tuple[List[str], str, float, List[Dict[str, Any]]]:
    raw = data.get("reaction_events")
    if isinstance(raw, (list, tuple)) and raw:
        visible = _visible_runtime_events(raw, character_id)
        reaction_events = _normalise_reaction_events({**data, "reaction_events": visible})
        if not reaction_events and len(visible) != len(raw):
            return [], "", 0.0, []
    else:
        reaction_events = _normalise_reaction_events(data)
    if reaction_events:
        is_batch = len(reaction_events) > 1
        lines = (
            [
                "Several game events occurred while your previous reply was being generated.",
                "React to their combined meaning as one current moment. Do not mechanically list or retell every event.",
                "Prioritize the most recent and most significant event.",
                "Events, oldest to newest:",
            ]
            if is_batch
            else ["React naturally to this game event:"]
        )
        for index, item in enumerate(reaction_events, start=1):
            count_suffix = f"; occurrences: {item['count']}" if item["count"] > 1 else ""
            # Do not expose duration until Unity defines it consistently: the
            # current payload may disagree with the event's own description.
            duration_suffix = ""
            prefix = f"{index}. " if is_batch else ""
            lines.append(
                f"{prefix}[{item['reason_type']}] {item['reason_content']}"
                f"{count_suffix}{duration_suffix}"
            )

        latest = reaction_events[-1]
        reason_text = latest["reason_content"]
        duration = max(item["duration"] for item in reaction_events)
        return lines, reason_text, duration, reaction_events

    if not unity_event_visible_to(data, character_id):
        return [], "", 0.0, []
    reason_type = str(data.get("reason_type") or "").strip()
    reason_content = str(data.get("reason_content") or "").strip()
    reason_text = reason_content or str(data.get("reason") or "").strip() or "player_react"
    try:
        duration = max(0.0, float(data.get("duration") or 0.0))
    except (TypeError, ValueError):
        duration = 0.0

    lines = ["React naturally to this game event:"]
    if reason_type:
        lines.append(f"Reason type: {reason_type}")
    lines.append(f"Reason: {reason_text}")
    # Do not expose duration until Unity defines it consistently: the current
    # payload may disagree with the event's own description.
    return lines, reason_text, duration, []


_TRANSIENT_GAME_STATE_KEYS = (
    "runtime_events",
    "tv_observation",
    "cognitive_effects",
    "cognitive_effect_changes",
    "cognitive_effect_aftermath",
)


def _build_persistent_game_state(
    game_state_payload: Dict[str, Any],
    character_id: str,
) -> Dict[str, Any]:
    persistent_game_state = dict(game_state_payload)
    for key in _TRANSIENT_GAME_STATE_KEYS:
        persistent_game_state.pop(key, None)
    persistent_game_state["character_id"] = str(character_id or "")
    return persistent_game_state


async def _dispatch_task(
    *,
    server,
    event_bus,
    ctx: RequestContext,
    task_type: str,
    model_event_type: str,
    policy_dict: dict,
    user_input: str,
    system_input: str,
    images: List,
    character_id: str,
    character_stats: dict,
    sender: str,
    participants: list,
    req_id,
    origin_message_id,
    event_type: str,
    dialogue: Optional[dict] = None,
    game_state: Optional[dict] = None,
    image_source: str = "",
    player_message_source: str = "",
    gm_instruction_override: str | None = None,
    extra_task_data: Optional[dict] = None,
    abort_reason: str = "Failed to create task",
    interim_tool_speech: bool = False,
    hardcore_scope: HardcoreActorMemory | None = None,
    hardcore: UnitySessions | None = None,
) -> Any:
    """
    Emit CREATE_TASK then SEND_MESSAGE — the shared boilerplate for most event types.
    Returns the created task, or None if creation failed (abort update already sent).
    """
    from core.tv_observation import format_tv_observation
    tv_context = format_tv_observation((game_state or {}).get("tv_observation"))
    if tv_context:
        system_input = "\n".join(part for part in (system_input, tv_context) if part)

    task_data: dict = {
        "character": character_id,
        "character_stats": character_stats,
        "user_input": user_input,
        "system_input": system_input,
        "client_id": ctx.client_id,
        "client_role": ctx.client_role,
        "event_type": event_type,
        "interim_tool_speech": bool(interim_tool_speech),
        "req_id": req_id,
        "sender": sender,
        "participants": participants,
        "origin_message_id": origin_message_id,
        "policy": policy_dict,
        "dialogue": dict(dialogue or {}),
    }
    if character_id.startswith("Cartridge_") or character_id in ("Cart_portal", "Cart_divan"):
        task_data["policy"].update(allow_voiceover=False, allow_streaming=False)
    if player_message_source:
        task_data["player_message_source"] = str(player_message_source)
    if extra_task_data:
        task_data.update(extra_task_data)
    if gm_instruction_override is not None:
        task_data["gm_instruction_override"] = gm_instruction_override

    if hardcore_scope is not None:
        task_data["hardcore_actor_memory"] = hardcore_scope.to_wire()

    unity_retry_message_id = ""
    if (
        hardcore_scope is None
        and str(model_event_type or "").strip().lower() == "chat"
        and str(player_message_source or "").strip().lower() == PlayerMessageSource.GAME.value
        and str(user_input or "").strip()
        and req_id
    ):
        unity_retry_message_id = ConversationMessageIds.incoming(req_id)
        task_data["unity_retry_message_id"] = unity_retry_message_id

    if hardcore_scope is None:
        task = use(TaskService).create_task(task_type, task_data)
    else:
        # Keep a scope pin only for task admission, never across I/O or generation.
        def admit():
            with hardcore.actor_memory_access(hardcore_scope):
                return use(TaskService).create_task(task_type, task_data)

        task = await asyncio.to_thread(admit)

    if task:
        server.client_tasks[ctx.client_id].add(task.uid)
        chat_event = {
            "user_input": user_input,
            "system_input": system_input,
            "image_data": images,
            "image_source": image_source,
            "task_uid": task.uid,
            "event_type": model_event_type,
            "character_id": character_id,
            "sender": sender,
            "participants": participants,
            "req_id": req_id,
            "origin_message_id": origin_message_id,
            "policy": policy_dict,
            "game_state": dict(game_state or {}),
            "dialogue": dict(dialogue or {}),
        }
        if hardcore_scope is not None:
            chat_event["hardcore_actor_memory"] = hardcore_scope.to_wire()
        if player_message_source:
            chat_event["player_message_source"] = str(player_message_source)
        if gm_instruction_override is not None:
            chat_event["gm_instruction_override"] = gm_instruction_override
        if unity_retry_message_id:
            retry_record = {
                "message_id": unity_retry_message_id,
                "character_id": str(character_id or ""),
                "created_at": time.time(),
                "text": str(user_input or ""),
                "task_type": str(task_type or "chat"),
                "task_data": {**task_data, "client_id": ""},
                "active_task_uid": str(task.uid),
                "request": {
                    "user_input": user_input,
                    "system_input": system_input,
                    "image_data": list(images or []),
                    "images_shown": False,
                    "image_source": image_source,
                    "event_type": model_event_type,
                    "character_id": character_id,
                    "sender": sender,
                    "participants": list(participants or []),
                    "req_id": req_id,
                    "origin_message_id": origin_message_id,
                    "policy": dict(policy_dict or {}),
                    "game_state": dict(game_state or {}),
                    "dialogue": dict(dialogue or {}),
                    "player_message_source": str(player_message_source or ""),
                    "gm_instruction_override": gm_instruction_override,
                    "unity_retry_message_id": unity_retry_message_id,
                },
            }
            retry_record["task_data"].pop("unity_retry_message_id", None)
            try:
                retry_store_ok = await asyncio.to_thread(
                    UnityRetryStore.add, character_id, retry_record
                )
            except Exception:
                logger.exception("Failed to persist Unity retry request %s", unity_retry_message_id)
                retry_store_ok = False
            if not retry_store_ok:
                logger.warning(
                    "Unity request %s will run without a persistent retry record",
                    unity_retry_message_id,
                )
        sent = await server.send_task_update(ctx.client_id, task)
        if hardcore_scope is None or sent:
            event_bus.emit(Events.Chat.SEND_MESSAGE, chat_event)
    else:
        await server._send_aborted_update(
            ctx.client_id, event_type, character_id,
            reason=abort_reason, req_id=req_id,
        )
    return task


class CreateTaskAction:
    async def _handle_exact(self, request, ctx, hardcore, data, context):
        event_type = request.get("type")
        template_id = request.get("character")
        req_id = request.get("req_id")

        try:
            if (ctx.client_role != "game" or not ctx.server.owns_player_input(ctx.client_id)
                    or event_type not in {"answer", "react"} or request.get("sender") != "Player"
                    or request.get("participants") not in (None, [])
                    or type(data) is not dict or type(context) is not dict
                    or type(req_id) is not str or not req_id or len(req_id) > 128
                    or request.get("origin_message_id") or request.get("interim_tool_speech")):
                raise InvalidTimelineOperation("Hardcore requires an exact game-owned turn")
            scope = HardcoreActorMemory.from_wire(context.get("hardcore_actor_memory"))
            dialogue = context.get("dialogue")
            participants = dialogue.get("participants") if isinstance(dialogue, dict) else None
            if (not isinstance(dialogue, dict) or dialogue.get("speaker_actor_id") != "Player"
                    or dialogue.get("responder_actor_id") != scope.actor_id or template_id != scope.template_id
                    or scope.actor_id == "Player" or type(participants) is not list or len(participants) != 1
                    or not isinstance(participants[0], dict) or participants[0].get("actor_id") != scope.actor_id
                    or participants[0].get("character_id") != scope.template_id
                    or _has_context_images(context)):
                raise InvalidTimelineOperation("Hardcore dialogue does not match the exact recipient")
            message = data.get("message", "") if event_type == "answer" else ""
            if event_type == "answer" and (type(message) is not str or not message.strip()):
                raise InvalidTimelineOperation("Hardcore player message is empty")
            if ctx.server._should_block_event(event_type):
                await ctx.server._send_aborted_update(ctx.client_id, event_type, template_id, req_id=req_id)
                return
            gameplay_context = context.get("exact_gameplay_context")
            gameplay = (isinstance(gameplay_context, str) and
                        0 < len(gameplay_context.strip()) <= 131_072)
            model_event_type = "react" if event_type == "react" else "chat"
            policy = resolve_policy(model_event_type=model_event_type, react_level=data.get("react_level"))
            reaction_context = ""
            if event_type == "react":
                if not gameplay:
                    raise InvalidTimelineOperation("Hardcore reaction requires exact gameplay context")
                settings = use(SettingsService)
                level_key = "REACT_L2_ENABLED" if policy.react_level == 2 else "REACT_L1_ENABLED"
                if not bool(settings.get("REACT_ENABLED", True)) or not bool(settings.get(level_key, policy.react_level == 2)):
                    await ctx.server._send_aborted_update(ctx.client_id, event_type, template_id,
                        reason="React disabled by settings", req_id=req_id)
                    return
                lines, _, _, _ = _build_react_prompt(data, character_id=scope.template_id)
                if not lines:
                    raise InvalidTimelineOperation("No visible reaction events")
                reaction_context = "\n".join(lines)
            policy = policy.to_dict()
            policy.update(allow_streaming=False, echo_to_ui=False)
            if hardcore.direct_text_preview and not gameplay:
                policy["allow_voiceover"] = False
            await _dispatch_task(
                server=ctx.server, event_bus=ctx.event_bus, ctx=ctx, task_type=model_event_type,
                model_event_type=model_event_type, policy_dict=policy, user_input=message,
                system_input="\n".join(part for part in (gameplay_context if gameplay else "", reaction_context) if part),
                images=[], character_id=scope.owner_id,
                character_stats={}, sender="Player", participants=[], req_id=req_id,
                origin_message_id=None, event_type=event_type,
                player_message_source=PlayerMessageSource.GAME.value if event_type == "answer" else "",
                game_state={"hardcore_gameplay": True} if gameplay else None,
                extra_task_data={"hardcore_gameplay": True} if gameplay else None,
                hardcore_scope=scope, hardcore=hardcore, abort_reason="Could not start exact Hardcore dialogue",
            )
        except (InvalidTimelineOperation, TimelineConflict, StateUnavailable) as error:
            await ctx.server._send_aborted_update(ctx.client_id, str(event_type or "answer"),
                str(template_id or ""), reason=str(error), req_id=req_id if isinstance(req_id, str) else None)

    async def handle(self, request: Dict[str, Any], ctx: RequestContext) -> None:
        server = ctx.server
        event_bus = ctx.event_bus

        event_type = request.get("type", "answer")
        character_id = request.get("character", "Mita")
        data = request.get("data", {}) or {}
        context = request.get("context", {}) or {}
        req_id = request.get("req_id", None)
        hardcore = services().get_optional(UnitySessions)
        has_exact_stamp = isinstance(context, dict) and "hardcore_actor_memory" in context
        if has_exact_stamp or (hardcore is not None and hardcore.active_requires_exact_actor_memory()):
            if not has_exact_stamp:
                await server._send_aborted_update(ctx.client_id, event_type, character_id,
                    reason="Missing exact Hardcore actor identity", req_id=req_id)
            elif hardcore is None:
                await server._send_aborted_update(ctx.client_id, event_type, character_id,
                    reason="Exact Hardcore dialogue requires the timeline service", req_id=req_id)
            else:
                await self._handle_exact(request, ctx, hardcore, data, context)
            return
        desktop_turn = ctx.client_role == "desktop"
        if desktop_turn and (event_type != "answer" or character_id != "Kind"):
            await server._send_aborted_update(ctx.client_id, event_type, character_id,
                reason="Desktop supports only Kind dialogue", req_id=req_id)
            return
        dialogue_payload = context.get("dialogue") if isinstance(context.get("dialogue"), dict) else {}

        if character_id == "TwoD":
            from domain.novel import validate_novel
            try:
                context["novel"] = validate_novel(context.get("novel"))
            except ValueError as error:
                await server._send_aborted_update(ctx.client_id, event_type, character_id,
                    reason=str(error), req_id=req_id)
                return

        is_cartridge = character_id in ("Cart_portal", "Cart_divan") or str(character_id).startswith("Cartridge_")
        if is_cartridge:
            from domain.cartridge_catalog import validate_session
            try:
                definitions = validate_session(context.get("cartridge"), character_id)
                registry = use(CharacterRegistry)
                registry.register_cartridges(definitions)
            except (ValueError, NotImplementedError) as error:
                await server._send_aborted_update(ctx.client_id, event_type, character_id,
                    reason=str(error), req_id=req_id)
                return

        identity_resolver = DialogueIdentityResolver(use(CharacterRegistry).get)
        resolved_speaker = identity_resolver.resolve(
            request.get("sender") or data.get("sender") or "Player",
            dialogue_payload,
        )
        sender = resolved_speaker.sender_id
        origin_message_id = request.get("origin_message_id") or data.get("origin_message_id")

        participants = request.get("participants")
        if participants is None:
            participants = data.get("participants")

        if participants is None or participants == []:
            last_map = getattr(server, "last_participants", None)
            if isinstance(last_map, dict):
                participants = last_map.get(ctx.client_id, [])
            else:
                participants = []
        else:
            if isinstance(participants, str):
                participants = [p.strip() for p in participants.split(",") if p.strip()]
            elif not isinstance(participants, list):
                participants = []
            participants = [str(x) for x in participants if str(x).strip()]

            last_map = getattr(server, "last_participants", None)
            if isinstance(last_map, dict):
                last_map[ctx.client_id] = participants

        def _get_character_stats(cid: str) -> Dict[str, float]:
            cid = str(cid or "").strip()
            if not cid:
                return {"attitude": 60.0, "boredom": 10.0, "stress": 5.0}
            try:
                ch = use(CharacterRegistry).get(cid)
                if ch is not None and hasattr(ch, "get_stats_dict"):
                    v = ch.get_stats_dict()
                    if isinstance(v, dict):
                        return {
                            "attitude": float(v.get("attitude", 60.0)),
                            "boredom": float(v.get("boredom", 10.0)),
                            "stress": float(v.get("stress", 5.0)),
                        }
            except Exception:
                pass
            return {"attitude": 60.0, "boredom": 10.0, "stress": 5.0}

        character_stats = _get_character_stats(character_id)

        game_state_payload = build_game_state_payload(context, character_id, dialogue_payload)
        if not desktop_turn:
            # Runtime events are consumable by this exact turn and must never leak
            # into the persistent fallback state used by non-Unity requests.
            persistent_game_state = _build_persistent_game_state(game_state_payload, character_id)
            if not is_cartridge and character_id != "TwoD" and should_update_unity_dialogue_target(event_type, resolved_speaker):
                target_changed = use(GameLinkService).set_unity_target_character_id(character_id)
                if target_changed:
                    event_bus.emit(
                        Events.Server.GAME_DIALOGUE_TARGET_CHANGED,
                        {"character_id": str(character_id or "")},
                    )
            event_bus.emit(Events.Server.SET_GAME_DATA, persistent_game_state)

            timeline_ingress = services().get_optional(UnityTimelineIngress)
            if timeline_ingress is not None:
                ingest = await asyncio.to_thread(
                    timeline_ingress.ingest, request, str(character_id), list(participants or []),
                )
                if ingest.trigger_id:
                    game_state_payload["_timeline_event_id"] = ingest.trigger_id
                if ingest.event_ids:
                    game_state_payload["_timeline_event_ids"] = list(ingest.event_ids)

        if server._should_block_event(event_type):
            await server._send_aborted_update(ctx.client_id, event_type, character_id, req_id=req_id)
            return

        # Shared kwargs forwarded to every _dispatch_task call
        _shared = dict(
            server=server,
            event_bus=event_bus,
            ctx=ctx,
            character_id=character_id,
            character_stats=character_stats,
            sender=sender,
            participants=participants,
            req_id=req_id,
            origin_message_id=origin_message_id,
            event_type=event_type,
            interim_tool_speech=request.get("interim_tool_speech") is True,
            dialogue=dialogue_payload,
            game_state=game_state_payload,
        )

        # Unity owns continuation admission and the shared dialogue budget.
        # Python processes the already-authorized turn like any other request.
        if event_type == "continue":
            instruction = str(
                data.get("message")
                or data.get("instruction")
                or "Continue your current thought naturally."
            ).strip()
            await _dispatch_task(
                **_shared,
                task_type="chat",
                model_event_type="chat",
                policy_dict=resolve_policy(model_event_type="chat").to_dict(),
                user_input=instruction,
                system_input="",
                images=[],
                image_source="",
                abort_reason="Failed to create continue task",
            )
            return

        # ── answer ────────────────────────────────────────────────────────────
        if event_type == "answer":
            model_event_type = "chat"
            policy = resolve_policy(model_event_type=model_event_type)
            user_input = data.get("message", "")

            # The player needs to see their own line in the desktop Sandbox.
            # Inter-Mita auto-turns already have a visible preceding reply and
            # a visible generated answer; echoing their internal relay prompt
            # produces a redundant English service bubble such as
            # "kind_mita: Kind Mita asks Cappie …".
            if user_input and resolved_speaker.kind is DialogueActorKind.PLAYER:
                event_bus.emit(Events.Server.ECHO_CHAT_MESSAGE_REQUESTED, {
                    "client_id": ctx.client_id,
                    "sender": sender,
                    "sender_kind": resolved_speaker.kind,
                    "text": str(user_input),
                    "message_id": req_id,
                    "presentation_message_id": ConversationMessageIds.incoming(req_id),
                    "origin_message_id": origin_message_id,
                    "character_id": character_id,
                    "participants": list(participants or []),
                })

            system_input = ""

            # Label continuous in-game camera frames when Unity flags them
            effective_image_source = str(context.get("image_source") or "")
            if _should_label_as_mita_camera(event_type, context):
                camera_label = "[Your eyes (in-game camera)] The attached image shows what you currently see through your own eyes in-game. It is not a player photo, selfie, or drawing."
                system_input = camera_label
                effective_image_source = "mita_camera"

            await _dispatch_task(
                **_shared,
                task_type="chat",
                model_event_type=model_event_type,
                policy_dict=policy.to_dict(),
                user_input=str(user_input or ""),
                system_input=system_input,
                images=collect_context_images(context, client_id=ctx.client_id),
                image_source=effective_image_source,
                player_message_source=(
                    (PlayerMessageSource.APPLICATION if desktop_turn else PlayerMessageSource.GAME).value
                    if user_input and resolved_speaker.kind is DialogueActorKind.PLAYER
                    else ""
                ),
                abort_reason="Failed to create task",
            )
            return

        # ── idle_timeout ──────────────────────────────────────────────────────
        # Kept separate: uses task type "idle", different SEND_MESSAGE system_input,
        # and must track server.last_idle_tasks.
        if event_type == "idle_timeout":
            model_event_type = "idle_timeout"
            policy = resolve_policy(model_event_type=model_event_type)
            policy_dict = policy.to_dict()

            last_idle_uid = server.last_idle_tasks.get(character_id)
            if last_idle_uid:
                last_task = use(TaskService).get_task(last_idle_uid)
                if last_task and last_task.status == TaskStatus.PENDING:
                    await server.send_task_update(ctx.client_id, last_task)
                    return

            # Порог простоя задаёт мод; здесь конкретное число не называем,
            # чтобы фолбэк не разошёлся с реальным таймером Unity.
            idle_prompt = data.get("message")
            if not isinstance(idle_prompt, str) or not idle_prompt.strip():
                idle_prompt = "The player has been silent for a while. React naturally to this silence."

            task = use(TaskService).create_task("idle", {
                "character": character_id,
                "character_stats": character_stats,
                "message": idle_prompt,
                "system_input": "",
                "client_id": ctx.client_id,
                "event_type": event_type,
                "req_id": req_id,
                "sender": sender,
                "participants": participants,
                "origin_message_id": origin_message_id,
                "policy": policy_dict,
            })
            if task:
                server.client_tasks[ctx.client_id].add(task.uid)
                server.last_idle_tasks[character_id] = task.uid
                await server.send_task_update(ctx.client_id, task)
                event_bus.emit(Events.Chat.SEND_MESSAGE, {
                    "user_input": "",
                    "system_input": idle_prompt,
                    "image_data": [],
                    "task_uid": task.uid,
                    "event_type": model_event_type,
                    "character_id": character_id,
                    "sender": sender,
                    "participants": participants,
                    "req_id": req_id,
                    "origin_message_id": origin_message_id,
                    "policy": policy_dict,
                    "game_state": dict(game_state_payload),
                })
            else:
                await server._send_aborted_update(ctx.client_id, event_type, character_id, reason="Failed to create idle task", req_id=req_id)
            return
        # ── game_master_observe ───────────────────────────────────────────────
        if event_type in {"game_master_observe", "game_master_command"}:
            command = str(
                data.get("command")
                or data.get("instruction")
                or data.get("message")
                or ""
            ).strip()
            if event_type == "game_master_command" and not command:
                await server._send_aborted_update(
                    ctx.client_id,
                    event_type,
                    "GameMaster",
                    reason="GameMaster command is empty",
                    req_id=req_id,
                )
                return
            policy = resolve_policy(model_event_type=event_type)
            gm_shared = dict(_shared)
            gm_shared.update(
                character_id="GameMaster",
                character_stats=_get_character_stats("GameMaster"),
                sender="GameMaster",
            )
            await _dispatch_task(
                **gm_shared,
                task_type="chat",
                model_event_type=event_type,
                policy_dict=policy.to_dict(),
                user_input="",
                system_input=(
                    command
                    or "Review the active conversation and emit only the structured "
                    "GameMaster intents needed to correct or guide it."
                ),
                images=[],
                image_source="",
                gm_instruction_override=(
                    command if event_type == "game_master_command" else None
                ),
                abort_reason=(
                    "Failed to create GameMaster command"
                    if event_type == "game_master_command"
                    else "Failed to create GameMaster observation"
                ),
            )
            return

        # ── system_info_flush ─────────────────────────────────────────────────
        if event_type == "system_info_flush":
            policy = resolve_policy(model_event_type="chat")
            runtime_events = context.get("runtime_events", [])
            if not isinstance(runtime_events, (list, tuple)):
                runtime_events = [runtime_events] if runtime_events else []
            flush_instruction = str(data.get("message") or "").strip()
            if not flush_instruction and not any(str(item).strip() for item in runtime_events):
                await server._send_aborted_update(ctx.client_id, event_type, character_id, reason="No runtime events or instruction to flush", req_id=req_id)
                return
            await _dispatch_task(
                **_shared,
                task_type="chat",
                model_event_type="chat",
                policy_dict=policy.to_dict(),
                user_input="",
                system_input=flush_instruction or "React to the accumulated Unity runtime events.",
                images=[],
                image_source="",
                abort_reason="Failed to flush runtime events",
            )
            return

        # ── react ─────────────────────────────────────────────────────────────
        if event_type == "react":
            model_event_type = "react"

            if not bool(use(SettingsService).get("REACT_ENABLED", True)):
                await server._send_aborted_update(ctx.client_id, event_type, character_id, reason="React disabled by settings", req_id=req_id)
                return

            incoming_level = data.get("react_level", None)
            policy = resolve_policy(model_event_type=model_event_type, react_level=incoming_level)
            level_key = "REACT_L2_ENABLED" if policy.react_level == 2 else "REACT_L1_ENABLED"
            level_default = policy.react_level == 2
            if not bool(use(SettingsService).get(level_key, level_default)):
                await server._send_aborted_update(ctx.client_id, event_type, character_id, reason=f"React level {policy.react_level or 1} disabled by settings", req_id=req_id)
                return

            react_lines, reason_text, duration, reaction_events = _build_react_prompt(
                data, character_id=str(character_id),
            )
            if not react_lines:
                await server._send_aborted_update(
                    ctx.client_id, event_type, character_id,
                    reason="No visible reaction events", req_id=req_id,
                )
                return

            # Label continuous in-game camera frames when Unity flags them
            effective_image_source = str(context.get("image_source") or "")
            if _should_label_as_mita_camera(event_type, context):
                react_lines.insert(0, "[Your eyes (in-game camera)] The attached image shows what you currently see through your own eyes in-game. It is not a player photo, selfie, or drawing.")
                effective_image_source = "mita_camera"

            await _dispatch_task(
                **_shared,
                task_type="react",
                model_event_type=model_event_type,
                policy_dict=policy.to_dict(),
                user_input="",
                system_input="\n".join(react_lines),
                images=collect_context_images(context, client_id=ctx.client_id),
                image_source=effective_image_source,
                extra_task_data={
                    "reason": reason_text,
                    "duration": duration,
                    "reaction_events": reaction_events,
                },
                abort_reason="Failed to create react task",
            )
            return

        # ── camera_snapshot_result ────────────────────────────────────────────
        if event_type == "camera_snapshot_result":
            policy = resolve_policy(model_event_type="chat")
            snapshot_msg = str(data.get("message", "Camera snapshot taken"))
            system_input = f"[Your eyes (in-game camera)] {snapshot_msg}"
            await _dispatch_task(
                **_shared,
                task_type="chat",
                model_event_type="chat",
                policy_dict=policy.to_dict(),
                user_input="",
                system_input=system_input,
                images=collect_context_images(context, client_id=ctx.client_id),
                image_source="mita_camera",
                abort_reason="Failed to create snapshot task",
            )
            return

        # ── tv_reaction ───────────────────────────────────────────────────────
        if event_type == "tv_reaction":
            policy = resolve_policy(model_event_type="react")
            raw_msg = str(data.get("message", "")).strip()
            tv_content = raw_msg or "The player is watching TV. React to what is shown."
            system_input = f"[TV] {tv_content}"
            await _dispatch_task(
                **_shared,
                task_type="react",
                model_event_type="react",
                policy_dict=policy.to_dict(),
                user_input="",
                system_input=system_input,
                images=collect_context_images(context, client_id=ctx.client_id),
                image_source=str(context.get("image_source") or ""),
                abort_reason="Failed to create TV reaction task",
            )
            return

        # ── easel_drawing ─────────────────────────────────────────────────────
        if event_type == "easel_drawing":
            policy = resolve_policy(model_event_type="chat")
            raw_msg = str(data.get("message", "")).strip()
            easel_label = "[Easel drawing] The attached image is the player's drawing shown on the in-game easel/canvas."
            system_input = raw_msg or easel_label
            if system_input != easel_label:
                system_input = f"{easel_label}\n{system_input}"
            await _dispatch_task(
                **_shared,
                task_type="chat",
                model_event_type="chat",
                policy_dict=policy.to_dict(),
                user_input="",
                system_input=system_input,
                images=collect_context_images(context, client_id=ctx.client_id),
                image_source="easel",
                abort_reason="Failed to create easel drawing task",
            )
            return

        await server._send_aborted_update(ctx.client_id, event_type, character_id, reason=f"Unknown event type: {event_type}", req_id=req_id)
