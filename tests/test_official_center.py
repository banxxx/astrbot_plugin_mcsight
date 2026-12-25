"""No real MySQL/credentials: shared synthetic metadata and fake DB-API only."""
from copy import deepcopy
import json
from pathlib import Path
import re
import sys
from types import ModuleType
import unittest
from unittest import mock

import test_official_bindings as prior

center = prior.prior.module("official_center")
bindings = prior.bindings_module
ROOT = Path(__file__).resolve().parents[1]
FIXTURE = json.loads((ROOT / "tests" / "fixtures" / "official_center_v1.json").read_text(encoding="utf-8"))
assert FIXTURE["synthetic"] is True


class Cursor:
    def __init__(self, *, metadata=None, failure=None, operation=None, tuples=False):
        self.metadata = deepcopy(metadata or FIXTURE["metadata"])
        self.failure, self.operation, self.tuples = failure, operation, tuples
        self.statements, self.rows, self.description, self.closed = [], [], [], False
    def execute(self, sql, values=()):
        self.statements.append((sql, values))
        if self.failure and self.failure[0] in sql:
            raise RuntimeError(self.failure[1], "SYNTHETIC_PRIVATE_CONNECTOR_TEXT")
        key = {center.SESSION_SQL: "session", center.TABLE_SQL: "tables",
               center.COLUMN_SQL: "columns", center.INDEX_SQL: "indexes"}.get(sql)
        self.rows = ([deepcopy(self.metadata[key])] if key == "session" else deepcopy(self.metadata[key])) if key else []
        if " WHERE operation_id=" in sql and sql.startswith("SELECT operation_id"):
            self.rows = [deepcopy(self.operation)] if self.operation else []
        if self.tuples and self.rows:
            names = list(self.rows[0])
            self.description = [(name,) for name in names]
            self.rows = [tuple(row[name] for name in names) for row in self.rows]
    def fetchmany(self, count):
        result, self.rows = self.rows[:count], self.rows[count:]
        return result
    def fetchall(self):
        result, self.rows = self.rows, []
        return result
    def fetchone(self):
        values = self.fetchmany(1)
        return values[0] if values else None
    def close(self): self.closed = True


class Connection:
    def __init__(self, cursor=None, *, commit_error=False):
        self.cur = cursor or Cursor()
        self.commits = self.rollbacks = self.begins = 0
        self.closed, self.commit_error = False, commit_error
        self.pings = 0
    def ping(self, reconnect=False):
        assert reconnect is False
        self.pings += 1
    def cursor(self): return self.cur
    def begin(self): self.begins += 1
    def commit(self):
        self.commits += 1
        if self.commit_error: raise TimeoutError("SYNTHETIC_PRIVATE_ACK_LOST")
    def rollback(self): self.rollbacks += 1
    def close(self): self.closed = True


def settings():
    return dict(host="db.example.invalid", port=4000, database="synthetic_official",
                user="SYNTHETIC_DB_USER", password="SYNTHETIC_NOT_A_REAL_PASSWORD", ssl_ca="SYNTHETIC_PUBLIC_CA.pem")


def connector(connect):
    stub = ModuleType("pymysql")
    stub.connect = connect
    return mock.patch.dict(sys.modules, {"pymysql": stub})


