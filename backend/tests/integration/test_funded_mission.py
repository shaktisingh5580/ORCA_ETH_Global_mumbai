"""Purpose: exercise the real local mission entry point across A2A, MCP, review and settlement.
Behavior: enforce budget rejection, safe fallback, correction, archival replay and single payout.
Refs: main_implementation plan.md P09/P13 and the funded research mission brief. Phase: P09/P13.
"""

import copy
import re
import time
from pathlib import Path
from urllib.parse import urljoin, urlsplit
from urllib.request import url2pathname

import pytest
from fastapi.testclient import TestClient
from mission_archive import MissionArchive
from student_federation import verify_report
from student_workspace import application

from orca.infrastructure.federation.settlement_receipt import verify_receipt

ORIGIN = "http://127.0.0.1:8765"
pytestmark = pytest.mark.enable_socket


def client(root):
    return TestClient(application(8765, root), base_url=ORIGIN, headers={"Origin": ORIGIN})


def test_workspace_assets_load_from_disk_and_server(tmp_path):
    source = Path(__file__).resolve().parents[1] / "support" / "student_workspace.html"
    with client(tmp_path) as web:
        page = web.get("/")
        for tag, attribute, suffix, mime in (
            ("link", "href", "css", "text/css"),
            ("script", "src", "js", "text/javascript"),
        ):
            reference = re.search(rf'<{tag}\b[^>]*\b{attribute}="([^"]+)"', page.text)
            assert reference is not None
            asset = reference.group(1)
            file_url = urlsplit(urljoin(source.as_uri(), asset))
            local = Path(url2pathname(file_url.path))
            assert local.parent == source.parent
            for url in (urljoin(str(page.url), asset), f"/workspace.{suffix}"):
                response = web.get(url)
                assert response.status_code == 200
                assert response.headers["content-type"].split(";")[0] == mime
                assert response.content == local.read_bytes()


def run(web, **params):
    response = web.post("/runs", json={"scenario": "normal", **params})
    assert response.status_code == 202, response.text
    route = "/runs/" + response.json()["run_id"]
    deadline = time.monotonic() + 160
    while time.monotonic() < deadline:
        state = web.get(route).json()
        if state["status"] != "running":
            return state
        time.sleep(0.15)
    pytest.fail("Mission did not terminate")


def test_discovery_review_and_ledger_replay(tmp_path):
    with client(tmp_path) as web:
        provider = {"name": "Tide Lab", "role": "analyst", "fee_minor": 6}
        assert web.post("/providers", json=provider).status_code == 201
        assert web.post("/providers", json={**provider, "fee_minor": 8}).status_code == 409
        assert provider in web.get("/providers").json()["providers"]
        assert (
            web.post(
                "/runs", json={"scenario": "normal"}, headers={"Origin": "https://other.example"}
            ).status_code
            == 403
        )
        state = run(web, scenario="lost-reply")
        assert state["status"] == "complete", state["error"]
        assert verify_report(state["report"]) == "matched"
        events, finance = state["events"], state["finance"]
        assert any("uncertain" in e["action"] for e in events)
        assert sum(e.get("rpc_method") == "message/send" for e in events) == 2
        assert sum("tool_receipt" in e for e in events) == 2
        cards = [e for e in events if "presentation" in e]
        assert len(cards) == 2
        for role, card in zip(("analyst", "reviewer"), cards, strict=True):
            payload = state["report"][role + "_artifact"]["payload"]
            assert card["presentation"] == payload["presentation"]
            assert card["task_id"] == payload["task_id"]
            assert card["presentation"]["createSurface"]["surfaceId"] == "evidence_" + card[
                "task_id"
            ].replace("-", "")
        assert {r["provider_name"] for r in finance["receipts"]} == {"Tide Lab", "Shelf Lab"}
        assert (
            finance["provider_net_minor"],
            finance["commission_minor"],
            finance["refund_minor"],
        ) == (15, 1, 9)
        assert finance["reserved_minor"] == 0 and finance["reconciled"]
        run_id = state["run_id"]
        issuer = web.get("/settlement-key").json()["public_key"]
        for receipt in finance["receipts"]:
            path = f"/runs/{run_id}/receipts/{receipt['task_id']}"
            downloaded = web.get(path).json()
            assert downloaded == receipt
            assert verify_receipt(downloaded, issuer) == receipt["receipt_id"]
            with pytest.raises(ValueError):
                verify_receipt({**downloaded, "net_minor": 777}, issuer)
            with pytest.raises(ValueError):
                verify_receipt(downloaded, state["report"]["coordinator"]["public_key"])
            public = web.get(f"/runs/{run_id}/contributions/{receipt['task_id']}").json()
            assert public["attributes"]["receiptDigest"] == receipt["receipt_id"]
            assert set(public["attributes"]) == {
                "taskId",
                "settlementMode",
                "artifactDigest",
                "reviewDigest",
                "receiptDigest",
            }
        ledger = MissionArchive(tmp_path).ledger
        assert ledger.settle(run_id, state["report"]) == finance
        tampered = copy.deepcopy(state["report"])
        tampered["analyst_artifact"]["payload"]["result"]["mean_celsius"] += 1
        with pytest.raises(ValueError):
            ledger.settle(run_id, tampered)
        assert web.get("/economy").json()["settlement_volume_minor"] == 16
        short = run(web, budget_cents=5)
        assert short["status"] == "failed" and "budget" in short["error"]
        assert web.get("/economy").json()["settlement_volume_minor"] == 16
    with client(tmp_path) as restarted:
        assert restarted.get("/settlement-key").json()["public_key"] == issuer
        assert restarted.get(f"/runs/{run_id}/report.json").json() == state["report"]
        assert restarted.get("/economy").json()["commission_minor"] == 1


def test_fallback_challenge_correction_and_refund(tmp_path):
    with client(tmp_path) as web:
        state = run(web, scenario="fallback", challenge=True, resolve_challenge=True)
        assert state["status"] == "complete", state["error"]
        assert [verify_report(r) for r in state["report"]["prior_reviews"]] == ["challenged"]
        assert verify_report(state["report"]) == "matched"
        assert {r["provider_name"] for r in state["finance"]["receipts"]} == {
            "Harbor Lab",
            "Shelf Lab",
        }
        assert [
            e["submissions"]
            for e in state["events"]
            if e["action"] == "Unavailable before submission"
        ] == [0]
        assert state["finance"]["reconciled"] and len(state["finance"]["receipts"]) == 2
        disputed = run(web, challenge=True)
        assert disputed["status"] == "challenged", disputed["error"]
        assert [r["role"] for r in disputed["finance"]["receipts"]] == ["reviewer"]
        assert disputed["finance"]["reserved_minor"] == 10
        path = f"/runs/{disputed['run_id']}/reject"
        outcome = web.post(path).json()
        assert outcome["status"] == "rejected" and outcome["finance"]["refund_minor"] == 15
        assert web.post(path).json()["finance"] == outcome["finance"]
