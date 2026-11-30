"""Read-only integrity checks for a frozen classification trial and review."""
import argparse
from collections import Counter
from pathlib import Path
import sys

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from plugins.db_kb.clustering_lab.contracts import read_json, write_json, file_hash, fingerprint
from plugins.db_kb.processing_contracts import compute_plan_id, catalog_fingerprint


def verify(bundle, trials, review, output):
    if output.exists():raise FileExistsError(output)
    root=Path(__file__).resolve().parents[1]
    tm,rm=read_json(trials/'manifest.json'),read_json(review/'manifest.json')
    control=read_json(bundle/'processing_plan.json')
    assert control['baseline_fingerprint']==catalog_fingerprint(bundle/control['candidate_catalog'])
    assert control['plan_id']==compute_plan_id(control)
    for manifest,key in [(tm,'implementation_fingerprints'),(rm,'analysis_implementation_fingerprints')]:
        for name,expected in manifest[key].items():
            assert file_hash(root/name)==expected, name
    for name,expected in rm['artifact_sha256'].items():
        assert file_hash(review/name)==expected, name
    for name,item in tm['variants'].items():
        assert fingerprint(read_json(trials/f'{name}_result.json')['result'])==item['result_fingerprint']
    checks={};metrics=read_json(review/'operational_metrics.json')
    for name,item in rm['operational_variants'].items():
        result=read_json(review/f'{name}_result.json')['result'];plan=read_json(review/f'{name}_plan.json')
        assert fingerprint(result)==item['result_fingerprint']
        assert fingerprint(plan)==item['plan_fingerprint']
        assert plan['plan_id']==compute_plan_id(plan)
        assert fingerprint(metrics[name])==item['metrics_fingerprint']
        assert fingerprint(read_json(review/f'{name}_owner_decisions.json'))==item['owner_decisions_fingerprint']
        for kind,key in [('nodes','owned_node_ids'),('edges','owned_edge_ids'),('texts','owned_text_ids')]:
            ids=[n for task in plan['tasks'] for n in task[key]]
            assert len(ids)==len(set(ids)) and set(ids)==set(control['ownership'][kind])
            assert {n:t['shard_id'] for t in plan['tasks'] for n in t[key]}==plan['ownership'][kind]
        checks[name]={'identity_and_hashes':True,'core_shards':len(result['clusters']),
            'tasks':len(plan['tasks']),'default_total_limit_50':len(plan['tasks'])<=50,
            'noncore_basis':dict(Counter(r['basis'] for r in plan['node_owner_basis'].values()))}
    report={'passed':True,'trial_manifest_sha256':file_hash(trials/'manifest.json'),
        'review_manifest_sha256':file_hash(review/'manifest.json'),'checks':checks,
        'review_readable_artifacts':{p.name:file_hash(p) for p in review.glob('*.md')},
        'verifier_sha256':file_hash(Path(__file__)),'scope':'identity, frozen code and artifacts; not semantic accuracy'}
    write_json(output,report)
    print('Verified frozen code, manifests, all variant outputs, and exact unique asset coverage.')
    return report


if __name__=='__main__':
    p=argparse.ArgumentParser(description=__doc__)
    for flag in ('bundle','trials','review','output'):p.add_argument('--'+flag,required=True,type=Path)
    a=p.parse_args();verify(a.bundle.resolve(),a.trials.resolve(),a.review.resolve(),a.output.resolve())
