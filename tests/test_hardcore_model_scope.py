from __future__ import annotations

import json
import os
from pathlib import Path
from threading import RLock
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import test_session_state_participants as fixtures

from controllers.model_controller import ModelController
from core.services import services
from domain.timeline.errors import InvalidTimelineOperation, TimelineError
from handlers.llm_providers.base import LLMResponse
from infrastructure.timeline.unity_sessions import SQLiteUnitySessions
from managers.character_manager import CharacterManager
from managers.conversation_event_writer import ConversationEventWriter
from managers.rag.rag_manager import RAGManager
from services.character_registry import ManagedCharacterRegistry
from services.contracts import CharacterRegistry, ChatGenerationRequest, PromptBuilderService, SettingsService
from services.conversation_timeline import ConversationTimeline
from services.unity_sessions import UnitySessions


class HardcoreModelScopeTests(unittest.TestCase):
    def register(self, key, value):
        prior = services().get_optional(key)
        services().register(key, value, replace=True)
        def restore():
            services().unregister(key)
            if prior is not None:
                services().register(key, prior)
        self.addCleanup(restore)

    def setUp(self):
        fixture = fixtures.StateParticipantTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.f = fixture
        root = Path(fixture.temp.name)
        for template in ("Crazy", "Kind"):
            prompts = root / "Prompts" / template / "Default"
            prompts.mkdir(parents=True)
            (prompts / "main_template.txt").write_text("Authored language and role", encoding="utf-8")
        env = patch.dict(os.environ, {"NEUROMITA_PROMPTS_DIR": str(root / "Prompts")})
        env.start()
        self.addCleanup(env.stop)
        self.settings = Mock(spec=SettingsService)
        values = {
            "RAG_ENABLED": True, "RAG_SIM_THRESHOLD": 0.0, "RAG_VECTOR_SEARCH_ENABLED": False,
            "RAG_CROSS_ENCODER_ENABLED": False, "RAG_SEARCH_GRAPH": False, "RAG_CONTINUITY_ENABLED": False,
            "RAG_KEYWORD_SEARCH": True, "RAG_USE_FTS": True,
        }
        self.settings.get.side_effect = lambda name, default=None: values.get(name, default)
        self.register(SettingsService, self.settings)
        self.register(ConversationTimeline, fixture.conversation)
        get_settings = patch("managers.rag.rag_manager.SettingsManager.get", side_effect=self.settings.get.side_effect)
        get_settings.start()
        self.addCleanup(get_settings.stop)
        rag_instances = patch.object(RAGManager, "_INSTANCES", {})
        rag_instances.start()
        self.addCleanup(rag_instances.stop)

        self.manager = CharacterManager(initial_character_id="Crazy", resources=fixture.resources)
        self.registry = ManagedCharacterRegistry(self.manager)
        self.register(CharacterRegistry, self.registry)
        fixture.manager.get_all_characters = lambda: ["A", "B", "Kind"]
        fixture.resources.register_character("Kind", "Kind Mita")
        fixture.resources.memory_for("Kind").rag = None
        fixture.resources.memory_for("Kind").add_memory("nectarine code from Sandbox")
        self.sandbox = fixture.runtime.timeline.branch
        self.sessions = UnitySessions(fixture.coordinator, SQLiteUnitySessions(fixture.database.get_connection))
        self.register(UnitySessions, self.sessions)
        self.transition("into-hc", "hardcore_new", initial_world=(
            {"snapshot_id": "initial-world", "sha256": "b" * 64, "version": 1, "scene": "KindHouse"}))
        branch = self.f.runtime.timeline.branch
        self.a = self.sessions.bind_actor_memory(branch.session_id, branch.branch_id, "body_a", "Kind")
        self.b = self.sessions.bind_actor_memory(branch.session_id, branch.branch_id, "body_b", "Kind")
        for scope, text in ((self.a, "nectarine code unique Alpha"), (self.b, "nectarine code unique Bravo")):
            actor = self.manager.get_exact_actor(scope, self.sessions)
            actor.memory_system.rag = None
            actor.memory_system.add_memory(text)

        controller = object.__new__(ModelController)
        self.controller = controller
        controller.settings = self.settings
        controller.event_bus = Mock()
        controller.event_writer = ConversationEventWriter(self.registry.get, fixture.conversation)
        controller.preset_resolver = SimpleNamespace(resolve=lambda _: SimpleNamespace(capabilities={}, dialect_id=""))
        controller._resolve_preset_id = Mock(return_value=4)
        controller.model_pricing_manager = SimpleNamespace(resolve_for_preset=lambda _: None)
        controller._temporary_system_infos_lock = RLock()
        controller._temporary_system_infos = {}
        controller.model = SimpleNamespace(generate=Mock(return_value=LLMResponse(text="Hi<cmd> <light:on>.")))
        controller._store_last_usage = Mock()
        self.prompt_calls = []
        def build_prompt(request):
            # Keep the actual exact timeline and RAG lookup; present a minimal
            # authored prompt so no provider/global app services are necessary.
            memory = request.character.history_manager.load_history()
            content = json.dumps(memory, ensure_ascii=False) + str(request.rag_context)
            self.prompt_calls.append(content)
            return SimpleNamespace(messages=[{"role": "system", "content": content}], support_intents=False)
        builder = Mock(spec=PromptBuilderService); builder.build.side_effect = build_prompt
        self.register(PromptBuilderService, builder)

    def transition(self, identity, kind, **kwargs):
        self.sessions.handle(dict(protocol_version=1, command="prepare", kind=kind, operation_id=identity,
            expected_branch_id=self.f.runtime.selection.branch_id,
            snapshot={"snapshot_id": identity, "sha256": "a" * 64, "version": 1, "scene": "KindHouse"}, **kwargs))
        self.sessions.handle(dict(protocol_version=1, command="commit", operation_id=identity))
        self.sessions.handle(dict(protocol_version=1, command="ack", operation_id=identity))

    def turn(self, scope, suffix):
        return self.controller.generate_chat(ChatGenerationRequest(character_id=scope.owner_id,
            hardcore_actor_memory=scope.to_wire(), user_input="tell me the nectarine code", req_id=suffix,
            participants=["Kind"], task_uid=f"task-{suffix}"))

    def test_scoped_model_reads_rag_and_turns_and_never_uses_canonical_kind(self):
        self.assertIn("Hi", self.turn(self.a, "left-1").text)
        self.assertNotIn("<", self.turn(self.a, "left-2").text)
        self.assertIn("unique Alpha", self.prompt_calls[0])
        self.assertNotIn("unique Bravo", self.prompt_calls[0])
        self.assertNotIn("from Sandbox", self.prompt_calls[0])
        self.assertIn("left-1", self.prompt_calls[1])
        self.assertTrue(all(call.args[-1] == "Kind" for call in self.controller._resolve_preset_id.call_args_list))
        self.turn(self.b, "right-1")
        self.assertIn("unique Bravo", self.prompt_calls[-1])
        self.assertNotIn("left-1", self.prompt_calls[-1])
        self.assertFalse(self.f.runtime.timeline.messages("Kind"))
        self.transition("back-sandbox", "resume", target_branch_id=self.sandbox.branch_id)
        scope = self.f.resources.memory_for("Kind")
        self.assertEqual(scope.get_memory_content(1), "nectarine code from Sandbox")

    def test_reset_while_provider_returns_rejects_late_reply(self):
        def generate(*args, **kwargs):
            self.sessions.reset_actor_memory(self.a.session_id, self.a.branch_id, self.a.actor_id, "death-a")
            return LLMResponse(text="STALE SHOULD NOT RETURN OR WRITE")
        self.controller.model.generate.side_effect = generate
        try:
            result = self.turn(self.a, "delayed")
        except TimelineError:
            result = None
        self.assertIsNone(result)
        new_a = self.sessions.bind_actor_memory(self.a.session_id, self.a.branch_id, self.a.actor_id, "Kind")
        self.assertFalse(self.f.runtime.timeline.messages(new_a.owner_id))
        self.assertFalse(any("STALE SHOULD NOT" in str(row) for row in self.f.runtime.timeline.events()))
        self.assertNotEqual(new_a.owner_id, self.a.owner_id)
        self.controller.model.generate.side_effect = None
        self.turn(new_a, "fresh")
        self.assertNotIn("unique Alpha", self.prompt_calls[-1])
        self.assertNotIn("delayed", self.prompt_calls[-1])
        self.turn(self.b, "survivor")
        self.assertIn("unique Bravo", self.prompt_calls[-1])
        with self.assertRaises(InvalidTimelineOperation):
            self.controller.generate_chat(ChatGenerationRequest(character_id="Kind", user_input="bypass"))
