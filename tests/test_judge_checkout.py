from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from trustmesh import judge_checkout as judge
from trustmesh.contracts import IdentityRejected, SERVICE
from trustmesh.purchase_api import PAYER, PRICE, RECIPIENT, SPONSOR
from trustmesh.sponsor_first import fixture_provider
from trustmesh.store import Store

TOKEN = "judge-test-invitation-" + "a" * 32
OTHER = "judge-test-invitation-" + "b" * 32
BUYER2 = "4" * 50
CONDITIONS = {"account": PAYER, "genesis": judge.GENESIS, "service": SERVICE,
              "cap_microccd": 150_000, "disclosure_allowed": True}


class Node:
    calls = None
    fee = 7_000_000
    evidence = None

    def __init__(self):
        self.calls = []

    def __call__(self, action, terms):
        self.calls.append(action)
        if action == "estimate":
            assert terms["amount"] == PRICE and terms["payee"] == RECIPIENT
            return {"fee": self.fee, "nonce": "1", "height": "100", "body": "a" * 64, "sponsor_key": "b" * 64}
        if action == "sign":
            return {"sponsored": True}
        assert terms["body"] == "a" * 64 and terms["nonce"] == "1"
        return self.evidence


@pytest.fixture
def checkout(tmp_path):
    store = Store(tmp_path / "judges.sqlite")
    node = Node()
    config = {PAYER: sha256(TOKEN.encode()).hexdigest(), BUYER2: sha256(OTHER.encode()).hexdigest()}
    provider = fixture_provider()
    controls = {"provider": provider}
    def verify():
        if controls["provider"] is None:
            raise IdentityRejected("revoked")
        return controls["provider"]

    def create():
        app = FastAPI()
        app.include_router(judge.judge_router(store, config, "unused seed", verify, node))
        return TestClient(app, headers={"Authorization": f"Bearer {TOKEN}"}, base_url="http://testserver/judge-api")

    return create(), node, controls, create


def prepare(client, **changes):
    return client.post("/quote", json={**CONDITIONS, **changes})


def approve(client, purchase):
    return client.post("/authorize", json={"quote_sha256": purchase["quote_sha256"]})


def test_judge_invitation_and_pre_sign_conditions(checkout):
    client, node, controls, _ = checkout
    assert client.get("/checkout", headers={"Authorization": "Bearer invalid"}).status_code == 401
    assert prepare(client, account=BUYER2).status_code == 403
    assert prepare(client, cap_microccd=99_999).status_code == 409
    assert prepare(client, disclosure_allowed=False).status_code == 422
    purchase = prepare(client).json()
    assert purchase["buyer"] == PAYER and purchase["payee"] == RECIPIENT
    assert client.post("/authorize", json={"quote_sha256": "0" * 64}).status_code == 409
    controls["provider"] = None
    assert approve(client, purchase).status_code == 409
    assert node.calls == []


def test_fee_threshold_and_authorization_replay(checkout):
    client, node, _, _ = checkout
    purchase = prepare(client).json()
    node.fee = judge.FEE_CAP + 1
    assert approve(client, purchase).status_code == 409
    assert node.calls == ["estimate"]
    node.fee = judge.FEE_CAP
    with ThreadPoolExecutor() as pool:
        first, second = list(pool.map(lambda _: approve(client, purchase), range(2)))
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert node.calls.count("sign") == 1
    assert prepare(client).json()["purchase_id"] == purchase["purchase_id"]
    assert "authorization" not in client.get("/checkout").json()


def test_durable_limit_across_buyers(checkout, monkeypatch):
    client, node, _, _ = checkout
    monkeypatch.setattr(judge, "AUTHORIZATION_LIMIT", 1)
    assert approve(client, prepare(client).json()).status_code == 200
    headers = {"Authorization": "Bearer " + OTHER}
    purchase = client.post("/quote", headers=headers, json={**CONDITIONS, "account": BUYER2}).json()
    blocked = client.post("/authorize", headers=headers, json={"quote_sha256": purchase["quote_sha256"]})
    assert blocked.status_code == 409
    assert node.calls.count("sign") == 1


def test_recovery_requires_verified_finality_and_survives_reopen(checkout):
    client, node, _, create = checkout
    purchase = prepare(client).json()
    assert approve(client, purchase).json()["report"] is None
    assert client.post("/recover", json={}).json()["report"] is None
    node.evidence = {"tx_hash": "1" * 64, "finalized_block": "2" * 64, "outcome": "success",
                     "payer": PAYER, "recipient": BUYER2, "amount_microccd": PRICE,
                     "sponsor": SPONSOR, "fee_microccd": judge.FEE_CAP + 1}
    assert client.post("/recover", json={}).status_code == 409
    node.evidence["recipient"] = RECIPIENT
    complete = client.post("/recover", json={}).json()
    assert complete["state"] == "completed"
    assert complete["report"]["evidence_basis"] == "synthetic_fixture"
    assert complete["receipt"]["fee_microccd"] > judge.FEE_CAP
    reopened = create().post("/recover", json={}).json()
    assert complete == reopened
    assert node.calls.count("sign") == 1
    assert node.calls.count("recover") == 3


def test_expired_authorization_can_be_replaced_and_still_counts(checkout, monkeypatch):
    client, node, _, _ = checkout
    now = judge.clock()
    monkeypatch.setattr(judge, "clock", lambda: now)
    monkeypatch.setattr(judge, "AUTHORIZATION_LIMIT", 1)
    first = prepare(client).json()
    assert approve(client, first).status_code == 200
    now += 121
    assert client.post("/recover", json={}).json()["state"] == "pending"
    node.evidence = {"expired": True}
    assert client.post("/recover", json={}).json()["state"] == "expired"
    replacement = prepare(client).json()
    assert replacement["purchase_id"] != first["purchase_id"]
    assert approve(client, replacement).status_code == 409
    assert node.calls.count("sign") == 1
