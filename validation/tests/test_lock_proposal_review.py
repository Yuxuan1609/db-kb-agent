from copy import deepcopy

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from plugins.db_kb import router
from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.asset_mutations import asset_content_fingerprint
from plugins.db_kb.engine import KBWorkspace
from plugins.db_kb.processing_contracts import canonical_hash
from plugins.db_kb.reactive_graph import PendingLockProposal


def staged_field_review(asset_root):
    ws = KBWorkspace(kb_root=asset_root)
    ws.sync_from_disk()
    fields = [{"field_id": f"review_{index}", "name": f"review_{index}",
               "data_type": "text", "comment": "Before review",
               "verification": {"verified_by": "user_confirm", "note": "Reviewed field"}}
              for index in range(24)]
    ws.mutate_node("upsert", node_id="shipment", fields_patch=fields)
    before = asset_content_fingerprint(ws.assets)
    result = ws.mutate_node("upsert", node_id="shipment", fields_patch=[
        {"field_id": field["field_id"], "comment": "After review"} for field in fields
    ])
    assert result["status"] == "pending_user_confirmation"
    assert result["diff_count"] == 24
    return ws, before, result


def test_all_catalog_proposal_diffs_are_reviewable_before_full_confirmation(asset_root):
    ws, baseline, first = staged_field_review(asset_root)
    proposal = ws.pending_lock_proposals[first["proposal_id"]]
    original_diffs = deepcopy(proposal.diff_summary)
    assert first["returned"] == 20 and first["partial"] is True
    assert first["next_query"]["path"].endswith(f"/{proposal.proposal_id}/diffs")
    continuation = first["next_query"]["params"]
    last = ws.get_lock_proposal_diffs(proposal.proposal_id, **continuation)
    assert last["returned"] == 4 and last["next_query"] is None
    assert last["proposal_id"] == first["proposal_id"]
    assert last["baseline_fingerprint"] == first["baseline_fingerprint"]
    assert last["diff_fingerprint"] == first["diff_fingerprint"] == canonical_hash(original_diffs)
    assert first["diff_summary"] + last["diff_summary"] == original_diffs
    for diff in original_diffs:
        field_id = diff["target_path"].split("#field.")[1]
        before = next(field for field in ws.assets.nodes["shipment"].raw["fields"]
                      if field["field_id"] == field_id)
        after = next(field for field in proposal.candidate.nodes["shipment"].raw["fields"]
                     if field["field_id"] == field_id)
        assert diff["before_fingerprint"] == canonical_hash({k: v for k, v in before.items() if k != "verification"})
        assert diff["after_fingerprint"] == canonical_hash({k: v for k, v in after.items() if k != "verification"})
    # The review is a detached projection; neither reading nor modifying a page applies a change.
    last["diff_summary"][0]["target_path"] = "altered response"
    assert proposal.diff_summary == original_diffs and proposal.status == "pending"
    assert asset_content_fingerprint(ws.assets) == baseline
    assert asset_content_fingerprint(load_knowledge_assets(asset_root)) == baseline
    result = ws.confirm_lock_proposal(proposal.proposal_id)
    assert result["status"] == "applied"
    cold = load_knowledge_assets(asset_root)
    assert all(field["comment"] == "After review" for field in cold.nodes["shipment"].raw["fields"]
               if field["field_id"].startswith("review_"))
    assert ws.get_lock_proposal_diffs(proposal.proposal_id, offset=20)["status"] == "confirmed"
    assert proposal.diff_summary == original_diffs


def test_lock_proposal_diff_http_continuation_and_admission(asset_root, monkeypatch):
    ws, baseline, staged = staged_field_review(asset_root)
    monkeypatch.setattr("plugins.db_kb.get_kb_workspace", lambda: ws)
    app = FastAPI()
    app.include_router(router)
    client = TestClient(app)
    listing = client.get("/api/plugins/db_kb/locks/proposals").json()
    assert listing["count"] == 1
    first = listing["proposals"][0]
    query = first["next_query"]
    response = client.get(query["path"], params=query["params"])
    assert response.status_code == 200
    assert response.json()["diff_summary"] == ws.pending_lock_proposals[staged["proposal_id"]].diff_summary[20:]
    path = query["path"]
    assert client.get(path, params={"offset": -1}).status_code == 422
    assert client.get(path, params={"limit": 101}).status_code == 422
    assert client.get(path, params={"expected_diff_fingerprint": "changed"}).status_code == 400
    assert client.get("/api/plugins/db_kb/locks/missing/diffs").status_code == 404
    assert asset_content_fingerprint(ws.assets) == baseline
    assert client.post(f"/api/plugins/db_kb/locks/{staged['proposal_id']}/reject").json()["status"] == "rejected"
    assert client.get(path).json()["status"] == "rejected"
    assert asset_content_fingerprint(ws.assets) == baseline


def test_legacy_lock_proposal_keeps_list_shape_and_supports_read_only_diff_pages(asset_root):
    ws = KBWorkspace(kb_root=asset_root)
    diffs = [{"target_path": f"shipment#field.{index}", "action": "modify_locked"} for index in range(24)]
    proposal = PendingLockProposal("legacy_review", "node", "shipment", {}, "", deepcopy(diffs))
    ws.pending_lock_proposals[proposal.proposal_id] = proposal
    assert ws.list_lock_proposals()["proposals"][0] == proposal.to_dict()
    assert ws.get_lock_proposal_diffs(proposal.proposal_id, offset=20)["diff_summary"] == diffs[20:]
    assert ws.get_lock_proposal_diffs(proposal.proposal_id, offset=100)["returned"] == 0
    assert proposal.diff_summary == diffs and proposal.status == "pending"


@pytest.mark.parametrize("offset,limit", [(-1, 20), (False, 20), (0, 0), (0, 101)])
def test_lock_diff_page_rejects_invalid_workspace_parameters(asset_root, offset, limit):
    ws = KBWorkspace(kb_root=asset_root)
    ws.pending_lock_proposals["review"] = PendingLockProposal("review", "node", "shipment", {}, "", [])
    with pytest.raises(ValueError):
        ws.get_lock_proposal_diffs("review", offset=offset, limit=limit)
