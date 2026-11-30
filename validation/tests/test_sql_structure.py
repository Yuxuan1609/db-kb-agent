from plugins.db_kb.sql_structure import analyze_sql, compare_sql
from plugins.db_kb.sql_materials import plan_sql_read, plan_sql_versions
import hashlib
import pytest


def fields(result, origin):
    return {(f["table"], f["column"]) for f in result["field_candidates"] if f["origin"] == origin}


def mappings(result):
    return {(f["source_table"], f["source_column"], f["target_table"], f["target_column"])
            for f in result["field_mappings"]}


def test_insert_explicit_target_and_unbound_alias_are_different():
    bound = analyze_sql("INSERT INTO ops.dst(customer_id) SELECT s.cust_id FROM ops.src s")
    assert bound["status"] == "complete"
    assert mappings(bound) == {("ops.src", "cust_id", "ops.dst", "customer_id")}
    assert fields(bound, "sql_projected") == {("ops.dst", "customer_id")}
    unknown = analyze_sql("INSERT INTO ops.dst SELECT s.cust_id AS k FROM ops.src s")
    assert fields(unknown, "sql_projected") == set()
    assert mappings(unknown) == set()
    assert fields(unknown, "sql_observed") == {("ops.src", "cust_id")}
    assert unknown["status"] == "partial"


def test_verified_schema_order_and_ctas_output_names():
    sql = "INSERT INTO ops.dst SELECT s.cust_id AS k FROM ops.src s"
    known = analyze_sql(sql, target_columns={"ops.dst": ["customer_id"]})
    assert mappings(known) == {("ops.src", "cust_id", "ops.dst", "customer_id")}
    created = analyze_sql("CREATE TABLE ops.dst AS SELECT s.cust_id AS k FROM ops.src s")
    assert fields(created, "sql_projected") == {("ops.dst", "k")}
    mismatch = analyze_sql(sql, target_columns={"ops.dst": ["a", "b"]})
    assert not mismatch["field_mappings"]


def test_cte_and_derived_outputs_resolve_to_physical_columns():
    sql = "WITH c AS (SELECT s.id AS k FROM ops.src s) INSERT INTO ops.dst(id) SELECT q.k FROM (SELECT c.k FROM c) q"
    result = analyze_sql(sql)
    assert result["status"] == "complete"
    assert mappings(result) == {("ops.src", "id", "ops.dst", "id")}
    assert fields(result, "sql_observed") == {("ops.src", "id")}
    assert result["writes"][0]["physical_reads"] == ["ops.src"]


def test_nested_alias_shadowing_and_correlated_predicate():
    sql = "INSERT INTO ops.dst(id) SELECT s.id FROM ops.outer_src s WHERE EXISTS (SELECT 1 FROM ops.inner_src s WHERE s.flag=1)"
    result = analyze_sql(sql)
    assert mappings(result) == {("ops.outer_src", "id", "ops.dst", "id")}
    assert ("ops.inner_src", "flag") in fields(result, "sql_observed")
    assert ("ops.outer_src", "flag") not in fields(result, "sql_observed")
    correlated = analyze_sql("SELECT a.id FROM ops.a a WHERE EXISTS (SELECT b.id FROM ops.b b WHERE b.parent=a.id)")
    assert correlated["status"] == "complete"
    assert fields(correlated, "sql_observed") == {("ops.a", "id"), ("ops.b", "id"), ("ops.b", "parent")}
    unqualified = analyze_sql("SELECT a.id, b.value FROM ops.a a JOIN (SELECT id,value FROM ops.b) b ON a.id=b.id")
    assert unqualified["status"] == "complete"
    assert fields(unqualified, "sql_observed") == {("ops.a", "id"), ("ops.b", "id"), ("ops.b", "value")}


def test_join_filter_only_does_not_generate_projection_mapping():
    sql = "INSERT INTO ops.dst(id) SELECT s.id FROM ops.src s LEFT JOIN ops.lookup l ON s.id=l.id WHERE l.active=1"
    result = analyze_sql(sql)
    assert mappings(result) == {("ops.src", "id", "ops.dst", "id")}
    assert fields(result, "sql_observed") >= {("ops.lookup", "id"), ("ops.lookup", "active")}
    assert result["query_blocks"][-1]["joins"][0]["kind"] == ["left", "join"]


