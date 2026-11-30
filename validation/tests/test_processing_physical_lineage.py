from collections import defaultdict

import pytest

from plugins.db_kb.physical_lineage import record_writes, trace_paths
from plugins.db_kb.probes import build_table_first_corpus_plan


def test_monthly_instances_and_source_order_survive_path_compression():
    hops, overwrites = {}, defaultdict(set)
    for name, sql in {
        'april.sql': 'INSERT INTO dw.tmp_202604 SELECT * FROM dw.source_april;',
        'july.sql': 'INSERT INTO dw.tmp_202607 SELECT * FROM dw.source_july;',
        'quarter.sql': ('INSERT INTO dw.quarter SELECT * FROM dw.tmp_202604;\n'
                        'INSERT INTO dw.tmp_202604 SELECT * FROM dw.written_later;'),
    }.items():
        record_writes(hops, overwrites, name, sql.encode(), sql)
    names = {'dw.source_april', 'dw.source_july', 'dw.written_later', 'dw.quarter'}
    old = [{'from_table': 'dw.source_july', 'to_table': 'dw.quarter'}]
    _, edges, witnesses = trace_paths(hops, ['dw.quarter'], {'dw.tmp_{YYYYMM}'}, names, old, overwrites)
    assert [(e['from_table'], e['to_table']) for e in edges] == [('dw.source_april', 'dw.quarter')]
    assert witnesses['unresolved'] == old
    chain = [witnesses['hops'][hid] for hid in witnesses['paths'][0]['hop_ids']]
    assert [h['rel_path'] for h in chain] == ['april.sql', 'quarter.sql']
    assert chain[0]['to_table'] == chain[1]['from_table'] == 'dw.tmp_202604'


@pytest.mark.parametrize(('middle', 'expected'), [
    ('INSERT OVERWRITE TABLE dw.tmp_202604 SELECT id FROM dw.new', {'dw.new'}),
    ('INSERT OVERWRITE TABLE dw.tmp_202604 SELECT 0', set()),
    ('INSERT OVERWRITE TABLE dw.tmp_202604 PARTITION (dt=1) SELECT id FROM dw.new', {'dw.old', 'dw.new'}),
    ('IF available THEN INSERT OVERWRITE TABLE dw.tmp_202604 SELECT id FROM dw.new; END IF', {'dw.old', 'dw.new'}),
    ('INSERT OVERWRITE TABLE dw.tmp_202604 SELECT id FROM dw.tmp_202604', {'dw.old'}),
])
def test_only_unconditional_whole_table_replacements_end_prior_lineage(tmp_path, middle, expected):
    (tmp_path / 'run.sql').write_text(
        f'INSERT INTO dw.tmp_202604 SELECT id FROM dw.old;\n{middle};\n'
        'INSERT INTO dw.result SELECT id FROM dw.tmp_202604;', encoding='utf-8')
    plan = build_table_first_corpus_plan(tmp_path)
    assert {e['from_table'] for e in plan['compressed_lineage_edges'] if e['to_table'] == 'dw.result'} == expected


def test_sql_looking_data_does_not_register_physical_assets(tmp_path):
    (tmp_path / 'notes.sql').write_text(
        "SELECT 'INSERT INTO wrong.quoted SELECT id FROM wrong.ghost';\n"
        "SELECT $sample$CREATE TABLE wrong.dollar AS SELECT * FROM wrong.reader$sample$;\n"
        "/* CREATE TABLE wrong.comment */ CREATE TABLE dw.actual (id INT);", encoding='utf-8')
    plan = build_table_first_corpus_plan(tmp_path)
    assert set(plan['tables']) == {'dw.actual'}


def test_prior_cross_file_input_does_not_bypass_local_replacement(tmp_path):
    (tmp_path / 'old.sql').write_text('INSERT INTO dw.tmp_x SELECT id FROM dw.old;', encoding='utf-8')
    (tmp_path / 'current.sql').write_text(
        'INSERT OVERWRITE dw.tmp_x SELECT id FROM dw.new;\n'
        'INSERT INTO dw.result SELECT id FROM dw.tmp_x;', encoding='utf-8')
    plan = build_table_first_corpus_plan(tmp_path)
    assert {e['from_table'] for e in plan['compressed_lineage_edges'] if e['to_table'] == 'dw.result'} == {'dw.new'}
