import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import httpx
import pytest
from pydantic import HttpUrl, ValidationError

from trustmesh.api import app
from trustmesh.contracts import Approval, ReportInput
from trustmesh.fixtures import (
    BUYER_PAYER, NOW, POLICY, PROVIDER, SPONSOR, FixtureDiscovery, FixtureFulfillment,
    FixturePayment, FixtureQuotes, intent,
)
from trustmesh.policy import digest
from trustmesh.store import Store
from trustmesh.workflow import Workflow


@pytest.fixture
def local(tmp_path):
    return Store(tmp_path / "stage01.sqlite3"), FixturePayment(), FixtureFulfillment()


def workflow(local, discovery=None, quotes=None):
    store, payment, fulfillment = local
    return Workflow(
        store, discovery or FixtureDiscovery(), quotes or FixtureQuotes(),
        payment, fulfillment, lambda: NOW,
    )


def purchase(buyer, order=None, policy=POLICY, approval=None):
    return buyer.purchase(order or intent("test"), policy, BUYER_PAYER, SPONSOR, approval)


def test_health():
    async def check():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            response = await client.get("/health")
            assert response.status_code == 200
            assert response.json() == {"status": "ok", "mode": "fixture"}

    asyncio.run(check())


def test_success_and_repeat(local):
    buyer = workflow(local)
    result = purchase(buyer)
    assert result.state == "completed"
    assert result.receipt.amount_microccd == 100_000
    assert result.report.evidence_basis == "synthetic_fixture"
    assert result.report_sha256 == digest(result.report)
    assert result == purchase(buyer) == buyer.recover(intent("test"))
    assert local[1].calls == 1


@pytest.mark.parametrize("status", ["invalid", "revoked"])
def test_bad_provider_denied_before_quote(local, status):
    class UnreachableQuotes(FixtureQuotes):
        def request_quote(self, *args):
            pytest.fail("invalid provider should receive no request")

    discovery = FixtureDiscovery(PROVIDER.model_copy(update={"status": status}))
    result = purchase(workflow(local, discovery, UnreachableQuotes()))
    assert (result.state, result.reason, local[1].calls) == ("rejected", "invalid_provider", 0)


def test_over_budget(local):
    result = purchase(workflow(local, quotes=FixtureQuotes(200_000)))
    assert (result.state, result.reason, local[1].calls) == ("rejected", "over_budget", 0)


@pytest.mark.parametrize("mode", ["missing", "wrong_quote", "expired", "valid"])
def test_human_approval(local, mode):
    order = intent("test")
    policy = POLICY.model_copy(update={"approval": "required"})
    quote = FixtureQuotes().request_quote(PROVIDER, order, NOW)
    approval = None if mode == "missing" else Approval(
        approval_id=uuid4(), policy_revision=policy.revision,
        quote_sha256="0" * 64 if mode == "wrong_quote" else digest(quote),
        expires_at=NOW if mode == "expired" else NOW + 30,
    )
    result = purchase(workflow(local), order, policy, approval)
    if mode == "valid":
        assert (result.state, local[1].calls) == ("completed", 1)
    else:
        assert (result.state, result.reason, local[1].calls) == ("rejected", "approval_required", 0)


def test_strict_input():
    with pytest.raises(ValidationError):
        ReportInput.model_validate({"area": "Westlands", "category": "cafe", "email": "unused"})
    with pytest.raises(ValidationError):
        ReportInput.model_validate({"area": "Nairobi", "category": "cafe"})
    quote = FixtureQuotes().request_quote(PROVIDER, intent("test"), NOW)
    for value in ("100000", True, 100_000.0, 0):
        with pytest.raises(ValidationError):
            type(quote).model_validate({**quote.model_dump(), "price_microccd": value})


