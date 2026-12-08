"""No-funds sponsor-first checkout. Its ledger and fee schedule are controlled fixtures."""

import json
import subprocess
from pathlib import Path
from time import time
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request
from pydantic import Field

from .contracts import (
    Approval, Digest, HttpUrl, Intent, NETWORK, PaymentRequest, Provider, Receipt, Record, Report, SERVICE, SponsorPolicy,
)
from .fixtures import FixtureFulfillment
from .policy import denial_reason, digest
from .purchase_api import BADGE, BUYER_CAP, CARD, ORIGIN, PAYER, PRICE, RECIPIENT, SPONSOR, PurchaseAPI
from .stage04 import INPUTS, POLICY
from .store import Store
from .x402 import ChallengeRejected, require_payment_challenge

router = APIRouter(prefix="/api/sponsor-first")
GENESIS = "4221332d34e1694168c2a0c0b3fd0f273809612cb13d000d5c2e00e85f50f796"
FEE_CAP = 7_500_000
# Controlled chain model: 10,000 now and at most 10,755 through every fixture expiry.
FIXTURE_RATE_LIMIT = 10_755
SCRIPT = Path(__file__).resolve().parents[1] / "contracts/payment/sponsor-first-dry.mjs"
SPONSOR_POLICY = SponsorPolicy(revision="sponsor-first-dry", sponsor=SPONSOR, max_fee_microccd=FEE_CAP)


class WalletSelection(Record):
    account: str
    genesis: str


class Conditions(WalletSelection):
    cap_microccd: int = Field(gt=0, le=BUYER_CAP)
    disclosure_allowed: Literal[True]


class ApprovedQuote(WalletSelection):
    quote_sha256: Digest


class FixtureObservation(Record):
    outcome: Literal["missing", "wrong_body", "unfinalized", "rejected", "finalized"]


