"""Explicit MySQL/TiDB connection and schema boundary; no config/data at import.

Only the owner may supply settings. Nothing searches environment variables,
option files, the old OneBot pool, user profiles, or a default database.
"""
from contextlib import contextmanager
import re
import threading
import time

from astrbot.api import logger

from .official_bindings import BindingError, OfficialBindings

TABLES = ("bindings_qqofficial", "bindings_qqofficial_ops")
# TiDB Serverless 跨境 TCP 建连偶发丢包/超时：单次 TCP 尝试用较短超时，
# 在建连阶段做有限重试；业务 SQL 本身仍不重放。查询超时单独放宽，避免
# 首次 SET SESSION / 事务查询被误判为 2013。
CONNECT_TIMEOUT = 3
# PyMySQL 的 connect_timeout 只限制 TCP connect，TLS/握手/初始化命令使用
# read/write_timeout。握手阶段先收紧，避免一次丢包把命令拖到 15 秒；建连
# 成功后再把业务查询超时放宽到 QUERY_TIMEOUT。
CONNECT_IO_TIMEOUT = 5
QUERY_TIMEOUT = 15
CONNECT_ATTEMPTS = 3
CONNECT_RETRY_DELAYS = (0.25, 0.5)
MAX_IDLE_CONNECTIONS = 4
MAX_POOL_KEYS = 4
IDLE_PING_AFTER = 2.0
WAIT_FOR_IDLE_TIMEOUT = 0.5
PREFLIGHT_TTL = 60.0
TRANSIENT_CONNECT_ERRNOS = {1040, 2002, 2003, 2006, 2013}
SESSION_SQL = ("SELECT @@SESSION.sql_mode AS sql_mode, @@SESSION.time_zone AS time_zone,"
               " @@SESSION.character_set_connection AS character_set_connection")
TABLE_SQL = ("SELECT TABLE_NAME AS table_name, TABLE_TYPE AS table_type, ENGINE AS engine,"
             " TABLE_COLLATION AS table_collation FROM information_schema.TABLES"
             " WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME IN ('bindings_qqofficial','bindings_qqofficial_ops')")
COLUMN_SQL = ("SELECT TABLE_NAME AS table_name, COLUMN_NAME AS column_name, DATA_TYPE AS data_type,"
              " COLUMN_TYPE AS column_type, IS_NULLABLE AS is_nullable, CHARACTER_MAXIMUM_LENGTH AS char_length,"
              " COLLATION_NAME AS collation_name, DATETIME_PRECISION AS datetime_precision, EXTRA AS extra"
              " FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE()"
              " AND TABLE_NAME IN ('bindings_qqofficial','bindings_qqofficial_ops')")
INDEX_SQL = ("SELECT TABLE_NAME AS table_name, INDEX_NAME AS index_name, NON_UNIQUE AS non_unique,"
             " SEQ_IN_INDEX AS seq_in_index, COLUMN_NAME AS column_name, SUB_PART AS sub_part"
             " FROM information_schema.STATISTICS WHERE TABLE_SCHEMA=DATABASE()"
             " AND TABLE_NAME IN ('bindings_qqofficial','bindings_qqofficial_ops')")


