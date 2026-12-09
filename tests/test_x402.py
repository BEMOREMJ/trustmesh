import base64
import json
from uuid import uuid4

import pytest

from trustmesh.contracts import PaymentRequest
from trustmesh.fixtures import BUYER_PAYER, NOW, POLICY, PROVIDER, SPONSOR, FixtureQuotes, intent
from trustmesh.policy import digest
from trustmesh.x402 import ChallengeRejected, require_payment_challenge


@pytest.fixture
def prepared():
    quote = FixtureQuotes().request_quote(PROVIDER, intent("x402"), NOW)
    request = PaymentRequest(
        attempt_id=uuid4(), quote=quote, quote_sha256=digest(quote),
        policy_revision=POLICY.revision, buyer_cap_microccd=POLICY.price_cap_microccd,
        provider=PROVIDER, expected_payer=BUYER_PAYER, sponsor_policy=SPONSOR,
        expires_at=quote.expiry,
    )
    offer = {
        "scheme": "exact", "network": quote.network, "asset": "CCD",
        "payTo": quote.recipient, "amount": "100000", "maxTimeoutSeconds": 60,
        "extra": {"feePayer": quote.sponsor, "paymentFlow": "upfront"},
    }
    challenge = {
        "x402Version": 2, "resource": {"url": str(quote.resource)}, "accepts": [offer],
    }
    return request, challenge, offer


def encode(data):
    return base64.b64encode(json.dumps(data).encode()).decode()


def test_checked_offer(prepared):
    request, challenge, offer = prepared
    current = PROVIDER.model_copy(update={"finalized_block": "3" * 64})
    assert require_payment_challenge(request, current, NOW, 402, encode(challenge)) == offer


@pytest.mark.parametrize(("field", "value"), [
    ("payTo", "different-wallet"), ("network", "ccd:mainnet"), ("asset", "PLT"),
    ("amount", "100001"), ("amount", 100000), ("scheme", "upto"),
    ("extra", {"feePayer": "different-sponsor", "paymentFlow": "upfront"}),
    ("extra", {"feePayer": SPONSOR.sponsor, "paymentFlow": "deferred"}),
    ("maxTimeoutSeconds", 121), ("maxTimeoutSeconds", True),
])
def test_changed_offer(prepared, field, value):
    request, challenge, offer = prepared
    offer[field] = value
    with pytest.raises(ChallengeRejected, match="payment_terms_mismatch"):
        require_payment_challenge(request, PROVIDER, NOW, 402, encode(challenge))


@pytest.mark.parametrize(("change", "reason"), [
    ("identity", "provider_changed"), ("budget", "over_budget"), ("expiry", "expired"),
    ("resource", "resource_or_protocol_mismatch"), ("status", "missing_payment_challenge"),
    ("bad_header", "invalid_payment_challenge"), ("duplicate_offer", "payment_terms_mismatch"),
    ("duplicate_member", "invalid_payment_challenge"),
])
def test_rejected_challenge(prepared, change, reason):
    request, challenge, offer = prepared
    provider, now, status = PROVIDER, NOW, 402
    if change == "identity":
        provider = PROVIDER.model_copy(update={"card_sha256": "4" * 64})
    elif change == "budget":
        request = request.model_copy(update={"buyer_cap_microccd": 99_999})
    elif change == "expiry":
        now = request.expires_at
    elif change == "resource":
        challenge["resource"]["url"] = "https://different.example/report"
    elif change == "status":
        status = 200
    elif change == "duplicate_offer":
        challenge["accepts"].append(offer)
    header = encode(challenge)
    if change == "bad_header":
        header = "not base64"
    elif change == "duplicate_member":
        raw = json.dumps(challenge).replace('"x402Version": 2', '"x402Version": 1, "x402Version": 2')
        header = base64.b64encode(raw.encode()).decode()
    with pytest.raises(ChallengeRejected, match=reason):
        require_payment_challenge(request, provider, now, status, header)



def test_workflow_checks_http_402_before_signing_and_recovers_delivery(tmp_path, prepared):
    from fastapi import FastAPI
    from fastapi.responses import JSONResponse
    from fastapi.testclient import TestClient

    from trustmesh.fixtures import FixtureDiscovery, FixtureFulfillment, FixturePayment
    from trustmesh.store import Store
    from trustmesh.workflow import Workflow
    from trustmesh.x402 import ChallengeCheckedPayment

    app = FastAPI()
    _, challenge, offer = prepared
    payment, delivery, quotes = FixturePayment(), FixtureFulfillment(), FixtureQuotes()
    discovery = FixtureDiscovery()
    store_file = tmp_path / "purchases.sqlite3"

    @app.get("/v1/purchases/{purchase_id}/report")
    def report_challenge(purchase_id: str):
        challenge["resource"]["url"] = f"https://provider.example/v1/purchases/{purchase_id}/report"
        return JSONResponse({}, status_code=402, headers={"PAYMENT-REQUIRED": encode(challenge)})

    with TestClient(app, base_url="https://provider.example") as client:
        def fetch_unpaid(url):
            response = client.get(url, follow_redirects=False)
            assert response.json() == {}
            return response.status_code, response.headers["PAYMENT-REQUIRED"]

        def submit_checked(request, offer):
            assert offer["payTo"] == request.provider.recipient
            return payment.submit(request)

        adapter = ChallengeCheckedPayment(
            discovery, fetch_unpaid, submit_checked, payment.reconcile, lambda: NOW,
        )
        workflow = Workflow(Store(store_file), discovery, quotes, adapter, delivery, lambda: NOW)
        offer["payTo"] = "different-wallet"
        denied = workflow.purchase(intent("wrong-payee"), POLICY, BUYER_PAYER, SPONSOR)
        assert (denied.state, denied.reason, payment.calls) == (
            "rejected", "payment_preflight_rejected", 0,
        )

        offer["payTo"] = PROVIDER.recipient
        delivery.unavailable = True
        purchase = intent("authorized")
        initial = workflow.purchase(purchase, POLICY, BUYER_PAYER, SPONSOR)
        assert initial.state == "delivery_due"
        assert initial.report is None

        delivery.unavailable = False
        restarted = Workflow(Store(store_file), discovery, quotes, adapter, delivery, lambda: NOW)
        recovered = restarted.recover(purchase)
        assert recovered.state == "completed"
        assert recovered.report.purchase_id == purchase.purchase_id
        assert restarted.purchase(purchase, POLICY, BUYER_PAYER, SPONSOR) == recovered
        assert payment.calls == 1
