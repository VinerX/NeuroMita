from __future__ import annotations

from typing import Any, Dict

from contextlib import contextmanager

from core.services import services, use
from core.state_barrier import StateUnavailable
from game_connections.hardcore_dialogue_wire import hardcore_task_body
from services.hardcore_task_lease import actor_memory_access, require_task_actor_memory
from services.unity_sessions import UnitySessions
from services.contracts import SettingsService, TaskService, TelegramService
from managers.task_manager import TaskStatus
from game_connections.handlers.registry import RequestContext


class GetTaskStatusAction:
    async def handle(self, request: Dict[str, Any], ctx: RequestContext) -> None:
        task_uid = request.get("task_uid")
        if not task_uid:
            await ctx.server.send_error(ctx.writer, "Missing task_uid")
            return

        task = use(TaskService).get_task(task_uid)
        if not task:
            await ctx.server.send_error(ctx.writer, f"Task {task_uid} not found")
            return

        try:
            scope = require_task_actor_memory(task, client_id=getattr(ctx, "client_id", ""), wait=False)
            if scope is not None:
                @contextmanager
                def guard():
                    with actor_memory_access(scope, wait=False):
                        if ctx.client_role != "game" or not ctx.server.owns_player_input(ctx.client_id):
                            raise StateUnavailable("Hardcore task game connection expired")
                        yield

                with guard():
                    response = hardcore_task_body(task, scope)
                if not await ctx.server.send_json(ctx.writer, response, guard=guard):
                    await ctx.server.send_error(ctx.writer, "Task is unavailable")
                return

            sessions = services().get_optional(UnitySessions)
            if sessions is not None and sessions.active_requires_exact_actor_memory():
                raise StateUnavailable("Task is not an exact Hardcore turn")
        except StateUnavailable:
            await ctx.server.send_error(ctx.writer, "Task is unavailable")
            return

        response = task.to_dict()

        if response.get("status", task.status.value) == TaskStatus.SUCCESS.value and response.get("result", task.result):
            result = response.get("result", task.result)
            audio_path = result.get("voiceover_path", "") if isinstance(result, dict) else ""
            if audio_path:
                response.setdefault("result", {})["audio_path"] = audio_path

            response["silero_connected"] = use(TelegramService).is_silero_connected()
            # GameMaster is an optional moderator, not the selected active Mita.
            # The previous implementation looked at CharacterRegistry.current_id(),
            # making GM_ON/GM_REPEAT UI settings ineffective for normal dialogues.
            settings = use(SettingsService)
            gm_enabled = bool(settings.get("GM_ON", False))
            try:
                gm_repeat = int(settings.get("GM_REPEAT", 2) or 2)
            except (TypeError, ValueError):
                gm_repeat = 2
            # The legacy Unity controller treats this as a number of NPC turns.
            # Keep a bounded positive interval even if settings were edited manually.
            gm_repeat = max(1, min(gm_repeat, 100))

            response["GM_ON"] = gm_enabled
            # Hidden moderator plans are executed by Unity as intents, never
            # rendered as a visible GameMaster chat reply.
            response["GM_READ"] = False
            response["GM_VOICE"] = bool(gm_enabled and settings.get("GM_VOICE", False))
            response["GM_REPEAT"] = gm_repeat
        await ctx.server.send_json(ctx.writer, response)
