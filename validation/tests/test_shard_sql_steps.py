from plugins.db_kb.processing import prepare_asset_processing, replan_asset_processing
from plugins.db_kb.processing_evidence import validate_evidence_ref
from plugins.db_kb.processing_steps import equivalent_primary_steps, index_edge_paths
from plugins.db_kb.shard_materials import browse
from plugins.db_kb.clustering_lab.contracts import read_json
from plugins.db_kb.shard_task_pack import FrozenTasks, make_pack, serve_units


def test_procedure_steps_are_registered_citable_and_keep_month_instances(tmp_path):
    source = tmp_path / 'source'
    source.mkdir()
    sql = ('CREATE TABLE ops.score (i INT);\n'
           'CREATE FUNCTION fill() RETURNS void AS $$ BEGIN\n'
           'INSERT INTO ops.tmp_202604 SELECT * FROM ops.raw;\n'
           'INSERT INTO ops.score WITH local_view AS (SELECT * FROM ops.tmp_202604) '
           'SELECT * FROM local_view; END; $$ LANGUAGE plpgsql;\n')
    (source / 'routine.sql').write_text(sql, encoding='utf-8')
    bundle, pack = tmp_path / 'bundle', tmp_path / 'pack'
    prepare_asset_processing(source, bundle, document_bindings={})
    frozen = FrozenTasks(bundle)
    task = next(t for t in frozen.plan['tasks'] if 'ops.score' in t['owned_tables'])
    sid = task['shard_id']
    writes = {u['sql_step']['physical_target']: u for u in frozen.units.values() if 'sql_step' in u}
    assert set(writes) == {'ops.score', 'ops.tmp_202604'}
    unit = writes['ops.score']
    step = unit['sql_step']
    assert step['physical_reads'] == ['ops.tmp_202604']
    assert step['reads'] == ['ops.tmp_{YYYYMM}']
    ref = {k: unit[k] for k in ('source_version_id', 'unit_id', 'locator')}
    assert validate_evidence_ref(frozen.catalog, ref) == ref
    assert unit['unit_id'] in task['primary_evidence_unit_ids']
    for chains in task['edge_paths'].values():
        assert any(all(set(task['lineage_hops'][h]['evidence_unit_ids']) & set(task['primary_evidence_unit_ids'])
                       for h in chain) for chain in chains)
    assert unit['parent_unit_id'] not in task['primary_evidence_unit_ids']
    make_pack(bundle, pack)
    item, = serve_units(pack, sid, [unit['unit_id']])
    assert item['text'] == sql[slice(*step['source_offsets'])]
    assert item['text'].startswith('INSERT INTO ops.score') and 'ops.raw' not in item['text']
    m = read_json(pack / 'tasks' / sid / 'materials.json')
    assert browse(m, tier='primary')['originals']
    assert m['summary']['primary_chars'] < m['summary']['candidate_chars']
    # Identical line ranges and canonical month families do not authorize different physical hops.
    hop = {'source_version_id': unit['source_version_id'], 'offsets': step['source_offsets'],
           'from_table': 'ops.tmp_202604', 'to_table': 'ops.score'}
    hops, _ = index_edge_paths({'hops': {'april': hop, 'july': {**hop, 'from_table': 'ops.tmp_202607'}}}, frozen.units)
    assert hops['april']['evidence_unit_ids'] == [unit['unit_id']]
    assert hops['july']['evidence_unit_ids'] == []
    replanned = tmp_path / 'replanned'
    replan_asset_processing(bundle, replanned)
    assert set(FrozenTasks(replanned).units) == set(frozen.units)


def test_controlled_wordlist_is_required_only_by_its_registered_consumer(tmp_path):
    source, bundle = tmp_path / 'source', tmp_path / 'bundle'
    (source / 'history').mkdir(parents=True)
    (source / 'words.csv').write_text('term\nactive\n', encoding='utf-8')
    (source / 'history/words.csv').write_text('term\nold\n', encoding='utf-8')
    (source / 'extract.py').write_text("words = open('words.csv').read()\n", encoding='utf-8')
    (source / 'job.sql').write_text('CREATE TABLE ops.job (id INT);', encoding='utf-8')
    policy = {'metadata_only': {}, 'required_consumers': {'words.csv': ['extract.py'], 'history/words.csv': []}}
    prepare_asset_processing(source, bundle, document_bindings={}, material_policy=policy)
    f = FrozenTasks(bundle)
    uid = {u['rel_path']: u['unit_id'] for u in f.units.values()}
    target = f.units[uid['extract.py']]['text_id']
    consumer = f.plan['ownership']['texts'][target]
    for task in f.plan['tasks']:
        primary = task['primary_evidence_unit_ids']
        assert (uid['words.csv'] in primary) == (task['shard_id'] == consumer)
        assert uid['history/words.csv'] not in primary
    owner = f.plan['ownership']['texts'][f.units[uid['history/words.csv']]['text_id']]
    assert uid['history/words.csv'] in f.tasks[owner]['candidate_evidence_unit_ids']


def test_duplicate_reading_needs_same_family_position_month_physical_action_and_owner_work():
    step = {'physical_target': 'ops.out', 'physical_reads': ['ops.april'], 'op_type': 'INSERT_INTO',
            'locator': {'statement_index': 7, 'write_index': 1}}
    def version(uid, *, family='job', month='202604', op=None):
        return {'source_version_id': uid, 'rel_path': uid, 'rel_paths': [f'{month}/{uid}'],
                'text_sha256': 'same', 'text_ids': [family], 'sql_steps': [op or step]}
    rows = {uid: version(uid) for uid in ('a', 'b', 'other-duty')}
    rows['other-family'] = version('other-family', family='other')
    rows['july'] = version('july', month='202607')
    rows['other-op'] = version('other-op', op={**step, 'physical_reads': ['ops.july']})
    rows['other-position'] = version('other-position', op={**step, 'locator': {'statement_index': 9, 'write_index': 1}})
    reasons = {uid: ['writes_owned_table'] for uid in rows}
    reasons['other-duty'] = ['reads_core_table']
    assert equivalent_primary_steps(reasons, rows) == {'b': 'a'}
    assert set(reasons) == rows.keys() - {'b'}