class CenterAdapterTests(unittest.TestCase):
    def assertCode(self, code, action):
        with self.assertRaises(bindings.BindingError) as error:
            action()
        self.assertEqual(error.exception.code, code)
        self.assertNotIn("SYNTHETIC_PRIVATE", str(error.exception))

    def tidb_metadata(self):
        value = deepcopy(FIXTURE["metadata"])
        # TiDB declares information_schema.STATISTICS.NON_UNIQUE as varchar(1).
        for row in value["indexes"]:
            row["non_unique"] = str(row["non_unique"])
        return value

    def test_tidb_string_index_metadata_passes_checked_warehouse(self):
        for tuples in (True, False):
            row = FIXTURE["operations"][3]["row"]
            connection = Connection(Cursor(metadata=self.tidb_metadata(), operation=row, tuples=tuples))
            store = center.CheckedOfficialBindings(lambda: connection)
            result = store.get_operation(prior.ENV, prior.OP_A, group_id=prior.GROUP)
            self.assertEqual(result["state"], "COMMITTED")
            self.assertEqual(connection.commits, 1)

    def test_schema_accepts_digit_string_index_positions(self):
        value = self.tidb_metadata()
        for row in value["indexes"]:
            row["seq_in_index"] = str(row["seq_in_index"])
        center.validate_schema(**value)

    def test_schema_rejects_malformed_or_overflowing_index_integers(self):
        for field in ("non_unique", "seq_in_index"):
            for wrong in (None, True, False, 1.5, 1.0, 18446744073709551616,
                          "", "-1", "+1", " 1", "1 ", "1.0", "1e0", "\u0661",
                          "9223372036854775808", "18446744073709551616"):
                with self.subTest(field=field, wrong=wrong):
                    value = self.tidb_metadata()
                    value["indexes"][0][field] = wrong
                    self.assertCode("SCHEMA_MISMATCH", lambda: center.validate_schema(**value))

    def test_tidb_metadata_still_rejects_index_drift(self):
        for change in (
            lambda m: m["indexes"][0].update(non_unique="1"),
            lambda m: m["indexes"][0].update(non_unique="2"),
            lambda m: m["indexes"][0].update(seq_in_index="0"),
            lambda m: m["indexes"][0].update(sub_part=8),
            lambda m: m["indexes"][0].update(column_name="qq"),
            lambda m: m["indexes"].pop(),
            lambda m: m["indexes"].append(dict(table_name=center.TABLES[0], index_name="bad_unique_user",
                non_unique="0", seq_in_index="1", column_name="qq", sub_part=None))):
            value = self.tidb_metadata(); change(value)
            self.assertCode("SCHEMA_MISMATCH", lambda: center.validate_schema(**value))

    def test_shared_schema_and_canonical_bytes_match_fixture(self):
        self.assertEqual(center.schema_spec(), FIXTURE["schema_spec"])
        for case in FIXTURE["canonical_cases"]:
            with self.subTest(case=case["name"]):
                self.assertEqual(bindings.canonical_intent_json(case["intent"]), case["canonical"])
                self.assertEqual(bindings.payload_hash(case["intent"]), case["payload_hash"])
        codec = FIXTURE["codec"]
        self.assertEqual(bindings.canonical_intent_json(codec["value"]), codec["canonical"])
        self.assertEqual(bindings.payload_hash(codec["value"]), codec["payload_hash"])

    def test_canonical_rejects_numbers_bools_surrogates_and_non_ascii_keys(self):
        for value in ({"revision": 1}, {"revision": True}, {"text": "\ud800"}, {"字段": "synthetic"}):
            with self.subTest(value=repr(value)):
                self.assertCode("INVALID_INPUT", lambda: bindings.payload_hash(value))
        with self.assertRaises(prior.core.OfficialError):
            prior.core.identifier("SYNTHETIC_\udfff")

    def test_all_shared_persisted_operations_pass_original_warehouse_validation(self):
        for operation in FIXTURE["operations"]:
            with self.subTest(operation=operation["name"]):
                bindings.OfficialBindings._validate_operation(deepcopy(operation["row"]))

    def test_schema_rejects_identity_collation_and_unsigned_or_precision_drift(self):
        for field, attribute, wrong in (("group_id", "collation_name", "utf8mb4_general_ci"),
                                        ("revision", "column_type", "bigint"),
                                        ("bind_time", "datetime_precision", 0),
                                        ("qq", "is_nullable", "YES")):
            value = deepcopy(FIXTURE["metadata"])
            next(row for row in value["columns"] if row["table_name"] == center.TABLES[0] and row["column_name"] == field)[attribute] = wrong
            with self.subTest(field=field): self.assertCode("SCHEMA_MISMATCH", lambda: center.validate_schema(**value))

    def test_schema_rejects_missing_table_columns_indexes_and_views(self):
        for change in (lambda m: m["tables"].pop(), lambda m: m["columns"].pop(),
                       lambda m: m["indexes"].pop(), lambda m: m["tables"][0].update(table_type="VIEW")):
            value = deepcopy(FIXTURE["metadata"]); change(value)
            self.assertCode("SCHEMA_MISMATCH", lambda: center.validate_schema(**value))

    def test_schema_rejects_extra_unique_user_index_prefix_and_wrong_key_order(self):
        for change in (
            lambda m: m["indexes"].append(dict(table_name=center.TABLES[0], index_name="bad_unique_user",
                non_unique=0, seq_in_index=1, column_name="qq", sub_part=None)),
            lambda m: m["indexes"][1].update(sub_part=8),
            lambda m: m["indexes"][1].update(column_name="qq")):
            value = deepcopy(FIXTURE["metadata"]); change(value)
            self.assertCode("SCHEMA_MISMATCH", lambda: center.validate_schema(**value))

    def test_schema_allows_extra_nonunique_index_and_mysql_integer_display_width(self):
        value = deepcopy(FIXTURE["metadata"])
        value["columns"][0]["column_type"] = "bigint(20) unsigned"
        value["indexes"].append(dict(table_name=center.TABLES[0], index_name="extra_lookup", non_unique=1,
                                      seq_in_index=1, column_name="updated_at", sub_part=None))
        center.validate_schema(**value)

    def test_schema_rejects_non_strict_session_and_non_utc(self):
        for session in (dict(sql_mode="NO_ENGINE_SUBSTITUTION", time_zone="+00:00"),
                        dict(sql_mode="STRICT_ALL_TABLES", time_zone="SYSTEM")):
            value = deepcopy(FIXTURE["metadata"]); value["session"] = session
            self.assertCode("SCHEMA_MISMATCH", lambda: center.validate_schema(**value))

    def test_schema_rejects_connection_charset_that_cannot_preserve_identity(self):
        value = deepcopy(FIXTURE["metadata"])
        value["session"]["character_set_connection"] = "utf8mb3"
        self.assertCode("SCHEMA_MISMATCH", lambda: center.validate_schema(**value))

    def test_preflight_uses_only_metadata_zero_rows_and_explain_without_analyze(self):
        for tuples in (True, False):
            cursor = Cursor(tuples=tuples)
            center.inspect_center(cursor)
            statements = [sql for sql, values in cursor.statements]
            self.assertEqual(sum(sql.startswith("EXPLAIN ") for sql in statements), 4)
            self.assertTrue(all(sql.startswith(("SELECT ", "EXPLAIN ")) for sql in statements))
            self.assertFalse(any("ANALYZE" in sql or "FROM bindings " in sql for sql in statements))
            self.assertTrue(all("WHERE 1=0" in sql for sql in statements if sql.startswith("SELECT ") and "FROM bindings_" in sql))

    def test_readonly_preflight_does_not_request_write_permission(self):
        cursor = Cursor()
        center.inspect_center(cursor, write_access=False)
        self.assertFalse(any(sql.startswith("EXPLAIN") for sql, _ in cursor.statements))

    def test_checked_warehouse_rejects_before_business_query_and_rolls_back(self):
        value = deepcopy(FIXTURE["metadata"]); value["tables"].pop()
        connection = Connection(Cursor(metadata=value))
        store = center.CheckedOfficialBindings(lambda: connection)
        self.assertCode("SCHEMA_MISMATCH", lambda: store.get_operation(prior.ENV, prior.OP_A, group_id=prior.GROUP))
        self.assertEqual((connection.commits, connection.rollbacks), (0, 1))
        self.assertTrue(connection.closed and connection.cur.closed)
        self.assertFalse(any("WHERE operation_id=" in sql for sql, _ in connection.cur.statements))

    def test_privilege_failure_is_safe_and_never_retried(self):
        connection = Connection(Cursor(failure=("EXPLAIN INSERT", 1142)))
        calls = []
        store = center.CheckedOfficialBindings(lambda: calls.append(True) or connection)
        self.assertCode("UNAUTHORIZED", lambda: store.get_operation(prior.ENV, prior.OP_A, group_id=prior.GROUP))
        self.assertEqual(len(calls), 1)
        self.assertEqual(connection.commits, 0)

    def test_unsupported_explain_does_not_silently_skip_permission_gate(self):
        connection = Connection(Cursor(failure=("EXPLAIN INSERT", 1235)))
        store = center.CheckedOfficialBindings(lambda: connection)
        self.assertCode("NOT_SUPPORTED", lambda: store.get_operation(prior.ENV, prior.OP_A, group_id=prior.GROUP))
        self.assertEqual((connection.commits, connection.rollbacks), (0, 1))

    def test_checked_warehouse_success_preserves_operation_and_unknown_commit(self):
        row = FIXTURE["operations"][3]["row"]
        connection = Connection(Cursor(operation=row))
        store = center.CheckedOfficialBindings(lambda: connection)
        result = store.get_operation(prior.ENV, prior.OP_A, group_id=prior.GROUP)
        self.assertEqual((result["state"], result["payload_hash"]), ("COMMITTED", row["payload_hash"]))
        connection = Connection(Cursor(operation=row), commit_error=True)
        store = center.CheckedOfficialBindings(lambda: connection)
        self.assertCode("RESULT_UNKNOWN", lambda: store.get_operation(prior.ENV, prior.OP_A, group_id=prior.GROUP))
        self.assertEqual(connection.commits, 1)

    def test_checked_warehouse_caches_successful_preflight_for_short_ttl(self):
        row = FIXTURE["operations"][3]["row"]
        connection = Connection(Cursor(operation=row))
        store = center.CheckedOfficialBindings(lambda: connection)
        store.get_operation(prior.ENV, prior.OP_A, group_id=prior.GROUP)
        first = list(connection.cur.statements)
        connection.cur.statements.clear()
        store.get_operation(prior.ENV, prior.OP_A, group_id=prior.GROUP)
        second = list(connection.cur.statements)
        self.assertTrue(any(sql == center.SESSION_SQL for sql, _ in first))
        self.assertTrue(any(sql == center.SESSION_SQL for sql, _ in second) is False)
        self.assertTrue(all(not sql.startswith("EXPLAIN ") for sql, _ in second))
        self.assertTrue(any("FROM bindings_qqofficial_ops" in sql for sql, _ in second))
        # 失败不进入缓存：新 store 首次核验失败后仍会继续拒绝。
        bad = Connection(Cursor(metadata=deepcopy(FIXTURE["metadata"])))
        bad.cur.metadata["tables"].pop()
        failed = center.CheckedOfficialBindings(lambda: bad)
        self.assertCode("SCHEMA_MISMATCH", lambda: failed.get_operation(prior.ENV, prior.OP_A, group_id=prior.GROUP))
        self.assertCode("SCHEMA_MISMATCH", lambda: failed.get_operation(prior.ENV, prior.OP_A, group_id=prior.GROUP))

    def test_factory_does_not_read_settings_while_inactive(self):
        def forbidden(): raise AssertionError("must not read any settings")
        factory = center.OfficialMySQLFactory(forbidden, lambda: False, connect_once=forbidden)
        self.assertCode("NOT_SUPPORTED", factory)

    def test_factory_single_connect_tls_deadlines_and_no_option_file(self):
        calls, connection = [], Connection()
        config = settings()
        factory = center.OfficialMySQLFactory(lambda: config, lambda: True,
            connect_once=lambda **options: calls.append(options) or connection)
        self.assertIs(factory(), connection)
        self.assertEqual(len(calls), 1)
        options = calls[0]
        self.assertEqual([options[k] for k in ("connect_timeout", "read_timeout", "write_timeout")],
                         [center.CONNECT_TIMEOUT, center.CONNECT_IO_TIMEOUT, center.CONNECT_IO_TIMEOUT])
        self.assertLessEqual(center.CONNECT_TIMEOUT, 5)
        self.assertLessEqual(center.CONNECT_IO_TIMEOUT, 5)
        self.assertGreaterEqual(center.QUERY_TIMEOUT, 10)
        self.assertEqual(connection._read_timeout, center.QUERY_TIMEOUT)
        self.assertEqual(connection._write_timeout, center.QUERY_TIMEOUT)
        self.assertGreaterEqual(center.CONNECT_ATTEMPTS, 3)
        self.assertTrue(options["ssl_verify_cert"] and options["ssl_verify_identity"])
        self.assertFalse(options["autocommit"] or options["local_infile"])
        self.assertEqual(connection.cur.statements, [("SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ", ())])
        self.assertNotIn("read_default_file", options)
        self.assertEqual(config, settings())

    def test_factory_rejects_url_failover_or_option_file_before_connect(self):
        for change in (dict(read_default_file="SYNTHETIC_FORBIDDEN.ini"),
                       dict(host="db.example.invalid,other.example.invalid"), dict(port=True), dict(database="bad?options")):
            config = settings(); config.update(change); calls = []
            factory = center.OfficialMySQLFactory(lambda: config, lambda: True,
                connect_once=lambda **options: calls.append(options))
            self.assertCode("DB_UNAVAILABLE", factory)
            self.assertEqual(calls, [])

    def test_factory_closes_if_instance_stops_during_open_and_sanitizes_auth_failure(self):
        active, connection = iter((True, True, False)), Connection()
        factory = center.OfficialMySQLFactory(settings, lambda: next(active), connect_once=lambda **_: connection)
        self.assertCode("NOT_SUPPORTED", factory)
        self.assertTrue(connection.closed)
        calls = []
        def fail(**options):
            calls.append(True)
            raise RuntimeError(1045, "SYNTHETIC_PRIVATE_PASSWORD")
        with self.assertLogs(center.logger, level="WARNING") as logs:
            self.assertCode("UNAUTHORIZED", center.OfficialMySQLFactory(settings, lambda: True, connect_once=fail))
        self.assertEqual(len(calls), 1)
        joined = "\n".join(logs.output)
        self.assertNotIn("db.example.invalid", joined)
        self.assertIn("error=RuntimeError errno=1045", joined)
        self.assertIn("reason=other", joined)
        self.assertNotIn("SYNTHETIC_PRIVATE_PASSWORD", joined)

    def test_connection_failure_reason_is_classified_without_leaking_address(self):
        for detail, reason in (("Can't connect to MySQL server on 'SYNTHETIC_HOST' ([Errno 111] Connection refused)", "refused"),
                               ("Can't connect to MySQL server on 'SYNTHETIC_HOST' (timed out)", "timeout"),
                               ("SSL: CERTIFICATE_VERIFY_FAILED SYNTHETIC_HOST", "tls"),
                               ("Lost connection to MySQL server during query SYNTHETIC_HOST", "connection_lost")):
            calls = []
            def fail(**options):
                calls.append(True)
                raise RuntimeError(2003, detail)
            with mock.patch.object(center.time, "sleep", lambda *_: None):
                with self.assertLogs(center.logger, level="WARNING") as logs:
                    self.assertCode("DB_UNAVAILABLE", center.OfficialMySQLFactory(settings, lambda: True, connect_once=fail))
            self.assertEqual(len(calls), center.CONNECT_ATTEMPTS)
            joined = "\n".join(logs.output)
            self.assertIn("reason=" + reason, joined)
            self.assertNotIn("db.example.invalid", joined)
            self.assertNotIn("SYNTHETIC_HOST", joined)

    def test_factory_retries_transient_connect_failure_then_succeeds(self):
        calls, delays, connection = [], [], Connection()
        def connect(**options):
            calls.append(options)
            if len(calls) < 3:
                raise RuntimeError(2003, "timed out")
            return connection
        factory = center.OfficialMySQLFactory(settings, lambda: True, connect_once=connect)
        with mock.patch.object(center.time, "sleep", delays.append):
            self.assertIs(factory(), connection)
        self.assertEqual(len(calls), 3)
        self.assertEqual(len(delays), 2)
        self.assertFalse(connection.closed)

    def test_factory_does_not_retry_non_transient_connect_failure(self):
        calls = []
        def fail(**options):
            calls.append(True)
            raise RuntimeError(1045, "denied")
        with mock.patch.object(center.time, "sleep", lambda *_: self.fail("must not sleep")):
            self.assertCode("UNAUTHORIZED", center.OfficialMySQLFactory(settings, lambda: True, connect_once=fail))
        self.assertEqual(len(calls), 1)

    def test_factory_reuses_idle_connection_without_new_tcp_connect(self):
        connections, connects = [], []
        def connect(**options):
            connects.append(options)
            connection = Connection()
            connections.append(connection)
            return connection
        factory = center.OfficialMySQLFactory(settings, lambda: True)
        with connector(connect):
            first = factory()
            first.commit()
            first.close()
            second = factory()
            second.rollback()
            second.close()
        self.assertEqual(len(connects), 1)
        self.assertEqual(len(connections), 1)
        self.assertEqual(connections[0].pings, 0)
        self.assertFalse(connections[0].closed)

    def test_shared_pool_reuses_connection_across_factory_instances(self):
        connects, connections = [], []
        def connect(**options):
            connects.append(options)
            connection = Connection()
            connections.append(connection)
            return connection
        pool = center._ConnectionPool()
        with connector(connect):
            first_factory = center.OfficialMySQLFactory(settings, lambda: True, pool=pool)
            first = first_factory()
            first.commit()
            first.close()
            second_factory = center.OfficialMySQLFactory(settings, lambda: True, pool=pool)
            second = second_factory()
            second.close()
        self.assertEqual(len(connects), 1)
        self.assertEqual(len(connections), 1)
        self.assertFalse(connections[0].closed)
        pool.close_all()
        self.assertTrue(connections[0].closed)

    def test_factory_discards_broken_connection_and_opens_new_one(self):
        connections, connects = [], []
        def connect(**options):
            connects.append(options)
            connection = Connection()
            connections.append(connection)
            return connection
        factory = center.OfficialMySQLFactory(settings, lambda: True)
        with connector(connect):
            first = factory()
            first._connection.commit_error = True
            with self.assertRaises(TimeoutError):
                first.commit()
            first.close()
            second = factory()
            second.close()
        self.assertEqual(len(connects), 2)
        self.assertTrue(connections[0].closed)
        self.assertFalse(connections[1].closed)

    def test_bind_reuses_connection_across_transactions_and_releases_it_for_recovery(self):
        options = settings()
        pool = center._ConnectionPool()
        self.addCleanup(pool.close_all)
        active = True
        factory = center.OfficialMySQLFactory(lambda: options, lambda: active, pool=pool)
        recovery = center.OfficialMySQLFactory(lambda: options, lambda: True, pool=pool)
        first, other = Connection(), Connection()
        with connector(mock.Mock(side_effect=[first, other])):
            with factory.binding_session():
                tx = factory()
                tx.begin()
                tx.commit()
                tx.close()
                with mock.patch.object(center, "WAIT_FOR_IDLE_TIMEOUT", 0):
                    background = recovery()
                self.assertIs(background._connection, other)
                background.close()
                tx = factory()
                self.assertIs(tx._connection, first)
                tx.close()
                active = False
                self.assertCode("NOT_SUPPORTED", factory)
            reused = recovery()
            self.assertIs(reused._connection, first)
            reused.close()

    def test_manual_ddl_matches_contract_and_never_touches_old_table(self):
        sql = (ROOT / "sql" / "qq_official_v1.sql").read_text(encoding="utf-8")
        fence = chr(96) * 3
        contract = (ROOT / "docs" / "QQ_OFFICIAL_IMPLEMENTATION_CONTRACT.md").read_text(encoding="utf-8")
        section = contract.split("## 附录 C：", 1)[1].split(fence + "sql\n", 1)[1].split(fence, 1)[0]
        self.assertTrue(sql.replace("IF NOT EXISTS ", "").endswith(section))
        self.assertEqual(re.findall(r"^CREATE TABLE IF NOT EXISTS (\w+)", sql, re.M), list(center.TABLES))
        self.assertFalse(re.search(r"^(?:USE|ALTER|DROP|DELETE|INSERT|UPDATE)\b", sql, re.M | re.I))


if __name__ == "__main__":
    unittest.main()
