"""Append-only ledger + trace + risk + audit. UPDATE/DELETE blocked by triggers.
SQLite is the default (with a process-wide write lock). PostgresStore is a real adapter (psycopg 3),
selected only when DATABASE_URL is set (e.g. a free Neon/Supabase database); it is never required."""
from __future__ import annotations
import abc, json, os, sqlite3, threading, uuid
from datetime import datetime, timezone
from decimal import Decimal
from .models import TraceRow, RiskEvent

# run_id is the LAST column so positional row access is unchanged; rows() never returns it.
TABLES = {
 "trace": "trace_id TEXT, ts TEXT, ticket_id TEXT, agent_id TEXT, crew TEXT, stage TEXT, msg_type TEXT, content TEXT, evidence TEXT, confidence TEXT, run_id TEXT NOT NULL, PRIMARY KEY (run_id, trace_id)",
 "ledger": "seq INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT DEFAULT CURRENT_TIMESTAMP, mode TEXT, ticket_id TEXT, kind TEXT, amount TEXT, fee TEXT, memo TEXT, run_id TEXT NOT NULL",
 "risk_events": "seq INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, kind TEXT, ticket_id TEXT, reason TEXT, severity TEXT, run_id TEXT NOT NULL",
 "audit_log": "seq INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT DEFAULT CURRENT_TIMESTAMP, actor TEXT, action TEXT, detail TEXT, run_id TEXT NOT NULL",
 "receipts": "seq INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT DEFAULT CURRENT_TIMESTAMP, receipt_id TEXT, body TEXT, run_id TEXT NOT NULL",
 "order_events": "seq INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, order_id TEXT, event TEXT, detail TEXT, token INTEGER, run_id TEXT NOT NULL",
 "leases": "seq INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, name TEXT, owner TEXT, token BIGINT, ttl_ms BIGINT, expires_ms BIGINT NOT NULL DEFAULT 0, kind TEXT NOT NULL DEFAULT 'renew', run_id TEXT NOT NULL",
}
COLS = {"trace": ["trace_id","ts","ticket_id","agent_id","crew","stage","msg_type","content","evidence","confidence"],
        "ledger": ["seq","ts","mode","ticket_id","kind","amount","fee","memo"],
        "risk_events": ["seq","ts","kind","ticket_id","reason","severity"], "audit_log": ["seq","ts","actor","action","detail"],
        "receipts": ["seq","ts","receipt_id","body"],
        "order_events": ["seq","ts","order_id","event","detail","token"], "leases": ["seq","ts","name","owner","token","ttl_ms"]}
INSERT_COLS = {"trace": COLS["trace"], "ledger": ["mode","ticket_id","kind","amount","fee","memo"],
               "risk_events": ["ts","kind","ticket_id","reason","severity"], "audit_log": ["actor","action","detail"],
               "receipts": ["ts","receipt_id","body"],
               "order_events": ["ts","order_id","event","detail","token"], "leases": ["ts","name","owner","token","ttl_ms"]}
# Table and column names below are the fixed literals of TABLES/COLS/INSERT_COLS in this module;
# values always travel as bound parameters.
INSERTS = {t: f"INSERT INTO {t}({','.join(c + ['run_id'])}) VALUES ({','.join(['?']*(len(c)+1))})" for t, c in INSERT_COLS.items()}  # nosec B608
ORDER = {"trace": "rowid", "ledger": "seq", "risk_events": "seq", "audit_log": "seq", "receipts": "seq",
         "order_events": "seq", "leases": "seq"}
LEGACY_RUN = "legacy"
_INIT_LOCK = threading.Lock()

# Atomic lease fencing SQL. Each statement checks the current lease and writes in the same
# statement, so there is no window between "is my token current?" and the write.
_ACQUIRE = ("INSERT INTO leases(ts, name, owner, token, ttl_ms, expires_ms, kind, run_id) "
            "SELECT ?, ?, ?, COALESCE((SELECT MAX(token) FROM leases WHERE name=?), 0) + 1, ?, ?, 'acquire', ? "
            "WHERE NOT EXISTS (SELECT 1 FROM leases l WHERE l.name = ? "
            "AND l.seq = (SELECT MAX(seq) FROM leases WHERE name = ?) "
            "AND l.ttl_ms > 0 AND l.expires_ms > ? AND l.owner <> ?)")
