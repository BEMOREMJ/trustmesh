from dataclasses import dataclass
from sqlite3 import IntegrityError
from typing import Callable
from uuid import uuid4

from .contracts import (
    Approval, DiscoveryPort, FulfillmentPort, IdentityRejected, Intent, PaymentNotSubmitted, PaymentPort, PaymentRequest,
    Policy, Provider, Quote, QuotePort, Receipt, Report, SponsorPolicy,
)
from .policy import denial_reason, digest, same_provider, verify_provider
from .store import Store


class DeliveryUnavailable(Exception):
    pass


class QuoteUnavailable(Exception):
    pass


def verified_quote(
    discovery: DiscoveryPort, quotes: QuotePort, intent: Intent, clock: Callable[[], int],
) -> tuple[Provider, Quote]:
    badge = discovery.discover()
    provider = discovery.verify(badge)
    if not verify_provider(provider, badge):
        raise IdentityRejected("provider did not pass policy verification")
    return provider, quotes.request_quote(provider, intent, clock())


@dataclass(frozen=True)
class Result:
    state: str
    reason: str | None
    receipt: Receipt | None
    report: Report | None
    report_sha256: str | None


class Workflow:
    def __init__(
        self, store: Store, discovery: DiscoveryPort, quotes: QuotePort,
        payment: PaymentPort, fulfillment: FulfillmentPort, clock: Callable[[], int],
        *, single_attempt: bool = False,
    ):
        self.store = store
        self.discovery = discovery
        self.quotes = quotes
        self.payment = payment
        self.fulfillment = fulfillment
        self.clock = clock
        self.single_attempt = single_attempt

    def purchase(
        self, intent: Intent, policy: Policy, expected_payer: str,
        sponsor: SponsorPolicy, approval: Approval | None = None,
    ) -> Result:
        purchase_id = str(intent.purchase_id)
        with self.store.transaction() as db:
            previous = self.store.result(db, purchase_id)
            if previous:
                self._require_same_intent(previous, intent)
                return self._result(previous)

        provider = quote = request = None
        reason = "scope_denied"
        if policy.service == intent.service and policy.allowed_inputs == intent.inputs:
            try:
                provider, quote = verified_quote(self.discovery, self.quotes, intent, self.clock)
            except IdentityRejected:
                reason = "invalid_provider"
            except QuoteUnavailable:
                reason = "quote_unavailable"
            if quote is not None:
                badge = provider.badge
                reason = denial_reason(intent, provider, policy, quote, sponsor, approval, self.clock())
                if reason is None:
                    try:
                        current = self.discovery.verify(badge)
                    except IdentityRejected:
                        current = None
                    provider_unchanged = (
                        current is not None and verify_provider(current, badge)
                        and same_provider(provider, current)
                    )
                    if provider_unchanged:
                        provider = current
                        reason = denial_reason(
                            intent, provider, policy, quote, sponsor, approval, self.clock()
                        )
                    else:
                        reason = "provider_rotated"
                if reason is None:
                    expires_at = approval.expires_at if policy.approval == "required" else quote.expiry
                    request = PaymentRequest(
                        attempt_id=uuid4(), quote=quote, quote_sha256=digest(quote),
                        policy_revision=policy.revision, buyer_cap_microccd=policy.price_cap_microccd,
                        provider=provider, expected_payer=expected_payer,
                        sponsor_policy=sponsor, expires_at=expires_at,
                    )

        with self.store.transaction() as db:
            previous = self.store.result(db, purchase_id)
            if previous:
                self._require_same_intent(previous, intent)
                return self._result(previous)

            if request and self.clock() >= request.expires_at:
                request = None
                reason = "quote_expiry_invalid"
            if request and self.single_attempt and db.execute("SELECT 1 FROM attempts LIMIT 1").fetchone():
                request = None
                reason = "existing_attempt_requires_reconciliation"
            state = "payment_pending" if request else "rejected"
            db.execute(
                "INSERT INTO purchases VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (purchase_id, intent.buyer, intent.model_dump_json(), policy.model_dump_json(),
                 state, reason, self._json(provider), self._json(quote), self._json(approval)),
            )
            if provider:
                self.store.event(db, purchase_id, "identity", "provider_checked")
            if quote:
                self.store.event(db, purchase_id, "quote", "quote_received")
            if request:
                db.execute(
                    "INSERT INTO reservations VALUES (?, ?)",
                    (purchase_id, str(request.quote.price_microccd)),
                )
                db.execute(
                    "INSERT INTO attempts VALUES (?, ?, ?)",
                    (purchase_id, str(request.attempt_id), request.model_dump_json()),
                )
            self.store.event(db, purchase_id, "policy", reason or "payment_reserved")

        if request:
            try:
                receipt = self.payment.submit(request)
            except PaymentNotSubmitted:
                with self.store.transaction() as db:
                    db.execute(
                        "UPDATE purchases SET state = 'rejected', reason = ? WHERE id = ?",
                        ("payment_preflight_rejected", purchase_id),
                    )
                    self.store.event(db, purchase_id, "payment", "payment_preflight_rejected")
                    return self._result(self.store.result(db, purchase_id))
            except TimeoutError:
                return self._record_pending(purchase_id, "submission_unknown")
            if not self._accept_receipt(request, receipt):
                return self._read(purchase_id)
            return self.recover(intent)
        return self._read(purchase_id)

    def recover(self, intent: Intent) -> Result:
        """Read payment evidence or retry report retrieval for the authorized intent."""
        purchase_id = str(intent.purchase_id)
        with self.store.transaction() as db:
            row = self.store.result(db, purchase_id)
            self._require_same_intent(row, intent)
            if row["state"] in ("completed", "rejected"):
                return self._result(row)
            request = PaymentRequest.model_validate_json(row["request"])
            needs_reconciliation = row["state"] == "payment_pending"

        if needs_reconciliation:
            try:
                receipt = self.payment.reconcile(request)
            except TimeoutError:
                return self._read(purchase_id)
            if receipt is None or not self._accept_receipt(request, receipt):
                return self._read(purchase_id)

        settled = self._read(purchase_id)
        if settled.state == "completed":
            return settled
        try:
            report = self.fulfillment.retrieve(request.quote, settled.receipt)
        except (DeliveryUnavailable, TimeoutError):
            return self._record_pending(purchase_id, "delivery_unavailable", "delivery_due")

        if report.purchase_id != intent.purchase_id or report.inputs != intent.inputs:
            return self._record_pending(purchase_id, "report_binding_mismatch", "delivery_due")

        with self.store.transaction() as db:
            row = self.store.result(db, purchase_id)
            if row["state"] == "delivery_due":
                db.execute(
                    "INSERT INTO fulfillments VALUES (?, ?, ?, ?)",
                    (purchase_id, str(report.report_id), digest(report), report.model_dump_json()),
                )
                db.execute(
                    "UPDATE purchases SET state = 'completed', reason = NULL WHERE id = ?",
                    (purchase_id,),
                )
                self.store.event(db, purchase_id, "fulfillment", "report_recorded")
            return self._result(self.store.result(db, purchase_id))

    def _accept_receipt(self, request: PaymentRequest, receipt: Receipt) -> bool:
        quote = request.quote
        purchase_id = str(quote.intent.purchase_id)
        if (
            receipt.attempt_id != request.attempt_id
            or receipt.quote_sha256 != request.quote_sha256
            or receipt.network != quote.network
            or receipt.payer != request.expected_payer
            or receipt.asset != quote.asset
            or receipt.amount_microccd != quote.price_microccd
            or receipt.recipient != quote.recipient
            or receipt.sponsor != request.sponsor_policy.sponsor
            or receipt.fee_microccd > request.sponsor_policy.max_fee_microccd
        ):
            self._record_pending(purchase_id, "receipt_binding_mismatch")
            return False

        try:
            with self.store.transaction() as db:
                row = self.store.result(db, purchase_id)
                previous = row["evidence"]
                if row["state"] != "payment_pending":
                    return previous is not None and Receipt.model_validate_json(previous) == receipt
                db.execute(
                    "INSERT INTO receipts VALUES (?, ?, ?, ?)",
                    (purchase_id, receipt.network, receipt.tx_hash, receipt.model_dump_json()),
                )
                db.execute(
                    "UPDATE purchases SET state = 'delivery_due', reason = NULL WHERE id = ?",
                    (purchase_id,),
                )
                self.store.event(db, purchase_id, "payment", "settlement_recorded")
        except IntegrityError:
            self._record_pending(purchase_id, "receipt_already_claimed")
            return False
        return True

    def _record_pending(self, purchase_id: str, reason: str, state: str = "payment_pending"):
        with self.store.transaction() as db:
            db.execute(
                "UPDATE purchases SET reason = ? WHERE id = ? AND state = ?",
                (reason, purchase_id, state),
            )
            component = "payment" if state == "payment_pending" else "fulfillment"
            self.store.event(db, purchase_id, component, reason)
            return self._result(self.store.result(db, purchase_id))

    def _read(self, purchase_id: str):
        with self.store.transaction() as db:
            return self._result(self.store.result(db, purchase_id))

    @staticmethod
    def _require_same_intent(row, intent: Intent):
        if row is None or Intent.model_validate_json(row["intent"]) != intent:
            raise LookupError("purchase unavailable")

    @staticmethod
    def _json(record: Provider | Quote | Approval | None):
        return record.model_dump_json() if record else None

    @staticmethod
    def _result(row):
        return Result(
            row["state"], row["reason"],
            Receipt.model_validate_json(row["evidence"]) if row["evidence"] else None,
            Report.model_validate_json(row["report"]) if row["report"] else None,
            row["digest"],
        )
