from copy import deepcopy
import hashlib
import json
from pathlib import Path

import pytest

from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.asset_model import TextAsset
from plugins.db_kb.asset_search import run
from plugins.db_kb.catalog_files import CatalogFiles
from plugins.db_kb.query_contracts import QueryError, canonical_schema, dumps, normalize
from core.tools.contracts import validate_arguments


def query(assets, **arguments):
    return run(assets, **normalize("db_kb_search", assets, arguments))


def flattened(response):
    return sorted([asset for domain in response["domains"] for asset in domain["assets"]], key=lambda row: row["global_rank"])


def add_text(assets, identity, body, *, domains=(), **extra):
    assets.texts[identity] = TextAsset({"text_id": identity, "kind": "runbook", "title": identity,
                                     "domain_ids": list(domains), "links": [], **extra}, body)


def add_script(assets, identity, version, code, *, encoding="utf-8", domains=()):
    path = assets.root / "scripts" / identity / f"{version}.sql"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(code.encode(encoding))
    row = {"version_id": version, "source_version_id": f"source-{version}",
           "code_path": path.relative_to(assets.root).as_posix(),
           "content_sha256": hashlib.sha256(path.read_bytes()).hexdigest(), "language": "sql"}
    if identity not in assets.texts:
        assets.texts[identity] = TextAsset({"text_id": identity, "kind": "script", "title": identity,
                                          "domain_ids": list(domains), "links": [], "script_versions": []}, "")
    assets.texts[identity].raw["script_versions"].append(row)
    return path


def check_continuations(response):
    def visit(value):
        if isinstance(value, dict):
            if value.get("tool") == "db_kb_search":
                validate_arguments({"function": {"parameters": canonical_schema(value["tool"])}}, value["arguments"])
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)
    visit(response)


def test_known_business_field_and_claim_are_located_in_their_own_scopes(asset_root):
    assets = load_knowledge_assets(asset_root)
    assets.nodes["shipment"].raw["fields"][0].update(name="customer_id", usage_note="客户唯一标识")
    field = flattened(query(assets, query="客户唯一标识", asset_kinds=["node"], search_scopes=["fields"]))[0]
    assert field["asset_id"] == "shipment"
    hit = field["matches"][0]
    assert hit["locator"]["field_id"] == "id"
    assert hit["read_query"]["arguments"]["field_id"] == "id"
    assert query(assets, query="客户唯一标识", asset_kinds=["node"], search_scopes=["identity"])["status"] == "not_found"
    claim = flattened(query(assets, query="发运量按日统计", search_scopes=["claims"]))[0]["matches"][0]
    assert claim["locator"]["claim_id"] == "c1"
    assert claim["locator"]["coordinate_kind"] == "virtual"


def test_later_field_and_virtual_body_recovery_queries_reach_the_actual_hit(asset_root):
    from plugins.db_kb.asset_projection import get_node, get_text
    assets = load_knowledge_assets(asset_root)
    assets.nodes["shipment"].raw["fields"].append({"field_id": "balance", "name": "ending_balance", "usage_note": "期末账户余额"})
    hit = flattened(query(assets, query="ending_balance", search_scopes=["fields"]))[0]["matches"][0]
    recovered = get_node(assets, **hit["read_query"]["arguments"])
    assert recovered["fields"][0]["field_id"] == "balance"
    add_text(assets, "long_body", "prefix\n" * 1500 + "located_at_the_end\n")
    hit = flattened(query(assets, query="located_at_the_end", search_scopes=["body"]))[0]["matches"][0]
    recovered = get_text(assets, **hit["read_query"]["arguments"])
    assert recovered["body"].strip() == "located_at_the_end"