_RENEW = ("INSERT INTO leases(ts, name, owner, token, ttl_ms, expires_ms, kind, run_id) "
          "SELECT ?, ?, ?, ?, ?, ?, ?, ? WHERE EXISTS (SELECT 1 FROM leases l WHERE l.name = ? "
          "AND l.seq = (SELECT MAX(seq) FROM leases WHERE name = ?) AND l.token = ? AND l.owner = ? "
          "AND l.ttl_ms > 0 AND l.expires_ms > ?)")
_FENCED_EVENT = ("INSERT INTO order_events(ts, order_id, event, detail, token, run_id) "
                 "SELECT ?, ?, ?, ?, ?, ? WHERE EXISTS (SELECT 1 FROM leases l WHERE l.name = ? "
                 "AND l.seq = (SELECT MAX(seq) FROM leases WHERE name = ?) AND l.token = ? "
                 "AND l.ttl_ms > 0 AND l.expires_ms > ?)")


def _iso(now_ms: int) -> str:
    return datetime.fromtimestamp(now_ms / 1000, timezone.utc).isoformat()


class AppendOnlyStore(abc.ABC):
    """Typed write API shared by every backend; subclasses implement _insert/_select only.
    Every row carries this store's run_id; rows()/net_pnl() are scoped to it, so concurrent runs sharing one database
    never see each other's ledger, trace, risk events or audit rows."""
    run_id: str
    @abc.abstractmethod
    def _insert(self, table: str, params: tuple) -> None: ...
    @abc.abstractmethod
    def rows(self, table: str) -> list: ...
    @abc.abstractmethod
    def latest_safety_action(self):
        """Return the latest global kill/owner-reset audit action across runs."""
        ...
    @abc.abstractmethod
    def latest_mode_state(self):
        """Return the latest global durable mode record across runs, or None."""
        ...
    def append_trace(self, r: TraceRow):
        self._insert("trace", (r.trace_id, r.ts.isoformat(), r.ticket_id, r.agent_id, r.crew, r.stage, r.msg_type, r.content,
                               json.dumps(list(r.evidence_refs)), None if r.confidence is None else str(r.confidence)))
    def append_ledger(self, mode, ticket_id, kind, amount: Decimal, fee: Decimal, memo=""):
        if not isinstance(amount, Decimal) or not isinstance(fee, Decimal): raise TypeError("ledger amounts must be Decimal")
        self._insert("ledger", (mode, ticket_id, kind, str(amount), str(fee), memo))
    def append_risk(self, e: RiskEvent):
        self._insert("risk_events", (e.ts.isoformat(), e.kind, e.ticket_id, e.reason, e.severity))
    def audit(self, actor, action, detail=""):
        self._insert("audit_log", (actor, action, detail))
    def append_receipt(self, receipt: dict) -> None:
        """Append one crew-proof/v1 receipt to the global receipt log (append-only, across runs)."""
        self._insert("receipts", (receipt.get("ts", ""), receipt.get("receipt_id", ""), json.dumps(receipt, sort_keys=True)))
    @abc.abstractmethod
    def receipts(self) -> list[str]:
        """Every stored receipt body in append order, across all runs (the chain is global)."""
        ...
    def append_order_event(self, order_id: str, event: str, detail: dict, token: int | None = None) -> None:
        """Unfenced append for a local (non-execution) writer. An execution writer must use
        append_order_event_if_lease so its token is checked in the same statement as the write."""
        self._insert("order_events", (datetime.now(timezone.utc).isoformat(), order_id, event,
                                      json.dumps(detail, sort_keys=True, default=str), token))
    # ---- lease fencing: one conditional INSERT per decision, so check and write are atomic ----
    @abc.abstractmethod
    def try_acquire_lease(self, name: str, owner: str, ttl_ms: int, now_ms: int) -> int | None:
        """Atomically take the lease. Returns the new fencing token, or None when another owner holds
        an unexpired lease. The token is MAX(token)+1 for this name, unique per (name, token), so two
        concurrent callers cannot both succeed."""
        ...
    @abc.abstractmethod
    def try_renew_lease(self, name: str, owner: str, token: int, ttl_ms: int, now_ms: int) -> bool: ...
    @abc.abstractmethod
    def try_release_lease(self, name: str, owner: str, token: int, now_ms: int) -> bool: ...
    @abc.abstractmethod
    def append_order_event_if_lease(self, order_id: str, event: str, detail: dict, lease_name: str,
                                    token: int, now_ms: int) -> bool:
        """Append the event only if `token` is the current unexpired token of `lease_name`.
        The EXISTS check and the INSERT are one statement: a stale writer cannot slip between them."""
        ...
    @abc.abstractmethod
    def order_events(self) -> list[tuple]:
        """Every order event in append order, across all runs: (seq, ts, order_id, event, detail, token)."""
        ...
    @abc.abstractmethod
    def leases(self) -> list[tuple]:
        """Every lease record in append order, across all runs: (seq, ts, name, owner, token, ttl_ms, expires_ms)."""
        ...
    def net_pnl(self, mode) -> Decimal:
        return sum((Decimal(r[5]) - Decimal(r[6]) for r in self.rows("ledger") if r[2] == mode), Decimal(0))

