from contextlib import contextmanager
from pathlib import Path
import sqlite3
from uuid import UUID

from .contracts import PaymentRequest

SCHEMA = """
CREATE TABLE IF NOT EXISTS purchases (
    id TEXT PRIMARY KEY,
    buyer TEXT NOT NULL,
    intent TEXT NOT NULL,
    policy TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN
        ('rejected', 'payment_pending', 'delivery_due', 'completed')),
    reason TEXT,
    provider TEXT,
    quote TEXT,
    approval TEXT
);
CREATE TABLE IF NOT EXISTS reservations (
    purchase_id TEXT PRIMARY KEY REFERENCES purchases(id),
    price_microccd TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS attempts (
    purchase_id TEXT PRIMARY KEY REFERENCES reservations(purchase_id),
    id TEXT NOT NULL UNIQUE,
    request TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS submissions (
    attempt_id TEXT PRIMARY KEY REFERENCES attempts(id),
    candidate TEXT UNIQUE,
    canonical TEXT UNIQUE
);
CREATE TABLE IF NOT EXISTS receipts (
    purchase_id TEXT PRIMARY KEY REFERENCES attempts(purchase_id),
    network TEXT NOT NULL,
    tx_hash TEXT NOT NULL,
    evidence TEXT NOT NULL,
    UNIQUE (network, tx_hash)
);
CREATE TABLE IF NOT EXISTS fulfillments (
    purchase_id TEXT PRIMARY KEY REFERENCES receipts(purchase_id),
    report_id TEXT NOT NULL UNIQUE,
    digest TEXT NOT NULL,
    report TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    sequence INTEGER PRIMARY KEY,
    purchase_id TEXT NOT NULL REFERENCES purchases(id),
    component TEXT NOT NULL,
    event TEXT NOT NULL,
    time_utc TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""


class Store:
    def __init__(self, path: Path):
        self.path = path
        with self.transaction() as db:
            # executescript ends any open transaction. Start a new one inside the script.
            db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)

    @contextmanager
    def transaction(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            db.execute("PRAGMA foreign_keys = ON")
            db.execute("PRAGMA synchronous = FULL")
            with db:
                db.execute("BEGIN IMMEDIATE")
                yield db
        finally:
            db.close()

    @staticmethod
    def event(db: sqlite3.Connection, purchase_id: str, component: str, event: str):
        db.execute(
            "INSERT INTO events(purchase_id, component, event) VALUES (?, ?, ?)",
            (purchase_id, component, event),
        )

    @staticmethod
    def result(db: sqlite3.Connection, purchase_id: str):
        return db.execute(
            """
            SELECT p.*, a.request, r.evidence, f.report, f.digest FROM purchases p
            LEFT JOIN attempts a ON p.id = a.purchase_id
            LEFT JOIN receipts r ON p.id = r.purchase_id
            LEFT JOIN fulfillments f ON p.id = f.purchase_id WHERE p.id = ?
            """,
            (purchase_id,),
        ).fetchone()


    @staticmethod
    def require_pending_attempt(db: sqlite3.Connection, request: PaymentRequest) -> None:
        row = Store.result(db, str(request.quote.intent.purchase_id))
        if (
            row is None or row["state"] != "payment_pending" or row["request"] is None
            or PaymentRequest.model_validate_json(row["request"]) != request
        ):
            raise LookupError("no matching pending payment attempt")

    @staticmethod
    def submission(db: sqlite3.Connection, attempt_id: UUID):
        return db.execute(
            "SELECT candidate, canonical FROM submissions WHERE attempt_id = ?",
            (str(attempt_id),),
        ).fetchone()
