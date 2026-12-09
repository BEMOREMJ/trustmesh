"""Bind an owner-local facilitator's finalized x402 payment to a hosted quote."""

import base64
import binascii
import hashlib
import json
from dataclasses import dataclass
from typing import Callable
from uuid import UUID, uuid5

from fastapi import HTTPException

from .contracts import Digest, Receipt, Record, Report
from .policy import digest
from .purchase_api import PAYER, PurchaseAPI, QuoteOffer
from .x402 import _unique_object

MAX_SIGNATURE_HEADER = 16_384


class Confirmation(Record):
    payload_sha256: Digest
    receipt: Receipt


class Delivery(Record):
    quote_id: UUID
    transaction: Digest
    report_sha256: Digest
    report: Report


@dataclass(frozen=True)
class ProviderSettlement:
    purchases: PurchaseAPI
    read_receipt: Callable[[str, UUID, str], Receipt | None]

    def __post_init__(self) -> None:
        with self.purchases.store.transaction() as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS provider_settlements (
                    purchase_id TEXT PRIMARY KEY REFERENCES provider_quotes(purchase_id),
                    payload_sha256 TEXT NOT NULL UNIQUE,
                    network TEXT,
                    tx_hash TEXT,
                    receipt TEXT,
                    delivery TEXT,
                    UNIQUE (network, tx_hash)
                )
            """)

    @staticmethod
    def _lookup(db, purchase_id: UUID):
        row = db.execute("""
            SELECT q.offer, s.payload_sha256, s.tx_hash, s.receipt, s.delivery
            FROM provider_quotes q
            LEFT JOIN provider_settlements s USING (purchase_id)
            WHERE q.purchase_id = ?
        """, (str(purchase_id),)).fetchone()
        if row is None:
            raise HTTPException(status_code=404)
        return row

    def delivery(self, purchase_id: UUID) -> Delivery | None:
        with self.purchases.store.transaction() as db:
            row = self._lookup(db, purchase_id)
        return Delivery.model_validate_json(row["delivery"]) if row["delivery"] else None

    def reserve(self, purchase_id: UUID, signature: str) -> str:
        if len(signature) > MAX_SIGNATURE_HEADER:
            raise HTTPException(status_code=413)
        try:
            raw = base64.b64decode(signature, validate=True)
            payload = json.loads(raw, object_pairs_hook=_unique_object)
            fingerprint = hashlib.sha256(raw).hexdigest()
            with self.purchases.store.transaction() as db:
                row = self._lookup(db, purchase_id)
                quote = QuoteOffer.model_validate_json(row["offer"]).quote
                accepted = payload["accepted"]
                if (
                    type(payload["x402Version"]) is not int or payload["x402Version"] != 2
                    or payload["resource"]["url"] != str(quote.resource)
                    or accepted["network"] != quote.network or accepted["scheme"] != quote.scheme
                    or accepted["asset"] != quote.asset or accepted["amount"] != str(quote.price_microccd)
                    or accepted["payTo"] != quote.recipient
                    or accepted["extra"] != {"feePayer": quote.sponsor, "paymentFlow": quote.payment_flow}
                    or payload["payload"]["signedTransaction"]["header"]["sender"] != PAYER
                ):
                    raise ValueError("terms mismatch")
                if row["payload_sha256"] == fingerprint:
                    return fingerprint
                if row["payload_sha256"] or row["delivery"]:
                    raise HTTPException(status_code=409, detail="Purchase already has a payment attempt")
                if self.purchases.clock() >= quote.expiry:
                    raise HTTPException(status_code=410, detail="Quote expired")
                existing = db.execute("SELECT 1 FROM provider_settlements WHERE payload_sha256 = ?",
                                      (fingerprint,)).fetchone()
                if existing:
                    raise HTTPException(status_code=409, detail="Payment payload already bound")
                db.execute("INSERT INTO provider_settlements (purchase_id, payload_sha256) VALUES (?, ?)",
                           (str(purchase_id), fingerprint))
        except (binascii.Error, ValueError, KeyError, TypeError, RecursionError):
            raise HTTPException(status_code=400, detail="Invalid x402 payment payload") from None
        return fingerprint

    def confirm(self, purchase_id: UUID, confirmation: Confirmation) -> Delivery:
        with self.purchases.store.transaction() as db:
            row = self._lookup(db, purchase_id)
        proof = confirmation.receipt
        quote = QuoteOffer.model_validate_json(row["offer"]).quote
        if (
            row["payload_sha256"] != confirmation.payload_sha256 or proof.quote_sha256 != digest(quote)
            or proof.network != quote.network or proof.payer != PAYER or proof.asset != quote.asset
            or proof.amount_microccd != quote.price_microccd or proof.recipient != quote.recipient
            or proof.sponsor != quote.sponsor
        ):
            raise HTTPException(status_code=409, detail="Payment evidence does not match the reserved purchase")
        if row["delivery"]:
            if Receipt.model_validate_json(row["receipt"]) != proof:
                raise HTTPException(status_code=409, detail="Purchase already has a receipt")
            return Delivery.model_validate_json(row["delivery"])

        # The separate local facilitator credential attests the digest-to-receipt binding.
        # The hosted reader independently obtains the transaction terms and finality.
        try:
            finalized = self.read_receipt(proof.tx_hash, proof.attempt_id, proof.quote_sha256)
        except TimeoutError:
            raise HTTPException(status_code=503, detail="Finalized receipt unavailable") from None
        if finalized != proof:
            raise HTTPException(status_code=409, detail="Finalized receipt does not match")

        report = Report(
            schema_version="1", report_id=uuid5(purchase_id, "trustmesh-westlands-cafe-report-v1"),
            purchase_id=purchase_id, inputs=quote.intent.inputs, evidence_basis="synthetic_fixture",
            source="trustmesh-provider/westlands-cafe-v1",
            indicators=("Synthetic office lunch demand: high", "Synthetic occupancy cost: high"),
            assessment="Pilot weekday lunch service before committing to a lease.",
            limitation="Demonstration inputs only. No observation of Westlands demand or rents.",
        )
        delivery = Delivery(quote_id=quote.quote_id, transaction=proof.tx_hash, report_sha256=digest(report),
                            report=report)
        with self.purchases.store.transaction() as db:
            row = self._lookup(db, purchase_id)
            if row["delivery"] and Receipt.model_validate_json(row["receipt"]) == proof:
                return Delivery.model_validate_json(row["delivery"])
            other = db.execute("SELECT 1 FROM provider_settlements WHERE network = ? AND tx_hash = ?",
                               (proof.network, proof.tx_hash)).fetchone()
            if row["delivery"] or other:
                raise HTTPException(status_code=409, detail="Receipt already bound")
            db.execute("UPDATE provider_settlements SET network = ?, tx_hash = ?, receipt = ?, delivery = ? "
                       "WHERE purchase_id = ?", (proof.network, proof.tx_hash, proof.model_dump_json(),
                                                delivery.model_dump_json(), str(purchase_id)))
        return delivery
