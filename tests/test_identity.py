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
from trustmesh.identity import ConcordiumDiscovery, FinalizedAgent, IdentityPin, IdentityUnavailable, badge_for, card_path
from trustmesh.provider import PROBE_MESSAGE, WELL_KNOWN, create_app, read_card_file, render_card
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


def test_local_card_verification_uses_served_bytes_and_checks_finalized_record(tmp_path, monkeypatch):
    path = tmp_path / f"{DIGEST}.json"
    path.write_bytes(CARD)
    monkeypatch.setattr(identity, "fetch_bytes", lambda *args: pytest.fail("unexpected public card request"))
    discovery = ConcordiumDiscovery(
        PIN, lambda token: RECORD, read_card=lambda digest: read_card_file(tmp_path, digest),
    )
    badge = badge_for(PIN.token_id)
    assert discovery.verify(badge).card_sha256 == DIGEST
    path.write_bytes(CARD + b" ")
    with pytest.raises(IdentityRejected, match="card digest mismatch"):
        discovery.verify(badge)
    discovery.read_finalized = lambda token: RECORD.model_copy(update={"status": "revoked"})
    with pytest.raises(IdentityRejected, match="finalized Registry binding failed"):
        discovery.verify(badge)
    discovery.read_finalized = lambda token: RECORD
    path.unlink()
    with pytest.raises(IdentityUnavailable, match="anchored Agent Card could not be read"):
        discovery.verify(badge)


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
        assert kwargs == {"capture_output": True, "timeout": 12}
        return subprocess.CompletedProcess(command, 0, stdout=dumps(proof).encode())

    monkeypatch.setattr(subprocess, "run", run)
    assert read_finalized_agent(15, "node.example:20000").finalized_block == "c" * 64
    proof["genesis"] = "0" * 64
    with pytest.raises(IdentityRejected):
        read_finalized_agent(15, "node.example:20000")


@pytest.mark.parametrize("codes, rejection", [
    ([75, 0], None), ([75, 75], IdentityUnavailable), ([1], IdentityRejected),
])
def test_checkout_registry_retries_only_temporary_transport_errors(agent_view_bytes, monkeypatch, codes, rejection):
    import json
    import subprocess

    proof = {"genesis": TESTNET_GENESIS, "finalized_block": "c" * 64, "agent_view_hex": agent_view_bytes.hex()}
    results = iter(codes)
    timeouts = []

    def run(command, *, capture_output, timeout):
        assert capture_output
        timeouts.append(timeout)
        return subprocess.CompletedProcess(command, next(results), stdout=json.dumps(proof).encode())

    monkeypatch.setattr(subprocess, "run", run)
    if rejection is None:
        assert read_finalized_agent(15, retry_transient=True).finalized_block == "c" * 64
    else:
        with pytest.raises(rejection) as raised:
            read_finalized_agent(15, retry_transient=True)
        assert type(raised.value) is rejection
    assert len(timeouts) == len(codes)
    assert all(0 < timeout <= 12 for timeout in timeouts)

# Public Concordium Testnet responses captured at finalized height 51,802,021.
TESTNET_CAPTURE_BLOCK = "97d1db23a458b5f06ed5be60c13da6b665fb990e6578d723caa55aefbefd52f3"


@pytest.mark.parametrize(
    "raw_hex, token_id, status, address, card_uri, digest, rejection",
    [
        pytest.param(
            "01085f050000000000006449374d42bafe4aa68c67000c072930ee5641c774109f44e193089ddf95506c01"
            "6600000068747470733a2f2f7261772e67697468756275736572636f6e74656e742e636f6d2f64616e6965"
            "6c783264343134342f76657269666965642d6167656e742d657363726f772f6d61696e2f63617264732f72"
            "65766f6361626c652d73656c6c65722e6a736f6e0122cc6b6cc0ec9d3e280850ce1e41a98778ab899caee5"
            "0074d352d46e3a9a48e100016449374d42bafe4aa68c67000c072930ee5641c774109f44e193089ddf9550"
            "6c003f81ddfda1010000000000000000",
            1375, "active", "3hurAcgoAiabk9VR5FqNaUySxW739FG2PcwnmWuhHp8D6jgNFY",
            "https://raw.githubusercontent.com/danielx2d4144/verified-agent-escrow/main/cards/revocable-seller.json",
            "22cc6b6cc0ec9d3e280850ce1e41a98778ab899caee50074d352d46e3a9a48e1",
            "anchored card URL is outside its configured origin or release path",
            id="active-with-card",
        ),
        pytest.param(
            "01082c00000000000000f6a94b9d00ce7c81e32808f956b41ac36e0aedfaf013cbdc6981a37b1371cbec00"
            "000001f6a94b9d00ce7c81e32808f956b41ac36e0aedfaf013cbdc6981a37b1371cbec016ae933b99e0100"
            "0001ca288fb99e010000010f000000746573746e657420636c65616e75700200000005000000746f706963"
            "0a000000746563686e6f6c6f6779080000006167656e745f69640d00000070726f62652d746563682d3031",
            44, "revoked", "4pNotsG1UCNQzNMPX19wdL9neufpBG3DwAdQSuuvY2mk9AcVi4", None, None,
            "finalized Registry binding failed",
            id="revoked-with-metadata",
        ),
    ],
)
def test_captured_testnet_view_passes_registry_read_and_preserves_provider_pins(
    raw_hex, token_id, status, address, card_uri, digest, rejection, monkeypatch,
):
    import json
    import subprocess

    proof = {"genesis": TESTNET_GENESIS, "finalized_block": TESTNET_CAPTURE_BLOCK, "agent_view_hex": raw_hex}

    def run(command, **kwargs):
        assert command[2] == str(token_id)
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(proof).encode())

    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(identity, "fetch_bytes", lambda *args: pytest.fail("unexpected card fetch"))
    record = read_finalized_agent(token_id)
    assert (record.token_id, record.status, record.finalized_block) == (token_id, status, TESTNET_CAPTURE_BLOCK)
    assert record.owner == record.recipient == address
    assert record.card_uri == (HttpUrl(card_uri) if card_uri else None)
    assert record.card_sha256 == digest

    pin = IdentityPin(token_id=token_id, provider_origin=HttpUrl("https://raw.githubusercontent.com"),
                      owner=address, recipient=address)
    with pytest.raises(IdentityRejected, match=rejection):
        ConcordiumDiscovery(pin, read_finalized_agent).verify(badge_for(token_id))


def test_wrapped_testnet_view_rejects_missing_or_malformed_metadata(agent_view_bytes):
    wrapped = b"\x01" + agent_view_bytes + b"\x00" * 4
    for malformed in (b"\x00", wrapped[:-1], wrapped + b"\x00", wrapped[:-4] + b"\x01\x00\x00\x00"):
        with pytest.raises(ValueError):
            decode_agent_view(malformed, TESTNET_CAPTURE_BLOCK)
