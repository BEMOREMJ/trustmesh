from dataclasses import asdict
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import UUID, NAMESPACE_URL, uuid5

from pydantic import HttpUrl

from .contracts import (
    NETWORK, SERVICE, Intent, PaymentRequest, Policy, Provider, Quote, Receipt,
    Report, ReportInput, SponsorPolicy,
)
from .store import Store
from .workflow import DeliveryUnavailable, Workflow

NOW = 1_795_631_400  # Clock fixed for repeatable offline runs.
BUYER_PAYER = "fixture-buyer-wallet"
INPUTS = ReportInput(area="Westlands", category="cafe")
POLICY = Policy(
    revision="owner-v1", service=SERVICE, allowed_inputs=INPUTS, price_cap_microccd=150_000,
    asset="CCD", approval="automatic_within_cap",
)
SPONSOR = SponsorPolicy(revision="sponsor-v1", sponsor="fixture-sponsor", max_fee_microccd=5_000_000)
PROVIDER = Provider(
    badge="fixture-westlands", network=NETWORK, registry_index=12802, registry_subindex=0,
    status="active", origin=HttpUrl("https://provider.example"),
    a2a_url=HttpUrl("https://provider.example/rpc"), card_sha256="1" * 64,
    finalized_block="2" * 64, recipient="fixture-provider-wallet", protocol="1.0",
)


def intent(name: str) -> Intent:
    return Intent(
        purchase_id=uuid5(NAMESPACE_URL, f"trustmesh:fixture:{name}"),
        buyer="fixture-owner", service=SERVICE, inputs=INPUTS,
    )


class FixtureDiscovery:
    def __init__(self, provider: Provider = PROVIDER):
        self.provider = provider

    def discover(self) -> str:
        return self.provider.badge

    def verify(self, badge: str) -> Provider:
        return self.provider


class FixtureQuotes:
    def __init__(self, amount: int = 100_000):
        self.amount = amount

    def request_quote(self, provider: Provider, intent: Intent, now: int) -> Quote:
        return Quote(
            quote_id=uuid5(intent.purchase_id, "quote"), intent=intent, badge=provider.badge,
            origin=provider.origin,
            resource=HttpUrl(f"{provider.origin}v1/purchases/{intent.purchase_id}/report"),
            network=NETWORK, protocol_version=2, scheme="exact", payment_flow="upfront",
            asset="CCD", price_microccd=self.amount, recipient=provider.recipient,
            sponsor=SPONSOR.sponsor, expiry=now + 120,
        )


class FixturePayment:
    def __init__(self):
        self.calls = 0
        self.receipt = None

    def submit(self, request: PaymentRequest) -> Receipt:
        self.calls += 1
        self.receipt = Receipt(
            attempt_id=request.attempt_id, quote_sha256=request.quote_sha256,
            network=NETWORK, tx_hash=hashlib.sha256(request.attempt_id.bytes).hexdigest(),
            finalized_block="3" * 64, outcome="success", payer=request.expected_payer,
            asset="CCD", amount_microccd=request.quote.price_microccd,
            recipient=request.quote.recipient, sponsor=request.sponsor_policy.sponsor,
            fee_microccd=4_915_242,
        )
        return self.receipt

    def reconcile(self, request: PaymentRequest) -> Receipt | None:
        if self.receipt and self.receipt.attempt_id == request.attempt_id:
            return self.receipt
        return None


class FixtureFulfillment:
    unavailable = False

    def retrieve(self, quote: Quote, receipt: Receipt) -> Report:
        if self.unavailable:
            raise DeliveryUnavailable
        return Report(
            schema_version="1", report_id=uuid5(quote.intent.purchase_id, "report"),
            purchase_id=quote.intent.purchase_id, inputs=quote.intent.inputs,
            evidence_basis="synthetic_fixture", source="trustmesh-fixture/westlands-cafe-v1",
            indicators=("Synthetic office lunch demand: high", "Synthetic occupancy cost: high"),
            assessment="Pilot weekday lunch service before committing to a lease.",
            limitation="Demonstration inputs only. No observation of Westlands demand or rents.",
        )


def main():
    with TemporaryDirectory() as directory:
        store = Store(Path(directory) / "rehearsal.sqlite3")
        for name, status, price in (("success", "active", 100_000),
                                    ("revoked", "revoked", 100_000),
                                    ("over_budget", "active", 200_000)):
            provider = PROVIDER.model_copy(update={"status": status})
            payment = FixturePayment()
            workflow = Workflow(
                store, FixtureDiscovery(provider), FixtureQuotes(price),
                payment, FixtureFulfillment(), lambda: NOW,
            )
            result = workflow.purchase(intent(name), POLICY, BUYER_PAYER, SPONSOR)
            output = asdict(result)
            if result.report:
                output["report"] = result.report.model_dump(mode="json")
            if result.receipt:
                output["receipt"] = result.receipt.model_dump(mode="json")
            print(json.dumps({"fixture": name, "payment_calls": payment.calls, **output}))


if __name__ == "__main__":
    main()