class SQLiteStore(AppendOnlyStore):
    backend = "sqlite"
    def __init__(self, path=":memory:", run_id: str | None = None):
        self.run_id = run_id or uuid.uuid4().hex
        self._lock = threading.RLock()   # serialises all writes/reads on the shared connection (asyncio.to_thread workers)
        self.db = sqlite3.connect(path, check_same_thread=False, timeout=30)
        self.db.execute("PRAGMA busy_timeout=30000")
        with _INIT_LOCK, self._lock:   # schema/migration is serialised in-process; busy_timeout covers other processes
            if path != ":memory:": self.db.execute("PRAGMA journal_mode=WAL")
            for t, cols in TABLES.items():
                self.db.execute(f"CREATE TABLE IF NOT EXISTS {t} ({cols})")
                have = [r[1] for r in self.db.execute(f"PRAGMA table_info({t})")]
                if "run_id" not in have:   # migration for pre-run_id databases (ADD COLUMN is not an UPDATE/DELETE)
                    self.db.execute(f"ALTER TABLE {t} ADD COLUMN run_id TEXT NOT NULL DEFAULT '{LEGACY_RUN}'")
                key = "trace_id" if t == "trace" else "seq"
                self.db.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS ux_{t}_run ON {t}(run_id, {key})")
                self.db.execute(f"CREATE INDEX IF NOT EXISTS ix_{t}_run ON {t}(run_id)")
                if t == "leases":
                    if "expires_ms" not in have:
                        self.db.execute("ALTER TABLE leases ADD COLUMN expires_ms INTEGER NOT NULL DEFAULT 0")
                    if "kind" not in have:
                        self.db.execute("ALTER TABLE leases ADD COLUMN kind TEXT NOT NULL DEFAULT 'renew'")
                    # one acquire per (name, token): two concurrent acquisitions cannot both win
                    self.db.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_leases_acquire ON leases(name, token) WHERE kind = 'acquire'")
                for op in ("UPDATE","DELETE"):
                    self.db.execute(f"CREATE TRIGGER IF NOT EXISTS no_{op.lower()}_{t} BEFORE {op} ON {t} "
                                    f"BEGIN SELECT RAISE(ABORT, '{t} is append-only'); END")
            self.db.commit()
    def _insert(self, table, params):
        with self._lock:
            self.db.execute(INSERTS[table], (*params, self.run_id)); self.db.commit()
    def rows(self, table, run_id: str | None = None):
        if table not in TABLES: raise KeyError(table)
        with self._lock:
            # table, columns and order are keys of the fixed TABLES/COLS/ORDER dicts; table is checked above
            return self.db.execute(f"SELECT {','.join(COLS[table])} FROM {table} WHERE run_id=? ORDER BY {ORDER[table]}",  # nosec B608
                                   (run_id or self.run_id,)).fetchall()
    def run_ids(self):
        with self._lock: return [r[0] for r in self.db.execute("SELECT DISTINCT run_id FROM ledger UNION SELECT DISTINCT run_id FROM trace")]
    def latest_safety_action(self):
        with self._lock:
            return self.db.execute("SELECT action,detail,actor FROM audit_log WHERE action IN ('kill','kill_reset') ORDER BY seq DESC LIMIT 1").fetchone()
    def latest_mode_state(self):
        with self._lock:
            row = self.db.execute("SELECT detail FROM audit_log WHERE action='mode_state' ORDER BY seq DESC LIMIT 1").fetchone()
            return row[0] if row else None
    def append_chained_receipt(self, build):
        with self._lock:
            self.db.execute("BEGIN IMMEDIATE")
            try:
                row = self.db.execute("SELECT body FROM receipts ORDER BY seq DESC LIMIT 1").fetchone()
                receipt = build(json.loads(row[0]) if row else None)
                self.db.execute(INSERTS["receipts"], (receipt["ts"], receipt["receipt_id"], json.dumps(receipt, sort_keys=True), self.run_id))
                self.db.commit()
                return receipt
            except BaseException:
                self.db.rollback()
                raise
    def receipts(self):
        with self._lock:
            return [r[0] for r in self.db.execute("SELECT body FROM receipts ORDER BY seq")]
    def order_events(self):
        with self._lock:
            return [tuple(r) for r in self.db.execute("SELECT seq, ts, order_id, event, detail, token FROM order_events ORDER BY seq")]
    def leases(self):
        with self._lock:
            return [tuple(r) for r in self.db.execute("SELECT seq, ts, name, owner, token, ttl_ms, expires_ms FROM leases ORDER BY seq")]
    def _try(self, sql, params) -> bool:
        with self._lock:
            cur = self.db.execute(sql, params); self.db.commit()
            return cur.rowcount == 1
    def try_acquire_lease(self, name, owner, ttl_ms, now_ms):
        params = (_iso(now_ms), name, owner, name, int(ttl_ms), now_ms + int(ttl_ms), self.run_id,
                  name, name, now_ms, owner)
        with self._lock:
            try:
                row = self.db.execute(_ACQUIRE + " RETURNING token", params).fetchone()
                self.db.commit()
            except sqlite3.IntegrityError:
                self.db.rollback()
                return None
        return int(row[0]) if row else None
    def try_renew_lease(self, name, owner, token, ttl_ms, now_ms):
        return self._try(_RENEW, (_iso(now_ms), name, owner, int(token), int(ttl_ms), now_ms + int(ttl_ms),
                                  "renew", self.run_id, name, name, int(token), owner, now_ms))
    def try_release_lease(self, name, owner, token, now_ms):
        return self._try(_RENEW, (_iso(now_ms), name, owner, int(token), 0, 0, "release", self.run_id,
                                  name, name, int(token), owner, now_ms))
    def append_order_event_if_lease(self, order_id, event, detail, lease_name, token, now_ms):
        return self._try(_FENCED_EVENT, (_iso(now_ms), order_id, event, json.dumps(detail, sort_keys=True, default=str),
                                         int(token), self.run_id, lease_name, lease_name, int(token), now_ms))