def schema_spec():
    """Version-one shape, also compared against the Java synthetic fixture."""
    def col(kind, *, nullable=False, length=None, collation=None, auto=False):
        return dict(data_type=kind, unsigned=kind == "bigint", nullable=nullable,
                    char_length=length, collation_name=collation,
                    datetime_precision=6 if kind == "datetime" else None,
                    auto_increment=auto)
    def ascii_col(kind="char", length=36, nullable=False):
        return col(kind, nullable=nullable, length=length, collation="ascii_bin")
    def text_col(nullable=False):
        return col("varchar", nullable=nullable, length=64, collation="utf8mb4_bin")
    binding = dict(id=col("bigint", auto=True), environment_id=ascii_col(), group_id=text_col(),
        game_key=ascii_col("varchar", 16), game_id=text_col(), qq=text_col(),
        state=ascii_col("varchar", 16), revision=col("bigint"), last_operation_id=ascii_col(),
        bind_time=col("datetime"), updated_at=col("datetime"))
    operation = dict(operation_id=ascii_col(), environment_id=ascii_col(), group_id=text_col(),
        request_key=ascii_col(length=64), payload_hash=ascii_col(length=64),
        kind=ascii_col("varchar", 16), actor_kind=ascii_col("varchar", 16), actor_id=text_col(),
        target_user_id=text_col(), original_server_id=ascii_col(nullable=True),
        token_generation=ascii_col(nullable=True), reservation_id=ascii_col(nullable=True),
        policy_revision=col("bigint"), intent=col("json"), nickname_basis=col("json", nullable=True),
        state=ascii_col("varchar", 16), result_code=ascii_col("varchar", 32, True),
        effects=col("json"), followup=col("json"), next_attempt_at=col("datetime", nullable=True),
        created_at=col("datetime"), updated_at=col("datetime"))
    return {
        TABLES[0]: dict(columns=binding, indexes={
            "PRIMARY": [True, ["id"]],
            "uq_official_game": [True, ["environment_id", "group_id", "game_key"]],
            "ix_official_user": [False, ["environment_id", "group_id", "qq", "state"]]}),
        TABLES[1]: dict(columns=operation, indexes={
            "PRIMARY": [True, ["operation_id"]],
            "uq_official_request": [True, ["environment_id", "request_key"]],
            "uq_official_token": [True, ["environment_id", "original_server_id", "token_generation"]],
            "ix_official_pending": [False, ["environment_id", "state", "next_attempt_at"]],
            "ix_official_actor": [False, ["environment_id", "group_id", "actor_id", "created_at"]]})}


def _error_reason(error):
    """Classify connector failures without logging addresses or credentials."""
    text = " ".join(str(arg) for arg in error.args[1:]).lower()
    if any(word in text for word in ("ssl", "certificate", "tls")):
        return "tls"
    if "timed out" in text or "timeout" in text:
        return "timeout"
    if "refused" in text:
        return "refused"
    if ("unknown mysql server host" in text or "name or service not known" in text
            or "getaddrinfo" in text or "nodename" in text):
        return "dns"
    if "lost connection" in text:
        return "connection_lost"
    if "access denied" in text:
        return "auth"
    if "unknown database" in text:
        return "unknown_database"
    if "too many connections" in text:
        return "too_many_connections"
    if "can't connect" in text:
        return "connect_failed"
    return "other"


def _error_errno(error):
    value = error.args[0] if error.args else None
    return value if type(value) is int else None


def _transient_connect_error(error):
    errno = _error_errno(error)
    if errno in TRANSIENT_CONNECT_ERRNOS:
        return True
    return errno is None and isinstance(error, (TimeoutError, ConnectionError, OSError))


def _metadata_integer(value):
    """TiDB NON_UNIQUE is varchar(1); accept decimal integers without coercion."""
    if type(value) is int:
        number = value
    elif isinstance(value, str) and re.fullmatch(r"[0-9]+", value):
        number = int(value)
    else:
        raise ValueError
    if not 0 <= number <= 9223372036854775807:
        raise ValueError
    return number


def validate_schema(tables, columns, indexes, session):
    """Validate metadata only; no binding or operation rows are read here."""
    try:
        modes = set(session["sql_mode"].upper().split(","))
        if (not modes.intersection({"STRICT_ALL_TABLES", "STRICT_TRANS_TABLES"})
                or session["time_zone"] != "+00:00" or session["character_set_connection"] != "utf8mb4"):
            raise ValueError
        spec = schema_spec()
        if len(tables) != 2 or {row["table_name"] for row in tables} != set(TABLES):
            raise ValueError
        for row in tables:
            if (row["table_type"] != "BASE TABLE" or row["engine"].upper() != "INNODB"
                    or row["table_collation"] != "utf8mb4_bin"):
                raise ValueError
        seen = {name: {} for name in TABLES}
        for row in columns:
            table, name = row["table_name"], row["column_name"]
            if table not in seen or name in seen[table]:
                raise ValueError
            extra = row["extra"].lower().strip()
            if extra not in ("", "auto_increment"):
                raise ValueError
            if row["is_nullable"] not in ("YES", "NO"):
                raise ValueError
            seen[table][name] = dict(data_type=row["data_type"].lower(),
                unsigned=bool(re.search(r"\bunsigned\b", row["column_type"].lower())),
                nullable=row["is_nullable"] == "YES", char_length=row["char_length"],
                collation_name=row["collation_name"], datetime_precision=row["datetime_precision"],
                auto_increment=extra == "auto_increment")
        for table in TABLES:
            if seen[table] != spec[table]["columns"]:
                raise ValueError
        grouped = {name: {} for name in TABLES}
        for row in indexes:
            table, name = row["table_name"], row["index_name"]
            non_unique = _metadata_integer(row["non_unique"])
            seq = _metadata_integer(row["seq_in_index"])
            if table not in grouped or row["sub_part"] is not None or non_unique not in (0, 1):
                raise ValueError
            unique, parts = grouped[table].setdefault(name, [non_unique == 0, {}])
            if (unique != (non_unique == 0) or seq in parts or seq < 1
                    or row["column_name"] not in seen[table]):
                raise ValueError
            parts[seq] = row["column_name"]
        for table, definitions in grouped.items():
            actual = {}
            for name, (unique, parts) in definitions.items():
                if sorted(parts) != list(range(1, len(parts) + 1)):
                    raise ValueError
                actual[name] = [unique, [parts[i] for i in sorted(parts)]]
            required = spec[table]["indexes"]
            if any(actual.get(name) != value for name, value in required.items()):
                raise ValueError
            # An extra UNIQUE(qq), or any other extra unique key, breaks the contract.
            if any(value[0] for name, value in actual.items() if name not in required):
                raise ValueError
    except (KeyError, TypeError, ValueError, AttributeError):
        raise BindingError("SCHEMA_MISMATCH", "官方中心结构或会话设置不符合版本一契约。") from None