def test_union_branches_keep_their_own_expression_ranges():
    sql = "INSERT INTO ops.dst(id) SELECT s.id FROM ops.src s UNION ALL SELECT t.other_id+1 FROM ops.other t"
    result = analyze_sql(sql)
    assert mappings(result) == {("ops.src", "id", "ops.dst", "id"), ("ops.other", "other_id", "ops.dst", "id")}
    expressions = {r["source_table"]: sql[slice(*r["char_range"])] for r in result["field_mappings"]}
    assert expressions == {"ops.src": "s.id", "ops.other": "t.other_id+1"}


def test_original_unicode_crlf_comments_and_semicolon_in_literal():
    sql = "-- 中文 SELECT fake.bad FROM fake.table;\r\n/* CREATE TABLE fake.x(a int); */\r\nINSERT INTO ops.dst(id,note) SELECT s.id, '你好;--x' FROM ops.src s;"
    result = analyze_sql(sql)
    assert result["status"] == "complete"
    assert len(result["writes"]) == 1
    assert fields(result, "sql_observed") == {("ops.src", "id")}
    mapping = result["field_mappings"][0]
    assert sql[slice(*mapping["source_range"])] == "s.id"
    assert sql[slice(*mapping["char_range"])] == "s.id"


def test_values_ddl_and_ordered_rule_indexes():
    sql = "CREATE TABLE ops.calendar(day varchar(10),flag int); INSERT INTO ops.calendar(day,flag) VALUES ('2026-01-01',1),('2026-01-02',0);"
    result = analyze_sql(sql)
    assert fields(result, "ddl_declared") == {("ops.calendar", "day"), ("ops.calendar", "flag")}
    values = result["literal_groups"][0]
    assert values["row_count"] == 2
    assert [sql[slice(*r)] for r in values["item_ranges"]] == ["('2026-01-01',1)", "('2026-01-02',0)"]
    rules = analyze_sql("SELECT CASE WHEN s.x IN ('a','b') THEN 1 WHEN s.x RLIKE '亮点|关键词' THEN 2 ELSE 0 END AS score FROM ops.src s")
    groups = {r["kind"]: r for r in rules["literal_groups"]}
    assert groups["membership_list"]["item_count"] == 2
    assert groups["ordered_case_rules"]["item_count"] == 3
    assert groups["regex_rule"]["item_count"] == 1
    functions = analyze_sql("SELECT regexp_replace(s.value,'a|b|c','') FROM ops.src s WHERE s.id IN (s.other, COALESCE(s.fallback,1))")
    assert [g["kind"] for g in functions["literal_groups"]] == ["regex_rule"]


def test_group_window_and_scalar_conditions_are_locatable():
    sql = "CREATE TABLE ops.dst AS SELECT s.id, SUM(s.amt) AS total, ROW_NUMBER() OVER (PARTITION BY s.id ORDER BY s.dt DESC) AS rank FROM ops.src s WHERE s.status=1 GROUP BY s.id,s.dt"
    result = analyze_sql(sql)
    assert result["status"] == "complete"
    assert fields(result, "sql_observed") == {("ops.src", "id"), ("ops.src", "amt"), ("ops.src", "dt"), ("ops.src", "status")}
    block = result["query_blocks"][0]
    assert {r["kind"] for r in block["clauses"]} == {"where", "group"}
    assert "PARTITION BY s.id" in sql[slice(*block["windows"][0]["char_range"])]


def test_ambiguous_unqualified_column_and_partition_stay_pending():
    ambiguous = analyze_sql("INSERT INTO ops.dst(id) SELECT id FROM ops.a a JOIN ops.b b ON a.id=b.id")
    assert not ambiguous["field_mappings"]
    assert any(d["code"] == "unresolved_column" for d in ambiguous["diagnostics"])
    partition = analyze_sql("INSERT OVERWRITE TABLE ops.dst PARTITION(dt='2026') SELECT s.id FROM ops.src s", target_columns={"ops.dst": ["id"]})
    assert not partition["field_mappings"]
    assert partition["status"] == "partial"