PG_TABLES = {t: c.replace("INTEGER PRIMARY KEY AUTOINCREMENT", "BIGSERIAL PRIMARY KEY") for t, c in TABLES.items()}
PG_ORDER = {"trace": "ts, trace_id", "ledger": "seq", "risk_events": "seq", "audit_log": "seq", "receipts": "seq",
            "order_events": "seq", "leases": "seq"}
class PostgresStore(AppendOnlyStore):
    """Real psycopg 3 adapter. Append-only enforced server-side by a trigger that raises on UPDATE/DELETE."""
    backend = "postgres"
    def __init__(self, url: str, run_id: str | None = None):
        self.run_id = run_id or uuid.uuid4().hex
        import psycopg   # optional dependency
        self._lock = threading.RLock(); self.db = psycopg.connect(url, autocommit=True, connect_timeout=int(os.environ.get("DB_CONNECT_TIMEOUT_S", "10")))
        with self._lock:
            self.db.execute("SELECT pg_advisory_lock(727001)")   # serialise concurrent DDL across sessions
            try:
                self.db.execute("CREATE OR REPLACE FUNCTION crew_append_only() RETURNS trigger LANGUAGE plpgsql AS "
                                "$$ BEGIN RAISE EXCEPTION '% is append-only', TG_TABLE_NAME; END $$")
                for t, cols in PG_TABLES.items():
                    self.db.execute(f"CREATE TABLE IF NOT EXISTS {t} ({cols})")
                    self.db.execute(f"ALTER TABLE {t} ADD COLUMN IF NOT EXISTS run_id TEXT NOT NULL DEFAULT '{LEGACY_RUN}'")
                    key = "trace_id" if t == "trace" else "seq"
                    self.db.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS ux_{t}_run ON {t}(run_id, {key})")
                    self.db.execute(f"CREATE INDEX IF NOT EXISTS ix_{t}_run ON {t}(run_id)")
                    if t == "leases":
                        self.db.execute("ALTER TABLE leases ADD COLUMN IF NOT EXISTS expires_ms INTEGER NOT NULL DEFAULT 0")
                        self.db.execute("ALTER TABLE leases ADD COLUMN IF NOT EXISTS kind TEXT NOT NULL DEFAULT 'renew'")
                        # epoch milliseconds exceed 32-bit: these three columns must be BIGINT
                        for col in ("token", "ttl_ms", "expires_ms"):
                            self.db.execute(f"ALTER TABLE leases ALTER COLUMN {col} TYPE BIGINT")
                        self.db.execute("CREATE UNIQUE INDEX IF NOT EXISTS ux_leases_acquire ON leases(name, token) WHERE kind = 'acquire'")
                    # Never drop the guard: a drop/create migration leaves a window
                    # where concurrent sessions can mutate the append-only ledger.
                    # t iterates the fixed PG_TABLES keys
                    self.db.execute(f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_trigger "  # nosec B608
                                    f"WHERE tgname = '{t}_append_only' AND tgrelid = '{t}'::regclass "
                                    f"AND NOT tgisinternal) THEN CREATE TRIGGER {t}_append_only "
                                    f"BEFORE UPDATE OR DELETE ON {t} FOR EACH ROW "
                                    f"EXECUTE FUNCTION crew_append_only(); END IF; END $$")
                    # Row triggers do not fire on TRUNCATE; add a statement-level guard (idempotent, additive migration).
                    # t iterates the fixed PG_TABLES keys
                    self.db.execute(f"DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_trigger "  # nosec B608
                                    f"WHERE tgname = '{t}_no_truncate' AND tgrelid = '{t}'::regclass "
                                    f"AND NOT tgisinternal) THEN CREATE TRIGGER {t}_no_truncate "
                                    f"BEFORE TRUNCATE ON {t} FOR EACH STATEMENT "
                                    f"EXECUTE FUNCTION crew_append_only(); END IF; END $$")
            finally: self.db.execute("SELECT pg_advisory_unlock(727001)")
    def _insert(self, table, params):
        with self._lock: self.db.execute(INSERTS[table].replace("?", "%s"), (*params, self.run_id))
    def rows(self, table, run_id: str | None = None):
        if table not in TABLES: raise KeyError(table)
        with self._lock:
            # fixed TABLES/COLS/PG_ORDER identifiers; table is checked above
            return [tuple(r) for r in self.db.execute(f"SELECT {','.join(COLS[table])} FROM {table} WHERE run_id=%s ORDER BY {PG_ORDER[table]}",  # nosec B608
                                                      (run_id or self.run_id,)).fetchall()]
    def latest_safety_action(self):
        with self._lock:
            row = self.db.execute("SELECT action,detail,actor FROM audit_log WHERE action IN ('kill','kill_reset') ORDER BY seq DESC LIMIT 1").fetchone()
            return tuple(row) if row else None
    def latest_mode_state(self):
        with self._lock:
            row = self.db.execute("SELECT detail FROM audit_log WHERE action='mode_state' ORDER BY seq DESC LIMIT 1").fetchone()
            return row[0] if row else None
    def append_chained_receipt(self, build):
        with self._lock, self.db.transaction():
            self.db.execute("LOCK TABLE receipts IN SHARE ROW EXCLUSIVE MODE")
            row = self.db.execute("SELECT body FROM receipts ORDER BY seq DESC LIMIT 1").fetchone()
            receipt = build(json.loads(row[0]) if row else None)
            self.db.execute(INSERTS["receipts"].replace("?", "%s"), (receipt["ts"], receipt["receipt_id"], json.dumps(receipt, sort_keys=True), self.run_id))
            return receipt
    def receipts(self):
        with self._lock:
            return [r[0] for r in self.db.execute("SELECT body FROM receipts ORDER BY seq").fetchall()]
    def order_events(self):
        with self._lock:
            return [tuple(r) for r in self.db.execute("SELECT seq, ts, order_id, event, detail, token FROM order_events ORDER BY seq").fetchall()]
    def leases(self):
        with self._lock:
            return [tuple(r) for r in self.db.execute("SELECT seq, ts, name, owner, token, ttl_ms, expires_ms FROM leases ORDER BY seq").fetchall()]
    def _pg(self, sql, params):
        return self.db.execute(sql.replace("?", "%s"), params)
    def try_acquire_lease(self, name, owner, ttl_ms, now_ms):
        params = (_iso(now_ms), name, owner, name, int(ttl_ms), now_ms + int(ttl_ms), self.run_id,
                  name, name, now_ms, owner)
        sql = _ACQUIRE + " ON CONFLICT (name, token) WHERE kind = 'acquire' DO NOTHING RETURNING token"
        with self._lock, self.db.transaction():
            self.db.execute("SELECT pg_advisory_xact_lock(727002)")
            row = self._pg(sql, params).fetchone()
        return int(row[0]) if row else None
    def try_renew_lease(self, name, owner, token, ttl_ms, now_ms):
        with self._lock, self.db.transaction():
            self.db.execute("SELECT pg_advisory_xact_lock(727002)")
            return self._pg(_RENEW, (_iso(now_ms), name, owner, int(token), int(ttl_ms), now_ms + int(ttl_ms),
                                     "renew", self.run_id, name, name, int(token), owner, now_ms)).rowcount == 1
    def try_release_lease(self, name, owner, token, now_ms):
        with self._lock, self.db.transaction():
            self.db.execute("SELECT pg_advisory_xact_lock(727002)")
            return self._pg(_RENEW, (_iso(now_ms), name, owner, int(token), 0, 0, "release", self.run_id,
                                     name, name, int(token), owner, now_ms)).rowcount == 1
    def append_order_event_if_lease(self, order_id, event, detail, lease_name, token, now_ms):
        with self._lock, self.db.transaction():
            self.db.execute("SELECT pg_advisory_xact_lock(727002)")
            return self._pg(_FENCED_EVENT, (_iso(now_ms), order_id, event, json.dumps(detail, sort_keys=True, default=str),
                                            int(token), self.run_id, lease_name, lease_name, int(token), now_ms)).rowcount == 1

def make_store(sqlite_path=":memory:", run_id: str | None = None) -> AppendOnlyStore:
    """DATABASE_URL (postgres://...) selects Postgres; otherwise SQLite. URL comes from env/.env only."""
    url = os.environ.get("DATABASE_URL", "")
    if url.startswith(("postgres://", "postgresql://")): return PostgresStore(url, run_id)
    return SQLiteStore(sqlite_path, run_id)