def _rows(cursor, sql, limit):
    cursor.execute(sql)
    values = cursor.fetchmany(limit + 1)
    if len(values) > limit:
        raise BindingError("SCHEMA_MISMATCH", "官方中心元数据超出预期范围。")
    return [dict(row) if isinstance(row, dict) else
            {field[0]: row[i] for i, field in enumerate(cursor.description)} for row in values]


def inspect_center(cursor, *, write_access=True):
    session = _rows(cursor, SESSION_SQL, 1)
    if len(session) != 1:
        raise BindingError("SCHEMA_MISMATCH", "官方中心会话核验失败。")
    validate_schema(_rows(cursor, TABLE_SQL, 2), _rows(cursor, COLUMN_SQL, 40),
                    _rows(cursor, INDEX_SQL, 200), session[0])
    for table, definition in schema_spec().items():
        columns = ",".join(definition["columns"])
        cursor.execute(f"SELECT {columns} FROM {table} WHERE 1=0")
        if write_access:
            # EXPLAIN only, never ANALYZE or executable probe DML. An engine
            # without this privilege-planning facility must fail closed.
            def sample(name, spec):
                if spec["nullable"]:
                    return "NULL"
                if spec["data_type"] == "bigint":
                    return "1"
                if spec["data_type"] == "datetime":
                    return "'2026-11-18 00:00:00.000000'"
                if spec["data_type"] == "json":
                    return "'[]'" if name == "effects" else "'{}'"
                return "'SYNTHETIC'"
            cursor.execute(f"EXPLAIN INSERT INTO {table} ({columns}) VALUES ("
                           + ",".join(sample(name, spec) for name, spec in definition["columns"].items()) + ")")
            cursor.fetchall()
            cursor.execute(f"EXPLAIN UPDATE {table} SET "
                           + ",".join(name + "=" + name for name in definition["columns"])
                           + " WHERE 1=0")
            cursor.fetchall()


class _ReusableConnection:
    """Return the underlying PyMySQL connection to the factory on close()."""
    def __init__(self, factory, connection, key=None):
        self._factory = factory
        self._connection = connection
        self._key = key
        self._closed = False
        self._broken = False

    def cursor(self):
        return self._connection.cursor()

    def begin(self):
        try:
            begin = getattr(self._connection, "begin", None)
            if callable(begin):
                return begin()
            cursor = self._connection.cursor()
            try:
                cursor.execute("BEGIN")
            finally:
                OfficialBindings._quiet(cursor, "close")
        except Exception:
            self._broken = True
            raise

    def commit(self):
        try:
            return self._connection.commit()
        except Exception:
            self._broken = True
            raise

    def rollback(self):
        try:
            return self._connection.rollback()
        except Exception:
            self._broken = True
            raise

    def close(self):
        if self._closed:
            return
        self._closed = True
        if self._broken:
            self._factory._discard(self._connection, self._key)
        else:
            self._factory._release(self._connection, self._key)

    def __getattr__(self, name):
        return getattr(self._connection, name)


