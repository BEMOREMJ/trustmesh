import base64
import json
import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import HttpUrl

from trustmesh.contracts import Approval, Intent, NETWORK, PaymentRequest, Receipt, SERVICE, SponsorPolicy
from trustmesh.fixtures import FixtureDiscovery, FixtureFulfillment, FixturePayment, NOW, PROVIDER
from trustmesh.provider import ConcordiumSettlementNode, configured_app, create_app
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


@pytest.mark.parametrize("dependency", ["store", "node"])
def test_paid_readiness_fails_closed_after_startup(tmp_path, monkeypatch, dependency):
    available = {"store": True, "node": True}
    local = Store(tmp_path / "readiness.sqlite3")

    def require(name):
        if not available[name]:
            raise RuntimeError("fixture dependency unavailable")

    monkeypatch.setenv("TRUSTMESH_CARD_DIGEST", CARD)
    monkeypatch.setenv("TRUSTMESH_PROVIDER_TOKEN", "fixture-token")
    monkeypatch.setenv("TRUSTMESH_PROVIDER_DATABASE_URL", "postgresql://unused-fixture")
    monkeypatch.setenv("TRUSTMESH_CONFIRMATION_TOKEN", "a-distinct-fixture-token-of-at-least-32-bytes")
    monkeypatch.setattr(PostgresProviderStore, "transaction", lambda self: local.transaction())
    monkeypatch.setattr(PostgresProviderStore, "require_available", lambda self: require("store"))
    monkeypatch.setattr(ConcordiumSettlementNode, "require_network", lambda self: require("node"))

    with TestClient(configured_app()) as client:
        assert client.get("/ready").status_code == 401
        headers = {"Authorization": "Bearer fixture-token"}
        assert client.get("/ready", headers=headers).status_code == 200
        available[dependency] = False
        assert client.get("/health").status_code == 200
        response = client.get("/ready", headers=headers)
        assert response.status_code == 503
        assert response.json() == {"detail": "Settlement unavailable"}
        available[dependency] = True
        assert client.get("/ready", headers=headers).status_code == 200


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
        if settlement is not None and isinstance(store, PostgresProviderStore):
            store.require_available()
        app = create_app(tmp_path, CARD, "fixture-token", api, settlement, "fixture-confirmation")
        return TestClient(app, base_url=str(ORIGIN))

    return start, clock, provider, intent, sponsor


def test_a2a_to_402_and_immutable_restart(demo):
    start, clock, provider, intent, sponsor = demo
    with start() as client:
        assert client.get("/ready", headers={"Authorization": "Bearer fixture-token"}).status_code == 503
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


@pytest.mark.parametrize("state", ["before_payload", "reserved_before_broadcast", "submission_unknown"])
def test_reconcile_only_reads_a_journaled_candidate(demo, tmp_path, monkeypatch, state):
    start, clock, provider, intent, sponsor = demo
    with start() as client:
        http = ProviderHTTP(client, "fixture-token")
        journal = tmp_path / "local-signer.jsonl"
        bridge = LocalBridge(http, journal, "fixture-confirmation", {})
        quote = http.request_quote(provider, intent, clock[0])
        request = PaymentRequest(
            attempt_id=uuid4(), quote=quote, quote_sha256=digest(quote), policy_revision=POLICY.revision,
            buyer_cap_microccd=POLICY.price_cap_microccd, provider=provider, expected_payer=PAYER,
            sponsor_policy=sponsor, expires_at=quote.expiry,
        )
        events = [{"event": "attempt_opened", "attemptId": str(request.attempt_id),
                   "quoteSha256": request.quote_sha256}]
        if state != "before_payload":
            events.append({"event": "provider_payload_reserved", "payloadSha256": "a" * 64})
        if state == "submission_unknown":
            events.append({"event": "submission_candidate", "purchaseId": str(intent.purchase_id),
                           "hash": "b" * 64})
        journal.write_text("".join(json.dumps(event) + "\n" for event in events) + "{", encoding="utf8")
        reads = []
        monkeypatch.setattr(bridge.node, "finalized_receipt", lambda req, tx: reads.append((req, tx)))
        assert bridge.reconcile(request) is None
        assert reads == ([(request, "b" * 64)] if state == "submission_unknown" else [])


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
            with ThreadPoolExecutor(max_workers=2) as contenders:
                calls = [contenders.submit(client.get, str(quote.resource), headers=headers) for _ in range(2)]
                responses = [call.result() for call in calls]
            assert [response.status_code for response in responses] == [202, 202]
            fingerprint = responses[0].json()["payload_sha256"]
            assert responses[1].json()["payload_sha256"] == fingerprint
            payload["payload"]["alternate"] = "different attempt"
            other = base64.b64encode(json.dumps(payload).encode()).decode()
            assert client.get(str(quote.resource), headers={**headers, "PAYMENT-SIGNATURE": other}).status_code == 409
            proof = Receipt(attempt_id=request.attempt_id, quote_sha256=request.quote_sha256, network=NETWORK,
                            tx_hash=uuid4().hex * 2, finalized_block="5" * 64, outcome="success", payer=PAYER,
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
        other_buyer = ProviderHTTP(restarted, "unrelated-fixture-token")
        assert restarted.get(str(quote.resource), headers=other_buyer.headers).status_code == 401

        other_intent = intent.model_copy(update={"purchase_id": uuid4()})
        other_quote = http.request_quote(provider, other_intent, clock[0])
        _, challenge = http.unpaid(str(other_quote.resource))
        challenge_body = json.loads(base64.b64decode(challenge))
        other_payload = {
            "x402Version": 2, "resource": challenge_body["resource"], "accepted": challenge_body["accepts"][0],
            "payload": {"signedTransaction": {"header": {"sender": PAYER}}},
        }
        other_headers = {**http.headers, "PAYMENT-SIGNATURE": base64.b64encode(
            json.dumps(other_payload).encode(),
        ).decode()}
        reserved = restarted.get(str(other_quote.resource), headers=other_headers)
        assert reserved.status_code == 202
        # The fixture node can return the same finalized transfer even when presented with a different quote.
        evidence["receipt"] = result.receipt.model_copy(update={"quote_sha256": digest(other_quote)})
        replay = Confirmation(payload_sha256=reserved.json()["payload_sha256"], receipt=evidence["receipt"])
        assert restarted.post(
            str(other_quote.resource).removesuffix("/report") + "/confirmation",
            headers={"Authorization": "Bearer fixture-confirmation"}, json=replay.model_dump(mode="json"),
        ).status_code == 409
        assert restarted.get(str(other_quote.resource), headers=http.headers).status_code == 402
