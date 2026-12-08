"""Admission for the original, server-owned Hardcore task stamp."""
from contextlib import contextmanager

from core.services import services
from core.state_barrier import StateUnavailable
from domain.timeline.errors import TimelineError
from services.unity_sessions import HardcoreActorMemory, UnitySessions


def task_actor_memory(task_or_data) -> HardcoreActorMemory | None:
    data = task_or_data if isinstance(task_or_data, dict) else getattr(task_or_data, "data", None)
    if not isinstance(data, dict):
        return None
    owner = data.get("character")
    if "hardcore_actor_memory" not in data:
        if isinstance(owner, str) and owner.startswith("hc_actor_"):
            raise StateUnavailable("Hardcore task has no original actor memory stamp")
        return None
    try:
        scope = HardcoreActorMemory.from_wire(data["hardcore_actor_memory"])
    except (TimelineError, TypeError, ValueError, KeyError) as error:
        raise StateUnavailable("Hardcore task has an invalid actor memory stamp") from error
    if scope is None or owner != scope.owner_id or data.get("client_role") != "game" or not data.get("client_id"):
        raise StateUnavailable("Hardcore task has no verified owner or game connection")
    return scope


@contextmanager
def actor_memory_access(scope: HardcoreActorMemory | None, *, wait: bool = True):
    if scope is None:
        yield
        return
    sessions = services().get_optional(UnitySessions)
    if sessions is None:
        raise StateUnavailable("Hardcore actor memory runtime is unavailable")
    try:
        with sessions.actor_memory_access(scope, wait=wait):
            yield
    except TimelineError as error:
        raise StateUnavailable("Hardcore task actor memory changed") from error


def require_actor_memory_current(scope: HardcoreActorMemory | None, *, wait: bool = True) -> None:
    with actor_memory_access(scope, wait=wait):
        pass


def require_task_actor_memory(task, *, client_id: str | None = None, wait: bool = True) -> HardcoreActorMemory | None:
    scope = task_actor_memory(task)
    if scope is not None and client_id is not None and task.data.get("client_id") != client_id:
        raise StateUnavailable("Hardcore task belongs to another game connection")
    require_actor_memory_current(scope, wait=wait)
    return scope