class _ConnectionPool:
    """Bounded idle connection pool keyed by full connection settings.

    Production shares one pool across events and the recovery loop, so the
    cross-border TLS connection is reused instead of rebuilt for every command.
    Each factory instance owns a private pool in tests or injected-connector use.
    """
    def __init__(self):
        self._cond = threading.Condition()
        self._idle = {}
        self._busy = {}
        self._announced = set()

    @staticmethod
    def _ping(connection):
        old_read = getattr(connection, "_read_timeout", None)
        old_write = getattr(connection, "_write_timeout", None)
        try:
            try:
                connection._read_timeout = CONNECT_IO_TIMEOUT
                connection._write_timeout = CONNECT_IO_TIMEOUT
            except Exception:
                pass
            connection.ping(reconnect=False)
        finally:
            try:
                if old_read is not None:
                    connection._read_timeout = old_read
                if old_write is not None:
                    connection._write_timeout = old_write
            except Exception:
                pass

    def take(self, key):
        now = time.monotonic()
        while True:
            with self._cond:
                entries = self._idle.get(key)
                if not entries:
                    return None
                connection, released_at = entries.pop()
                if not entries:
                    self._idle.pop(key, None)
            try:
                # 刚释放的连接立即可用；空闲较久才 ping，避免每个事务多一次跨境往返。
                if now - released_at > IDLE_PING_AFTER:
                    self._ping(connection)
                return connection
            except Exception:
                OfficialBindings._quiet(connection, "close")

    def wait_take(self, key, timeout):
        """Wait briefly for an in-use pooled connection instead of opening a
        second flaky cross-border connection."""
        deadline = time.monotonic() + timeout
        while True:
            connection = self.take(key)
            if connection is not None:
                return connection
            with self._cond:
                # A release between take() and acquiring the condition must not
                # be missed, even if it was the last borrower.
                if self._idle.get(key):
                    continue
                if self._busy.get(key, 0) <= 0:
                    return None
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self._cond.wait(remaining)

    def mark_busy(self, key):
        with self._cond:
            self._busy[key] = self._busy.get(key, 0) + 1

    def _mark_free_locked(self, key):
        count = self._busy.get(key, 0) - 1
        if count > 0:
            self._busy[key] = count
        else:
            self._busy.pop(key, None)
        self._cond.notify_all()

    def mark_free(self, key):
        with self._cond:
            self._mark_free_locked(key)

    def release(self, key, connection):
        evicted = []
        with self._cond:
            entries = self._idle.get(key)
            if entries is None:
                if len(self._idle) >= MAX_POOL_KEYS:
                    oldest = next(iter(self._idle))
                    evicted = [item for item, _ in self._idle.pop(oldest)]
                entries = []
                self._idle[key] = entries
            if len(entries) >= MAX_IDLE_CONNECTIONS:
                keep = False
            else:
                entries.append((connection, time.monotonic()))
                keep = True
            self._mark_free_locked(key)
        for old in evicted:
            OfficialBindings._quiet(old, "close")
        return keep

    def announce(self, key):
        with self._cond:
            if key in self._announced:
                return False
            self._announced.add(key)
            return True

    def close_all(self):
        with self._cond:
            pending = [item for entries in self._idle.values() for item, _ in entries]
            self._idle.clear()
            self._busy.clear()
            self._announced.clear()
            self._cond.notify_all()
        for connection in pending:
            OfficialBindings._quiet(connection, "close")


class _PreflightCache:
    """Share successful schema/privilege preflight across short-lived sessions."""
    def __init__(self):
        self._lock = threading.Lock()
        self._until = {}

    def ready(self, key):
        with self._lock:
            return time.monotonic() < self._until.get(key, 0.0)

    def mark(self, key):
        with self._lock:
            self._until[key] = time.monotonic() + PREFLIGHT_TTL

    def clear(self):
        with self._lock:
            self._until.clear()


SHARED_CENTER_POOL = _ConnectionPool()
SHARED_PREFLIGHT_CACHE = _PreflightCache()


def close_shared_pool():
    SHARED_CENTER_POOL.close_all()
    SHARED_PREFLIGHT_CACHE.clear()


