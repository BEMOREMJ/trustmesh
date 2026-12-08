import base64
import json
import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import HttpUrl

from trustmesh.contracts import Approval, Intent, NETWORK, Receipt, SERVICE, SponsorPolicy
from trustmesh.fixtures import FixtureDiscovery, FixtureFulfillment, FixturePayment, NOW, PROVIDER
from trustmesh.provider import configured_app, create_app
from trustmesh.provider_settlement import Confirmation, ProviderSettlement
from trustmesh.provider_store import PostgresProviderStore
from trustmesh.policy import digest
from trustmesh.purchase_api import BADGE, CARD, ORIGIN, PAYER, RECIPIENT, SPONSOR, PurchaseAPI
from trustmesh.stage04 import INPUTS, POLICY, ProviderHTTP, preflight
from trustmesh.stage04_checkout import LocalBridge
from trustmesh.store import Store
from trustmesh.workflow import QuoteUnavailable, Workflow
from trustmesh.x402 import ChallengeCheckedPayment, ChallengeRejected


POSTGRES_TEST_URL = os.getenv("TRUSTMESH_TEST_PROVIDER_DATABASE_URL")


def test_sqlite_configuration_cannot_enable_paid_routes(tmp_path, monkeypatch):
    monkeypatch.setenv("TRUSTMESH_CARD_DIGEST", CARD)
    monkeypatch.setenv("TRUSTMESH_PROVIDER_TOKEN", "fixture-token")
    monkeypatch.setenv("TRUSTMESH_PROVIDER_DB", str(tmp_path / "temporary.sqlite3"))
    monkeypatch.delenv("TRUSTMESH_PROVIDER_DATABASE_URL", raising=False)
    monkeypatch.setenv("TRUSTMESH_CONFIRMATION_TOKEN", "a-distinct-fixture-token-of-at-least-32-bytes")
    with pytest.raises(ValueError, match="hosted settlement requires PostgreSQL"):
        configured_app()


@pytest.fixture(params=["sqlite", "postgres"] if POSTGRES_TEST_URL else ["sqlite"])
def demo(tmp_path, request):
    db = tmp_path / "provider.sqlite3"
    clock = [NOW]
    provider = PROVIDER.model_copy(update={
        "badge": BADGE, "origin": ORIGIN, "a2a_url": HttpUrl(f"{ORIGIN}rpc"),
        "recipient": RECIPIENT, "card_sha256": CARD,
    })
    intent = Intent(purchase_id=uuid4(), buyer=PAYER, service=SERVICE, inputs=INPUTS)
    sponsor = SponsorPolicy(revision="fixture", sponsor=SPONSOR, max_fee_microccd=1)

    def start(price=100_000, receipt_reader=None):
        store = PostgresProviderStore(POSTGRES_TEST_URL) if request.param == "postgres" else Store(db)
        api = PurchaseAPI(store, lambda: clock[0], price_microccd=price)
        settlement = ProviderSettlement(api, receipt_reader) if receipt_reader else None
        app = create_app(tmp_path, CARD, "fixture-token", api, settlement, "fixture-confirmation")
        return TestClient(app, base_url=str(ORIGIN))

    return start, clock, provider, intent, sponsor


def test_a2a_to_402_and_immutable_restart(demo):
    start, clock, provider, intent, sponsor = demo
    with start() as client:
        result = preflight(FixtureDiscovery(provider), ProviderHTTP(client, "fixture-token"),
                           intent, sponsor, lambda: clock[0])
    assert result["policy"] == "approval_required"
    assert result["http_status"] == 402
    assert result["terms"]["amount"] == "100000"
    assert result["terms"]["network"] == NETWORK
    assert result["terms"]["extra"]["feePayer"] == SPONSOR
    assert not result["submitted"]

    with start(200_000) as restarted:
        same_quote = ProviderHTTP(restarted, "fixture-token").request_quote(provider, intent, clock[0])
        assert str(same_quote.quote_id) == result["quote_id"]
        assert same_quote.price_microccd == 100_000
        response = restarted.get(str(same_quote.resource))
        assert response.status_code == 401
        response = restarted.get(str(same_quote.resource), headers={
            "Authorization": "Bearer fixture-token", "PAYMENT-SIGNATURE": "unexpected",
        })
        assert response.status_code == 503
        clock[0] = same_quote.expiry
        assert restarted.get(
            str(same_quote.resource), headers={"Authorization": "Bearer fixture-token"},
        ).status_code == 410
        with pytest.raises(QuoteUnavailable):
            ProviderHTTP(restarted, "fixture-token").request_quote(provider, intent, clock[0])


@pytest.mark.parametrize(("revoked", "expected"), [(True, "invalid_provider"), (False, "over_budget")])
def test_denials_use_workflow_and_never_pay(demo, tmp_path, revoked, expected):
    start, clock, provider, intent, sponsor = demo
    if revoked:
        provider = provider.model_copy(update={"status": "revoked"})
    payment = FixturePayment()
    with start(200_000) as client:
        quote_port = ProviderHTTP(client, "fixture-token")
        workflow = Workflow(Store(tmp_path / "buyer.sqlite3"), FixtureDiscovery(provider),
                            quote_port, payment, FixtureFulfillment(), lambda: clock[0])
        result = workflow.purchase(intent, POLICY, PAYER, sponsor)
    assert (result.state, result.reason, payment.calls) == ("rejected", expected, 0)
    assert (quote_port.request_id is None) == revoked


