"""Contract, snapshot, evidence and soft UTF-8 output budget regressions."""
from copy import deepcopy
import json
from pathlib import Path
import time

import pytest

from core.tools.contracts import _Validator
from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.query_contracts import (QueryContext, QueryError, canonical_schema,
    compatibility_schema, error_result, normalize, dumps)
from plugins.db_kb.query_snapshot import QuerySnapshot
from plugins.db_kb.qa_runner import (ReadOnlyCatalogSession, _observed_references,
    deterministic_reference_check)
from test_catalog_files import register_script

ROOT = Path(__file__).resolve().parents[1]
ARTIFACT = ROOT / "docs/engineering/contracts/query_tools_v2.input_cases.json"
CASES = json.loads(ARTIFACT.read_text(encoding="utf-8"))["cases"]


@pytest.mark.parametrize("case", CASES, ids=[case["id"] for case in CASES])
def test_approved_canonical_examples(case):
    request = case["request"]
    validator = _Validator(canonical_schema(request["tool"]))
    assert validator.is_valid(request["arguments"]) == case["schema_valid"]


def test_runtime_schema_matches_reviewed_contract():
    runtime = ROOT / "plugins/db_kb/query_contracts.schema.json"
    reviewed = ROOT / "docs/engineering/contracts/query_tools_v2.inputs.schema.json"
    assert json.loads(runtime.read_text(encoding="utf-8")) == json.loads(reviewed.read_text(encoding="utf-8"))
    for tool in ("db_kb_search", "db_kb_inspect_script", "db_kb_get_lineage_context"):
        _Validator.check_schema(compatibility_schema(tool)["function"]["parameters"])
    assert not _Validator(canonical_schema("db_kb_search")).is_valid({"query": "x", "limit": 1.0})


def test_normalization_keeps_modes_and_rejects_conflicting_aliases(asset_root):
    raw = register_script(asset_root, "SELECT 1;", versions=2)
    assets = load_knowledge_assets(asset_root)
    tool = "db_kb_inspect_script"
    default = normalize(tool, assets, {"script_id": raw["text_id"]})
    assert default["scripts"] == [raw["text_id"]] and "match_offset" not in default
    assert default["max_matches_per_script"] == 100
    version = raw["script_versions"][1]["version_id"]
    selected = normalize(tool, assets, {"script_id": raw["text_id"], "version_id": version})
    assert selected["scripts"] == [version]
    with pytest.raises(QueryError, match="Conflicting"):
        normalize(tool, assets, {"scripts": [version], "script_id": raw["text_id"]})
    with pytest.raises(QueryError) as exc:
        normalize(tool, assets, {"script_id": raw["text_id"], "version_id": "src-v1"})
    assert exc.value.code == "unknown_identity"
    narrow = normalize("db_kb_search", assets, {"query": "id", "asset_ref": {"kind": "node", "id": "shipment"}})
    assert narrow["limit"] == 1 and narrow["offset"] == 0


def test_legacy_window_returns_registered_executable_recovery(asset_root):
    raw = register_script(asset_root, "SELECT 1;")
    assets = load_knowledge_assets(asset_root)
    with pytest.raises(QueryError) as exc:
        normalize("db_kb_inspect_script", assets, {"script_id": raw["text_id"], "keyword": "SELECT"})
    assert exc.value.code == "legacy_read_parameters"
    assert exc.value.recovery[0]["tool"] == "grep"
    assert Path(exc.value.recovery[0]["arguments"]["path"]).is_file()


