"""Public Concordium Testnet checkout on the existing hosted provider."""

import json
import logging
import os
import re
import subprocess
from collections.abc import Callable
from functools import partial
from hashlib import sha256
from hmac import digest as hmac_digest
from pathlib import Path
from secrets import compare_digest, token_hex
from time import time
from typing import Annotated, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import Field

from .catalog import CatalogFulfillment
from .contracts import Approval, Digest, HttpUrl, IdentityRejected, Intent, NETWORK, PaymentRequest, Provider
from .contracts import Quote, Receipt, Record, SERVICE, SponsorPolicy
from .identity import IdentityPin, IdentityUnavailable
from .policy import denial_reason, digest, same_provider
from .provider_store import PostgresProviderStore
from .purchase_api import BADGE, ORIGIN, PRICE, RECIPIENT, SPONSOR
from .registry import read_finalized_agent
from .sponsor_first import FEE_CAP, GENESIS
from .stage04 import DirectPinnedDiscovery, INPUTS, POLICY

AUTHORIZATION_LIMIT = 100
LOGGER = logging.getLogger(__name__)
SCRIPT = Path(__file__).resolve().parents[1] / "contracts/payment/judge-checkout.mjs"
SPONSOR_POLICY = SponsorPolicy(revision="judge-testnet-v1", sponsor=SPONSOR, max_fee_microccd=FEE_CAP)
ADDRESS = re.compile(r"[1-9A-HJ-NP-Za-km-z]{50}")
TOKEN = re.compile(r"([1-9A-HJ-NP-Za-km-z]{50})\.([0-9]{1,12})\.([a-f0-9]{32})\.([a-f0-9]{64})")
CHALLENGE_TTL = 300
SESSION_TTL = 3600
MAX_QUOTE_CAP = 2**53 - 1


class Conditions(Record):
    account: str
    genesis: Literal[GENESIS]
    service: Literal[SERVICE]
    cap_microccd: Annotated[int, Field(gt=0, le=MAX_QUOTE_CAP)]
    disclosure_allowed: Literal[True]


class WalletConnection(Record):
    account: Annotated[str, Field(pattern=ADDRESS.pattern + "$", min_length=50, max_length=50)]
    genesis: Literal[GENESIS]


class WalletProof(Record):
    challenge: Annotated[str, Field(max_length=170)]
    signature: dict[Literal["0"], dict[Literal["0"], Annotated[str, Field(pattern=r"^[a-fA-F0-9]{128}$")]]]


class Approved(Record):
    quote_sha256: Digest


class Recovery(Record):
    tx_hash: Digest | None = None


class Estimate(Record):
    nonce: Annotated[str, Field(pattern=r"^[1-9][0-9]{0,19}$")]
    height: Annotated[str, Field(pattern=r"^[0-9]{1,20}$")]
    body: Digest
    sponsor_key: Digest
    observed_fee_upper: Annotated[int, Field(gt=0)]


def clock() -> int:
    return int(time())