def test_regex_alternation_is_one_pattern_and_whitespace_means_coverage(asset_root):
    assets = load_knowledge_assets(asset_root)
    add_text(assets, "one", "意向转接听")
    add_text(assets, "two", "外呼 rt_tiao")
    result = query(assets, query="外呼 意向.*接听|rt_tiao", asset_kinds=["text"])
    assert len(result["patterns"]) == 2
    rows = flattened(result)
    assert rows[0]["asset_id"] == "two" and rows[0]["direct_pattern_count"] == 2
    assert rows[1]["asset_id"] == "one" and rows[1]["direct_pattern_count"] == 1
    assert flattened(query(assets, query="外呼 rt_tiao", query_mode="literal", asset_kinds=["text"]))[0]["asset_id"] == "two"


def test_cjk_fallback_requires_two_distinct_ngrams_and_is_marked_weak(asset_root):
    assets = load_knowledge_assets(asset_root)
    add_text(assets, "weak", "客户 推荐 结果")
    add_text(assets, "insufficient", "客户 alone")
    result = query(assets, query="客户推荐结果", asset_kinds=["text"], search_scopes=["body"])
    rows = flattened(result)
    assert [row["asset_id"] for row in rows] == ["weak"]
    assert rows[0]["direct_pattern_count"] == 0 and rows[0]["weak_pattern_count"] == 1
    assert rows[0]["matches"][0]["fallback_tokenized"] is True
    assert set(rows[0]["matches"][0]["fallback_tokens"]) >= {"客户", "推荐"}


def test_asset_continuation_preserves_global_fallback_decision(asset_root):
    assets = load_knowledge_assets(asset_root)
    add_text(assets, "exact", "客户推荐结果")
    add_text(assets, "weak", "客户 推荐 结果")
    result = query(assets, query="客户推荐结果", asset_kinds=["text"], search_scopes=["body"])
    assert [row["asset_id"] for row in flattened(result)] == ["exact"]
    restricted = query(assets, query="客户推荐结果", asset_kinds=["text"], search_scopes=["body"], asset_ref={"kind": "text", "id": "weak"})
    assert restricted["status"] == "not_found"
    assert not restricted["patterns"][0].get("fallback_tokenized")


def test_duplicate_matching_lines_do_not_inflate_asset_score(asset_root):
    assets = load_knowledge_assets(asset_root)
    add_text(assets, "once", "threshold")
    add_text(assets, "repeated", "\n".join(["threshold"] * 100))
    result = query(assets, query="threshold", search_scopes=["body"])
    rows = {row["asset_id"]: row for row in flattened(result)}
    assert rows["once"]["score"] == rows["repeated"]["score"]
    assert rows["once"]["total_hits_in_asset"] == 1
    assert rows["repeated"]["total_hits_in_asset"] == 100


def test_global_sort_precedes_domain_grouping_and_filtered_domain_is_preserved(asset_root):
    assets = load_knowledge_assets(asset_root)
    add_text(assets, "a", "alpha", domains=["dispatch"])
    add_text(assets, "z", "alpha beta", domains=["warehouse"])
    add_text(assets, "multi", "alpha beta gamma", domains=["dispatch", "warehouse"], primary_domain_id="dispatch")
    first = query(assets, query="alpha beta gamma", search_scopes=["body"], limit=1)
    assert flattened(first)[0]["asset_id"] == "multi"
    second = run(assets, **first["page"]["next_query"]["arguments"])
    assert flattened(second)[0]["asset_id"] == "z"
    filtered = query(assets, query="gamma", domain_ids=["warehouse"], search_scopes=["body"])
    assert filtered["domains"][0]["domain_id"] == "warehouse"
    row = flattened(filtered)[0]
    assert row["all_domain_ids"] == ["dispatch", "warehouse"] and row["primary_domain_id"] == "dispatch"
    assert row["domain_assignment"] == "deterministic_display"
    check_continuations(first)