def test_snapshot_cache_cannot_hide_changed_source_or_metadata(asset_root):
    raw = register_script(asset_root, "-- 中文\r\nSELECT 1;", encoding="gb18030")
    assets = load_knowledge_assets(asset_root)
    version = raw["script_versions"][0]
    snapshot = QuerySnapshot(assets)
    location, content, encoding = snapshot.read_script(raw["text_id"], version)
    assert encoding == "gb18030" and "\r\n" in content
    assert snapshot.cached_analysis("test/1", version["version_id"], version["content_sha256"], lambda: {"v": 1}) == {"v": 1}
    Path(location["abs_path"]).write_bytes(b"SELECT 2;")
    with pytest.raises(QueryError) as exc:
        snapshot.read_script(raw["text_id"], version)
    assert exc.value.code == "source_changed"
    with pytest.raises(QueryError):
        snapshot.verify()
    fresh = QuerySnapshot(assets)
    assets.nodes["shipment"].raw["title"] = "changed"
    with pytest.raises(QueryError) as exc:
        fresh.verify()
    assert exc.value.code == "stale_catalog"


def test_utf8_50000_bytes_is_soft_not_a_truncation_gate(asset_root):
    assets = load_knowledge_assets(asset_root)
    ctx = QueryContext(assets, "db_kb_search", {"query": "中", "max_output_chars": 48000})
    result = ctx.base()
    result["page"] = ctx.page("assets", 0, 1, 1, 1)
    result["business_preview"] = "中" * 18000
    out = ctx.finish(result)
    assert out["business_preview"] == "中" * 18000
    assert out["metrics"]["over_output_guideline"]
    assert out["metrics"]["output_bytes"] == len(dumps(out).encode("utf-8")) > 50000
    assert out["metrics"]["output_chars"] == len(dumps(out)) < 48000


def test_output_error_and_deadline_are_explicit(asset_root):
    assets = load_knowledge_assets(asset_root)
    ctx = QueryContext(assets, "db_kb_search", {"query": "x", "max_output_chars": 2000})
    out = ctx.base()
    out.update(page=ctx.page("assets", 0, 1, 1, 1), body="a" * 2200)
    with pytest.raises(QueryError) as exc:
        ctx.finish(out)
    assert exc.value.code == "response_item_too_large"
    assert len(dumps(error_result(exc.value, 2000))) <= 2000
    ctx.deadline = time.monotonic() - 1
    with pytest.raises(QueryError) as exc:
        ctx.check_time()
    assert exc.value.code == "timeout"


def test_query_echo_continuations_and_synthetic_keys_are_not_observed():
    claim = "claim_e85d6429889b2ecfa0ff6"
    node = "node_" + "a" * 24
    unobserved = "node_" + "b" * 24
    payload = {"contract_version": "db-kb-query/2", "status": "ok",
        "query": {"source_version_id": claim}, "diagnostics": [{"message": claim}],
        "page": {"next_query": {"tool": "db_kb_get_node", "arguments": {"target": unobserved}}},
        "nodes": {"local:p:q": {"pipeline_id": "p", "local_id": "q"}},
        "domains": [{"assets": [{"asset_kind": "node", "asset_id": node}]}],
        "relations": {"qrel_fake": {"relation_id": "qrel_fake", "read_query": {"claim_id": claim}}},
        "abs_path": f"scripts/{claim}.sql"}
    refs = _observed_references(payload)
    assert {"kind": "node_id", "value": node} in refs
    assert all(ref["value"] not in {claim, unobserved, "qrel_fake"} for ref in refs)
    check = deterministic_reference_check({"reported_evidence": [node, claim, unobserved],
        "observed_references": refs, "messages": [{"role": "tool", "content": dumps(payload)}]})
    assert check["unobserved_references"] == [claim, unobserved]


def test_qa_error_payload_is_failed_and_does_not_observe_recovery(asset_root):
    from plugins.db_kb.asset_tools import READ_METHODS
    methods = dict(READ_METHODS)
    methods["db_kb_search"] = lambda *a, **kw: error_result(
        QueryError("unknown_identity", "missing", recovery=[{"node_id": "node_" + "f" * 24}]))
    session = ReadOnlyCatalogSession(asset_root, read_methods=methods)
    content, trace = session.dispatch("db_kb_search", '{"query":"missing"}')
    assert not trace["success"] and trace["error_code"] == "unknown_identity"
    assert not trace["observed_references"]
    assert trace["response_utf8_bytes"] == len(content.encode("utf-8"))
    assert not trace["over_50000_bytes"]


