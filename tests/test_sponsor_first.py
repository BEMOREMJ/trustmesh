from fastapi.testclient import TestClient

from trustmesh import sponsor_first as sf
from trustmesh.console import app
from trustmesh.purchase_api import PAYER, SPONSOR


WALLET = {"account": PAYER, "genesis": sf.GENESIS}
CONDITIONS = {**WALLET, "cap_microccd": 150_000, "disclosure_allowed": True}


def test_no_funds_hash_loss_recovery_and_durable_reopen(tmp_path, monkeypatch):
    monkeypatch.setenv("TRUSTMESH_PREVIEW_DB", str(tmp_path / "checkout.sqlite3"))
    with TestClient(app) as client:
        response = client.post("/api/sponsor-first/quote", json=CONDITIONS)
        assert response.status_code == 201, response.text
        preview = response.json()
        assert preview["price_microccd"] == 100_000
        assert preview["challenge_status"] == 402
        assert preview["broadcast_enabled"] is False
        path = "/api/sponsor-first/" + preview["purchase_id"]
        assert client.post(path + "/reserve", json={**WALLET, "quote_sha256": "0" * 64}).status_code == 409

        approval = {**WALLET, "quote_sha256": preview["quote_sha256"]}
        reserved = client.post(path + "/reserve", json=approval)
        assert reserved.status_code == 200, reserved.text
        pending = reserved.json()
        assert pending["state"] == "pending"
        assert pending["reservation"]["fee_bound_microccd"] == 6_829_425
        assert client.post(path + "/reserve", json=approval).json() == pending
        assert client.post("/api/sponsor-first/quote", json=CONDITIONS).json() == pending
        assert client.post(path + "/recover", json={}).json() == pending

        for outcome in ("wrong_body", "unfinalized", "rejected"):
            observed = client.post(path + "/fixture", json={"outcome": outcome})
            assert observed.status_code == 200, observed.text
            assert observed.json() == pending

        finalized = client.post(path + "/fixture", json={"outcome": "finalized"})
        assert finalized.status_code == 200, finalized.text
        done = finalized.json()
        assert done["state"] == "completed"
        assert done["receipt"]["fee_microccd"] == 6_350_000
        assert done["receipt"]["quote_sha256"] == preview["quote_sha256"]
        assert done["report_sha256"]
    with TestClient(app) as client:
        assert client.get(path).json() == done
        assert client.post(path + "/recover", json={}).json() == done


def test_blocks_sponsor_wrong_network_expired_quote_and_unbounded_fee(tmp_path, monkeypatch):
    monkeypatch.setenv("TRUSTMESH_PREVIEW_DB", str(tmp_path / "checkout.sqlite3"))
    monkeypatch.setattr(sf, "clock", lambda: 2_000_000_000)
    with TestClient(app) as client:
        for settings in (
            {"account": SPONSOR}, {"genesis": "0" * 64}, {"cap_microccd": 99_999},
        ):
            assert client.post("/api/sponsor-first/quote", json={**CONDITIONS, **settings}).status_code == 409

        quote = client.post("/api/sponsor-first/quote", json=CONDITIONS).json()
        path = "/api/sponsor-first/" + quote["purchase_id"]
        approval = {**WALLET, "quote_sha256": quote["quote_sha256"]}
        monkeypatch.setattr(sf, "FIXTURE_RATE_LIMIT", 12_000)
        assert client.post(path + "/reserve", json=approval).status_code == 409
        assert client.get(path).json()["reservation"] is None

        monkeypatch.setattr(sf, "clock", lambda: 2_000_000_061)
        assert client.post(path + "/reserve", json=approval).status_code == 409
        assert client.get(path).json()["reservation"] is None