def run_node(action: str, terms: dict):
    # The signing seed travels only on stdin. Legacy child processes do not need this credential.
    env = {key: value for key, value in os.environ.items() if not key.startswith("TRUSTMESH_JUDGE_")}
    try:
        call = subprocess.run(
            ["node", str(SCRIPT)], input=json.dumps({"action": action, **terms}),
            env=env, text=True, capture_output=True, check=True, timeout=24 if action == "recover" else 12,
        )
        return json.loads(call.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        raise HTTPException(503, "Concordium Testnet checkout is temporarily unavailable.") from None


def configured_checkout(store, read_card: Callable[[str], bytes]):
    seed = os.getenv("TRUSTMESH_JUDGE_SPONSOR_SIGN_KEY")
    if not seed:
        return None
    if not re.fullmatch(r"[a-f0-9]{64}", seed) or not isinstance(store, PostgresProviderStore):
        raise ValueError("Testnet checkout requires a valid sponsor key and persistent PostgreSQL.")
    discovery = DirectPinnedDiscovery(
        IdentityPin(token_id=1980, provider_origin=ORIGIN, owner=RECIPIENT, recipient=RECIPIENT),
        partial(read_finalized_agent, retry_transient=True),
        read_card=read_card,
    )
    return judge_router(
        store, seed, lambda: discovery.verify(BADGE),
        accept_rate_change_risk=os.getenv("TRUSTMESH_JUDGE_ACCEPT_RATE_CHANGE_RISK") == "true",
    )


def wallet_message(challenge: str) -> str:
    return (
        "TrustMesh Testnet checkout\n"
        "Verify ownership of your Concordium wallet. This message does not authorize a payment.\n"
        f"Challenge: {challenge}"
    )


def terms_for(payment: PaymentRequest) -> dict:
    quote = payment.quote
    return {
        "buyer": payment.expected_payer, "payee": quote.recipient, "sponsor": quote.sponsor,
        "amount": quote.price_microccd, "expiry": payment.expires_at, "fee_limit": FEE_CAP,
    }


def load(db, buyer):
    return db.execute("SELECT * FROM judge_checkouts WHERE buyer = ?", (buyer,)).fetchone()


def payment_for(row):
    if row is None:
        raise HTTPException(404, "Start a checkout first.")
    return PaymentRequest.model_validate_json(row["payment"])


def snapshot(row):
    if row is None:
        return {"state": "new"}
    payment = payment_for(row)
    quote = payment.quote
    receipt = Receipt.model_validate_json(row["receipt"]) if row["receipt"] else None
    report = json.loads(row["report"]) if receipt else None
    if receipt:
        state = "completed"
    elif row["authorization"] and not row["authorization_expired"]:
        state = "pending"
    else:
        state = "expired" if clock() >= payment.expires_at - 10 else "review"
    return {
        "state": state, "purchase_id": str(quote.intent.purchase_id),
        "quote_sha256": payment.quote_sha256, "buyer": payment.expected_payer,
        "price_microccd": quote.price_microccd, "cap_microccd": payment.buyer_cap_microccd,
        "payee": quote.recipient, "sponsor": quote.sponsor, "expiry": payment.expires_at,
        "badge": payment.provider.badge, "card_sha256": payment.provider.card_sha256,
        "provider_finalized_block": payment.provider.finalized_block,
        "fee_threshold_microccd": FEE_CAP, "estimated_fee_microccd": row["fee_estimate"],
        "receipt": receipt.model_dump(mode="json") if receipt else None,
        "report": report, "report_sha256": row["report_sha256"],
    }


def judge_router(
    store, seed: str, provider_reader: Callable[[], Provider],
    node: Callable = run_node, *, accept_rate_change_risk: bool = False,
) -> APIRouter:
    with store.transaction() as db:
        db.execute("""CREATE TABLE IF NOT EXISTS judge_checkouts (
            buyer TEXT PRIMARY KEY, payment TEXT NOT NULL, "authorization" TEXT,
            body TEXT, nonce TEXT, start_height TEXT, fee_estimate INTEGER,
            tx_hash TEXT UNIQUE, receipt TEXT, report TEXT, report_sha256 TEXT,
            authorization_expired INTEGER NOT NULL DEFAULT 0
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS judge_authorizations (
            purchase_id TEXT PRIMARY KEY, buyer TEXT NOT NULL, body TEXT NOT NULL UNIQUE
        )""")
        db.execute("""CREATE TABLE IF NOT EXISTS judge_wallet_proofs (
            nonce TEXT PRIMARY KEY, expires_at BIGINT NOT NULL
        )""")
    router = APIRouter(prefix="/judge-api")
    auth_key = hmac_digest(seed.encode(), b"TrustMesh Testnet checkout wallet authentication v1", "sha256")

    def token_mac(purpose: str, payload: str) -> str:
        return hmac_digest(auth_key, f"{purpose}:{payload}".encode(), "sha256").hex()

    def issue_token(purpose: str, buyer: str, expires_at: int) -> str:
        payload = f"{buyer}.{expires_at}.{token_hex(16)}"
        return f"{payload}.{token_mac(purpose, payload)}"

    def read_token(purpose: str, token: str) -> tuple[str, int, str]:
        match = TOKEN.fullmatch(token)
        if match:
            buyer, expiry, nonce, mac = match.groups()
            if int(expiry) > clock() and compare_digest(mac, token_mac(purpose, token.rsplit(".", 1)[0])):
                return buyer, int(expiry), nonce
        raise HTTPException(401, "Connect and verify your Concordium Testnet wallet.")

    def session(request: Request) -> str:
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        buyer, _, _ = read_token("session", token if scheme.lower() == "bearer" else "")
        return buyer

    def verified_provider():
        try:
            return provider_reader()
        except IdentityUnavailable as exc:
            LOGGER.warning("Checkout provider verification unavailable: %s", exc)
            raise HTTPException(503, str(exc)) from None
        except IdentityRejected as exc:
            LOGGER.warning("Checkout provider verification rejected: %s", exc)
            raise HTTPException(409, "The provider badge, Agent Card or registered payee could not be verified.") from None

    def response(data):
        return JSONResponse(data, headers={"Cache-Control": "no-store"})

    @router.post("/wallet/challenge")
    def challenge(connection: WalletConnection):
        if connection.account in (SPONSOR, RECIPIENT):
            raise HTTPException(403, "Connect a buyer wallet on Concordium Testnet.")
        token = issue_token("challenge", connection.account, clock() + CHALLENGE_TTL)
        return response({"challenge": token, "message": wallet_message(token)})

    @router.post("/wallet/session")
    def verify_wallet(proof: WalletProof):
        buyer, expiry, nonce = read_token("challenge", proof.challenge)
        if not proof.signature.get("0", {}).get("0"):
            raise HTTPException(401, "The wallet did not provide a valid signature.")
        with store.transaction() as db:
            if db.execute("SELECT nonce FROM judge_wallet_proofs WHERE nonce = ?", (nonce,)).fetchone():
                raise HTTPException(401, "This wallet challenge was already used. Reconnect your wallet.")
        if node("verify_wallet", {
            "buyer": buyer, "message": wallet_message(proof.challenge), "signature": proof.signature,
        }) is not True:
            raise HTTPException(401, "The wallet signature did not match a supported Testnet account.")
        with store.transaction() as db:
            if expiry <= clock():
                raise HTTPException(401, "The wallet challenge expired. Reconnect your wallet.")
            db.execute("DELETE FROM judge_wallet_proofs WHERE expires_at <= ?", (clock(),))
            inserted = db.execute(
                "INSERT INTO judge_wallet_proofs VALUES (?, ?) ON CONFLICT DO NOTHING RETURNING nonce",
                (nonce, expiry),
            ).fetchone()
            if not inserted:
                raise HTTPException(401, "This wallet challenge was already used. Reconnect your wallet.")
        return response({"token": issue_token("session", buyer, clock() + SESSION_TTL)})

    @router.get("/checkout")
    def review(buyer: str = Depends(session)):
        with store.transaction() as db:
            return response(snapshot(load(db, buyer)))

    @router.post("/quote")
    def quote(conditions: Conditions, buyer: str = Depends(session)):
        if buyer != conditions.account:
            raise HTTPException(403, "Connect and verify the buyer wallet for this checkout.")
        if conditions.cap_microccd < PRICE:
            raise HTTPException(409, "The 0.10 test CCD quote exceeds your spending cap.")
        with store.transaction() as db:
            row = load(db, buyer)
            if row and row["authorization"] and not row["authorization_expired"]:
                return response(snapshot(row))
        provider = verified_provider()
        purchase_id = uuid4()
        now = clock()
        intent = Intent(purchase_id=purchase_id, buyer=buyer, service=SERVICE, inputs=INPUTS)
        offer = Quote(
            quote_id=uuid4(), intent=intent, badge=provider.badge, origin=ORIGIN,
            resource=HttpUrl(f"{ORIGIN}v1/purchases/{purchase_id}/report"), network=NETWORK,
            protocol_version=2, scheme="exact", payment_flow="upfront", asset="CCD",
            price_microccd=PRICE, recipient=RECIPIENT, sponsor=SPONSOR, expiry=now + 120,
        )
        policy = POLICY.model_copy(update={"price_cap_microccd": conditions.cap_microccd})
        if denial_reason(intent, provider, policy, offer, SPONSOR_POLICY, None, now) != "approval_required":
            raise HTTPException(409, "The verified provider or quote is outside your purchase conditions.")
        payment = PaymentRequest(
            attempt_id=purchase_id, quote=offer, quote_sha256=digest(offer), policy_revision=policy.revision,
            buyer_cap_microccd=conditions.cap_microccd, provider=provider, expected_payer=buyer,
            sponsor_policy=SPONSOR_POLICY, expires_at=offer.expiry,
        )
        with store.transaction() as db:
            row = load(db, buyer)
            if not row or not row["authorization"] or row["authorization_expired"]:
                db.execute("""INSERT INTO judge_checkouts (buyer, payment) VALUES (?, ?)
                    ON CONFLICT(buyer) DO UPDATE SET payment = excluded.payment,
                    "authorization" = NULL, body = NULL, nonce = NULL, start_height = NULL, fee_estimate = NULL,
                    authorization_expired = 0""", (buyer, payment.model_dump_json()))
            return response(snapshot(load(db, buyer)))

    def approved_payment(row, approved):
        payment = payment_for(row)
        if approved.quote_sha256 != payment.quote_sha256:
            raise HTTPException(409, "The quote changed. Review it again.")
        if clock() >= payment.expires_at - 10:
            raise HTTPException(410, "The quote expired. Reopen checkout to view its current state.")
        return payment

    def authorization_response(row):
        return response({**snapshot(row), "authorization": json.loads(row["authorization"])})

    @router.post("/authorize")
    def authorize(approved: Approved, buyer: str = Depends(session)):
        with store.transaction() as db:
            row = load(db, buyer)
            payment = approved_payment(row, approved)
            if row["receipt"]:
                return response(snapshot(row))
        if not accept_rate_change_risk:
            raise HTTPException(409, "Sponsored payment is disabled because Testnet has no guaranteed CCD fee cap.")

        current = verified_provider()
        policy = POLICY.model_copy(update={"price_cap_microccd": payment.buyer_cap_microccd})
        owner = Approval(approval_id=payment.attempt_id, policy_revision=policy.revision,
                         quote_sha256=approved.quote_sha256, expires_at=payment.expires_at)
        if not same_provider(payment.provider, current) or denial_reason(
            payment.quote.intent, current, policy, payment.quote, SPONSOR_POLICY, owner, clock(),
        ) is not None:
            raise HTTPException(409, "The approved quote or verified provider changed.")
        terms = terms_for(payment)
        started = clock()
        result = node("estimate", terms)
        if isinstance(result, dict) and result.get("problem"):
            messages = {
                "fee_threshold": "Observed rates through expiry put the sponsor fee estimate above 7.50 test CCD.",
                "fee_evidence": "Current or scheduled Testnet fee rates could not be checked through expiry.",
                "buyer_pending": "The buyer wallet has a pending transaction. Check again after finality.",
                "balance": "The buyer or sponsor wallet has insufficient Testnet funds.",
                "wallet_shape": "Use a canonical Testnet wallet with one signing key.",
            }
            raise HTTPException(409, messages.get(result["problem"], "The fee estimate is unavailable."))
        try:
            estimate = Estimate.model_validate(result)
        except ValueError:
            raise HTTPException(503, "The sponsor estimate is unavailable.") from None
        if estimate.observed_fee_upper > FEE_CAP:
            raise HTTPException(409, "Observed rates through expiry put the sponsor fee estimate above 7.50 test CCD.")

        with store.transaction() as db:
            row = load(db, buyer)
            approved_payment(row, approved)
            if row["receipt"]:
                return response(snapshot(row))
            if clock() - started >= 15:
                raise HTTPException(409, "The fee estimate aged while waiting. Try again.")
            if row["authorization"]:
                if row["authorization_expired"] or row["body"] != estimate.body:
                    raise HTTPException(409, "The previous authorization no longer matches the current Testnet state.")
                db.execute("UPDATE judge_checkouts SET fee_estimate = ? WHERE buyer = ?",
                           (estimate.observed_fee_upper, buyer))
                return authorization_response(load(db, buyer))
            count = db.execute("SELECT COUNT(*) AS total FROM judge_authorizations")
            if count.fetchone()["total"] >= AUTHORIZATION_LIMIT:
                raise HTTPException(409, "The pilot reached its sponsorship authorization limit.")
            db.execute("INSERT INTO judge_authorizations VALUES (?, ?, ?)",
                       (str(payment.attempt_id), buyer, estimate.body))
            authorization = node("sign", {**terms, **estimate.model_dump(), "seed": seed})
            db.execute("""UPDATE judge_checkouts
                SET "authorization" = ?, body = ?, nonce = ?, start_height = ?, fee_estimate = ? WHERE buyer = ?""",
                (json.dumps(authorization), estimate.body, estimate.nonce, estimate.height,
                 estimate.observed_fee_upper, buyer))
            return authorization_response(load(db, buyer))

    @router.post("/recover")
    def recover(query: Recovery, buyer: str = Depends(session)):
        with store.transaction() as db:
            row = load(db, buyer)
            if not row or row["receipt"] or not row["authorization"] or row["authorization_expired"]:
                return response(snapshot(row))
            payment = payment_for(row)
            terms = {**terms_for(payment), "body": row["body"], "nonce": row["nonce"],
                     "height": row["start_height"], "hint": query.tx_hash}
        evidence = node("recover", terms)
        if evidence is None:
            return response(snapshot(row))
        if evidence == {"expired": True}:
            with store.transaction() as db:
                latest = load(db, buyer)
                if latest["body"] == terms["body"] and not latest["receipt"]:
                    db.execute("UPDATE judge_checkouts SET authorization_expired = 1 WHERE buyer = ?", (buyer,))
                return response(snapshot(load(db, buyer)))
        try:
            receipt = Receipt(
                **evidence, attempt_id=payment.attempt_id, quote_sha256=payment.quote_sha256,
                network=NETWORK, asset="CCD",
            )
        except (ValueError, TypeError):
            raise HTTPException(503, "Finalized receipt evidence was invalid.") from None
        quote = payment.quote
        if (receipt.payer, receipt.recipient, receipt.amount_microccd, receipt.sponsor) != (
            buyer, quote.recipient, quote.price_microccd, quote.sponsor,
        ):
            raise HTTPException(409, "Finalized receipt does not match the sponsored purchase.")
        report = CatalogFulfillment().retrieve(quote, receipt)
        with store.transaction() as db:
            row = load(db, buyer)
            if row["body"] == terms["body"] and not row["receipt"]:
                db.execute("""UPDATE judge_checkouts SET tx_hash = ?, receipt = ?, report = ?, report_sha256 = ?
                    WHERE buyer = ?""", (receipt.tx_hash, receipt.model_dump_json(), report.model_dump_json(),
                                         digest(report), buyer))
            return response(snapshot(load(db, buyer)))
    return router
