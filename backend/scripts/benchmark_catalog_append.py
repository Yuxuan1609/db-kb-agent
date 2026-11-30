"""Measure append via registered tools against an isolated copy of a delivery Catalog."""
import argparse
import json
from pathlib import Path
import re
import shutil
import sys
from time import perf_counter

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from core.tools.registry import ToolRegistry
from plugins.catalog_builder import mount_tools
from plugins.db_kb.asset_loader import load_knowledge_assets
from plugins.db_kb.catalog_files import read_registered_script
from plugins.db_kb.clustering_lab.contracts import read_json, write_json, separate
from plugins.db_kb.processing_contracts import catalog_fingerprint
from plugins.db_kb.shard_assembly import submit_work
from plugins.db_kb.shard_reads import serve_ranges


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('catalog', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--config', type=Path, help='Use host auxiliary for one semantic response on the first SQL batch')
    args = parser.parse_args()
    src = args.catalog.resolve(strict=True)
    out = separate(args.output, src)
    out.mkdir(parents=True, exist_ok=False)
    target = out / 'catalog'
    before = catalog_fingerprint(src)
    shutil.copytree(src, target)
    assets = load_knowledge_assets(target)
    eligible = [(n.raw['object'].get('fully_qualified_name', ''), [f['name'] for f in n.raw.get('fields', [])
                 if re.fullmatch(r'[a-zA-Z_][a-zA-Z_0-9]*', f.get('name', ''))]) for n in assets.nodes.values()]
    table, columns = next((name, fields) for name, fields in eligible if len(fields) >= 2
                          and re.fullmatch(r'[a-zA-Z_]\w*\.[a-zA-Z_]\w*', name))
    report = {'baseline': assets.overview() | {'domains': len(assets.metadata.get('domains', {}))},
              'original_fingerprint': before, 'operations': [], 'model_calls': 0}
    reg = ToolRegistry('append-acceptance')
    mount_tools(reg, None)
    source = out / 'materials' / 'append_probe.sql'
    source.parent.mkdir()
    work = None

    def tool(name, **kw):
        began = perf_counter()
        reply = json.loads(reg.dispatch(name, kw))
        rc = read_json(reply['receipt_path'])
        if reply['status'] != 'success':
            raise RuntimeError(rc['message'])
        value = read_json(rc['result_path'])
        report['operations'].append({'batch': work.name, 'phase': kw.get('action', 'prepare'),
                                     'seconds': round(perf_counter()-began, 3),
                                     'receipt_bytes': len(json.dumps(reply).encode()),
                                     'status': value.get('result', value)['status']})
        write_json(out/'measurement.json', report)
        return value

    for round_name, field in [('first', columns[0]), ('repeat', columns[0]), ('revised', columns[1])]:
        started = perf_counter()
        work = out / round_name
        source.write_text(f'CREATE TABLE append_demo.result (probe_value VARCHAR(128));\n'
                          f'INSERT INTO append_demo.result(probe_value) SELECT s.{field} FROM {table} s;\n',
                          encoding='utf-8')
        prepared = tool('catalog_builder', mode='append', source_dir=str(source), workspace_dir=str(work),
                        catalog_root=str(target), load_guidance=False)
        if round_name == 'repeat':
            assert prepared['status'] == 'unchanged' and not (work/'dispatch').exists()
            report.setdefault('batch_seconds', {})[round_name] = round(perf_counter()-started, 3)
            continue
        pack = work / 'dispatch'
        sid, = prepared['prompt_files']
        task = pack / 'tasks' / sid
        ctx = read_json(task/'context.json')
        ev = ctx['evidence']
        served = serve_ranges(pack, sid, [{'unit_id': k, 'char_range': [0, v['char_count']]} for k, v in ev.items()])
        draft = read_json(task/'work/return.json')
        summary = 'Copies a registered source field to probe_value.'
        if args.config and round_name == 'first':
            from core.llm_factory import build_llm_client
            client = build_llm_client(config_path=args.config.resolve(), role='auxiliary')
            client.max_tokens = None
            began = perf_counter()
            response = client.chat([{'role': 'system', 'content': '用一句话解释这份SQL的字段映射。只说材料支持的内容。'},
                                    {'role': 'user', 'content': '\n'.join(row['text'] for row in served)}])
            summary = response.text.strip()
            assert summary and field.casefold() in summary.casefold() and 'probe_value' in summary.casefold()
            report.update(model_calls=1, model=client.model, llm_seconds=round(perf_counter()-began, 3),
                          semantic_response=summary)
        for row in draft['nodes'] + draft['edges'] + draft['texts']:
            row.update(status='observed', detail='Inspected this SQL', evidence=list(ev))
        for row in draft['edges']:
            row['semantic'] = {'summary': summary, 'basis': 'direct'}
        write_json(task/'work/return.json', draft)
        submit_work(task/'work')
        inspected = tool('catalog_finalize', action='inspect', workspace_dir=str(work))
        assert inspected['structural_ready']
        staged = tool('catalog_finalize', action='assemble', workspace_dir=str(work))['result']
        report.setdefault('scope', {})[round_name] = {'shards': 1, 'files': len(prepared['batch']['new_files']),
               'local_nodes': len(draft['nodes']), 'local_edges': len(draft['edges']), 'affected': staged['affected']}
        result = tool('catalog_finalize', action='publish', workspace_dir=str(work))['result']
        assert result['status'] == 'applied'
        report.setdefault('batch_seconds', {})[round_name] = round(perf_counter()-started, 3)
    final = load_knowledge_assets(target)
    script, = [t for t in final.texts.values() if t.raw['title'] == 'append_probe']
    assert len(script.raw['script_versions']) == 2
    for version, field in zip(script.raw['script_versions'], columns):
        _, sql, _ = read_registered_script(final, script.text_id, version)
        assert f's.{field}' in sql
    assert len(final.nodes) == len(assets.nodes)+1 and len(final.source_versions) == len(assets.source_versions)+2
    edge, = (e for e in final.edges.values() if e.edge_id not in assets.edges)
    assert len({m['from_field'] for m in edge.raw['field_mappings']}) == 2
    assert before == catalog_fingerprint(src)
    report.update(original_unchanged=True, versions_read_back=2, field_mappings=len(edge.raw['field_mappings']),
                  completed=True)
    write_json(out/'measurement.json', report)
    print(json.dumps(report['operations'], ensure_ascii=False))


if __name__ == '__main__':
    main()
