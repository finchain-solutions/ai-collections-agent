"""SQLite storage: customers, invoices, messages, disputes, the approval queue,
payments and a hash-chained audit log."""
import hashlib
import json
import sqlite3
import threading
from contextlib import contextmanager

GENESIS = "0" * 64

SCHEMA = """
CREATE TABLE IF NOT EXISTS customers (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    email TEXT NOT NULL,
    contact_name TEXT,
    utc_offset_minutes INTEGER NOT NULL DEFAULT 0,
    do_not_contact INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS invoices (
    id TEXT PRIMARY KEY,
    number TEXT NOT NULL UNIQUE,
    customer_id TEXT NOT NULL REFERENCES customers(id),
    currency TEXT NOT NULL,
    amount INTEGER NOT NULL,
    paid INTEGER NOT NULL DEFAULT 0,
    credited INTEGER NOT NULL DEFAULT 0,
    issued_on TEXT NOT NULL,
    due_on TEXT NOT NULL,
    status TEXT NOT NULL,
    reminder_step INTEGER NOT NULL DEFAULT 0,
    last_contact_at REAL,
    paused_until TEXT,
    promised_on TEXT,
    broken_promises INTEGER NOT NULL DEFAULT 0,
    plan TEXT NOT NULL DEFAULT '[]',
    lines TEXT NOT NULL DEFAULT '[]',
    documents TEXT NOT NULL DEFAULT '[]',
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS invoices_status ON invoices(status);
CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    invoice_id TEXT,
    direction TEXT NOT NULL,
    message_id TEXT UNIQUE,
    in_reply_to TEXT,
    sender TEXT,
    recipient TEXT,
    subject TEXT,
    body TEXT,
    kind TEXT NOT NULL,
    created_at REAL NOT NULL,
    data TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS messages_invoice ON messages(invoice_id);
CREATE TABLE IF NOT EXISTS disputes (
    id TEXT PRIMARY KEY,
    invoice_id TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT NOT NULL,
    disputed_amount INTEGER,
    summary TEXT,
    created_at REAL NOT NULL,
    resolved_at REAL,
    resolution TEXT
);
CREATE TABLE IF NOT EXISTS actions (
    id TEXT PRIMARY KEY,
    invoice_id TEXT,
    kind TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT NOT NULL,
    payload TEXT NOT NULL DEFAULT '{}',
    created_at REAL NOT NULL,
    decided_at REAL,
    decided_by TEXT
);
CREATE INDEX IF NOT EXISTS actions_status ON actions(status);
CREATE TABLE IF NOT EXISTS payments (
    id TEXT PRIMARY KEY,
    invoice_id TEXT NOT NULL,
    provider TEXT NOT NULL,
    provider_ref TEXT NOT NULL,
    amount INTEGER NOT NULL,
    currency TEXT NOT NULL,
    received_at REAL NOT NULL,
    UNIQUE(provider, provider_ref)
);
CREATE TABLE IF NOT EXISTS audit (
    seq INTEGER PRIMARY KEY,
    ts REAL NOT NULL,
    type TEXT NOT NULL,
    actor TEXT NOT NULL,
    invoice_id TEXT,
    data TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    hash TEXT NOT NULL
);
"""

JSON_COLUMNS = {"lines", "documents", "data", "payload", "plan"}


