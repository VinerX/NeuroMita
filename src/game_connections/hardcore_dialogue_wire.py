from __future__ import annotations

from managers.task_manager import TaskStatus
from schemas.structured_response import RESPONSE_PROTOCOL_VERSION


def hardcore_task_body(task, scope, *, expired=False):
    """Expose the current actor's speech and validated Unity response channels."""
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
            if data.get("hardcore_gameplay") is True and result.get("control_plane_trusted") is True:
                segments = result.get("segments")
                if isinstance(segments, list):
                    fields = {"text", "intents", "emotions", "animations", "idle_animations",
                              "movement_modes", "visual_effects", "clothes", "music",
                              "interactions", "face_params", "hint", "allow_sleep"}
                    visible["segments"] = [
                        {key: value for key, value in segment.items() if key in fields}
                        for segment in segments if isinstance(segment, dict)
                    ]
            if visible:
                visible["response_protocol_version"] = RESPONSE_PROTOCOL_VERSION
    if not expired and source["status"] == TaskStatus.FAILED_ON_GENERATION.value:
        result = source.get("result")
        details = result.get("error_details") if isinstance(result, dict) else None
        if isinstance(details, dict) and details.get("hardcore_provider_failure") is True:
            visible["hardcore_provider_failure"] = True
    status = TaskStatus.CANCELLED.value if expired else source["status"]
    return {
        "uid": str(task.uid), "status": status, "type": "react" if data.get("event_type") == "react" else "chat",
        "data": {"character": scope.template_id, "event_type": data.get("event_type", "answer"), "req_id": data.get("req_id"),
                 "hardcore_actor_memory": scope.to_wire()},
        "created_at": source["created_at"], "updated_at": source["updated_at"],
        "revision": source["revision"] + int(expired), "result": visible,
        # Backend/voice provider exception messages should not leak into Unity.
        "error": ("Hardcore actor memory changed" if expired else
                  "Hardcore dialogue could not finish" if source.get("error") else None),
    }