def test_script_versions_remain_one_asset_with_exact_utf8_and_gb18030_line_coordinates(asset_root):
    assets = load_knowledge_assets(asset_root)
    texts = {"v1": "-- UTF8\r\nSELECT 接听数/意向数 AS rt_tiao;\r\n", "v2": "-- GB18030\nSELECT 接听数/意向数 AS rt_tiao;\n"}
    for version, content in texts.items():
        add_script(assets, "formula", version, content, encoding="gb18030" if version == "v2" else "utf-8")
    response = query(assets, query="接听数/意向数", query_mode="literal", asset_kinds=["script"], search_scopes=["script_code"], context_lines=0)
    rows = flattened(response)
    assert len(rows) == 1 and response["page"]["total"] == 1
    assert rows[0]["total_hits_in_asset"] == 2 and "abs_path" not in rows[0]
    for hit in rows[0]["matches"]:
        locator = hit["locator"]
        assert locator["line_range"] == [2, 2]
        start, end = locator["char_range"]
        assert texts[locator["version_id"]][start:end] == "SELECT 接听数/意向数 AS rt_tiao;"
        read = CatalogFiles(assets).read_file(**hit["read_query"]["arguments"])
        assert "接听数/意向数" in read["lines"][0]["text"]


def test_markdown_body_coordinates_include_frontmatter_and_claims_are_not_body(asset_root):
    assets = load_knowledge_assets(asset_root)
    response = query(assets, query="仅用于结构测试", asset_kinds=["text"], search_scopes=["body"])
    hit = flattened(response)[0]["matches"][0]
    assert hit["locator"]["line_range"][0] > 15
    read = CatalogFiles(assets).read_file(**hit["read_query"]["arguments"])
    assert read["lines"][0]["text"] == "仅用于结构测试。"
    assert query(assets, query="发运量按日统计$", search_scopes=["body"])["status"] == "not_found"


def test_multiple_patterns_on_same_code_line_count_as_one_hit_and_long_line_preview_finds_match(asset_root):
    assets = load_knowledge_assets(asset_root)
    add_script(assets, "long", "v-long", "--" + "中" * 400 + " actual_threshold >= 1000 AND flag = 1\n")
    response = query(assets, query="actual_threshold flag", asset_kinds=["script"], search_scopes=["script_code"])
    row = flattened(response)[0]
    assert row["total_hits_in_asset"] == 1
    hit = row["matches"][0]
    assert len(hit["matched_patterns"]) == 2 and hit["preview_truncated"]
    assert "actual_threshold" in hit["preview_lines"][0]["text"]
    assert hit["preview_lines"][0]["column_start"] > 0


def test_single_asset_hit_pagination_is_complete_without_repeating_versions(asset_root):
    assets = load_knowledge_assets(asset_root)
    add_script(assets, "many", "v-many", "\n".join(f"SELECT threshold_{i};" for i in range(11)))
    result = query(assets, query="threshold", asset_kinds=["script"], search_scopes=["script_code"], max_matches_per_asset=2)
    found = []
    while True:
        check_continuations(result)
        row = flattened(result)[0]
        found.extend(hit["locator"]["line_range"][0] for hit in row["matches"])
        next_query = row["matches_page"]["next_query"]
        if next_query is None:
            assert not row["matches_page"]["has_more"]
            assert result["status"] == "ok"
            break
        result = run(assets, **next_query["arguments"])
    assert found == list(range(1, 12))


def test_empty_match_set_rejects_nonzero_cursor_and_neighbor_hits_are_marked(asset_root):
    assets = load_knowledge_assets(asset_root)
    add_script(assets, "nearby", "v-nearby", "SELECT id;\nSELECT id;\nSELECT other;")
    from plugins.db_kb.asset_queries import search
    error = search(assets, query="missing", asset_kinds=["script"], search_scopes=["script_code"],
                   asset_ref={"kind": "script", "id": "nearby"}, match_offset=1)
    assert error["error_code"] == "invalid_cursor"
    response = query(assets, query="id", search_scopes=["script_code"], context_lines=1)
    first = flattened(response)[0]["matches"][0]
    assert [line["is_match"] for line in first["preview_lines"]] == [True, True]