def _entry_hash(prev_hash, seq, ts, type_, actor, invoice_id, data) -> str:
    canonical = json.dumps([prev_hash, seq, round(ts, 6), type_, actor, invoice_id, data],
                           separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()


def _decode(row):
    if row is None:
        return None
    out = dict(row)
    for key in JSON_COLUMNS & out.keys():
        out[key] = json.loads(out[key]) if out[key] else ({} if key in ("data", "payload") else [])
    return out


def _encode(fields: dict) -> dict:
    return {k: (json.dumps(v, sort_keys=True, ensure_ascii=False) if k in JSON_COLUMNS else v)
            for k, v in fields.items()}


class Store:
    TABLES = ("customers", "invoices", "messages", "disputes", "actions", "payments")

    def __init__(self, path: str = ":memory:"):
        self.db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self._depth = 0
        if path != ":memory:":
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.execute("PRAGMA busy_timeout=5000")
        self.db.executescript(SCHEMA)

    @contextmanager
    def transaction(self):
        """Nested-safe write transaction. BEGIN IMMEDIATE serialises writers across processes."""
        with self._lock:
            outer = self._depth == 0
            if outer:
                self.db.execute("BEGIN IMMEDIATE")
            self._depth += 1
            try:
                yield
            except BaseException:
                self._depth -= 1
                if outer:
                    self.db.execute("ROLLBACK")
                raise
            self._depth -= 1
            if outer:
                self.db.execute("COMMIT")

    def rows(self, sql, params=()) -> list:
        with self._lock:
            return [_decode(r) for r in self.db.execute(sql, params).fetchall()]

    def run(self, sql, params=()):
        with self._lock:
            return self.db.execute(sql, params)

    # -- generic row helpers (table and column names are never user input) --
    def insert(self, table: str, fields: dict) -> None:
        assert table in self.TABLES
        enc = _encode(fields)
        cols = ", ".join(enc)
        marks = ", ".join("?" for _ in enc)
        self.run(f"INSERT INTO {table} ({cols}) VALUES ({marks})", list(enc.values()))

    def update(self, table: str, row_id: str, **fields) -> None:
        assert table in self.TABLES
        enc = _encode(fields)
        sets = ", ".join(f"{k}=?" for k in enc)
        self.run(f"UPDATE {table} SET {sets} WHERE id=?", [*enc.values(), row_id])

    def get(self, table: str, row_id: str):
        assert table in self.TABLES
        found = self.rows(f"SELECT * FROM {table} WHERE id=?", (row_id,))
        return found[0] if found else None

    # -- lookups ---------------------------------------------------------------
    def invoice_by_number(self, number: str):
        found = self.rows("SELECT * FROM invoices WHERE number=? COLLATE NOCASE", (number,))
        return found[0] if found else None

    def invoices(self, status=None, customer_id=None, limit=500) -> list:
        sql, params, where = "SELECT * FROM invoices", [], []
        if status:
            where.append("status=?")
            params.append(status)
        if customer_id:
            where.append("customer_id=?")
            params.append(customer_id)
        if where:
            sql += " WHERE " + " AND ".join(where)
        return self.rows(sql + " ORDER BY due_on, number LIMIT ?", [*params, limit])

    def message_by_message_id(self, message_id: str):
        found = self.rows("SELECT * FROM messages WHERE message_id=?", (message_id,))
        return found[0] if found else None

    def messages_for(self, invoice_id: str) -> list:
        return self.rows("SELECT * FROM messages WHERE invoice_id=? ORDER BY created_at, rowid", (invoice_id,))

    def open_dispute(self, invoice_id: str):
        found = self.rows("SELECT * FROM disputes WHERE invoice_id=? AND status='open' "
                          "ORDER BY created_at DESC LIMIT 1", (invoice_id,))
        return found[0] if found else None

    def actions(self, status=None, invoice_id=None, limit=200) -> list:
        sql, params, where = "SELECT * FROM actions", [], []
        if status:
            where.append("status=?")
            params.append(status)
        if invoice_id:
            where.append("invoice_id=?")
            params.append(invoice_id)
        if where:
            sql += " WHERE " + " AND ".join(where)
        return self.rows(sql + " ORDER BY created_at, rowid LIMIT ?", [*params, limit])

    def payment_exists(self, provider: str, provider_ref: str) -> bool:
        return bool(self.rows("SELECT 1 FROM payments WHERE provider=? AND provider_ref=?",
                              (provider, provider_ref)))

    # -- audit log ---------------------------------------------------------------
    def audit(self, type_: str, actor: str, data: dict, now: float, invoice_id=None) -> None:
        with self.transaction():
            last = self.db.execute("SELECT seq, hash FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
            prev = last["hash"] if last else GENESIS
            seq = (last["seq"] if last else 0) + 1
            body = json.dumps(data, sort_keys=True, ensure_ascii=False)
            digest = _entry_hash(prev, seq, now, type_, actor, invoice_id, body)
            self.run("INSERT INTO audit (seq, ts, type, actor, invoice_id, data, prev_hash, hash) "
                     "VALUES (?,?,?,?,?,?,?,?)", (seq, now, type_, actor, invoice_id, body, prev, digest))

    def audit_entries(self, invoice_id=None, limit=1000) -> list:
        sql, params = "SELECT * FROM audit", []
        if invoice_id:
            sql += " WHERE invoice_id=?"
            params.append(invoice_id)
        with self._lock:
            rows = self.db.execute(sql + " ORDER BY seq LIMIT ?", [*params, limit]).fetchall()
        return [{**dict(r), "data": json.loads(r["data"])} for r in rows]

    def verify_audit(self) -> dict:
        """Recompute the chain. Any edited, deleted or reordered entry breaks it."""
        prev, expected_seq, count = GENESIS, 1, 0
        with self._lock:
            rows = self.db.execute("SELECT * FROM audit ORDER BY seq").fetchall()
        for r in rows:
            digest = _entry_hash(prev, r["seq"], r["ts"], r["type"], r["actor"], r["invoice_id"], r["data"])
            if r["seq"] != expected_seq or r["prev_hash"] != prev or r["hash"] != digest:
                return {"ok": False, "entries": count, "broken_at": r["seq"]}
            prev, expected_seq, count = r["hash"], expected_seq + 1, count + 1
        return {"ok": True, "entries": count, "head": prev}
