"""Synthetic ingress/host integration; only fresh temp files and SQLite are used.

No framework import, user config, network, process, environment or credential
discovery. The only source read is main.py for an extracted alias definition.
"""
import ast
import asyncio
from contextlib import closing
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
import re
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4, uuid5

import test_official_readonly as prior
import test_official_bindings as warehouse
import test_official_center as center_tests

commands = prior.module("official_binding_commands")
host_module = prior.module("official_binding_host")
core, bindings = prior.core, warehouse.bindings_module
ENV, GROUP, USER = prior.ENV, prior.GROUP, prior.USER
OTHER = "SYNTHETIC_USER_B"


def binding_alias(handler, *, accepts=lambda _: True):
    """Extract the registered alias without importing AstrBot or plugin config."""
    tree = ast.parse((prior.ROOT / "main.py").read_text(encoding="utf-8-sig"))
    cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "MCWatcher")
    method = deepcopy(next(node for node in cls.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "bind_command"))
    pattern = method.decorator_list[0].args[0].value
    method.decorator_list = []
    namespace = {"AstrMessageEvent": prior.Event, "platform_activation": SimpleNamespace(accepts=accepts),
                 "handle_mc_command": handler}
    exec(compile(ast.fix_missing_locations(ast.Module(body=[method], type_ignores=[])), "<synthetic-alias>", "exec"), namespace)
    return pattern, namespace["bind_command"]


class Peer:
    def __init__(self):
        self.calls, self.saved = [], {}
        self.game, self.generation = "Player_A", warehouse.TOKEN_A
        self.valid, self.capability, self.finalize_unknown = True, True, False
        self.before_validate = lambda: None

    def handshake(self):
        self.calls.append("handshake")
        return {"token_reservation_query": self.capability}

    def validate(self, scope, code, server):
        self.calls.append("validate")
        self.before_validate()
        if isinstance(self.valid, Exception):
            raise self.valid
        if not self.valid:
            raise bindings.BindingError("TOKEN_INVALID", "synthetic invalid")
        return dict(scope=scope.wire(), state="FOUND", game_id=self.game, game_key=self.game.lower(),
                    token_generation=self.generation, expires_at="2099-01-01T00:00:00Z")

    @staticmethod
    def receipt(scope, operation, state):
        return dict(scope=scope.wire(), state=state, operation_id=operation["operation_id"],
            token_generation=operation["token_generation"], reservation_id=str(uuid5(commands.NAMESPACE, operation["operation_id"])),
            game_key=operation["intent"]["game_key"], user_id=operation["target_user_id"])

    def reserve(self, scope, operation, code):
        self.calls.append("reserve")
        self.saved[operation["operation_id"]] = "RESERVED"
        return self.receipt(scope, operation, "RESERVED")

    def finalize(self, scope, operation, decision):
        self.calls.append("finalize")
        if self.finalize_unknown:
            raise bindings.BindingError("RESULT_UNKNOWN", "synthetic finalize unknown")
        state = "CONSUMED" if decision == "COMMITTED" else "INVALIDATED"
        self.saved[operation["operation_id"]] = state
        return self.receipt(scope, operation, state)

    def status(self, scope, operation):
        self.calls.append("status")
        return self.receipt(scope, operation, self.saved.get(operation["operation_id"], "RESERVED"))


class ParseTests(unittest.TestCase):
    def test_unbind_without_target_defaults_to_all_like_onebot(self):
        self.assertEqual(commands.parse("unbind", ""), (["all"], None))
        self.assertEqual(commands.parse("unbind", "-s one"), (["all"], "one"))
        self.assertEqual(commands.parse("unbind", "Player_A -s one"), (["Player_A"], "one"))
        self.assertEqual(commands.parse("unbind", "all"), (["all"], None))

    def test_bind_accepts_and_normalizes_six_character_crockford_codes(self):
        self.assertEqual(commands.parse("bind", "h2k7m2"), (["H2K7M2"], None))
        self.assertEqual(commands.parse("bind", "h2m2qo -s one"), (["H2M2Q0"], "one"))
        self.assertEqual(commands.parse("bind", "H2M2QI"), (["H2M2Q1"], None))
        self.assertEqual(commands.parse("bind", "H2M2QL"), (["H2M2Q1"], None))
        self.assertEqual(commands.parse("operation", "abcdef12 retry k7m2qo"), (["abcdef12", "retry", "K7M2Q0"], None))
        for code in ("12345", "1234567", "H2M2QU", "１２３４５６", "H2M2Q "):
            with self.subTest(code=code):
                with self.assertRaises(bindings.BindingError):
                    commands.parse("bind", code)
        with self.assertRaises(bindings.BindingError):
            commands.parse("operation", "abcdef12 retry ABCU12")

    def test_routing_tag_matches_mod_vectors(self):
        codec = prior.module("official_binding_code")
        self.assertEqual(len(codec.ALPHABET), 32)
        self.assertEqual(set(codec.ALPHABET) & set("ILOU"), set())
        self.assertEqual(codec.tag_for_server("33333333-3333-4333-8333-333333333333"), "H2")
        self.assertEqual(codec.tag_for_server("11111111-1111-4111-8111-111111111111"), "BP")
        self.assertEqual(codec.tag_for_server("ABC-def"), "Z7")


class CommandIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="official-ingress-synthetic-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.db_path = self.root / "synthetic-center.sqlite3"
        with closing(sqlite3.connect(self.db_path)) as db:
            db.executescript(warehouse.SCHEMA)
            db.commit()
        self.center = bindings.OfficialBindings(lambda: sqlite3.connect(self.db_path), placeholder="?")
        # 中心库改为按群开关；这些集成测试显式开启，覆盖既有中心路径。
        self.groups = core.OfficialStore(self.root / "groups",
                                         policy_defaults=lambda: {"use_central_db": True})
        self.addCleanup(self.groups.close)
        self.event = prior.scope(message_id="SYNTHETIC_BIND_EVENT_A")
        candidate = self.groups.register(self.event)
        self.group = self.groups.approve(ENV, candidate["candidate_id"], self.groups.list_state(ENV)["revision"],
                                         "Synthetic", "123456789")
        self.update({"enabled": True, "servers": [prior.server()]})
        self.current, self.unchanged, self.opens = dict(prior.SELECTION), True, 0
        self.peers, self.dependencies = {}, []
        self.settings = host_module.CenterSettings(center_tests.settings(), lambda: self.unchanged)
        def center_factory(settings, guard):
            self.dependencies.append("center")
            guard()
            return self.center
        def peer_factory(target, token_source, guard):
            guard()
            self.dependencies.append("peer")
            return self.peers.setdefault(target.scope.server_id, Peer())
        self.host = host_module.OfficialBindingHost(self.groups, lambda: self.current,
            settings_source=self.settings_source, center_factory=center_factory, peer_factory=peer_factory)
        self.commands = commands.OfficialBindingCommands(self.host)

    def settings_source(self, environment):
        self.opens += 1
        self.assertEqual(environment, ENV)
        return self.settings

    def update(self, changes):
        changes = deepcopy(changes)
        for field, role in (("administrators", "group_admin"), ("blacklist", "blacklist")):
            for user in changes.pop(field, []):
                candidate = self.groups.register(replace(self.event, user_id=user))
                self.group = self.groups.authorize(ENV, self.group["config_id"], candidate["candidate_id"],
                                                    role, self.group["revision"])
        if changes:
            self.group = self.groups.update(ENV, self.group["config_id"], self.group["revision"], changes)

    def peer(self, index=0):
        server = self.group["servers"][index]
        return self.peers.setdefault(server["server_id"], Peer())

    def execute(self, command="bind", arguments="123456 -s one", event=None):
        return self.commands.execute(event or self.event, command, arguments)[1]

    def operation(self, event=None, action="bind"):
        _, operation_id = commands.request_identity(event or self.event, action)
        return self.center.get_operation(ENV, operation_id, group_id=GROUP)

    def test_bind_runs_through_real_service_policy_and_center_without_code_in_result(self):
        lines = self.execute()
        operation = self.operation()
        self.assertEqual(operation["state"], "COMMITTED")
        self.assertEqual(operation["followup"]["token_finalize"]["state"], "CONSUMED")
        self.assertEqual(lines, ["✅ 绑定成功！", "游戏ID：Player_A", "消息：绑定成功"])
        self.assertNotIn("123456", str(lines) + json.dumps(operation) + repr(self.settings))
        self.assertEqual(self.peer().calls, ["handshake", "validate", "reserve", "finalize"])

    def test_same_event_is_idempotent_and_new_event_same_generation_reuses_original(self):
        self.execute()
        operation = self.operation()
        self.execute()
        other = replace(self.event, message_id="SYNTHETIC_DUPLICATE_EVENT")
        lines = self.execute(event=other)
        self.assertEqual(lines, ["✅ 绑定成功！", "游戏ID：Player_A", "消息：绑定成功"])
        self.assertEqual(self.peer().calls.count("reserve"), 1)
        with closing(sqlite3.connect(self.db_path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM bindings_qqofficial_ops").fetchone()[0], 1)

    def test_explicit_server_failure_never_probes_another_server(self):
        self.update({"servers": self.group["servers"] + [prior.server("two")]})
        self.peer().valid = False
        lines = self.execute()
        self.assertIn("模组未接受", str(lines))
        self.assertNotIn("123456", str(lines))
        self.assertEqual(self.peer().calls, ["handshake", "validate"])
        self.assertEqual(self.peer(1).calls, [])
        self.assertIsNone(self.operation())

    def test_unknown_tag_requests_selection_without_sending_code_then_explicit_bind_works(self):
        with patch.object(commands, "tag_for_server", return_value="AA"):
            lines = self.execute(arguments="BB1234")
            self.assertIn("尚未向模组验码", str(lines))
            self.assertIn("-s", str(lines))
            self.assertIn("可选服务器：one", str(lines))
            self.assertNotIn("BB1234", str(lines))
            self.assertEqual(self.peers, {})
            self.assertIsNone(self.operation())
            self.execute(arguments="BB1234 -s one")
        self.assertEqual(self.operation()["state"], "COMMITTED")
        self.assertEqual(self.peer().calls, ["handshake", "validate", "reserve", "finalize"])

    def tag_map(self):
        alphabet = "".join(chr(c) for c in range(48, 58)) + "".join(chr(c) for c in range(65, 91) if chr(c) not in ("I", "L", "O", "U"))
        return {server["server_id"]: alphabet[i % 32] + "A"
                for i, server in enumerate(self.group["servers"])}

    def test_automatic_location_only_probes_servers_with_matching_tag(self):
        self.update({"servers": self.group["servers"] + [prior.server("two")]})
        self.peer(1).valid = bindings.BindingError("DB_UNAVAILABLE", "synthetic unavailable")
        tags = self.tag_map()
        with patch.object(commands, "tag_for_server", tags.get):
            lines = self.execute(arguments=tags[self.group["servers"][0]["server_id"]] + "1234")
        self.assertEqual(lines, ["✅ 绑定成功！", "游戏ID：Player_A", "消息：绑定成功"])
        self.assertEqual(self.operation()["state"], "COMMITTED")
        self.assertEqual(self.peer(1).calls, [])

    def test_same_tag_candidates_require_all_candidates_to_be_conclusive(self):
        self.update({"servers": self.group["servers"] + [prior.server("two")]})
        self.peer(1).valid = bindings.BindingError("DB_UNAVAILABLE", "synthetic unavailable")
        with patch.object(commands, "tag_for_server", lambda _: "AA"):
            lines = self.execute(arguments="AA1234")
        self.assertIn("-s", str(lines))
        self.assertIn("同标签服务器", str(lines))
        self.assertIsNone(self.operation())
        self.assertNotIn("reserve", self.peer().calls)

    def test_same_tag_two_server_matches_do_not_create_a_center_operation(self):
        self.update({"servers": self.group["servers"] + [prior.server("two")]})
        with patch.object(commands, "tag_for_server", lambda _: "AA"):
            lines = self.execute(arguments="AA1234")
        self.assertIn("多服命中", str(lines))
        self.assertIsNone(self.operation())

    def test_unique_tag_match_skips_other_servers_and_reserves(self):
        self.update({"servers": self.group["servers"] + [prior.server("two")]})
        tags = self.tag_map()
        with patch.object(commands, "tag_for_server", tags.get):
            self.execute(arguments=tags[self.group["servers"][0]["server_id"]] + "1234")
        self.assertEqual(self.operation()["state"], "COMMITTED")
        self.assertEqual(self.peer().calls, ["handshake", "validate", "reserve", "finalize"])
        self.assertEqual(self.peer(1).calls, [])

    def test_more_than_four_servers_auto_route_by_tag_without_probing_others(self):
        self.update({"servers": [prior.server(str(i)) for i in range(5)]})
        tags = self.tag_map()
        target = self.group["servers"][2]["server_id"]
        with patch.object(commands, "tag_for_server", tags.get):
            lines = self.execute(arguments=tags[target] + "1234")
        self.assertEqual(lines, ["✅ 绑定成功！", "游戏ID：Player_A", "消息：绑定成功"])
        self.assertEqual(self.operation()["state"], "COMMITTED")
        self.assertEqual(set(self.peers), {target})
        self.assertEqual(self.peer(2).calls, ["handshake", "validate", "reserve", "finalize"])

    def test_hidden_and_non_mod_servers_do_not_participate_in_tag_routing(self):
        self.update({"servers": [prior.server(str(i)) for i in range(5)] +
                     [prior.server("SYNTHETIC_HIDDEN", hidden=True), prior.server("SYNTHETIC_NO_MOD", api_port=None)]})
        hidden_id = self.group["servers"][5]["server_id"]
        first_id = self.group["servers"][0]["server_id"]
        tags = {server["server_id"]: "B" + "01234ABCDEFGHJKMNPQRSTVWXYZ"[i]
                for i, server in enumerate(self.group["servers"][:5])}
        tags[hidden_id] = "HH"
        def tag(sid):
            return tags.get(sid, "ZZ")
        with patch.object(commands, "tag_for_server", tag):
            lines = self.execute(arguments="HH1234")
        self.assertIn("尚未向模组验码", str(lines))
        self.assertNotIn("过期", str(lines))
        self.assertNotIn("SYNTHETIC_HIDDEN", str(lines))
        self.assertNotIn("SYNTHETIC_NO_MOD", str(lines))
        self.assertEqual(self.peers, {})
        with patch.object(commands, "tag_for_server", tag):
            lines = self.execute(arguments=tags[first_id] + "1234")
        self.assertEqual(lines, ["✅ 绑定成功！", "游戏ID：Player_A", "消息：绑定成功"])
        self.assertEqual(set(self.peers), {first_id})
        self.assertEqual(self.peer(0).calls, ["handshake", "validate", "reserve", "finalize"])
        self.assertEqual(self.peer(5).calls, [])

    def test_no_mod_server_reports_configuration_problem(self):
        self.update({"servers": [prior.server("one", api_port=None)]})
        lines = self.execute(arguments="123456")
        self.assertIn("当前群没有可访问的模组服务器", str(lines))
        self.assertNotIn("至多探测4服", str(lines))
        self.assertEqual(self.peers, {})

    def test_prefixed_alias_binds_explicit_server_and_replies_with_many_servers(self):
        self.update({"servers": [prior.server("one")] + [prior.server(str(i)) for i in range(1, 6)]})
        event = prior.Event("@SyntheticBot /绑定 123456 -s one", message_id=self.event.message_id)
        # Exercise alias -> runtime reply -> real service/policy -> synthetic SQL.
        prior.module("debounce").reset()
        class Activation:
            @staticmethod
            def status():
                return {"state": "active", "selection": dict(prior.SELECTION), "environments": [{"environment_id": ENV, "platform": "qq_official"}]}
            @staticmethod
            def accepts(value): return core.event_scope(value, prior.SELECTION) is not None
        class Sender:
            def __init__(self, incoming, scope, record): self.incoming, self.record = incoming, record
            async def text(self, value):
                self.record["calls"] += 1
                self.incoming.sent.append(value)
        runtime = prior.runtime_module.OfficialRuntime(self.root / "runtime", Activation(), sender=Sender)
        self.addCleanup(runtime.store.close)
        runtime.store, runtime.binding_commands = self.groups, self.commands
        async def handle(incoming):
            await runtime.handle(incoming)
            if False: yield None
        pattern, alias = binding_alias(handle)
        self.assertIsNotNone(re.fullmatch(pattern, event.message_str))
        async def invoke():
            _ = [item async for item in alias(None, event)]
        asyncio.run(invoke())
        self.assertEqual(self.operation()["state"], "COMMITTED")
        self.assertEqual(self.operation()["followup"]["token_finalize"]["state"], "CONSUMED")
        self.assertEqual(len(event.sent), 1)
        self.assertEqual(event.sent[0], "✅ 绑定成功！\n游戏ID：Player_A\n消息：绑定成功")
        self.assertNotIn("官方绑定结果", event.sent[0])
        self.assertNotIn("第 1/1 页", event.sent[0])
        self.assertNotIn("123456", event.sent[0])
        self.assertEqual(self.peer().calls, ["handshake", "validate", "reserve", "finalize"])
        self.assertEqual(len(self.peers), 1)

    def test_incomplete_capabilities_block_all_mutations(self):
        self.peer().capability = False
        self.execute()
        self.assertIsNone(self.operation())
        self.assertEqual(self.peer().calls, ["handshake"])

    def test_handshake_timeout_reports_api_stage_and_does_not_submit_binding(self):
        import test_official_transport as wire
        connection = wire.Connection(response_error=TimeoutError("SYNTHETIC_PRIVATE"))
        def peer_factory(target, token_source, guard):
            client = wire.transport.V2ModClient(target, connection_factory=lambda *_: connection)
            return wire.transport.V2TokenPeer(client, lambda: wire.CREDENTIAL, revalidate=guard)
        self.host.peer_factory = peer_factory
        with self.assertLogs(wire.transport.logger, level="WARNING"):
            lines = self.execute()
        self.assertIn("模组 API 响应超时", " ".join(lines))
        self.assertIn("本次尚未提交绑定", " ".join(lines))
        self.assertIn("capabilities/response_timeout", " ".join(lines))
        self.assertNotIn("官方中心暂不可用", " ".join(lines))
        self.assertNotIn("SYNTHETIC_PRIVATE", " ".join(lines))
        self.assertIsNone(self.operation())
        self.assertEqual(len(connection.requests), 1)
        self.assertEqual(connection.requests[0][0][0], "GET")

    def test_handshake_database_failure_is_distinct_from_network_timeout(self):
        import test_official_transport as wire
        payload = wire.envelope(code="DB_UNAVAILABLE", success=False)
        payload["data"] = {"protocol_version": 2}
        response = wire.Response(payload, status=503)
        connection = wire.Connection(response)
        self.host.peer_factory = lambda target, source, guard: wire.transport.V2TokenPeer(
            wire.transport.V2ModClient(target, connection_factory=lambda *_: connection), lambda: wire.CREDENTIAL, revalidate=guard)
        with self.assertLogs(wire.transport.logger, level="WARNING"):
            lines = self.execute()
        self.assertIn("模组已响应", " ".join(lines))
        self.assertIn("capabilities/business", " ".join(lines))
        self.assertNotIn("响应超时", " ".join(lines))
        self.assertIsNone(self.operation())

    def test_capability_mode_mismatch_reports_diagnostic_and_does_not_submit_binding(self):
        import test_official_transport as wire
        payload = wire.capability("local")
        payload["data"]["scope"] = {"protocol_version": 2, "environment_id": ENV,
                                    "group_id": GROUP, "server_id": self.group["servers"][0]["server_id"]}
        response = wire.Response(payload)
        connection = wire.Connection(response)
        self.host.peer_factory = lambda target, source, guard: wire.transport.V2TokenPeer(
            wire.transport.V2ModClient(target, connection_factory=lambda *_: connection),
            lambda: wire.CREDENTIAL, revalidate=guard)
        with self.assertLogs(wire.transport.logger, level="WARNING"):
            lines = self.execute()
        text = " ".join(lines)
        self.assertIn("机器人与模组", text)
        self.assertIn("本次尚未提交绑定", text)
        self.assertIn("capabilities/capability_mismatch", text)
        self.assertIn("storage_mode", text)
        self.assertIsNone(self.operation())
        self.assertEqual(len(connection.requests), 1)

    def test_capability_scope_mismatch_explains_which_settings_to_check(self):
        import test_official_transport as wire
        connection = wire.Connection(wire.Response(wire.envelope(code="SCOPE_MISMATCH", success=False), status=404))
        self.host.peer_factory = lambda target, source, guard: wire.transport.V2TokenPeer(
            wire.transport.V2ModClient(target, connection_factory=lambda *_: connection),
            lambda: wire.CREDENTIAL, revalidate=guard)
        with self.assertLogs(wire.transport.logger, level="WARNING"):
            text = " ".join(self.execute())
        self.assertIn("环境 ID、群 OpenID 和服务器 UUID", text)
        self.assertIn("本次尚未提交绑定", text)
        self.assertIsNone(self.operation())
        self.assertEqual([request[0][0] for request in connection.requests], ["GET"])

    def test_missing_card_does_not_fall_back_to_username_or_create_binding(self):
        self.execute(event=replace(self.event, nickname=""))
        self.assertIsNone(self.operation())
        self.assertNotIn("reserve", self.peer().calls)

    def test_permission_or_revision_change_during_validation_prevents_reserve(self):
        self.peer().before_validate = lambda: self.update({"blacklist": [USER]})
        self.execute()
        self.assertIsNone(self.operation())
        self.assertNotIn("reserve", self.peer().calls)

    def test_config_disabled_blacklisted_or_other_instance_never_loads_center_settings(self):
        self.current = dict(prior.SELECTION, instance_id="other")
        self.execute()
        self.current = dict(prior.SELECTION)
        self.update({"enabled": False})
        self.execute()
        self.update({"enabled": True, "blacklist": [USER]})
        self.execute()
        self.assertEqual(self.opens, 0)

    def test_user_check_returns_only_current_users_active_rows(self):
        self.execute()
        self.assertIn("Player_A", str(self.execute("check", "")))
        self.assertNotIn("Player_A", str(self.execute("check", "", replace(self.event, user_id=OTHER))))
        self.execute("unbind", "Player_A", replace(self.event, message_id="SYNTHETIC_UNBIND"))
        self.assertNotIn("Player_A", str(self.execute("check", "")))

    def test_self_single_unbind_uses_current_row_revision_and_no_remote_write(self):
        self.execute()
        before = list(self.peer().calls)
        event = replace(self.event, message_id="SYNTHETIC_UNBIND")
        lines = self.execute("unbind", "Player_A", event)
        operation = self.operation(event, "unbind_game")
        self.assertEqual(operation["state"], "COMMITTED")
        self.assertEqual(operation["intent"]["targets"], [{"game_key": "player_a", "expected_revision": "1"}])
        self.assertEqual(lines, ["✅ 解绑成功！", "游戏ID：Player_A", "消息：解绑成功"])
        self.assertEqual(self.peer().calls, before + ["handshake"])

    def test_other_member_cannot_unbind_or_inspect_owners_operation(self):
        self.execute()
        other = replace(self.event, user_id=OTHER, message_id="SYNTHETIC_OTHER")
        lines = self.execute("unbind", "Player_A", other)
        self.assertIn("本人", str(lines))
        lines = self.execute("operation", self.operation()["operation_id"][:8], other)
        self.assertNotIn("COMMITTED", str(lines))
        self.assertNotIn("operation_id", str(lines))

    def test_admin_unbind_by_user_uses_fixed_current_scope_only(self):
        self.execute()
        self.update({"administrators": [OTHER]})
        admin = replace(self.event, user_id=OTHER, message_id="SYNTHETIC_ADMIN")
        self.execute("unbind", "user " + USER, admin)
        operation = self.operation(admin, "unbind_user")
        self.assertEqual(operation["state"], "COMMITTED")
        self.assertEqual(operation["intent"]["authorization"]["scope"], "group")

    def test_repeat_unbind_does_not_expand_to_accounts_added_after_original(self):
        self.execute()
        event = replace(self.event, message_id="SYNTHETIC_UNBIND_ALL")
        self.execute("unbind", "all", event)
        original = self.operation(event, "unbind_user")
        self.peer().game, self.peer().generation = "Player_B", warehouse.TOKEN_B
        newer = replace(self.event, message_id="SYNTHETIC_BIND_B", nickname="玩家(Player_B)")
        self.execute(event=newer)
        self.execute("unbind", "all", event)
        self.assertEqual(self.operation(event, "unbind_user")["effects"], original["effects"])
        self.assertEqual([row["game_key"] for row in self.center.active_snapshot(ENV, GROUP, USER)], ["player_b"])

    def test_prepared_unbind_can_resume_original_fixed_targets(self):
        self.execute()
        event = replace(self.event, message_id="SYNTHETIC_PREPARED_UNBIND")
        with patch.object(self.center, "commit_unbind", side_effect=bindings.BindingError("RESULT_UNKNOWN", "synthetic lost")):
            self.execute("unbind", "all", event)
        operation = self.operation(event, "unbind_user")
        self.assertEqual(operation["state"], "PREPARED")
        lines = self.execute("operation", operation["operation_id"] + " retry", replace(event, message_id="SYNTHETIC_RETRY"))
        self.assertEqual(lines, ["✅ 解绑成功！", "游戏ID：Player_A", "消息：解绑成功"])
        self.assertEqual(self.operation(event, "unbind_user")["effects"][0]["revision"], "2")

    def test_prepared_unbind_can_be_cancelled_without_touching_binding_or_mod(self):
        self.execute()
        event = replace(self.event, message_id="SYNTHETIC_CANCEL_UNBIND")
        with patch.object(self.center, "commit_unbind", side_effect=bindings.BindingError("RESULT_UNKNOWN", "synthetic lost")):
            self.execute("unbind", "all", event)
        operation = self.operation(event, "unbind_user")
        before = list(self.peer().calls)
        lines = self.execute("operation", operation["operation_id"] + " cancel", replace(event, message_id="SYNTHETIC_CANCEL"))
        self.assertEqual(lines, ["已取消操作。"])
        self.assertEqual(self.center.active_snapshot(ENV, GROUP, USER)[0]["revision"], "1")
        self.assertEqual(self.peer().calls, before)

    def test_same_event_cannot_be_reused_for_another_unbind_selector(self):
        self.execute()
        event = replace(self.event, message_id="SYNTHETIC_SELECTOR")
        self.execute("unbind", "Player_A", event)
        lines = self.execute("unbind", "Player_B", event)
        self.assertIn("不同解绑目标", str(lines))

    def test_changed_policy_rejects_prepared_unbind_instead_of_expanding_it(self):
        self.execute()
        event = replace(self.event, message_id="SYNTHETIC_POLICY_CHANGE")
        with patch.object(self.center, "commit_unbind", side_effect=bindings.BindingError("RESULT_UNKNOWN", "synthetic lost")):
            self.execute("unbind", "all", event)
        operation = self.operation(event, "unbind_user")
        self.update({"alias": "Changed alias"})
        self.execute("operation", operation["operation_id"] + " retry", replace(event, message_id="SYNTHETIC_POLICY_RETRY"))
        self.assertEqual(self.operation(event, "unbind_user")["state"], "REJECTED")
        self.assertEqual(self.center.active_snapshot(ENV, GROUP, USER)[0]["revision"], "1")

    def test_terminal_retry_finishes_token_without_rebinding_or_claiming_effects_applied(self):
        self.peer().finalize_unknown = True
        self.execute()
        operation = self.operation()
        self.peer().finalize_unknown = False
        lines = self.execute("operation", operation["operation_id"][:8] + " retry")
        self.assertEqual(lines, ["✅ 绑定成功！", "游戏ID：Player_A", "消息：绑定成功"])
        self.assertEqual(self.peer().calls.count("reserve"), 1)
        self.assertEqual(self.center.active_snapshot(ENV, GROUP, USER)[0]["revision"], "1")

    def test_prefix_ambiguity_is_detected_only_among_authorized_operations(self):
        self.execute()
        original = self.operation()
        # A real second normalized operation with the same visible prefix.
        prefix = original["operation_id"][:8]
        operation_id = prefix + "-0000-4000-8000-000000000000"
        self.center.prepare_unbind(operation_id=operation_id, request_key="e" * 64, environment_id=ENV, group_id=GROUP,
            actor_kind="qq_member", actor_id=OTHER, target_user_id=OTHER, kind="unbind_game",
            targets=[{"game_key": "player_b", "expected_revision": "1"}], policy_revision="2",
            authorization={"scope": "self", "policy_revision": "2"}, target_server_ids=[self.group["servers"][0]["server_id"]])
        self.assertEqual(self.center.resolve_operation(ENV, GROUP, prefix, requester=USER)["operation_id"], original["operation_id"])
        with self.assertRaises(bindings.BindingError):
            self.center.resolve_operation(ENV, GROUP, prefix, requester=USER, administrator=True)

    def test_budget_rejects_seventh_attempt_without_growing_unbounded(self):
        self.peer().valid = False
        for _ in range(6):
            self.execute()
        before = self.opens
        self.assertIn("频繁", str(self.execute()))
        self.assertEqual(self.opens, before)
        self.assertEqual(len(self.commands.budget.entries), 3)

    def test_settings_rotation_stops_existing_session_before_network_or_center_access(self):
        session = self.host.open(self.event)
        self.unchanged = False
        with self.assertRaises(bindings.BindingError):
            session.peer(self.group["servers"][0])
        self.assertEqual(self.peers, {})

    def test_group_center_switch_off_uses_local_without_loading_center_settings(self):
        policy = dict(self.group["policy"], use_central_db=False)
        self.update({"policy": policy})
        before = self.opens
        session = self.host.open(self.event)
        self.assertEqual((session.settings.storage_mode, session.settings.connection), ("local", None))
        self.assertIsInstance(session.central, host_module.UnselectedAuthority)
        self.assertEqual(self.opens, before)

    def test_public_hidden_target_is_not_probed_but_remains_a_fixed_sync_target(self):
        self.update({"servers": self.group["servers"] + [prior.server("hidden", hidden=True)]})
        tags = self.tag_map()
        with patch.object(commands, "tag_for_server", tags.get):
            self.execute(arguments=tags[self.group["servers"][0]["server_id"]] + "1234")
        self.assertEqual(len(self.operation()["intent"]["target_server_ids"]), 2)
        self.assertEqual(self.peer(1).calls, [])

    def test_malformed_arguments_are_rejected_before_settings_or_dependencies(self):
        for command, value in (("bind", "123456 -s one -s two"), ("bind", "１２３４５６"),
                               ("unbind", "QQ 123456"), ("operation", "%%%%%%%% retry"),
                               ("check", "Player_A extra")):
            self.execute(command, value)
        self.assertEqual(self.opens, 0)

    def test_unexpected_private_exception_is_not_echoed(self):
        self.host.settings_source = lambda _: (_ for _ in ()).throw(RuntimeError("SYNTHETIC_PRIVATE_MATERIAL"))
        lines = self.execute()
        self.assertNotIn("SYNTHETIC_PRIVATE_MATERIAL", str(lines))
        self.assertNotIn("123456", str(lines))


class SettingsTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="official-settings-synthetic-")
        self.addCleanup(self.temp.cleanup)
        self.groups = core.OfficialStore(self.temp.name)
        self.addCleanup(self.groups.close)
        self.host = host_module.OfficialBindingHost(self.groups, lambda: prior.SELECTION)
        self.path = Path(self.temp.name) / ENV / "center_settings.json"
        self.data = dict(schema_version=1, environment_id=ENV, enabled=True, storage_mode="hybrid", connection=center_tests.settings())

    def write(self):
        core.atomic_json(self.path, self.data)

    def test_missing_disabled_wrong_environment_and_unsupported_modes_fail_closed(self):
        with self.assertRaises(bindings.BindingError): self.host._settings(ENV)
        for key, value in (("enabled", False), ("environment_id", prior.OTHER_ENV), ("storage_mode", "unsupported"),
                           ("schema_version", True), ("connection", {})):
            before = deepcopy(self.data)
            self.data[key] = value
            self.write()
            with self.assertRaises(bindings.BindingError): self.host._settings(ENV)
            self.data = before

    def test_valid_explicit_file_is_bound_to_its_metadata_and_never_prints_connection(self):
        self.write()
        settings = self.host._settings(ENV)
        self.assertTrue(settings.unchanged())
        self.assertNotIn("SYNTHETIC_DB_USER", repr(settings))
        self.data["enabled"] = False
        self.write()
        self.assertFalse(settings.unchanged())
        self.data.update(enabled=True,storage_mode="local",connection=None)
        self.write()
        self.assertEqual(self.host._settings(ENV).storage_mode,"local")

    def test_duplicate_json_key_is_not_accepted(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text('{"enabled":true,"enabled":false}', encoding="utf-8")
        with self.assertRaises(bindings.BindingError): self.host._settings(ENV)

    def test_missing_file_uses_global_defaults_and_revalidates(self):
        snapshot = dict(enabled=True, storage_mode="hybrid", connection=center_tests.settings())
        host = host_module.OfficialBindingHost(
            self.groups, lambda: prior.SELECTION, center_defaults=lambda: deepcopy(snapshot))
        settings = host._settings(ENV)
        self.assertEqual((settings.storage_mode, settings.server_modes), ("hybrid", {}))
        self.assertEqual(settings.connection["host"], center_tests.settings()["host"])
        self.assertTrue(settings.unchanged())
        snapshot["enabled"] = False
        self.assertFalse(settings.unchanged())

    def test_global_local_mode_needs_no_connection(self):
        host = host_module.OfficialBindingHost(
            self.groups, lambda: prior.SELECTION,
            center_defaults=lambda: {"enabled": True, "storage_mode": "local", "connection": None})
        settings = host._settings(ENV)
        self.assertEqual((settings.storage_mode, settings.connection), ("local", None))

    def test_invalid_explicit_file_never_falls_back_to_global_defaults(self):
        self.data["storage_mode"] = "unsupported"
        self.write()
        host = host_module.OfficialBindingHost(
            self.groups, lambda: prior.SELECTION,
            center_defaults=lambda: dict(enabled=True, storage_mode="hybrid",
                                         connection=center_tests.settings()))
        with self.assertRaises(bindings.BindingError):
            host._settings(ENV)


class RuntimeIngressTests(unittest.IsolatedAsyncioTestCase):
    async def test_registered_runtime_command_calls_worker_and_replayed_event_does_not_repeat(self):
        fixture = prior.RuntimeTests("test_setup_code_creates_group_and_help_only_before_activation")
        fixture.setUp()
        self.addCleanup(fixture.temp.cleanup)
        self.addCleanup(fixture.store.close)
        runtime = fixture.make_runtime()
        self.addCleanup(runtime._original_store.close)
        _, group = fixture.approve()
        fixture.store.update(ENV, group["config_id"], group["revision"], {"enabled": True, "servers": [prior.server()]})
        calls = []
        def execute(scope, command, arguments):
            calls.append(command)
            return "", ["✅ 绑定成功！", "游戏ID：Player_A", "消息：绑定成功"]
        runtime.binding_commands = SimpleNamespace(execute=execute)
        event = prior.Event("/mc bind 123456 -s one")
        await runtime.handle(event)
        await runtime.handle(event)
        self.assertEqual(calls, ["bind"])
        self.assertEqual(len(event.sent), 1)
        self.assertEqual(event.sent[0][1], "✅ 绑定成功！\n游戏ID：Player_A\n消息：绑定成功")
        self.assertNotIn("第 1/1 页", event.sent[0][1])
        self.assertNotIn("123456", event.sent[0][1])
        self.assertFalse(runtime.state(ENV)["binding_ready"])

    async def test_official_chinese_binding_alias_preserves_explicit_server(self):
        # Extract one method only; never import the framework/plugin main module.
        tree = ast.parse((prior.ROOT / "main.py").read_text(encoding="utf-8-sig"))
        cls = next(node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == "MCWatcher")
        method = deepcopy(next(node for node in cls.body if isinstance(node, ast.AsyncFunctionDef) and node.name == "bind_command"))
        pattern = method.decorator_list[0].args[0].value
        self.assertIsNotNone(re.fullmatch(pattern, "/绑定 123456 -s one"))
        method.decorator_list = []
        calls = []
        async def handle(event):
            calls.append(event.message_str)
            if False: yield None
        namespace = {"AstrMessageEvent": prior.Event, "platform_activation": SimpleNamespace(accepts=lambda _: True),
                     "handle_mc_command": handle}
        exec(compile(ast.fix_missing_locations(ast.Module(body=[method], type_ignores=[])), "<synthetic-alias>", "exec"), namespace)
        event = prior.Event("/绑定 123456 -s one")
        _ = [item async for item in namespace["bind_command"](None, event)]
        self.assertEqual(calls, ["/mc bind 123456 -s one"])
        old = prior.Event("/绑定 123456 -s one", platform="aiocqhttp")
        _ = [item async for item in namespace["bind_command"](None, old)]
        # 两个平台都支持显式选服，OneBot 不再丢弃 -s。
        self.assertEqual(calls, ["/mc bind 123456 -s one", "/mc bind 123456 -s one"])

    async def test_binding_alias_with_display_mention_preserves_arguments(self):
        calls = []
        async def handle(event):
            calls.append(event.message_str)
            if False: yield None
        pattern, alias = binding_alias(handle)
        for platform in ("qq_official", "qq_official_webhook", "aiocqhttp"):
            for text in ("@SyntheticBot /绑定 123456 -s one", "  /绑定 123456 -s one  ", "绑定123456 -s one"):
                with self.subTest(platform=platform, text=text):
                    self.assertIsNotNone(re.fullmatch(pattern, text))
                    _ = [item async for item in alias(None, prior.Event(text, platform=platform))]
                    self.assertEqual(calls[-1], "/mc bind 123456 -s one")
            for text in ("@SyntheticBot /绑定 K7M2QX -s one", "/绑定 h2k7m2 -s one", "绑定K7M2QX"):
                with self.subTest(platform=platform, text=text):
                    self.assertIsNotNone(re.fullmatch(pattern, text))
                    _ = [item async for item in alias(None, prior.Event(text, platform=platform))]
                    self.assertTrue(calls[-1].startswith("/mc bind "))
                    self.assertIn(calls[-1].split()[2], ("K7M2QX", "h2k7m2"))
        for text in ("/绑定帮助", "/绑定状态", "/bindcheck", "/bindhelp", "聊天里提到 /绑定 123456"):
            self.assertIsNone(re.fullmatch(pattern, text))

    async def test_malformed_binding_alias_reaches_usage_validation(self):
        calls = []
        async def handle(event):
            calls.append(event.message_str)
            if False: yield None
        pattern, alias = binding_alias(handle)
        for text in ("/绑定 1234567", "/绑定 ABCU12", "/绑定 123456 -s", "/绑定 -s one"):
            self.assertIsNotNone(re.fullmatch(pattern, text))
            _ = [item async for item in alias(None, prior.Event(text))]
        self.assertEqual(calls, ["/mc bind 1234567", "/mc bind ABCU12", "/mc bind 123456 -s", "/mc bind -s one"])

    async def test_display_mention_never_bypasses_activation_or_wakeup(self):
        calls = []
        async def handle(event):
            calls.append(event.message_str)
            if False: yield None
        _, alias = binding_alias(handle)
        event = prior.Event("@SyntheticBot /绑定 123456 -s one")
        event.is_at_or_wake_command = False
        event.plain_result = lambda text: text
        replies = [item async for item in alias(None, event)]
        self.assertEqual(len(replies), 1)
        self.assertIn("请用 QQ 的 @ 功能", replies[0])
        self.assertNotIn("123456", replies[0])
        self.assertNotIn("SyntheticBot", replies[0])
        onebot = prior.Event("@SyntheticBot /绑定 123456 -s one", platform="aiocqhttp")
        onebot.is_at_or_wake_command = False
        self.assertEqual([item async for item in alias(None, onebot)], [])
        _, inactive = binding_alias(handle, accepts=lambda _: False)
        _ = [item async for item in inactive(None, prior.Event("@SyntheticBot /绑定 123456 -s one"))]
        self.assertEqual(calls, [])
