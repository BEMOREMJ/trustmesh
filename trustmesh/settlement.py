"""Keep the public identifiers needed to reconcile an interrupted node submission."""

from dataclasses import dataclass
from typing import Callable, Protocol

from .contracts import Digest, PaymentRequest, Receipt, Record
from .store import Store


class SubmissionHashes(Record):
    candidate: Digest
    canonical: Digest | None = None


@dataclass(frozen=True)
class PreparedSubmission:
    # The callback retains the signed block item in memory and returns the node's identifier.
    candidate: str
    broadcast: Callable[[], str]


class SettlementNode(Protocol):
    def finalized_receipt(self, request: PaymentRequest, tx_hash: str) -> Receipt | None: ...


class JournaledSettlement:
    def __init__(
        self, store: Store, node: SettlementNode,
        prepare: Callable[[PaymentRequest, dict], PreparedSubmission],
    ):
        self.store = store
        self.node = node
        self.prepare = prepare

    def submit_checked(self, request: PaymentRequest, offer: dict) -> Receipt:
        with self.store.transaction() as db:
            self.store.require_pending_attempt(db, request)
            if self.store.submission(db, request.attempt_id):
                raise TimeoutError("reconcile the existing submission")
            db.execute("INSERT INTO submissions (attempt_id) VALUES (?)", (str(request.attempt_id),))

        prepared = self.prepare(request, offer)
        hashes = SubmissionHashes(candidate=prepared.candidate)
        with self.store.transaction() as db:
            self.store.require_pending_attempt(db, request)
            db.execute(
                "UPDATE submissions SET candidate = ? WHERE attempt_id = ?",
                (hashes.candidate, str(request.attempt_id)),
            )
            self.store.event(db, str(request.quote.intent.purchase_id), "payment", "candidate_recorded")

        canonical = prepared.broadcast()
        hashes = SubmissionHashes(candidate=hashes.candidate, canonical=canonical)
        with self.store.transaction() as db:
            db.execute(
                "UPDATE submissions SET canonical = ? WHERE attempt_id = ?",
                (hashes.canonical, str(request.attempt_id)),
            )
            self.store.event(db, str(request.quote.intent.purchase_id), "payment", "node_hash_recorded")

        receipt = self.reconcile(request)
        if receipt is None:
            raise TimeoutError("awaiting finalized settlement")
        return receipt

    def reconcile(self, request: PaymentRequest) -> Receipt | None:
        with self.store.transaction() as db:
            row = self.store.submission(db, request.attempt_id)
        if row is None or row["candidate"] is None:
            return None

        hashes = SubmissionHashes.model_validate(dict(row))
        tx_hash = hashes.canonical or hashes.candidate
        receipt = self.node.finalized_receipt(request, tx_hash)
        if receipt is not None and receipt.tx_hash == tx_hash:
            return receipt
        return None