@pytest.mark.parametrize("change", [
    {"recipient": "another-wallet"},
    {"resource": HttpUrl("https://another.example/v1/report")},
    {"expiry": NOW},
])
def test_quote_binding(local, change):
    class WrongQuote(FixtureQuotes):
        def request_quote(self, *args):
            return super().request_quote(*args).model_copy(update=change)

    result = purchase(workflow(local, quotes=WrongQuote()))
    assert result.reason in ("quote_binding_mismatch", "quote_expiry_invalid")
    assert local[1].calls == 0


def test_provider_rotation_blocks_before_payment(local):
    class RotatingDiscovery(FixtureDiscovery):
        reads = 0

        def verify(self, badge):
            self.reads += 1
            return PROVIDER if self.reads == 1 else PROVIDER.model_copy(
                update={"recipient": "rotated-wallet"}
            )

    assert purchase(workflow(local, RotatingDiscovery())).reason == "provider_rotated"
    assert local[1].calls == 0


@pytest.mark.parametrize("change", [
    {"recipient": "another-wallet"},
    {"amount_microccd": 200_000},
    {"payer": "another-buyer"},
    {"sponsor": "another-sponsor"},
    {"fee_microccd": 5_000_001},
    {"quote_sha256": "0" * 64},
])
def test_wrong_receipt_keeps_payment_pending(local, change):
    class WrongReceipt(FixturePayment):
        def submit(self, request):
            return super().submit(request).model_copy(update=change)

    result = purchase(workflow((local[0], WrongReceipt(), local[2])))
    assert (result.state, result.reason) == ("payment_pending", "receipt_binding_mismatch")
    assert result.report is None
    assert result.receipt is None


def test_delivery_failure_does_not_change_payment(local):
    local[2].unavailable = True
    buyer = workflow(local)
    pending = purchase(buyer)
    assert (pending.state, pending.reason) == ("delivery_due", "delivery_unavailable")
    assert pending.receipt.outcome == "success"
    assert pending.report is None
    local[2].unavailable = False
    recovered = buyer.recover(intent("test"))
    assert recovered.state == "completed"
    assert recovered.receipt == pending.receipt
    assert local[1].calls == 1


def test_ambiguous_submission_survives_buyer_restart(local):
    class AmbiguousPayment(FixturePayment):
        def submit(self, request):
            super().submit(request)
            raise TimeoutError

    store, _, fulfillment = local
    adapter = AmbiguousPayment()
    assert purchase(workflow((store, adapter, fulfillment))).reason == "submission_unknown"
    # A new buyer workflow/connection with the same durable DB.
    # The shared test double represents a separately durable facilitator journal.
    restarted = workflow((Store(store.path), adapter, fulfillment))
    assert purchase(restarted).state == "payment_pending"
    assert restarted.recover(intent("test")).state == "completed"
    assert adapter.calls == 1


def test_concurrent_attempts_reserve_once(local):
    class ConcurrentQuotes(FixtureQuotes):
        barrier = Barrier(2)

        def request_quote(self, *args):
            self.barrier.wait(timeout=5)
            return super().request_quote(*args)

    buyer = workflow(local, quotes=ConcurrentQuotes())
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = [pool.submit(purchase, buyer) for _ in range(2)]
        assert {future.result(timeout=10).state for future in outcomes} <= {
            "payment_pending", "delivery_due", "completed",
        }
    with local[0].transaction() as db:
        assert db.execute("SELECT count(*) FROM reservations").fetchone()[0] == 1
    assert local[1].calls == 1


def test_transaction_cannot_fund_two_purchases(local):
    class DuplicateHash(FixturePayment):
        def submit(self, request):
            return super().submit(request).model_copy(update={"tx_hash": "0" * 64})

    buyer = workflow((local[0], DuplicateHash(), local[2]))
    assert purchase(buyer).state == "completed"
    result = purchase(buyer, intent("another"))
    assert (result.state, result.reason) == ("payment_pending", "receipt_already_claimed")


def test_recovery_rejects_different_buyer(local):
    buyer = workflow(local)
    purchase(buyer)
    with pytest.raises(LookupError, match="purchase unavailable"):
        buyer.recover(intent("test").model_copy(update={"buyer": "someone-else"}))
