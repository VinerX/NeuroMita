from __future__ import annotations

from managers.task_manager import TaskStatus
from schemas.structured_response import RESPONSE_PROTOCOL_VERSION


def hardcore_task_body(task, scope, *, expired=False):
    """The first exact player turn has a speech-only surface, never a command plan."""
    data = task.data
    source = task.to_dict()
    visible = {}
    if not expired and source["status"] in (
            TaskStatus.VOICING.value, TaskStatus.SUCCESS.value, TaskStatus.FAILED_ON_VOICEOVER.value):
        result = source.get("result")
        if isinstance(result, dict):
            for key in ("response", "voiceover_path"):
                value = result.get(key)
                if isinstance(value, str):
                    visible[key] = value
            if visible:
                visible["response_protocol_version"] = RESPONSE_PROTOCOL_VERSION
    status = TaskStatus.CANCELLED.value if expired else source["status"]
    return {
        "uid": str(task.uid), "status": status, "type": "chat",
        "data": {"character": scope.template_id, "event_type": "answer", "req_id": data.get("req_id"),
                 "hardcore_actor_memory": scope.to_wire()},
        "created_at": source["created_at"], "updated_at": source["updated_at"],
        "revision": source["revision"] + int(expired), "result": visible,
        # Backend/voice provider exception messages should not leak into Unity.
        "error": ("Hardcore actor memory changed" if expired else
                  "Hardcore dialogue could not finish" if source.get("error") else None),
    }