def test_main_paging_respects_full_json_budget_and_utf8_reasonableness(asset_root):
    assets = load_knowledge_assets(asset_root)
    for index in range(25):
        add_text(assets, f"book_{index:02}", "命中" + "中文业务规则" * 80)
    result = query(assets, query="命中", asset_kinds=["text"], search_scopes=["body"], limit=100, max_output_chars=6000)
    found = []
    while True:
        payload = dumps(result)
        assert len(payload) <= 6000
        assert len(payload.encode("utf-8")) == result["metrics"]["output_bytes"]
        assert result["metrics"]["output_bytes"] < 50000
        found.extend(row["asset_id"] for row in flattened(result))
        check_continuations(result)
        next_query = result["page"]["next_query"]
        if not next_query:
            assert not result["partial"]
            break
        result = run(assets, **next_query["arguments"])
    assert found == [f"book_{index:02}" for index in range(25)]


def test_hash_changes_are_rejected_and_sources_are_never_searched(asset_root):
    assets = load_knowledge_assets(asset_root)
    add_script(assets, "real", "v-real", "SELECT registered_only;")
    (asset_root / "sources/answer.sql").write_text("SELECT secret_gold_marker", encoding="utf-8")
    assert query(assets, query="secret_gold_marker")["status"] == "not_found"
    path = asset_root / assets.texts["real"].raw["script_versions"][0]["code_path"]
    path.write_text("SELECT changed_content;", encoding="utf-8")
    with pytest.raises(QueryError, match="hash changed") as caught:
        query(assets, query="registered_only", search_scopes=["script_code"])
    assert caught.value.code == "source_changed"


def test_known_missing_script_is_incomplete_and_does_not_claim_global_top_results(asset_root):
    assets = load_knowledge_assets(asset_root)
    path = add_script(assets, "missing", "v-missing", "SELECT hidden;")
    path.unlink()
    result = query(assets, query="hidden", search_scopes=["script_code"])
    assert result["status"] == "partial" and not result["coverage"]["complete"]
    assert result["page"]["total_kind"] == "unknown" and not result["page"]["next_query"]
    assert result["domains"] == []


def test_regex_timeout_does_not_report_false_absence_or_start_cjk_fallback(asset_root, monkeypatch):
    from plugins.db_kb import asset_search
    from plugins.db_kb.query_pattern_worker import PatternTimeout
    assets = load_knowledge_assets(asset_root)
    def timeout(*args, **kwargs):
        raise PatternTimeout("forced timeout")
    monkeypatch.setattr(asset_search, "match_rows", timeout)
    result = query(assets, query="客户推荐结果")
    assert result["status"] == "partial" and result["total_hits"] is None
    assert result["page"]["next_query"] is None
    assert not result["patterns"][0].get("fallback_tokenized")


def test_scope_mismatch_unknown_domain_and_stale_continuation_are_explicit(asset_root):
    assets = load_knowledge_assets(asset_root)
    with pytest.raises(QueryError) as caught:
        query(assets, query="x", asset_kinds=["domain"], search_scopes=["script_code"])
    assert caught.value.code == "invalid_arguments"
    with pytest.raises(QueryError) as caught:
        query(assets, query="x", domain_ids=["missing"])
    assert caught.value.code == "unknown_identity"
    first = query(assets, query="id", limit=1)
    assets.nodes["shipment"].raw["title"] = "Changed"
    with pytest.raises(QueryError) as caught:
        run(assets, **first["page"]["next_query"]["arguments"])
    assert caught.value.code == "stale_catalog"


def test_query_preserves_catalog_and_edge_mapping_names(asset_root):
    assets = load_knowledge_assets(asset_root)
    assets.edges["lineage-shipment"].raw["field_mappings"] = [
        {"source_field": "cust_id", "target_field": "customer_id", "expression": "cust_id"}]
    before = deepcopy(assets.edges["lineage-shipment"].raw)
    result = query(assets, query="customer_id", asset_kinds=["edge"], search_scopes=["fields"])
    assert flattened(result)[0]["asset_id"] == "lineage-shipment"
    hit = flattened(result)[0]["matches"][0]
    assert hit["read_query"]["arguments"]["section"] == "field_mappings"
    assert assets.edges["lineage-shipment"].raw == before