def test_lifecycle_and_opaque_statements():
    result = analyze_sql("DROP TABLE ops.t; TRUNCATE TABLE ops.t; ALTER TABLE ops.t RENAME TO ops.u;")
    assert [x["op_type"] for x in result["lifecycle"]] == ["DROP", "TRUNCATE", "RENAME"]
    assert not result["field_candidates"]
    assert not analyze_sql("ALTER TABLE ops.t RENAME COLUMN old TO new")["lifecycle"]
    assert not analyze_sql("DROP FUNCTION ops.fn")["lifecycle"]
    dynamic = analyze_sql("EXECUTE 'INSERT INTO ops.dst SELECT * FROM ops.src'")
    assert dynamic["status"] == "unsupported"
    assert not dynamic["writes"]
    for sql in ["INSERT INTO ops.dst_${month}(id) SELECT s.id FROM ops.src s",
                "SELECT s.id FROM ops.src s /* unfinished",
                "SELECT s.id FROM ops.src s WHERE s.x='unfinished"]:
        result = analyze_sql(sql)
        assert result["status"] == "unsupported"
        assert not result["field_candidates"]


def test_structure_diff_is_version_bound_and_does_not_assert_equivalence():
    left = "SELECT s.id FROM stg_db.src s WHERE s.month='202606'"
    right = "SELECT s.id FROM mart_db.src s WHERE s.month='202607'"
    result = compare_sql(left, right)
    assert result["comparable_structure"]
    assert result["semantic_equivalence"] == "unverified"
    assert [(left[slice(*r["left_range"])], right[slice(*r["right_range"])]) for r in result["differences"]] == [('stg_db', 'mart_db'), ("'202606'", "'202607'")]
    assert not compare_sql(left, right + " AND s.flag=1")["comparable_structure"]


def test_routine_lifecycle_is_located_but_branch_execution_is_unresolved():
    sql = "CREATE OR REPLACE PROCEDURE ops.p() AS $body$ BEGIN IF flag=1 THEN DROP TABLE IF EXISTS ops.tmp; ELSE TRUNCATE TABLE ops.tmp; END IF; ALTER TABLE ops.tmp RENAME TO ops.finished; EXECUTE 'DROP TABLE fake.t'; END; $body$ LANGUAGE plpgsql"
    result = analyze_sql(sql)
    assert result["status"] == "partial"
    assert not result["field_candidates"] and not result["writes"]
    assert [(e["op_type"], e["physical_target"]) for e in result["lifecycle"]] == [
        ("DROP", "ops.tmp"), ("TRUNCATE", "ops.tmp"), ("RENAME", "ops.tmp")]
    assert all(e["conditional"] and e["partial"] for e in result["lifecycle"])
    assert sql[slice(*result["lifecycle"][0]["char_range"])] == "DROP TABLE IF EXISTS ops.tmp"
    assert result["lifecycle"][-1]["new_name"] == "ops.finished"
    unknown = analyze_sql("IF flag=1 THEN DROP TABLE ops.tmp")
    assert unknown["lifecycle"][0]["conditional"]
    assert not analyze_sql("SELECT 'CREATE PROCEDURE fake'; SELECT $$DROP TABLE fake.t$$")["lifecycle"]


def test_values_overview_lookup_and_full_semantics_have_distinct_ranges():
    sql = "INSERT INTO ops.calendar(day,flag) VALUES " + ",".join(f"('2026-01-{d:02d}',{d % 2})" for d in range(1, 20))
    parsed = analyze_sql(sql)
    overview = plan_sql_read(sql, parsed, purpose="structure", sample_items=2)
    full = plan_sql_read(sql, parsed)
    assert overview["planned_chars"] < full["planned_chars"]
    assert overview["supports"] == "structure_only"
    assert overview["literal_groups"][0]["omitted_item_count"] == 17
    assert len(overview["required_ranges"]) <= 2
    lookup = plan_sql_read(sql, parsed, purpose="literal_lookup", literal_value="2026-01-17")
    pieces = [sql[slice(*span)] for span in lookup["required_ranges"]]
    assert "('2026-01-17',1)" in pieces
    assert not any("2026-01-18" in piece for piece in pieces)
    assert lookup["supports"] == "matched_items_only"
    with pytest.raises(ValueError, match="different source"):
        plan_sql_read(sql + " ", parsed)


def test_read_ranges_do_not_drop_transformation_rule_lists():
    sql = "INSERT INTO ops.dst(id) SELECT s.id FROM ops.src s WHERE s.code IN ('a','b','c','d','e')"
    full = plan_sql_read(sql)
    assert full["required_ranges"] == [[0, len(sql)]]
    short = plan_sql_read(sql, purpose="structure", sample_items=1)
    assert short["supports"] == "structure_only"
    assert short["planned_chars"] < len(sql)


