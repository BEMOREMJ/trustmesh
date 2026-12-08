import base64
import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import HttpUrl

from trustmesh.contracts import Intent, NETWORK, SERVICE, SponsorPolicy
from trustmesh.fixtures import FixtureDiscovery, FixtureFulfillment, FixturePayment, NOW, PROVIDER
from trustmesh.provider import create_app
from trustmesh.purchase_api import BADGE, CARD, ORIGIN, PAYER, RECIPIENT, SPONSOR, PurchaseAPI
from trustmesh.stage04 import INPUTS, POLICY, ProviderHTTP, preflight
from trustmesh.store import Store
from trustmesh.workflow import QuoteUnavailable, Workflow
from trustmesh.x402 import ChallengeRejected


@pytest.fixture
def demo(tmp_path):
    db = tmp_path / "provider.sqlite3"
    clock = [NOW]
    provider = PROVIDER.model_copy(update={
        "badge": BADGE, "origin": ORIGIN, "a2a_url": HttpUrl(f"{ORIGIN}rpc"),
        "recipient": RECIPIENT, "card_sha256": CARD,
    })
    intent = Intent(purchase_id=uuid4(), buyer=PAYER, service=SERVICE, inputs=INPUTS)
    sponsor = SponsorPolicy(revision="fixture", sponsor=SPONSOR, max_fee_microccd=1)

    def start(price=100_000):
        api = PurchaseAPI(Store(db), lambda: clock[0], price_microccd=price)
        return TestClient(create_app(tmp_path, CARD, "fixture-token", api), base_url=str(ORIGIN))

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
