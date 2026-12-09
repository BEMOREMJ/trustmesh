import json

from fastapi.testclient import TestClient

from trustmesh import console
from trustmesh.contracts import Report
from trustmesh.policy import digest


def test_console_requires_exact_approval_and_reopens_after_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("TRUSTMESH_PREVIEW_DB", str(tmp_path / "preview.sqlite3"))
    monkeypatch.setattr(console, "clock", lambda: 1_795_631_400)
    with TestClient(console.app) as client:
        draft = client.post("/api/rehearsals", json={"scenario": "standard", "cap_microccd": 150_000}).json()
        route = f"/api/rehearsals/{draft['purchase_id']}"
        assert draft["reason"] == "approval_required"
        assert draft["payment_calls"] == 0
        assert client.post(route + "/approve", json={"quote_sha256": "0" * 64}).status_code == 409
        assert client.get(route).json()["payment_calls"] == 0

        approval = {"quote_sha256": draft["quote_sha256"]}
        paid = client.post(route + "/approve", json=approval).json()
        assert paid["result"]["state"] == "completed"
        assert [event["event"] for event in paid["events"]][-3:] == [
            "payment_reserved", "settlement_recorded", "report_recorded",
        ]
        assert paid["payment_calls"] == 1

    monkeypatch.setattr(console, "clock", lambda: 1_795_632_000)
    with TestClient(console.app) as client:
        assert client.get(route).json() == paid
        assert client.post(route + "/recover").json() == paid
        assert client.post(route + "/approve", json=approval).json() == paid
        assert client.get(f"/purchase/{draft['purchase_id']}").status_code == 200


def test_console_blocks_denials_and_expired_quotes(tmp_path, monkeypatch):
    monkeypatch.setenv("TRUSTMESH_PREVIEW_DB", str(tmp_path / "preview.sqlite3"))
    monkeypatch.setattr(console, "clock", lambda: 1_795_631_400)
    with TestClient(console.app) as client:
        for scenario, reason in (("revoked", "invalid_provider"), ("over_budget", "over_budget")):
            draft = client.post("/api/rehearsals", json={"scenario": scenario, "cap_microccd": 150_000}).json()
            assert draft["reason"] == reason
            if scenario == "revoked":
                assert draft["quote"] is None
            else:
                assert draft["quote"]["price_microccd"] == 200_000
            route = f"/api/rehearsals/{draft['purchase_id']}"
            assert client.post(route + "/approve", json={"quote_sha256": "0" * 64}).status_code == 409
            assert client.get(route).json()["payment_calls"] == 0

        draft = client.post("/api/rehearsals", json={"scenario": "standard", "cap_microccd": 150_000}).json()
        route = f"/api/rehearsals/{draft['purchase_id']}"
        monkeypatch.setattr(console, "clock", lambda: 1_795_631_520)
        assert client.post(route + "/approve", json={"quote_sha256": draft["quote_sha256"]}).status_code == 409
        expired = client.get(route).json()
        assert expired["reason"] == "quote_expiry_invalid"
        assert expired["payment_calls"] == 0


def test_storefront_services_use_scoped_inputs_and_distinct_reports(tmp_path, monkeypatch):
    monkeypatch.setenv("TRUSTMESH_PREVIEW_DB", str(tmp_path / "preview.sqlite3"))
    with TestClient(console.app) as client:
        assert client.get("/").status_code == 200
        assert client.get("/activity").status_code == 200
        services = {entry["id"]: entry for entry in client.get("/api/services").json()}
        assert len(services) == 3
        assert sum(entry["testnet_candidate"] for entry in services.values()) == 1

        for service_id, price, expected_inputs in (
            ("nairobi-market-location-v1", 100_000, {"area": "Westlands", "category": "cafe"}),
            ("cafe-competitors-v1", 80_000, {"area": "Westlands", "category": "cafe"}),
            ("cafe-suppliers-v1", 120_000, {"product_category": "coffee", "delivery_area": "Westlands"}),
        ):
            draft = client.post("/api/rehearsals", json={
                "scenario": "standard", "cap_microccd": 150_000, "service": service_id,
            }).json()
            assert draft["quote"]["intent"]["inputs"] == expected_inputs
            assert draft["quote"]["price_microccd"] == price
            route = f"/api/rehearsals/{draft['purchase_id']}"
            paid = client.post(route + "/approve", json={"quote_sha256": draft["quote_sha256"]}).json()
            assert paid["service"] == service_id
            assert paid["result"]["report"]["inputs"] == expected_inputs
            assert paid["result"]["receipt"]["amount_microccd"] == price
            assert paid["payment_calls"] == 1
            assert client.get(route).json()["result"] == paid["result"]


def test_recorded_report_matches_the_funded_digest():
    data = json.loads((console.WEB / "assets" / "recorded-purchase.json").read_text(encoding="utf-8"))
    result = data["result"]
    report = Report.model_validate_json(json.dumps(result["report"]))
    assert str(report.purchase_id) == data["purchase_id"]
    assert digest(report) == result["report_sha256"] == "d7be6ee1889b73f58001689f1232b0c389cb721043fdc9e657f3a610b81944e8"
    assert result["receipt"]["tx_hash"] in data["explorer"]