def test_invalid_explicit_target_list_does_not_fall_back_to_schema_order():
    result = analyze_sql("INSERT INTO ops.dst(id+1) SELECT s.id FROM ops.src s", target_columns={"ops.dst": ["id"]})
    assert not result["field_mappings"]
    assert fields(result, "sql_projected") == set()
    assert any(d["code"] == "invalid_column_list" for d in result["diagnostics"])
    mixed = analyze_sql("INSERT INTO ops.dst(id) SELECT s.id FROM ops.src s GROUP BY s.id DROP TABLE IF EXISTS ops.tmp")
    assert fields(mixed, "sql_observed") == {("ops.src", "id")}
    assert mixed["lifecycle"][-1]["physical_target"] == "ops.tmp"
    assert mixed["status"] == "partial"


def test_ctas_table_properties_are_not_a_cte_query():
    result = analyze_sql("CREATE TABLE ops.dst WITH(format='parquet',parquet_compression='ZSTD') AS SELECT s.id FROM ops.src s")
    assert result["status"] == "complete"
    assert result["writes"][0]["write_role"] == "transformation"
    assert mappings(result) == {("ops.src", "id", "ops.dst", "id")}


def test_version_reading_retains_bindings_differences_and_never_shares_receipts():
    first = "INSERT INTO stg_db.result(id,total) SELECT s.id, SUM(s.amt) FROM stg_db.src s WHERE s.dt='2026-06-30' AND s.flag=1 GROUP BY s.id"
    second = first.replace("stg_db", "mart_db").replace("2026-06-30", "2026-07-31")
    units = []
    for index, text in enumerate([first, second]):
        units.append({"unit_id": str(index), "source_version_id": "source" + str(index), "text_ids": ["family"],
                      "rel_path": str(index), "text": text, "text_sha256": hashlib.sha256(text.encode()).hexdigest(),
                      "sql_structure": analyze_sql(text)})
    reading = {u["unit_id"]: plan_sql_read(u["text"], u["sql_structure"]) for u in units}
    compared = plan_sql_versions(units, reading)
    assert compared["0"]["required_ranges"] == [[0, len(first)]]
    assert compared["0"]["version_baseline"] and "version_diff" not in compared["0"]
    assert compared["1"]["planned_chars"] < reading["1"]["planned_chars"]
    assert compared["1"]["version_diff"]["semantic_equivalence"] == "unverified"
    shown = "\n".join(second[slice(*s)] for s in compared["1"]["required_ranges"])
    assert "INSERT INTO mart_db.result" in shown and "mart_db.src" in shown and "s.dt='2026-07-31'" in shown
    units[1]["text"] = second.replace("flag=1", "flag=2")
    units[1]["sql_structure"] = analyze_sql(units[1]["text"])
    units[1]["text_sha256"] = hashlib.sha256(units[1]["text"].encode()).hexdigest()
    changed = {u["unit_id"]: plan_sql_read(u["text"], u["sql_structure"]) for u in units}
    variation = plan_sql_versions(units, changed)["1"]
    shown = "\n".join(units[1]["text"][slice(*s)] for s in variation["required_ranges"])
    assert "s.flag=2" in shown and "s.dt='2026-07-31'" in shown
    assert variation["version_diff"]["semantic_equivalence"] == "unverified"


def test_version_comparison_reads_changed_field_qualifier_as_expression():
    texts = ["INSERT INTO ops.dst(id) SELECT a.id FROM ops.src a JOIN ops.extra b ON a.id=b.id",
             "INSERT INTO ops.dst(id) SELECT b.id FROM ops.src a JOIN ops.extra b ON a.id=b.id"]
    units = [{"unit_id": str(i), "source_version_id": str(i), "text_ids": ["family"], "text": text,
              "text_sha256": hashlib.sha256(text.encode()).hexdigest(), "sql_structure": analyze_sql(text)}
             for i, text in enumerate(texts)]
    reads = {u["unit_id"]: plan_sql_read(u["text"], u["sql_structure"]) for u in units}
    result = plan_sql_versions(units, reads, group_mode="write_target")["1"]
    assert any("b.id" in texts[1][slice(*span)] for span in result["required_ranges"])
    assert all("role" not in d for d in result.get("version_diff", {}).get("differences", []))


