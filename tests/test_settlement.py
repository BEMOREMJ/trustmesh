import pytest

from trustmesh.fixtures import (
    BUYER_PAYER, NOW, POLICY, SPONSOR, FixtureDiscovery, FixtureFulfillment, FixturePayment,
    FixtureQuotes, intent,
)
from trustmesh.settlement import JournaledSettlement, PreparedSubmission
from trustmesh.store import Store
from trustmesh.workflow import Workflow


@pytest.mark.parametrize("response_lost", [True, False])
def test_restart_reconciles_journaled_node_submission(tmp_path, response_lost):
    candidate = "a" * 64
    canonical = candidate if response_lost else "b" * 64
    database = tmp_path / "purchases.sqlite3"
    purchase = intent("journal")
    store = Store(database)
    receipts = FixturePayment()
    broadcasts = []
    status_lookups = []
    finalized = False

    class Node:
        def finalized_receipt(self, request, tx_hash):
            status_lookups.append(tx_hash)
            if finalized and tx_hash == canonical:
                return receipts.submit(request).model_copy(update={"tx_hash": canonical})
            return None

    def prepare(request, offer):
        def broadcast():
            with Store(database).transaction() as db:
                saved = Store.submission(db, request.attempt_id)
                assert saved["candidate"] == candidate and saved["canonical"] is None
            broadcasts.append(request.attempt_id)
            if response_lost:
                raise TimeoutError("node response lost")
            return canonical

        return PreparedSubmission(candidate, broadcast)

    class Payment(JournaledSettlement):
        def submit(self, request):
            return self.submit_checked(request, {})

    def workflow(current_store):
        return Workflow(
            current_store, FixtureDiscovery(), FixtureQuotes(), Payment(current_store, Node(), prepare),
            FixtureFulfillment(), lambda: NOW,
        )

    result = workflow(store).purchase(purchase, POLICY, BUYER_PAYER, SPONSOR)
    assert result.state == "payment_pending" and result.report is None
    with store.transaction() as db:
        hashes = Store.submission(db, broadcasts[0])
        assert hashes["canonical"] == (None if response_lost else canonical)

    finalized = True
    restarted = workflow(Store(database))
    result = restarted.recover(purchase)
    assert result.state == "completed" and result.receipt.tx_hash == canonical
    assert restarted.purchase(purchase, POLICY, BUYER_PAYER, SPONSOR) == result
    assert len(broadcasts) == 1
    assert status_lookups == ([canonical] if response_lost else [canonical, canonical])
