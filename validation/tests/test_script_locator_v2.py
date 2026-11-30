"""Business locations and conservative counterexamples for higher-order script inspection."""
from copy import deepcopy
import hashlib
import json
from pathlib import Path

import pytest

from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.asset_model import TextAsset
from plugins.db_kb.query_contracts import QueryError, dumps, normalize
from plugins.db_kb.script_locator import CONSTRUCTS, analyze_script, run

FIXTURES = json.loads((Path(__file__).parent / "fixtures/post_shard_source_probe_v1.json").read_text(encoding="utf-8"))
PROBES = {row["case_id"]: row for row in FIXTURES}


def register(assets, code, *, script_id="script_business", version_id="version_01", language="sql", encoding="utf-8"):
    suffix = "py" if language == "python" else "sql"
    path = assets.root / "scripts" / script_id / f"{version_id}.{suffix}"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(code.encode(encoding))
    version = {"version_id": version_id, "source_version_id": "source_" + version_id,
               "code_path": path.relative_to(assets.root).as_posix(), "language": language,
               "content_sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    if script_id not in assets.texts:
        assets.texts[script_id] = TextAsset({"text_id": script_id, "kind": "script",
            "links": [{"target_type": "node", "target_id": "shipment", "role": "describes"}],
            "script_versions": []}, "Registered business example")
    assets.texts[script_id].raw["script_versions"].append(version)
    return path


def inspect(assets, **arguments):
    return run(assets, **normalize("db_kb_inspect_script", assets, arguments))


def rows(result, kind):
    return [row for row in result["logical_matches"] if row["construct_type"] == kind]


def output_rows(result):
    return [row for doc in result["documents"].values() for row in doc["logical_matches"]]


def follow(assets, request):
    assert request["tool"] == "db_kb_inspect_script"
    return inspect(assets, **request["arguments"])


def test_s01_reverse_alias_and_zero_branch_are_preserved_without_interpretation():
    sql = """SELECT CASE WHEN intention_cnt=0 THEN 0 ELSE answer_cnt/intention_cnt END
AS rt_tiao_yx_to_succ FROM app.calls; --意向率: intention_cnt/answer_cnt"""
    result = analyze_script(sql, "sql", "v1")
    rule = rows(result, "case_when_rule")[0]
    assert "answer_cnt/intention_cnt" in sql[slice(*rule["focus_char_range"])]
    assert "intention_cnt=0 THEN 0" in rule["excerpt"]
    assert rule["projection_alias"] == "rt_tiao_yx_to_succ"
    assert "意向率" not in rule["excerpt"]
    assert len(rule["rule_branch_ranges"]) == 2


def test_s05_normal_formula_does_not_invent_reversal():
    sql = PROBES["S05"]["synthetic_sql"]
    rule = rows(analyze_script(sql, "sql", "v5"), "case_when_rule")[0]
    assert "clicks/sends" in rule["excerpt"]
    assert rule["target_field"] == "click_rate"
    assert not any(key in rule for key in ("conflict", "reversed", "business_error"))


def test_s02_two_windows_bind_only_the_actual_consuming_filter():
    sql = """SELECT x.*, ROW_NUMBER() OVER(PARTITION BY x.dt,x.cust_id ORDER BY x.score DESC) AS rnk_all
FROM (
 SELECT s.*, ROW_NUMBER() OVER(PARTITION BY s.dt,s.cust_id,s.prod_id ORDER BY s.score DESC) AS rnk_prod_sel
 FROM app.scores s
) x WHERE x.rnk_prod_sel=1"""
    result = analyze_script(sql, "sql", "v2")
    windows = {row["projection_alias"]: row for row in rows(result, "window_dedup")}
    inner, outer = windows["rnk_prod_sel"], windows["rnk_all"]
    assert inner["dedup_status"] == "filtered_window"
    assert outer["dedup_status"] == "numbering_only"
    relation = next(r for r in inner["related_locations"] if r["relation"] == "outer_filter")
    assert sql[slice(*relation["char_range"])] == "WHERE x.rnk_prod_sel=1"
    assert relation["query_block_id"] == outer["query_block_id"]
    assert inner["parent_query_block_id"] == outer["query_block_id"]
    downstream = next(r for r in inner["related_locations"] if r["relation"] == "downstream_window")
    assert "AS rnk_all" in sql[slice(*downstream["char_range"])]
    before_outer = next(r for r in outer["related_locations"] if r["relation"] == "input_filter")
    assert before_outer["applicability"] == "before_window_in_same_query"


def test_cte_window_filter_and_unrelated_alias_are_not_confused():
    sql = """WITH ranked AS (SELECT cust_id, ROW_NUMBER() OVER(PARTITION BY cust_id ORDER BY score DESC) AS rn FROM app.events)
SELECT r.cust_id FROM ranked r JOIN app.flags f ON r.cust_id=f.cust_id WHERE f.rn=1"""
    result = analyze_script(sql, "sql", "cte")
    window = rows(result, "window_dedup")[0]
    assert window["dedup_status"] == "numbering_only"
    assert rows(result, "subquery_cte")
    assert rows(result, "join_relation")[0]["read_sources"] == ["app.events", "app.flags"]


def test_s06_numbering_alone_is_not_deduplication():
    result = analyze_script(PROBES["S06"]["synthetic_sql"], "sql", "v6")
    assert len(rows(result, "window_dedup")) == 1
    assert rows(result, "window_dedup")[0]["dedup_status"] == "numbering_only"


def test_s03_scope_and_exact_thresholds_exclude_debug_comments():
    sql = """INSERT INTO app.result(cust_id,amt,bucket)
SELECT a.cust_id,a.amt,CASE WHEN m.aum BETWEEN 20 AND 21 AND m.lc_ck BETWEEN 30 AND 31 THEN 1 ELSE 0 END
FROM (SELECT cust_id,SUM(txn_amt) AS amt FROM app.txn WHERE txn_amt>=1000 GROUP BY cust_id) a
JOIN app.last_month m ON a.cust_id=m.cust_id;
--DELETE FROM app.result;
--WHERE txn_amt > 1000"""
    result = analyze_script(sql, "sql", "v3")
    where = rows(result, "filter_where")[0]
    assert where["excerpt"] == "WHERE txn_amt>=1000"
    assert where["read_sources"] == ["app.txn"]
    assert where["parent_query_block_id"] is not None
    case = rows(result, "case_when_rule")[0]
    assert "BETWEEN 20 AND 21" in case["excerpt"]
    assert "BETWEEN 30 AND 31" in case["excerpt"]
    assert result["step_count"] == 1
    assert all(row["op_type"] != "DELETE" for row in result["logical_matches"])


def test_s07_literal_vip_and_comment_are_not_executable_filters():
    sql = PROBES["S07"]["synthetic_sql"]
    result = analyze_script(sql, "sql", "v7")
    clause = rows(result, "filter_where")[0]["excerpt"]
    assert "amount > 1000" in clause and "amount >= 1000" not in clause
    assert "event_dt >= DATE '2026-01-01'" in clause and "event_dt < DATE '2026-02-01'" in clause
    assert "VIP" not in clause
    projection = next(row for row in rows(result, "field_projection") if row["target_field"] == "customer_type")
    assert projection["excerpt"] == "'VIP' AS customer_type"
    assert projection["source_fields"] == []


def test_s04_same_version_ddl_binds_positions_and_keeps_zero_columns():
    sql = """CREATE TABLE app.output(cust_id STRING,dt STRING,prod STRING,model STRING,segment STRING,
success_ind INT,score DOUBLE,rank INT,tag STRING,txn_amt_succ DOUBLE);
INSERT INTO app.output
SELECT cust_id,dt,prod,model,segment,0,pred,NTILE(1000) OVER(ORDER BY pred DESC),tag,0 FROM app.model;"""
    result = analyze_script(sql, "sql", "v4")
    projections = {row["ordinal"]: row for row in rows(result, "field_projection")}
    assert projections[7]["target_field"] == "score"
    assert projections[7]["excerpt"] == "pred"
    assert projections[6]["target_field"] == "success_ind" and projections[6]["excerpt"] == "0"
    assert projections[10]["target_field"] == "txn_amt_succ" and projections[10]["excerpt"] == "0"
    assert projections[7]["binding_kind"] == "same_version_ddl"
    ddl = projections[7]["related_locations"][0]
    assert sql[slice(*ddl["char_range"])].startswith("CREATE TABLE app.output")
    assert "NTILE(1000)" in rows(result, "window_dedup")[0]["excerpt"]
    assert "ORDER BY pred DESC" in rows(result, "window_dedup")[0]["excerpt"]


def test_s08_other_schema_ddl_cannot_bind_target_columns():
    result = analyze_script(PROBES["S08"]["synthetic_sql"], "sql", "v8")
    pred = next(row for row in rows(result, "field_projection") if row["ordinal"] == 2)
    assert pred["excerpt"] == "pred" and pred["target_field"] is None
    assert pred["binding_kind"] == "unbound_projection"
    assert not pred["related_locations"]


@pytest.mark.parametrize("barrier", ["DROP TABLE app.o;", "ALTER TABLE app.o ADD COLUMN x INT;"])
def test_schema_barriers_prevent_stale_column_position_binding(barrier):
    sql = f"CREATE TABLE app.o(id INT,score FLOAT); {barrier} INSERT INTO app.o SELECT id,pred FROM app.m;"
    projections = rows(analyze_script(sql, "sql", "barrier"), "field_projection")
    assert all(row["target_field"] is None for row in projections)


def test_explicit_insert_order_overrides_earlier_ddl_and_versions_never_share_ddl(asset_root):
    assets = load_knowledge_assets(asset_root)
    register(assets, "CREATE TABLE app.o(id INT,score FLOAT); INSERT INTO app.o(score,id) SELECT pred,id FROM app.m;",
             version_id="v1")
    register(assets, "INSERT INTO app.o SELECT id,pred FROM app.m;", version_id="v2")
    result = inspect(assets, scripts=["script_business"], construct_types=["field_projection"], max_output_chars=48000)
    first = result["documents"]["v1"]["logical_matches"]
    second = result["documents"]["v2"]["logical_matches"]
    assert [row["target_field"] for row in first] == ["score", "id"]
    assert all(row["binding_kind"] == "explicit_insert_columns" for row in first)
    assert all(row["target_field"] is None for row in second)


@pytest.mark.parametrize("kind", CONSTRUCTS)
def test_each_construct_has_a_known_business_location(kind):
    sql = """CREATE TABLE app.o(cust_id INT,flag INT,rn INT);
WITH source AS (SELECT cust_id,score FROM app.events WHERE score>20)
INSERT INTO app.o(cust_id,flag,rn)
SELECT s.cust_id,CASE WHEN f.active=1 THEN 1 ELSE 0 END,
ROW_NUMBER() OVER(PARTITION BY s.cust_id ORDER BY s.score DESC)
FROM source s JOIN app.flags f ON s.cust_id=f.cust_id WHERE f.active=1;"""
    result = analyze_script(sql, "sql", "all")
    selected = rows(result, kind)
    assert selected, kind
    for row in selected:
        assert sql[slice(*row["focus_char_range"])].startswith(row["excerpt"].split("\n")[0][:30])
        assert row["statement_char_range"][0] <= row["focus_char_range"][0] < row["focus_char_range"][1]
        assert row["focus_char_range"][1] <= row["statement_char_range"][1]


def test_and_conditions_cannot_be_satisfied_by_unrelated_statements(asset_root):
    assets = load_knowledge_assets(asset_root)
    register(assets, "INSERT INTO app.o(id) SELECT id FROM app.a; INSERT INTO app.x(id) SELECT id FROM app.b;")
    result = inspect(assets, scripts=["script_business"], write_target="app.o", read_source="app.b",
                     allow_partial_matches=False)
    assert output_rows(result) == []
    partial = inspect(assets, scripts=["script_business"], write_target="app.o", read_source="app.b")
    assert output_rows(partial)
    assert all(row["condition_match"] == "partial" for row in output_rows(partial))
    assert all(len(row["unmatched_conditions"]) == 1 for row in output_rows(partial))


def test_target_anchor_is_read_or_write_not_read_and_write(asset_root):
    assets = load_knowledge_assets(asset_root)
    register(assets, "INSERT INTO ops.shipment(id) SELECT id FROM ops.calendar;")
    result = inspect(assets, scripts=["script_business"], target_node="shipment", construct_types=["write_statement"])
    assert len(output_rows(result)) == 1
    assert output_rows(result)[0]["condition_match"] == "all"
    register(assets, "SELECT id FROM ops.shipment;", version_id="v2")
    result = inspect(assets, scripts=["v2"], target_node="shipment", construct_types=["field_projection"])
    assert len(output_rows(result)) == 1


def test_full_identifier_does_not_match_suffix_and_short_field_is_exact(asset_root):
    assets = load_knowledge_assets(asset_root)
    register(assets, "SELECT cust_id FROM other.shipment;")
    by_field = inspect(assets, scripts=["script_business"], source_field="id", allow_partial_matches=False)
    assert not output_rows(by_field)
    by_table = inspect(assets, scripts=["script_business"], target_node="shipment")
    assert not output_rows(by_table)


def test_multi_version_document_pages_are_deduplicated_and_recoverable(asset_root):
    assets = load_knowledge_assets(asset_root)
    for number in range(7):
        register(assets, f"SELECT id FROM app.events WHERE id={number}", version_id=f"v{number}")
    result = inspect(assets, scripts=["script_business", "v2"], max_output_chars=48000)
    assert list(result["documents"]) == [f"v{i}" for i in range(5)]
    assert result["page"]["total"] == 7
    next_result = follow(assets, result["page"]["next_query"])
    assert list(next_result["documents"]) == ["v5", "v6"]
    assert not next_result["page"]["has_more"]


def test_logical_match_paging_keeps_anchor_and_has_no_gaps(asset_root):
    assets = load_knowledge_assets(asset_root)
    register(assets, "\n".join(f"INSERT INTO ops.shipment(id) SELECT {i} AS id;" for i in range(20)))
    request = dict(scripts=["version_01"], target_node="shipment",
                   construct_types=["write_statement"], max_matches_per_script=3)
    found = []
    for _ in range(20):
        result = inspect(assets, **request)
        assert len(dumps(result).encode("utf-8")) <= 50000
        doc = result["documents"]["version_01"]
        found.extend(row["step_index"] for row in doc["logical_matches"])
        nxt = doc["matches_page"]["next_query"]
        if not nxt:
            break
        assert nxt["arguments"]["target_node"] == "shipment"
        request = nxt["arguments"]
    assert found == list(range(1, 21))
    assert not result["partial"]


def test_gb18030_original_crlf_and_preview_budget_have_readable_locations(asset_root):
    assets = load_knowledge_assets(asset_root)
    code = "--中文注释\r\nSELECT '" + "业务内容" * 1000 + "' AS note FROM ops.shipment;"
    path = register(assets, code, encoding="gb18030")
    result = inspect(assets, scripts=["version_01"], construct_types=["field_projection"])
    doc, row = result["documents"]["version_01"], output_rows(result)[0]
    assert doc["encoding"].casefold() == "gb18030"
    assert row["focus_lines"] == [2, 2] and row["preview_truncated"]
    assert row["read_query"]["arguments"]["path"] == str(path.resolve())
    assert len(dumps(result)) <= 12000
    assert len(dumps(result).encode("utf-8")) <= 50000
    assert result["metrics"]["output_bytes"] == len(dumps(result).encode("utf-8"))


def test_cache_never_bypasses_changed_registered_source(asset_root):
    assets = load_knowledge_assets(asset_root)
    path = register(assets, "SELECT id FROM app.original")
    inspect(assets, scripts=["version_01"])
    path.write_text("SELECT secret FROM app.changed", encoding="utf-8")
    with pytest.raises(QueryError) as exc:
        inspect(assets, scripts=["version_01"])
    assert exc.value.code == "source_changed"


def test_python_utf8_byte_columns_are_returned_as_original_character_ranges():
    code = '标签 = "中文"; df = spark.table("app.events")\nclean = df.filter("amount > 1000")\nclean.write.saveAsTable("app.result")\n'
    result = analyze_script(code, "python", "py")
    where = rows(result, "filter_where")[0]
    assert code[slice(*where["focus_char_range"])] == 'df.filter("amount > 1000")'
    write = rows(result, "write_statement")[0]
    assert write["write_target"] == "app.result"
    assert write["read_sources"] == ["app.events"]
    assert where["read_sources"] == ["app.events"]


def test_python_static_embedded_sql_maps_to_original_file_and_function_is_not_execution():
    code = '''def build():
    标记 = "中文"; spark.sql("SELECT CASE WHEN n=0 THEN 0 ELSE x/n END AS rate FROM app.events")
'''
    result = analyze_script(code, "python", "py_sql")
    case = rows(result, "case_when_rule")[0]
    assert code[slice(*case["focus_char_range"])] == "CASE WHEN n=0 THEN 0 ELSE x/n END"
    assert case["execution_scope"] == "function_definition"
    assert case["focus_lines"] == [2, 2]


def test_python_escaped_embedded_sql_uses_call_range_not_invented_sql_line():
    code = 'spark.sql("SELECT id\\nFROM app.events")'
    result = analyze_script(code, "python", "py_escaped")
    projection = rows(result, "field_projection")[0]
    assert projection["context_status"] == "embedded_mapping_unavailable"
    assert code[slice(*projection["focus_char_range"])] == code
    assert any(d["code"] == "embedded_mapping_unavailable" for d in result["diagnostics"])


def test_python_dynamic_sql_and_syntax_failure_remain_candidates():
    dynamic = analyze_script('spark.sql(f"SELECT * FROM {table}")', "python", "dynamic")
    assert rows(dynamic, "write_statement")[0]["parse_basis"] == "lexical_candidate"
    malformed = analyze_script("if broken\n  value =", "python", "syntax")
    assert malformed["parse_status"] == "unsupported"
    assert rows(malformed, "step_outline")[0]["parse_basis"] == "lexical_candidate"


def test_other_registered_script_ddl_is_located_but_not_silently_bound(asset_root):
    assets = load_knowledge_assets(asset_root)
    assets.nodes["shipment"].raw["object"]["fully_qualified_name"] = "app.o"
    ddl_path = register(assets, "-- DDL\nCREATE TABLE app.o(id INT,score FLOAT);",
                        script_id="ddl", version_id="ddl_v1")
    write_path = register(assets, "INSERT INTO app.o SELECT id,pred FROM app.m;",
                          script_id="write", version_id="write_v1")
    result = inspect(assets, scripts=["write_v1"], construct_types=["field_projection"], source_field="pred")
    projection = output_rows(result)[0]
    assert projection["target_field"] is None and projection["ordinal"] == 2
    candidate = projection["related_locations"][0]
    assert candidate["relation"] == "ddl_candidate"
    assert candidate["applicability"] == "unverified_other_version"
    assert candidate["version_id"] == "ddl_v1"
    assert candidate["read_query"]["arguments"]["path"] == str(ddl_path.resolve())
    assert candidate["line_range"] == [2, 2]
    assert projection["read_query"]["arguments"]["path"] == str(write_path.resolve())


def test_regex_selectors_use_structured_names_and_invalid_pattern_is_marked(asset_root):
    assets = load_knowledge_assets(asset_root)
    register(assets, 'SELECT "pred(" FROM app.model; SELECT ignored FROM app.other;')
    result = inspect(assets, scripts=["version_01"], construct_types=["field_projection"],
                     read_source="app\\.model", source_field="pred(", selector_mode="regex")
    assert len(output_rows(result)) == 1
    assert output_rows(result)[0]["source_fields"]
    assert any(d["code"] == "regex_literal_fallback" for d in result["diagnostics"])


def test_one_regex_timeout_does_not_hide_another_version(asset_root, monkeypatch):
    from plugins.db_kb import query_snapshot
    original = query_snapshot.query_settings
    monkeypatch.setattr(query_snapshot, "query_settings", lambda: {**original(), "regex_timeout_seconds": 0.3})
    assets = load_knowledge_assets(asset_root)
    register(assets, "SELECT id FROM app." + "a" * 300 + "b;", version_id="v1")
    register(assets, "SELECT id FROM app.normal;", version_id="v2")
    result = inspect(assets, scripts=["script_business"], read_source="(a+)+$|normal", selector_mode="regex",
                     construct_types=["field_projection"])
    assert result["documents"]["v1"]["parse_status"] == "error"
    assert result["documents"]["v2"]["logical_matches"]
    assert result["status"] == "partial"
    assert any(d["code"] == "document_timeout" for d in result["diagnostics"])


def test_python_conditional_reassignment_invalidates_static_source_binding():
    code = '''df = spark.table("app.first")
if mode:
    df = spark.table("app.second")
df.write.saveAsTable("app.result")
'''
    result = analyze_script(code, "python", "branch")
    write = rows(result, "write_statement")[0]
    assert write["read_sources"] == []
    assert write["parse_basis"] == "lexical_candidate"


def test_python_recovers_complete_prefix_before_invalid_tail():
    code = 'df = spark.table("app.events")\ndf.write.saveAsTable("app.out")\nif broken\n'
    result = analyze_script(code, "python", "recover")
    assert result["parse_status"] == "partial"
    assert rows(result, "write_statement")[0]["write_target"] == "app.out"
    assert rows(result, "step_outline")[-1]["parse_basis"] == "lexical_candidate"


def test_actual_delete_where_and_case_are_located_but_routine_stays_candidate():
    sql = "DELETE FROM app.events e WHERE CASE WHEN e.flag=1 THEN 1 ELSE 0 END=1;"
    result = analyze_script(sql, "sql", "delete")
    assert rows(result, "write_statement")[0]["op_type"] == "DELETE"
    assert rows(result, "filter_where")[0]["excerpt"].startswith("WHERE CASE")
    assert rows(result, "case_when_rule")[0]["excerpt"].startswith("CASE WHEN e.flag=1")
    routine = analyze_script("CREATE PROCEDURE p AS BEGIN; INSERT INTO app.o(id) SELECT id FROM app.i; END;", "sql", "routine")
    assert routine["parse_status"] == "partial"
    assert all(row["parse_basis"] == "lexical_candidate" for row in routine["logical_matches"])


def test_ambiguous_short_table_selector_reports_scoped_bindings(asset_root):
    assets = load_knowledge_assets(asset_root)
    register(assets, "SELECT a.id FROM one.events a JOIN two.events b ON a.id=b.id;")
    result = inspect(assets, scripts=["version_01"], read_source="events", allow_partial_matches=False)
    assert not output_rows(result)
    assert result["status"] == "partial"
    assert any(d["code"] == "ambiguous_selector" for d in result["diagnostics"])


def test_logical_date_template_anchor_keeps_concrete_names(asset_root):
    assets = load_knowledge_assets(asset_root)
    assets.nodes["shipment"].raw["object"].update(fully_qualified_name="ops.events_{YYYYMM}",
                                                 time_variants=[{"template": "ops.events_{YYYYMM}"}])
    register(assets, "SELECT id FROM ops.events_202611;")
    result = inspect(assets, scripts=["version_01"], target_node="shipment", construct_types=["field_projection"])
    assert output_rows(result)[0]["read_sources"] == ["ops.events_202611"]


def test_locator_identity_includes_content_not_only_equal_length_offsets():
    first = analyze_script("SELECT a FROM app.t", "sql", "same_version")
    second = analyze_script("SELECT b FROM app.t", "sql", "same_version")
    assert rows(first, "step_outline")[0]["match_id"] != rows(second, "step_outline")[0]["match_id"]


@pytest.mark.parametrize("budget", [2000, 12000, 48000])
def test_five_documents_with_many_matches_have_progress_or_explicit_size_recovery(asset_root, budget):
    assets = load_knowledge_assets(asset_root)
    for number in range(5):
        register(assets, "\n".join(f"SELECT id FROM app.events WHERE id={i};" for i in range(40)),
                 version_id=f"v{number}")
    try:
        result = inspect(assets, scripts=["script_business"], construct_types=["filter_where"],
                         max_output_chars=budget)
    except QueryError as exc:
        assert budget == 2000 and exc.code == "response_item_too_large"
        assert exc.recovery
        return
    assert len(dumps(result)) <= budget
    assert output_rows(result) or result["page"]["next_query"] or any(
        doc["matches_page"]["next_query"] for doc in result["documents"].values())
    assert result["metrics"]["output_bytes"] == len(dumps(result).encode("utf-8"))
    for doc in result["documents"].values():
        if doc["matches_page"]["next_query"]:
            next_result = follow(assets, doc["matches_page"]["next_query"])
            assert output_rows(next_result)


def test_long_expression_preview_includes_requested_field_and_exact_excerpt_range(asset_root):
    assets = load_knowledge_assets(asset_root)
    expression = " + ".join(["padding"] * 200 + ["wanted_value"])
    code = f"SELECT {expression} AS computed FROM app.events;"
    register(assets, code)
    result = inspect(assets, scripts=["version_01"], construct_types=["field_projection"], source_field="wanted_value")
    projection = output_rows(result)[0]
    assert "wanted_value" in projection["excerpt"]
    assert code[slice(*projection["excerpt_char_range"])] == projection["excerpt"]
    assert projection["preview_truncated"]


def test_nested_exists_local_rn_does_not_filter_outer_window():
    sql = """WITH ranked AS (
SELECT id,ROW_NUMBER() OVER(PARTITION BY id ORDER BY score DESC) AS rn FROM app.a)
SELECT r.id FROM ranked r WHERE EXISTS (SELECT 1 FROM app.other o WHERE rn=1)"""
    result = analyze_script(sql, "sql", "nested_alias")
    window = rows(result, "window_dedup")[0]
    assert window["dedup_status"] == "numbering_only"
    assert not any(loc["relation"] == "outer_filter" for loc in window["related_locations"])


@pytest.mark.parametrize("join,expected", [("JOIN", "filtered_window"), ("INNER JOIN", "filtered_window"),
                                          ("LEFT JOIN", "numbering_only")])
def test_join_filter_respects_preserved_side_semantics(join, expected):
    sql = f"""WITH ranked AS (
SELECT id,ROW_NUMBER() OVER(PARTITION BY id ORDER BY score DESC) AS rn FROM app.a)
SELECT r.id FROM ranked r {join} app.other o ON r.id=o.id AND r.rn=1"""
    window = rows(analyze_script(sql, "sql", "join_window"), "window_dedup")[0]
    assert window["dedup_status"] == expected
    assert bool([loc for loc in window["related_locations"] if loc["relation"] == "join_filter"]) == (
        expected == "filtered_window")


def test_conditional_create_does_not_replace_known_schema_order():
    sql = """CREATE TABLE app.o(cust_id INT,score FLOAT);
CREATE TABLE IF NOT EXISTS app.o(score FLOAT,cust_id INT);
INSERT INTO app.o SELECT cust_id,pred FROM app.model;"""
    result = analyze_script(sql, "sql", "conditional_create")
    pred = next(row for row in rows(result, "field_projection") if row["ordinal"] == 2)
    assert pred["target_field"] == "score"
    assert pred["related_locations"][0]["char_range"][0] == 0
    uncertain = analyze_script(
        "CREATE TABLE IF NOT EXISTS app.o(score FLOAT,cust_id INT); INSERT INTO app.o SELECT pred,id FROM app.model;",
        "sql", "conditional_unknown")
    assert all(row["target_field"] is None for row in rows(uncertain, "field_projection"))
    assert uncertain["parse_status"] == "partial"


def test_unused_cte_does_not_satisfy_write_or_outline_source_conditions(asset_root):
    assets = load_knowledge_assets(asset_root)
    register(assets, """WITH unused AS (SELECT secret FROM app.secret)
INSERT INTO app.out(id) SELECT id FROM app.a;""")
    for kind in ("write_statement", "step_outline"):
        result = inspect(assets, scripts=["version_01"], construct_types=[kind],
                         read_source="app.a", source_field="secret", allow_partial_matches=False)
        assert not output_rows(result)
    from plugins.db_kb.sql_structure import analyze_sql
    assert analyze_sql("""WITH unused AS (SELECT secret FROM app.secret)
INSERT INTO app.out(id) SELECT id FROM app.a;""")["writes"][0]["physical_reads"] == ["app.a"]


def test_used_correlated_subquery_still_contributes_physical_reads():
    from plugins.db_kb.sql_structure import analyze_sql
    sql = "INSERT INTO app.o(id) SELECT a.id FROM app.a a WHERE EXISTS (SELECT 1 FROM app.b b WHERE b.id=a.id)"
    assert analyze_sql(sql)["writes"][0]["physical_reads"] == ["app.a", "app.b"]


@pytest.mark.parametrize("body,expected", [
    ('def save(df):\n    df.write.saveAsTable("app.out")\n', []),
    ('def save():\n    df.write.saveAsTable("app.out")\n    df = spark.table("app.local")\n', []),
    ('def save():\n    df = spark.table("app.local")\n    df.write.saveAsTable("app.out")\n', ["app.local"]),
])
def test_python_function_parameters_and_locals_shadow_global_dataframe(body, expected):
    code = 'df = spark.table("app.global_source")\n' + body
    result = analyze_script(code, "python", "py_scope")
    write = rows(result, "write_statement")[0]
    assert write["read_sources"] == expected
    assert write["parse_basis"] == ("parsed" if expected else "lexical_candidate")
    assert write["execution_scope"] == "function_definition"


def test_comments_and_semicolons_inside_literals_do_not_create_executable_steps():
    comments = analyze_script("-- DELETE FROM app.o;\n/* DROP TABLE app.o; */", "sql", "comments")
    assert comments["parse_status"] == "complete" and comments["step_count"] == 0
    sql = "SELECT '你好; DELETE FROM app.o;' AS note FROM app.events; --DROP TABLE app.events;"
    result = analyze_script(sql, "sql", "literal")
    assert result["step_count"] == 1
    assert rows(result, "field_projection")[0]["excerpt"] == "'你好; DELETE FROM app.o;' AS note"


def test_qualify_does_not_confuse_a_qualified_physical_column_with_window_alias():
    sql = "SELECT ROW_NUMBER() OVER(PARTITION BY a.id ORDER BY a.score DESC) AS rn FROM app.a a QUALIFY a.rn=1"
    window = rows(analyze_script(sql, "sql", "qualify_physical"), "window_dedup")[0]
    assert window["dedup_status"] == "numbering_only"
    alias = sql.replace("QUALIFY a.rn=1", "QUALIFY rn=1")
    assert rows(analyze_script(alias, "sql", "qualify_alias"), "window_dedup")[0]["dedup_status"] == "filtered_window"


def test_inline_qualify_window_has_its_expression_and_consuming_clause():
    sql = "SELECT id FROM app.events QUALIFY ROW_NUMBER() OVER(PARTITION BY id ORDER BY score DESC)=1"
    window = rows(analyze_script(sql, "sql", "qualify_inline"), "window_dedup")[0]
    assert window["dedup_status"] == "filtered_window" and window["qualify_inline"]
    assert window["excerpt"] == "ROW_NUMBER() OVER(PARTITION BY id ORDER BY score DESC)"
    assert sql[slice(*window["related_locations"][0]["char_range"])].startswith("QUALIFY ROW_NUMBER()")