@pytest.mark.parametrize("arguments", [{"scripts": ["../gold.sql"]}, {"targets": ["C:/gold"]}])
def test_array_identity_paths_denied_in_qa(asset_root, arguments):
    session = ReadOnlyCatalogSession(asset_root)
    tool = "db_kb_inspect_script" if "scripts" in arguments else "db_kb_get_lineage_context"
    content, trace = session.dispatch(tool, dumps(arguments))
    assert not trace["success"] and trace["error_code"] == "capability_denied"



def test_semantically_equal_aliases_do_not_conflict_or_erase_physical_constraints(asset_root):
    raw = register_script(asset_root, "SELECT 1;")
    assets = load_knowledge_assets(asset_root)
    assets.texts[raw["text_id"]].raw["extensions"] = {"db_kb": {"logical": {"aliases": ["old_script"]}}}
    assets.nodes["shipment"].raw["extensions"]["db_kb"] = {"logical": {"aliases": ["old_shipment"]}}
    script = normalize("db_kb_inspect_script", assets, {"scripts": [raw["text_id"]], "script_id": "old_script"})
    assert script["scripts"] == [raw["text_id"]]
    graph = normalize("db_kb_get_lineage_context", assets, {"targets": ["shipment"], "target": "old_shipment"})
    assert graph["targets"] == ["shipment"]
    assets.nodes["shipment"].raw["object"]["fully_qualified_name"] = "ops.daily_{YYYYMMDD}"
    with pytest.raises(QueryError) as exc:
        normalize("db_kb_get_lineage_context", assets, {"targets": ["ops.daily_20261109"], "target": "ops.daily_20261110"})
    assert exc.value.code == "conflicting_arguments"


def test_v2_admission_error_respects_requested_budget_in_host_and_qa(asset_root):
    from plugins.db_kb.asset_tools import handle
    arguments = {"query": "x", "max_output_chars": 2000, **{("unknown_" + str(i) + "x" * 50): True for i in range(100)}}
    hosted = handle("db_kb_search", arguments)
    session = ReadOnlyCatalogSession(asset_root)
    sandboxed, trace = session.dispatch("db_kb_search", dumps(arguments))
    for text in (hosted, sandboxed):
        result = json.loads(text)
        assert result["contract_version"] == "db-kb-query/2"
        assert result["status"] == "error" and result["error_code"] == "invalid_arguments"
        assert len(text) <= 2000
    assert not trace["success"]


@pytest.mark.parametrize("value", [float("inf"), float("nan"), -1, True])
def test_query_deadline_configuration_rejects_non_finite_or_invalid_values(monkeypatch, value):
    from plugins.db_kb import query_snapshot
    monkeypatch.setattr(query_snapshot, "load_config", lambda: {"db_kb_query": {"total_timeout_seconds": value}})
    with pytest.raises(ValueError):
        query_snapshot.query_settings()


def test_preview_receipts_do_not_claim_unread_statement_or_foreign_DDL():
    from plugins.db_kb.qa_runner import _observed_previews
    value = {'status': 'ok', 'documents': {'v': {'script_id': 's', 'abs_path': 'scripts/v.sql',
        'logical_matches': [{'excerpt': 'SELECT 1', 'excerpt_char_range': [100,108],
            'statement_lines': [1,200], 'focus_char_range': [0,1000],
            'related_locations': [{'version_id': 'foreign', 'char_range': [0,9999]}]}]}}}
    rows = _observed_previews(value)
    assert rows == [{'script_id':'s','version_id':'v','path':'scripts/v.sql',
                     'char_range':[100,108],'returned_chars':8}]
    assert _observed_previews({'status':'error', **{k:v for k,v in value.items() if k!='status'}}) == []
