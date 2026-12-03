import hashlib
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import HttpUrl

from trustmesh import identity
from trustmesh.contracts import NETWORK, IdentityRejected
from trustmesh.fixtures import (
    BUYER_PAYER, NOW, POLICY, SPONSOR, FixtureFulfillment, FixturePayment, FixtureQuotes, intent,
)
from trustmesh.identity import ConcordiumDiscovery, FinalizedAgent, IdentityPin, badge_for, card_path
from trustmesh.provider import PROBE_MESSAGE, WELL_KNOWN, create_app, render_card
from trustmesh.registry import TESTNET_GENESIS, decode_agent_view, read_finalized_agent
from trustmesh.store import Store
from trustmesh.workflow import Workflow

PIN = IdentityPin(token_id=15, provider_origin=HttpUrl("https://provider.example"),
                  owner="fixture-owner", recipient="fixture-recipient")
CARD = render_card(PIN)
DIGEST = hashlib.sha256(CARD).hexdigest()
RECORD = FinalizedAgent(network=NETWORK, registry_index=12802, registry_subindex=0,
                        token_id=15, finalized_block="2" * 64, status="active", owner=PIN.owner,
                        recipient=PIN.recipient, card_uri=HttpUrl(f"{PIN.provider_origin}cards/{DIGEST}.json"),
                        card_sha256=DIGEST)


@pytest.fixture
def fetch_calls(monkeypatch):
    calls = []

    def fetch(url, *, params=None):
        calls.append((url, params))
        return b"{}" if params else CARD

    monkeypatch.setattr(identity, "fetch_bytes", fetch)
    return calls


def test_discovery_is_separate_from_authoritative_read(fetch_calls):
    discovery = ConcordiumDiscovery(PIN, lambda token: RECORD)
    badge = discovery.discover()
    assert fetch_calls == [(f"{identity.DISCOVERY_ORIGIN}/v1/verify-agent-card/{badge}",
                            {"network": "testnet", "fetch": "false"})]
    provider = discovery.verify(badge)
    assert provider.registry_owner == PIN.owner
    assert provider.recipient == PIN.recipient
    assert provider.finalized_block == RECORD.finalized_block
    assert provider.card_sha256 == DIGEST
    assert fetch_calls[-1] == (str(RECORD.card_uri), None)


@pytest.mark.parametrize("changes", [
    {"network": "ccd:wrong"}, {"registry_index": 10082}, {"token_id": 16},
    {"status": "revoked"}, {"owner": "changed-owner"}, {"recipient": None},
    {"recipient": "changed-wallet"}, {"card_uri": HttpUrl(f"https://changed.example{card_path(DIGEST)}")},
    {"card_uri": HttpUrl(f"https://provider.example{card_path(DIGEST)}?version=1")},
    {"card_sha256": None},
])
def test_bad_registry_record_is_rejected_before_card_fetch(changes, fetch_calls):
    discovery = ConcordiumDiscovery(PIN, lambda token: FinalizedAgent(**(RECORD.model_dump() | changes)))
    with pytest.raises(IdentityRejected):
        discovery.verify(badge_for(PIN.token_id))
    assert fetch_calls == []


def test_malformed_or_wrong_badge_does_not_reach_node():
    discovery = ConcordiumDiscovery(PIN, lambda token: pytest.fail("unexpected node read"))
    for badge in ("bad badge", badge_for(16), f"ccd:wrong/cis-2:{badge_for(15)}"):
        with pytest.raises(IdentityRejected):
            discovery.verify(badge)


@pytest.mark.parametrize("card, pin_digest", [
    (CARD + b" ", False), (CARD.replace(b'"JSONRPC"', b'"HTTP+JSON"'), True),
    (CARD.replace(b"https://provider.example/rpc", b"https://changed.example/rpc"), True),
])
def test_card_must_match_digest_and_advertise_pinned_interface(monkeypatch, card, pin_digest):
    digest = hashlib.sha256(card).hexdigest() if pin_digest else DIGEST
    record = RECORD.model_copy(update={"card_sha256": digest,
                                       "card_uri": HttpUrl(f"https://provider.example{card_path(digest)}")})
    monkeypatch.setattr(identity, "fetch_bytes", lambda url: card)
    with pytest.raises(IdentityRejected):
        ConcordiumDiscovery(PIN, lambda token: record).verify(badge_for(15))