def test_version_diff_added_predicate_and_removed_clause_keep_complete_context():
    base = "INSERT INTO ops.dst(id,total) SELECT s.id, s.amt*0.6 AS total FROM ops.src s WHERE s.active=1 GROUP BY s.id,s.amt"
    added = base.replace("s.active=1", "s.active=1 AND s.region='east'")
    removed = base.replace(" WHERE s.active=1", "")
    def plans(other):
        texts = [base, other]
        units = [{"unit_id": str(i), "source_version_id": str(i), "text_ids": ["family"], "text": text,
                  "text_sha256": hashlib.sha256(text.encode()).hexdigest(), "sql_structure": analyze_sql(text)}
                 for i, text in enumerate(texts)]
        reads = {u["unit_id"]: plan_sql_read(u["text"], u["sql_structure"]) for u in units}
        return plan_sql_versions(units, reads)["1"]
    result = plans(added)
    assert "version_diff" in result
    assert "WHERE s.active=1 AND s.region='east'" in "\n".join(added[slice(*s)] for s in result["required_ranges"])
    assert any(d["operation"] == "insert" for d in result["version_diff"]["differences"])
    removal = plans(removed)
    assert removal["required_ranges"] == [[0, len(removed)]]


def test_delete_preserves_table_dependencies_without_inventing_parameter_fields():
    from plugins.db_kb.processing_facts import _capabilities
    text = 'delete from EDW_OPS.DAILY_ORDER_RANK_SORT where statistics_dt = v_date;'
    facts = _capabilities(analyze_sql(text))
    assert facts['table_dependency_status'] == 'complete'
    assert facts['field_binding_status'] == 'partial'
    assert facts['writes'][0]['op_type'] == 'DELETE'
    assert facts['writes'][0]['physical_reads'] == []
    assert not facts['writes'][0]['full_overwrite']
    assert not any(f['column'] == 'v_date' for f in facts['field_candidates'])
    whole = _capabilities(analyze_sql('DELETE FROM db.tmp;'))
    assert whole['table_dependency_status'] == 'complete' and whole['writes'][0]['full_overwrite']


def test_delete_subquery_sources_are_exact_and_unsupported_forms_remain_partial():
    from plugins.db_kb.processing_facts import _capabilities
    facts = _capabilities(analyze_sql('DELETE FROM db.target t WHERE t.id IN (SELECT s.id FROM db.src s);'))
    assert facts['table_dependency_status'] == 'complete'
    assert facts['writes'][0]['physical_reads'] == ['db.src']
    assert _capabilities(analyze_sql('DELETE FROM db.target USING db.src WHERE target.id=src.id;'))['table_dependency_status'] == 'partial'
    assert _capabilities(analyze_sql('DELETE FROM db.target WHERE id IN (SELECT id FROM table_func());'))['table_dependency_status'] == 'partial'


def test_transport_and_unknown_code_remain_locatable_candidates_in_ledger():
    from plugins.db_kb.processing_facts import _supplemental_actions

    text = "-- LOAD DATA is a comment\nLOAD DATA LOCAL INFILE '输入;data.csv' INTO TABLE ops.target;\nCOPY ops.export TO 'out.csv';\nCOPY ops.target(id) FROM 'in.csv';\nSET date_value='2026-01-01';\nVACUUM ops.target;"
    unit = {'unit_id': 'unit', 'source_version_id': 'version', 'text': text,
            'rel_paths': ['work/transport.sql'], 'locator': {'lines': [1, 6]}}
    facts = analyze_sql(text)
    rows = _supplemental_actions(unit, facts)
    transports = [row for row in rows if row['action'] == 'data_transport']
    assert [row['direction'] for row in transports] == ['import', 'export', 'import']
    assert transports[0]['physical_target'] == transports[2]['physical_target'] == 'ops.target'
    assert transports[1]['physical_source'] == 'ops.export' and transports[1]['physical_target'] is None
    assert all(row['execution_status'] == 'unconfirmed' and row['requires_review'] for row in transports)
    assert {row['action'] for row in rows} >= {'runtime_parameter', 'unsupported'}
    assert not facts['writes'] and not facts['field_mappings']
    for row in rows:
        assert row['rel_paths'] == ['work/transport.sql'] and row['locator']['lines'] == [1, 6]
        assert text[slice(*row['char_range'])].strip() and row['evidence'][0]['unit_id'] == 'unit'