def test_challenge_recipient_change_rejected(demo, monkeypatch):
    start, clock, provider, intent, sponsor = demo
    with start() as client:
        quote_port = ProviderHTTP(client, "fixture-token")
        original = quote_port.unpaid

        def altered(url):
            status, header = original(url)
            value = json.loads(base64.b64decode(header))
            value["accepts"][0]["payTo"] = PAYER
            return status, base64.b64encode(json.dumps(value).encode()).decode()

        monkeypatch.setattr(quote_port, "unpaid", altered)
        with pytest.raises(ChallengeRejected, match="payment_terms_mismatch"):
            preflight(FixtureDiscovery(provider), quote_port, intent, sponsor, lambda: clock[0])


def test_paid_route_recovery_with_fixture_receipt(demo, tmp_path):
    start, clock, provider, intent, sponsor = demo
    evidence = {}
    discovery = FixtureDiscovery(provider)
    journal = tmp_path / "fixture.jsonl"
    store = Store(tmp_path / "buyer.sqlite3")

    def read_receipt(tx_hash, attempt_id, quote_sha256):
        receipt = evidence.get("receipt")
        if receipt and (tx_hash, attempt_id, quote_sha256) == (
            receipt.tx_hash, receipt.attempt_id, receipt.quote_sha256,
        ):
            return receipt
        return None

    with start(receipt_reader=read_receipt) as client:
        http = ProviderHTTP(client, "fixture-token")
        bridge = LocalBridge(http, journal, "fixture-confirmation", {})
        quote = http.request_quote(provider, intent, clock[0])
        approval = Approval(approval_id=uuid4(), policy_revision=POLICY.revision,
                            quote_sha256=digest(quote), expires_at=quote.expiry)

        def simulate_submission(request, offer):
            payload = {"x402Version": 2, "resource": {"url": str(quote.resource)}, "accepted": offer,
                       "payload": {"signedTransaction": {"header": {"sender": PAYER}}}}
            encoded = base64.b64encode(json.dumps(payload).encode()).decode()
            headers = {**http.headers, "PAYMENT-SIGNATURE": encoded}
            response = client.get(str(quote.resource), headers=headers)
            assert response.status_code == 202
            fingerprint = response.json()["payload_sha256"]
            assert client.get(str(quote.resource), headers=headers).json()["payload_sha256"] == fingerprint
            payload["payload"]["alternate"] = "different attempt"
            other = base64.b64encode(json.dumps(payload).encode()).decode()
            assert client.get(str(quote.resource), headers={**headers, "PAYMENT-SIGNATURE": other}).status_code == 409
            proof = Receipt(attempt_id=request.attempt_id, quote_sha256=request.quote_sha256, network=NETWORK,
                            tx_hash="4" * 64, finalized_block="5" * 64, outcome="success", payer=PAYER,
                            asset="CCD", amount_microccd=100_000, recipient=RECIPIENT, sponsor=SPONSOR,
                            fee_microccd=1)
            journal.write_text(json.dumps({"event": "provider_payload_reserved", "payloadSha256": fingerprint}) + "\n")
            route = str(quote.resource).removesuffix("/report") + "/confirmation"
            proof_body = Confirmation(payload_sha256=fingerprint, receipt=proof).model_dump(mode="json")
            assert client.post(route, headers=http.headers, json=proof_body).status_code == 401
            assert client.post(route, headers={"Authorization": "Bearer fixture-confirmation"},
                               json=proof_body).status_code == 409
            assert client.get(str(quote.resource), headers=http.headers).status_code == 402
            evidence["receipt"] = proof
            raise TimeoutError("fixture lost submission response")

        payment = ChallengeCheckedPayment(discovery, bridge.unpaid, simulate_submission,
                                          lambda request: evidence["receipt"], lambda: clock[0])
        workflow = Workflow(store, discovery, http, payment, bridge, lambda: clock[0], single_attempt=True)
        result = workflow.purchase(intent, POLICY, PAYER, sponsor, approval)
        assert (result.state, result.reason) == ("payment_pending", "submission_unknown")

    clock[0] = quote.expiry + 1
    with start(receipt_reader=read_receipt) as restarted:
        http = ProviderHTTP(restarted, "fixture-token")
        bridge = LocalBridge(http, journal, "fixture-confirmation", {})
        def forbid_submission(*_args):
            pytest.fail("retry must not invoke the signer")
        payment = ChallengeCheckedPayment(discovery, bridge.unpaid, forbid_submission,
                                          lambda request: evidence["receipt"], lambda: clock[0])
        workflow = Workflow(store, discovery, http, payment, bridge, lambda: clock[0], single_attempt=True)
        result = workflow.recover(intent)
        assert result.state == "completed"
        assert bridge.retrieve(quote, result.receipt) == result.report
        assert workflow.purchase(intent, POLICY, PAYER, sponsor, approval) == result
        assert restarted.get(str(quote.resource)).status_code == 401
