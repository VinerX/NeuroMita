from __future__ import annotations

from typing import Any, Dict, List

from services.contracts import CharacterRegistry, SettingsService


class ManagedCharacterRegistry(CharacterRegistry):
    """CharacterRegistry поверх CharacterManager. Владелец — CharacterController."""

    def __init__(self, character_manager) -> None:
        self._manager = character_manager

    def get(self, character_id: str) -> Any:
        if not character_id:
            return None
        return self._manager.get_character(str(character_id))

    def get_exact_actor(self, scope, sessions):
        return self._manager.get_exact_actor(scope, sessions)

    def register_cartridges(self, definitions) -> None:
        self._manager.register_cartridges(definitions)

    def all_ids(self) -> List[str]:
        return list(self._manager.get_all_characters())

    def stats_of(self, character_id: str) -> Dict[str, float]:
        return self._manager.get_character_stats(character_id)

    def current(self) -> Any:
        return self._manager.current_character

    def current_id(self) -> str:
        return str(getattr(self.current(), "char_id", "") or "")

    def current_profile(self) -> Dict[str, Any]:
        ref = self.current()
        if ref is None:
            return {}
        if hasattr(ref, "to_voice_profile"):
            return ref.to_voice_profile()
        return {
            "character_id": str(getattr(ref, "char_id", "") or ""),
            "display_name": str(getattr(ref, "display_name", "") or ""),
        }

    def current_display_name(self) -> str:
        return str(getattr(self.current(), "display_name", "") or "")

    def display_name_of(self, character_id: str) -> str:
        return self._manager.get_display_name(character_id)


class SettingsOnlyCharacterRegistry(CharacterRegistry):
    """GUI-only режим: персонажи не загружены, известен только выбранный id."""

    def __init__(self, settings: SettingsService) -> None:
        self._settings = settings

    def _selected_id(self) -> str:
        return str(self._settings.get("CHARACTER", "") or "").strip()

    def get(self, character_id: str) -> Any:
        return None

    def all_ids(self) -> List[str]:
        selected = self._selected_id()
        return [selected] if selected else []

    def current(self) -> Any:
        return None

    def current_id(self) -> str:
        return self._selected_id()

    def current_profile(self) -> Dict[str, Any]:
        selected = self._selected_id()
        if not selected:
            return {}
        return {"character_id": selected, "display_name": selected}

    def current_display_name(self) -> str:
        return self._selected_id()

    def display_name_of(self, character_id: str) -> str:
        return str(character_id or "")
