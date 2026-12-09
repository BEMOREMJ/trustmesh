import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from trustmesh import judge_checkout as judge
from trustmesh.contracts import IdentityRejected, SERVICE
from trustmesh.identity import IdentityUnavailable
from trustmesh.provider_store import PostgresProviderStore
from trustmesh.purchase_api import PAYER, PRICE, RECIPIENT, SPONSOR
from trustmesh.sponsor_first import fixture_provider
from trustmesh.store import Store

SIGNATURE = {"0": {"0": "a" * 128}}
POSTGRES_TEST_URL = os.getenv("TRUSTMESH_TEST_PROVIDER_DATABASE_URL")
BUYER2 = "4" * 50
CONDITIONS = {"account": PAYER, "genesis": judge.GENESIS, "service": SERVICE,
              "cap_microccd": 150_000, "disclosure_allowed": True}


class Node:
    calls = None
    proofs = None
    fee = 7_000_000
    fee_problem = None
    evidence = None

    def __init__(self):
        self.calls = []
        self.proofs = []

    def __call__(self, action, terms):
        if action == "verify_wallet":
            self.proofs.append(terms)
            return terms["signature"] == SIGNATURE
        self.calls.append(action)
        if action == "estimate":
            assert terms["amount"] == PRICE and terms["payee"] == RECIPIENT
            if self.fee_problem:
                return {"problem": self.fee_problem}
            return {"observed_fee_upper": self.fee, "nonce": "1", "height": "100",
                    "body": "a" * 64, "sponsor_key": "b" * 64}
        if action == "sign":
            return {"sponsored": True}
        assert terms["body"] == "a" * 64 and terms["nonce"] == "1"
        return self.evidence


@pytest.fixture(params=["sqlite", "postgres"] if POSTGRES_TEST_URL else ["sqlite"])
def judge_store(tmp_path, request):
    if request.param == "sqlite":
        yield Store(tmp_path / "judges.sqlite")
        return

    import psycopg
    from psycopg import sql

    schema = sql.Identifier(f"test_judge_{uuid4().hex}")

    class IsolatedStore(PostgresProviderStore):
        @contextmanager
        def transaction(self):
            with super().transaction() as db:
                db.connection.execute(sql.SQL("SET LOCAL search_path TO {}").format(schema))
                yield db

    with psycopg.connect(POSTGRES_TEST_URL, autocommit=True) as connection:
        connection.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        try:
            yield IsolatedStore(POSTGRES_TEST_URL)
        finally:
            connection.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))


@pytest.fixture
def checkout(judge_store):
    store = judge_store
    node = Node()
    provider = fixture_provider()
    controls = {"provider": provider}
    def verify():
        if isinstance(controls["provider"], IdentityRejected):
            raise controls["provider"]
        return controls["provider"]

    def create(account=PAYER, *, accept_rate_change_risk=True):
        app = FastAPI()
        app.include_router(judge.judge_router(
            store, "unused seed", verify, node, accept_rate_change_risk=accept_rate_change_risk,
        ))
        client = TestClient(app, base_url="http://testserver/judge-api")
        if account is not None:
            challenge = wallet_challenge(client, account)
            session = client.post("/wallet/session", json={"challenge": challenge["challenge"], "signature": SIGNATURE})
            assert session.status_code == 200
            client.headers["Authorization"] = "Bearer " + session.json()["token"]
        return client

    return create(), node, controls, create


def wallet_challenge(client, account):
    response = client.post("/wallet/challenge", json={"account": account, "genesis": judge.GENESIS})
    assert response.status_code == 200
    return response.json()


def prepare(client, **changes):
    return client.post("/quote", json={**CONDITIONS, **changes})


def approve(client, purchase):
    return client.post("/authorize", json={"quote_sha256": purchase["quote_sha256"]})


def test_public_wallet_challenge_checks_signature_expiry_and_replay(checkout, monkeypatch):
    _, node, _, create = checkout
    client = create(None)
    challenge = wallet_challenge(client, PAYER)
    assert challenge["challenge"] in challenge["message"]
    assert client.get("/checkout", headers={"Authorization": "Bearer " + challenge["challenge"]}).status_code == 401
    payload = {"challenge": challenge["challenge"], "signature": {"0": {"0": "b" * 128}}}
    assert client.post("/wallet/session", json=payload).status_code == 401
    payload["signature"] = SIGNATURE
    assert client.post("/wallet/session", json=payload).status_code == 200
    assert node.proofs[-1]["buyer"] == PAYER
    assert client.post("/wallet/session", json=payload).status_code == 401
    payload["challenge"] = wallet_challenge(client, BUYER2)["challenge"]
    expired = judge.clock() + judge.CHALLENGE_TTL
    monkeypatch.setattr(judge, "clock", lambda: expired)
    assert client.post("/wallet/session", json=payload).status_code == 401
    assert node.calls == []


def test_wallet_session_and_pre_sign_conditions(checkout):
    client, node, controls, _ = checkout
    assert client.get("/checkout", headers={"Authorization": "Bearer invalid"}).status_code == 401
    assert prepare(client, account=BUYER2).status_code == 403
    assert prepare(client, cap_microccd=99_999).status_code == 409
    assert prepare(client, disclosure_allowed=False).status_code == 422
    purchase = prepare(client).json()
    assert purchase["buyer"] == PAYER and purchase["payee"] == RECIPIENT
    assert client.post("/authorize", json={"quote_sha256": "0" * 64}).status_code == 409
    controls["provider"] = IdentityUnavailable("The finalized Testnet Registry is temporarily unavailable. Try again.")
    unavailable = approve(client, purchase)
    assert unavailable.status_code == 503
    assert "finalized Testnet Registry" in unavailable.json()["detail"]
    controls["provider"] = IdentityRejected("revoked")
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
    node.fee_problem = "fee_evidence"
    assert approve(client, purchase).status_code == 409
    node.fee_problem = None
    node.fee = judge.FEE_CAP + 1
    assert approve(client, purchase).status_code == 409
    assert node.calls.count("sign") == 1


def test_signing_is_disabled_without_explicit_testnet_risk_acceptance(checkout):
    client, node, _, create = checkout
    default = create(accept_rate_change_risk=False)
    purchase = prepare(default).json()
    assert approve(default, purchase).status_code == 409
    assert node.calls == []
    assert approve(client, purchase).status_code == 200
    assert approve(default, purchase).status_code == 409
    assert node.calls == ["estimate", "sign"]


def test_durable_limit_across_buyers(checkout, monkeypatch):
    client, node, _, create = checkout
    monkeypatch.setattr(judge, "AUTHORIZATION_LIMIT", 1)
    assert approve(client, prepare(client).json()).status_code == 200
    other = create(BUYER2)
    purchase = prepare(other, account=BUYER2).json()
    blocked = approve(other, purchase)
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