@pytest.mark.parametrize("outage", ["discovery", "card", "pre_sign", "wallet_rotation"])
def test_workflow_blocks_purchase_when_identity_is_unavailable_or_changes(tmp_path, monkeypatch, outage):
    reads = 0

    def read_finalized(token):
        nonlocal reads
        reads += 1
        if reads == 2 and outage == "pre_sign":
            raise TimeoutError
        if reads == 2 and outage == "wallet_rotation":
            return RECORD.model_copy(update={"recipient": "rotated-recipient"})
        return RECORD

    def fetch(url, *, params=None):
        if (params and outage == "discovery") or (not params and outage == "card"):
            raise IdentityRejected("fixture outage")
        return b"{}" if params else CARD

    monkeypatch.setattr(identity, "fetch_bytes", fetch)
    payment = FixturePayment()
    workflow = Workflow(Store(tmp_path / "identity.sqlite"), ConcordiumDiscovery(PIN, read_finalized),
                        FixtureQuotes(), payment, FixtureFulfillment(), lambda: NOW)
    result = workflow.purchase(intent(outage), POLICY, BUYER_PAYER, SPONSOR)
    assert result.state == "rejected"
    assert result.reason == ("invalid_provider" if outage in ("discovery", "card") else "provider_rotated")
    assert payment.calls == 0


@pytest.mark.parametrize("status, body", [(302, b""), (200, b"x" * (identity.MAX_RESPONSE_BYTES + 1))],
                         ids=["redirect", "oversized"])
def test_card_transport_refuses_redirects_and_oversized_responses(monkeypatch, status, body):
    stream = httpx.stream

    def intercepted(method, url, **options):
        assert options["follow_redirects"] is False
        assert options["trust_env"] is False
        assert options["timeout"].read == 3
        client = httpx.Client(transport=httpx.MockTransport(
            lambda request: httpx.Response(status, stream=httpx.ByteStream(body),
                                           headers={"Location": "https://other.example"})
        ))
        monkeypatch.setattr(identity.httpx, "stream", stream)
        return client.stream(method, url, headers=options["headers"])

    monkeypatch.setattr(identity.httpx, "stream", intercepted)
    with pytest.raises(IdentityRejected):
        identity.fetch_bytes(str(RECORD.card_uri))


def test_provider_serves_exact_card_and_authenticates_a2a(tmp_path: Path):
    (tmp_path / f"{DIGEST}.json").write_bytes(CARD)
    client = TestClient(create_app(tmp_path, DIGEST, "fixture-token"))
    assert client.get("/health").json() == {"status": "ok", "mode": "provider"}
    versioned = client.get(card_path(DIGEST))
    assert versioned.content == client.get(WELL_KNOWN).content == CARD
    assert "immutable" in versioned.headers["cache-control"]
    request = {"jsonrpc": "2.0", "id": 42, "method": "SendMessage", "params": {"message": {
        "role": "ROLE_USER", "messageId": "smoke-1", "parts": [{"text": PROBE_MESSAGE}],
    }}}
    assert client.post("/rpc", json=request).status_code == 401
    response = client.post("/rpc", json=request, headers={"Authorization": "Bearer fixture-token"})
    assert response.status_code == 200
    assert response.json()["id"] == 42
    assert response.json()["result"]["message"]["role"] == "ROLE_AGENT"
    assert "synthetic Westlands" in response.json()["result"]["message"]["parts"][0]["text"]
    (tmp_path / f"{DIGEST}.json").write_bytes(CARD + b" ")
    assert client.get(card_path(DIGEST)).status_code == 503


@pytest.fixture
def agent_view_bytes():
    uri = str(RECORD.card_uri).encode()
    return (b"\x08" + (15).to_bytes(8, "little") + b"\x22" * 32
            + b"\x01" + len(uri).to_bytes(4, "little") + uri + b"\x01" + bytes.fromhex(DIGEST)
            + b"\x00\x01" + b"\x33" * 32 + b"\x00" + b"\x00" * 10)


def test_native_wire_view_decodes_and_rejects_trailing_or_missing_bytes(agent_view_bytes):
    view = decode_agent_view(agent_view_bytes, "a" * 64)
    assert (view.token_id, view.status, view.card_uri, view.card_sha256) == (15, "active", RECORD.card_uri, DIGEST)
    assert view.owner == identity.base58check(b"\x01" + b"\x22" * 32)
    assert view.recipient == identity.base58check(b"\x01" + b"\x33" * 32)
    for malformed in (agent_view_bytes[:-1], agent_view_bytes + b"\x00"):
        with pytest.raises(ValueError):
            decode_agent_view(malformed, "a" * 64)


def test_node_bridge_requires_testnet_genesis(agent_view_bytes, monkeypatch):
    import subprocess
    from json import dumps

    proof = {"genesis": TESTNET_GENESIS, "finalized_block": "c" * 64, "agent_view_hex": agent_view_bytes.hex()}

    def run(command, **kwargs):
        assert command[2:] == ["15", "node.example:20000"]
        assert kwargs == {"check": True, "capture_output": True, "timeout": 12}
        return subprocess.CompletedProcess(command, 0, stdout=dumps(proof).encode())

    monkeypatch.setattr(subprocess, "run", run)
    assert read_finalized_agent(15, "node.example:20000").finalized_block == "c" * 64
    proof["genesis"] = "0" * 64
    with pytest.raises(IdentityRejected):
        read_finalized_agent(15, "node.example:20000")