def initialize(store: Store):
    with store.transaction() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS sponsor_first_quotes (
            id TEXT PRIMARY KEY, request TEXT NOT NULL)""")
        db.execute("""CREATE TABLE IF NOT EXISTS sponsor_first_attempts (
            purchase_id TEXT PRIMARY KEY REFERENCES sponsor_first_quotes(id),
            sender TEXT NOT NULL, nonce INTEGER NOT NULL, body TEXT NOT NULL, fee_bound INTEGER NOT NULL,
            receipt TEXT, report TEXT, UNIQUE(sender, nonce))""")
        db.execute("""CREATE TABLE IF NOT EXISTS sponsor_first_fixture_ledger (
            sender TEXT NOT NULL, nonce INTEGER NOT NULL, body TEXT NOT NULL,
            tx_hash TEXT NOT NULL, status TEXT NOT NULL, block TEXT NOT NULL, fee INTEGER NOT NULL,
            PRIMARY KEY(sender, nonce))""")


def clock():
    return int(time())


def verify_selection(selection: WalletSelection):
    if selection.genesis != GENESIS:
        raise HTTPException(409, "Select Concordium Testnet.")
    if selection.account != PAYER:
        raise HTTPException(409, "Select the configured buyer account. The sponsor account pays fees separately.")


def fixture_provider():
    return Provider(
        badge=BADGE, network=NETWORK, registry_index=12802, registry_subindex=0, status="active",
        origin=ORIGIN, a2a_url=HttpUrl(f"{ORIGIN}rpc"), card_sha256=CARD,
        finalized_block="1" * 64, recipient=RECIPIENT, protocol="1.0",
    )


def sdk_transaction(payment: PaymentRequest, nonce: int, *, fixture=False, wrong_body=False):
    quote = payment.quote
    data = {
        "sender": payment.expected_payer, "sponsor": quote.sponsor, "payee": quote.recipient,
        "amount": quote.price_microccd, "nonce": nonce,
        "expiry": payment.expires_at - int(wrong_body), "finalize_fixture": fixture,
    }
    try:
        call = subprocess.run(["node", str(SCRIPT)], input=json.dumps(data), capture_output=True,
                              text=True, check=True, timeout=12)
        return json.loads(call.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        raise HTTPException(503, "The offline transaction builder is unavailable.") from None


def purchase(db, purchase_id: UUID):
    row = db.execute("SELECT request FROM sponsor_first_quotes WHERE id = ?", (str(purchase_id),)).fetchone()
    if row is None:
        raise HTTPException(404, "Checkout not found.")
    return PaymentRequest.model_validate_json(row["request"])


def attempt(db, purchase_id: UUID):
    return db.execute("SELECT * FROM sponsor_first_attempts WHERE purchase_id = ?", (str(purchase_id),)).fetchone()


def snapshot(payment: PaymentRequest, row):
    return {
        "purchase_id": payment.quote.intent.purchase_id, "quote_sha256": payment.quote_sha256,
        "price_microccd": payment.quote.price_microccd, "cap_microccd": payment.buyer_cap_microccd,
        "payee": payment.quote.recipient, "expiry": payment.expires_at, "fee_cap_microccd": FEE_CAP,
        "broadcast_enabled": False, "challenge_status": 402,
        "report_sha256": digest(Report.model_validate_json(row["report"])) if row and row["report"] else None,
        "state": "completed" if row and row["receipt"] else "pending" if row else "review",
        "reservation": {"nonce": row["nonce"], "body_sha256": row["body"], "fee_bound_microccd": row["fee_bound"]}
        if row else None,
        "receipt": json.loads(row["receipt"]) if row and row["receipt"] else None,
        "report": json.loads(row["report"]) if row and row["report"] else None,
    }


@router.post("/quote", status_code=201)
def quote_purchase(conditions: Conditions, http: Request):
    verify_selection(conditions)
    if conditions.cap_microccd < PRICE:
        raise HTTPException(409, "The 0.10 test CCD quote exceeds your spending cap.")
    store = http.app.state.store
    with store.transaction() as db:
        pending = db.execute(
            "SELECT purchase_id FROM sponsor_first_attempts WHERE sender = ? AND receipt IS NULL", (PAYER,)
        ).fetchone()
        if pending:
            existing = UUID(pending["purchase_id"])
            return snapshot(purchase(db, existing), attempt(db, existing))
    purchase_id = uuid4()
    now = clock()
    api = PurchaseAPI(store, clock=lambda: now)
    provider = fixture_provider()
    intent = Intent(purchase_id=purchase_id, buyer=PAYER, service=SERVICE, inputs=INPUTS)
    quote = api.quote(intent).quote
    policy = POLICY.model_copy(update={"price_cap_microccd": conditions.cap_microccd})
    if denial_reason(intent, provider, policy, quote, SPONSOR_POLICY, None, now) != "approval_required":
        raise HTTPException(409, "The quote or provider is outside the purchase policy.")
    payment = PaymentRequest(
        attempt_id=purchase_id, quote=quote, quote_sha256=digest(quote),
        policy_revision=policy.revision, buyer_cap_microccd=conditions.cap_microccd,
        provider=provider, expected_payer=PAYER, sponsor_policy=SPONSOR_POLICY,
        expires_at=now + 60,
    )
    challenge = api.challenge(purchase_id)
    try:
        require_payment_challenge(payment, provider, now, challenge.status_code, challenge.headers["payment-required"])
    except ChallengeRejected:
        raise HTTPException(409, "The x402 challenge does not match the quote.") from None
    with store.transaction() as db:
        db.execute("INSERT INTO sponsor_first_quotes VALUES (?, ?)", (str(purchase_id), payment.model_dump_json()))
    return snapshot(payment, None)


@router.get("/{purchase_id}")
def review(purchase_id: UUID, http: Request):
    with http.app.state.store.transaction() as db:
        return snapshot(purchase(db, purchase_id), attempt(db, purchase_id))


@router.post("/{purchase_id}/reserve")
def reserve(purchase_id: UUID, approval: ApprovedQuote, http: Request):
    verify_selection(approval)
    with http.app.state.store.transaction() as db:
        payment = purchase(db, purchase_id)
        if approval.quote_sha256 != payment.quote_sha256:
            raise HTTPException(409, "Quote changed. Review the purchase again.")
        row = attempt(db, purchase_id)
        if row:
            return snapshot(payment, row)
        current = fixture_provider()
        now = clock()
        policy = POLICY.model_copy(update={"price_cap_microccd": payment.buyer_cap_microccd})
        owner = Approval(approval_id=purchase_id, policy_revision=policy.revision,
                         quote_sha256=approval.quote_sha256, expires_at=payment.expires_at)
        if now >= payment.expires_at or current != payment.provider or denial_reason(
            payment.quote.intent, current, policy, payment.quote, payment.sponsor_policy, owner, now,
        ) is not None:
            raise HTTPException(409, "The provider or approved quote is no longer valid.")
        other = db.execute(
            "SELECT purchase_id FROM sponsor_first_attempts WHERE sender = ? AND receipt IS NULL", (PAYER,)
        ).fetchone()
        if other:
            raise HTTPException(409, f"A checkout is pending. Recover purchase {other['purchase_id']} first.")
        nonce = db.execute("SELECT COALESCE(MAX(nonce), 0) + 1 FROM sponsor_first_attempts WHERE sender = ?",
                           (PAYER,)).fetchone()[0]
        body = sdk_transaction(payment, nonce)
        fee = body["energy"] * FIXTURE_RATE_LIMIT
        if fee > FEE_CAP or clock() >= payment.expires_at:
            raise HTTPException(409, "The fee or expiry bound could not be established.")
        db.execute("INSERT INTO sponsor_first_attempts VALUES (?, ?, ?, ?, ?, NULL, NULL)",
                   (str(purchase_id), PAYER, nonce, body["body"], fee))
        return snapshot(payment, attempt(db, purchase_id))


def reconcile(db, payment: PaymentRequest, row):
    if row is None or row["receipt"]:
        return row
    found = db.execute("SELECT * FROM sponsor_first_fixture_ledger WHERE sender = ? AND nonce = ?",
                       (row["sender"], row["nonce"])).fetchone()
    if not found or found["body"] != row["body"] or found["status"] != "finalized_success" or not 0 < found["fee"] <= row["fee_bound"]:
        return row
    quote = payment.quote
    receipt = Receipt(
        attempt_id=payment.attempt_id, quote_sha256=payment.quote_sha256, network=quote.network,
        tx_hash=found["tx_hash"], finalized_block=found["block"], outcome="success", payer=row["sender"],
        asset=quote.asset, amount_microccd=quote.price_microccd, recipient=quote.recipient,
        sponsor=quote.sponsor, fee_microccd=found["fee"],
    )
    report = FixtureFulfillment().retrieve(quote, receipt)
    db.execute("UPDATE sponsor_first_attempts SET receipt = ?, report = ? WHERE purchase_id = ?",
               (receipt.model_dump_json(), report.model_dump_json(), str(quote.intent.purchase_id)))
    return attempt(db, quote.intent.purchase_id)


@router.post("/{purchase_id}/recover")
def recover(purchase_id: UUID, http: Request):
    with http.app.state.store.transaction() as db:
        payment = purchase(db, purchase_id)
        return snapshot(payment, reconcile(db, payment, attempt(db, purchase_id)))


@router.post("/{purchase_id}/fixture")
def fixture(purchase_id: UUID, evidence: FixtureObservation, http: Request):
    """Operate a private synthetic ledger. No wallet authorization or node submission."""
    with http.app.state.store.transaction() as db:
        payment = purchase(db, purchase_id)
        row = attempt(db, purchase_id)
        if row is None:
            raise HTTPException(409, "Reserve an approved quote first.")
        if row["receipt"] is None and evidence.outcome != "missing":
            tx = sdk_transaction(payment, row["nonce"], fixture=True, wrong_body=evidence.outcome == "wrong_body")
            status = {"wrong_body": "finalized_success", "unfinalized": "pending",
                      "rejected": "finalized_reject", "finalized": "finalized_success"}[evidence.outcome]
            db.execute("INSERT OR REPLACE INTO sponsor_first_fixture_ledger VALUES (?, ?, ?, ?, ?, ?, ?)",
                       (row["sender"], row["nonce"], tx["body"], tx["fixture_hash"], status, "2" * 64,
                        tx["energy"] * 10_000))
        return snapshot(payment, reconcile(db, payment, row))
