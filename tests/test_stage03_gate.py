import json
from dataclasses import dataclass
from time import time
from uuid import UUID

import pytest
from pydantic import HttpUrl

from trustmesh import stage03_gate as gate
from trustmesh.contracts import NETWORK, Provider
from trustmesh.identity import badge_for
from trustmesh.x402 import ChallengeRejected

PURCHASE = UUID("d189e0de-2022-4b73-802e-9c438474d2b7")


@dataclass
class Input:
    data: dict

    def read(self):
        return json.dumps(self.data)


@pytest.fixture
def checked_input(monkeypatch):
    badge = badge_for(1980)
    provider = Provider(
        badge=badge, network=NETWORK, registry_index=12802, registry_subindex=0,
        status="active", origin=gate.ORIGIN, a2a_url=HttpUrl(f"{gate.ORIGIN}rpc"),
        card_sha256=gate.CARD, finalized_block="1" * 64, recipient=gate.RECIPIENT,
        protocol="1.0",
    )
    monkeypatch.setattr(gate.ConcordiumDiscovery, "verify", lambda self, badge: provider)
    monkeypatch.setenv("TRUSTMESH_REGISTRY_READER", "registry-read.mjs")
    url = f"http://127.0.0.1:55555/v1/purchases/{PURCHASE}/report"
    data = {
        "purchaseId": str(PURCHASE), "buyer": "local-buyer", "sponsor": "local-sponsor",
        "expiresAt": int(time()) + 115, "feeLimit": 7_500_000, "fixtureUrl": url,
        "challenge": {
            "x402Version": 2, "resource": {"url": url}, "accepts": [{
                "network": NETWORK, "scheme": "exact", "amount": "100000", "asset": "CCD",
                "payTo": gate.RECIPIENT, "maxTimeoutSeconds": 60,
                "extra": {"paymentFlow": "upfront", "feePayer": "local-sponsor"},
            }],
        },
    }
    monkeypatch.setattr(gate.sys, "stdin", Input(data))
    return data


def test_fixture_gate_binds_verified_origin_and_quote(checked_input, capsys):
    gate.main()
    binding = json.loads(capsys.readouterr().out)
    assert binding["resource"] == f"{gate.ORIGIN}v1/purchases/{PURCHASE}/report"
    assert binding["cardSha256"] == gate.CARD
    assert len(binding["quoteSha256"]) == 64


def test_fixture_gate_rejects_wrong_recipient(checked_input):
    checked_input["challenge"]["accepts"][0]["payTo"] = "different-wallet"
    with pytest.raises(ChallengeRejected, match="payment_terms_mismatch"):
        gate.main()