class OfficialMySQLFactory:
    """Single-host PyMySQL connections with bounded connect retry and reuse.

    A failed TCP connect / initial session setup has not touched business data,
    so it may be retried. Business transactions themselves are never replayed.
    Tests inject connect_once; production shares one pool so commands and the
    recovery loop keep one cross-border TLS connection warm.
    """
    def __init__(self, settings_provider, active_guard, *, connect_once=None, pool=None):
        if not callable(settings_provider) or not callable(active_guard):
            raise ValueError("Explicit settings provider and active guard required")
        self._settings = settings_provider
        self._active = active_guard
        self._connect = connect_once
        self._shared = pool is not None
        self._pool = pool if pool is not None else _ConnectionPool()
        self._local = threading.local()

    @contextmanager
    def binding_session(self):
        """Keep one idle physical connection between this worker's short transactions."""
        if not self._shared or getattr(self._local, "binding", False):
            yield
            return
        self._local.binding = True
        try:
            yield
        finally:
            self._local.binding = False
            held = self._local.__dict__.pop("held", None)
            if held is not None:
                self._release(*held)

    def _discard(self, connection, key=None):
        OfficialBindings._quiet(connection, "close")
        if key is not None:
            try:
                self._pool.mark_free(key)
            except Exception:
                pass

    def _release(self, connection, key):
        if key is not None and getattr(self._local, "binding", False) and not hasattr(self._local, "held"):
            self._local.held = connection, key
            return
        keep = False
        if key is not None and (self._shared or self._active()):
            try:
                keep = self._pool.release(key, connection)
            except Exception:
                keep = False
                try:
                    self._pool.mark_free(key)
                except Exception:
                    pass
        else:
            if key is not None:
                try:
                    self._pool.mark_free(key)
                except Exception:
                    pass
        if not keep:
            OfficialBindings._quiet(connection, "close")

    def _take_idle(self, key, wait=False):
        connection = self._pool.take(key)
        if connection is None and wait and self._shared:
            connection = self._pool.wait_take(key, WAIT_FOR_IDLE_TIMEOUT)
        return connection

    def _reuse(self, connection, key):
        if not self._active():
            self._discard(connection)
            raise BindingError("NOT_SUPPORTED", "当前实例未开放官方中心。")
        self._pool.mark_busy(key)
        return _ReusableConnection(self, connection, key)

    @staticmethod
    def _prepare(connection):
        cursor = None
        try:
            cursor = connection.cursor()
            cursor.execute("SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        finally:
            OfficialBindings._quiet(cursor, "close")

    @staticmethod
    def _extend_query_timeouts(connection):
        """连接握手完成后放宽业务 SQL 超时；不依赖公开 API 的失败不影响使用。"""
        try:
            connection._read_timeout = QUERY_TIMEOUT
            connection._write_timeout = QUERY_TIMEOUT
        except Exception:
            pass

    def _open(self, values):
        connect = self._connect
        if connect is None:
            import pymysql
            connect = pymysql.connect
        return connect(**values, charset="utf8mb4", autocommit=False,
            connect_timeout=CONNECT_TIMEOUT, read_timeout=CONNECT_IO_TIMEOUT,
            write_timeout=CONNECT_IO_TIMEOUT, local_infile=False,
            ssl_verify_cert=True, ssl_verify_identity=True,
            sql_mode="STRICT_ALL_TABLES,NO_ENGINE_SUBSTITUTION", init_command="SET time_zone = '+00:00'")

    def __call__(self):
        values = None
        try:
            if not self._active():
                raise BindingError("NOT_SUPPORTED", "当前实例未开放官方中心。")
            values = self._settings()
            if not isinstance(values, dict) or set(values) != {"host", "port", "user", "password", "database", "ssl_ca"}:
                raise ValueError
            values = dict(values)
            if (not isinstance(values["host"], str) or not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", values["host"])
                    or type(values["port"]) is not int or not 1 <= values["port"] <= 65535
                    or not isinstance(values["database"], str) or not re.fullmatch(r"[A-Za-z0-9_]{1,64}", values["database"])):
                raise ValueError
            if any(not isinstance(values[key], str) or not values[key] or "\0" in values[key]
                   for key in ("user", "password", "ssl_ca")):
                raise ValueError
            use_pool = self._connect is None
            key = tuple(values[name] for name in ("host", "port", "user", "password", "database", "ssl_ca"))
            if use_pool:
                held = self._local.__dict__.pop("held", None)
                if held is not None:
                    connection, previous_key = held
                    if previous_key == key:
                        # Already counted as busy. The active guard and settings
                        # above must run again before every new transaction.
                        return _ReusableConnection(self, connection, key)
                    self._discard(connection, previous_key)
                reused = self._take_idle(key, wait=True)
                if reused is not None:
                    return self._reuse(reused, key)
            for attempt in range(CONNECT_ATTEMPTS):
                connection = None
                try:
                    if attempt > 0 and use_pool:
                        # 重试前先看恢复循环/其它命令是否已归还健康连接；
                        # 跨境链路上复用旧连接通常比重新握手可靠得多。
                        reused = self._take_idle(key)
                        if reused is not None:
                            return self._reuse(reused, key)
                    if not self._active():
                        raise BindingError("NOT_SUPPORTED", "当前实例未开放官方中心。")
                    connection = self._open(values)
                    if not self._active():
                        raise BindingError("NOT_SUPPORTED", "当前实例未开放官方中心。")
                    self._prepare(connection)
                    self._extend_query_timeouts(connection)
                    if not self._active():
                        raise BindingError("NOT_SUPPORTED", "当前实例未开放官方中心。")
                    if self._shared and self._pool.announce(key):
                        logger.info("QQ 官方中心数据库连接已建立")
                    if use_pool:
                        self._pool.mark_busy(key)
                        return _ReusableConnection(self, connection, key)
                    return connection
                except BindingError:
                    if connection is not None:
                        self._discard(connection)
                    raise
                except Exception as error:
                    if connection is not None:
                        self._discard(connection)
                    if attempt + 1 >= CONNECT_ATTEMPTS or not _transient_connect_error(error):
                        raise
                    time.sleep(CONNECT_RETRY_DELAYS[min(attempt, len(CONNECT_RETRY_DELAYS) - 1)])
            raise BindingError("DB_UNAVAILABLE", "官方中心连接未建立，暂停变更。")
        except BindingError:
            raise
        except Exception as error:
            errno = _error_errno(error)
            logger.warning("QQ 官方中心连接失败: source=%s error=%s errno=%s reason=%s",
                           "bind" if getattr(self._local, "binding", False) else "other",
                           type(error).__name__, errno, _error_reason(error))
            if errno in (1044, 1045, 1142, 1143):
                raise BindingError("UNAUTHORIZED", "官方中心连接权限不足。") from None
            raise BindingError("DB_UNAVAILABLE", "官方中心连接未建立，暂停变更。") from None


class CheckedOfficialBindings(OfficialBindings):
    """Run schema/zero-row privilege preflight before every production unit.

    Kept separate from the SQLite-only synthetic warehouse and old OneBot pool.
    It never repairs a table, creates a schema, or transparently retries.
    """
    def __init__(self, connection_factory, *, preflight_cache=None, preflight_key=None):
        super().__init__(connection_factory)
        self._preflight_lock = threading.Lock()
        self._preflight_until = 0.0
        self._shared_preflight = preflight_cache if preflight_key is not None else None
        self._preflight_key = preflight_key

    def _preflight(self, cursor):
        # 跨境 TiDB 每次往返约 200ms；完整核验包含 10 条元数据/EXPLAIN 查询。
        # 成功核验后在短 TTL 内复用结果，避免每个事务都重复支付这 10 次往返。
        # 失败绝不缓存；TTL 过期后重新核验，表/权限变化仍会在业务 SQL 上 fail-closed。
        if self._shared_preflight is not None:
            if self._shared_preflight.ready(self._preflight_key):
                return
        elif time.monotonic() < self._preflight_until:
            return
        try:
            inspect_center(cursor)
        except BindingError as error:
            logger.warning("QQ 官方中心结构核验失败: code=%s", error.code)
            raise
        except Exception as error:
            errno = error.args[0] if error.args else None
            logger.warning("QQ 官方中心结构核验失败: error=%s errno=%s",
                           type(error).__name__, errno if type(errno) is int else None)
            if error.args and error.args[0] in (1064, 1235):
                raise BindingError("NOT_SUPPORTED", "中心不支持当前无写入核验方式，尚不能开放官方变更。") from None
            raise
        if self._shared_preflight is not None:
            self._shared_preflight.mark(self._preflight_key)
        else:
            with self._preflight_lock:
                self._preflight_until = time.monotonic() + PREFLIGHT_TTL
