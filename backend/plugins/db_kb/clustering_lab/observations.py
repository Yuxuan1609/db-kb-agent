"""First-result observations for discussion. No quality rubric or ranking."""
from collections import Counter
from statistics import median

from .contracts import fingerprint, validate_result


def describe_partition(case, result, *, processing_plan=None, review_pack=None):
    validate_result(result, case)
    names = {t['node_id']: t['table_name'] for t in case['tables']}
    old_owner = {n: c['cluster_id'] for c in case['baseline']['clusters'] for n in c['member_ids']}
    new_owner = {n: c['cluster_id'] for c in result['clusters'] for n in c['member_ids']}
    def sizes(clusters):
        counts = [len(c['member_ids']) for c in clusters]
        return {'clusters': len(counts), 'min': min(counts, default=0), 'median': median(counts) if counts else 0,
                'max': max(counts, default=0), 'singletons': counts.count(1)}
    clusters = []
    for c in sorted(result['clusters'], key=lambda x: (-len(x['member_ids']), x['cluster_id'])):
        clusters.append({'cluster_id': c['cluster_id'], 'tables': sorted(names[n] for n in c['member_ids']),
                         'old_memberships': dict(sorted(Counter(old_owner[n] for n in c['member_ids']).items())),
                         'families': len(c.get('family_ids', [])), 'documents': len(c.get('document_ids', []))})
    assigned = {d for c in result['clusters'] for d in c.get('document_ids', [])}
    result_doc = {d: {c['cluster_id'] for c in result['clusters'] if d in c.get('document_ids', [])} for d in assigned}
    result_family = {f['family_id']: {c['cluster_id'] for c in result['clusters'] if f['family_id'] in c.get('family_ids', [])}
                     for f in case['families']}
    cards = []
    if review_pack:
        if review_pack['case_id'] != case['case_id']:
            raise ValueError('Review cards belong to another case')
        for card in review_pack['cards']:
            sides, node_sides = {}, {}
            for side in ('left', 'right'):
                data = card[side]
                ids = {new_owner[n] for n in data.get('node_ids', []) if n in new_owner}
                node_sides[side] = sorted(ids)
                ids.update(cid for d in data.get('document_ids', []) for cid in result_doc.get(d, ()))
                ids.update(cid for f in data.get('family_ids', []) for cid in result_family.get(f, ()))
                sides[side] = sorted(ids)
            cards.append({'scenario_id': card['scenario_id'], **sides,
                          'core_node_clusters': node_sides,
                          'shared_clusters': sorted(set(sides['left']) & set(sides['right'])),
                          'note': 'Includes family/document routes; overlap is not an acceptance judgment.'})
    execution = None
    if processing_plan is not None:
        core_groups = sorted(sorted(t['core_node_ids']) for t in processing_plan['tasks'] if t.get('core_node_ids'))
        if core_groups != sorted(sorted(c['member_ids']) for c in result['clusters']):
            raise ValueError('Execution changed the experiment core partition')
        tasks = processing_plan['tasks']
        execution = {'tasks': len(tasks), 'core_tasks': len(core_groups), 'kinds': dict(Counter(t['kind'] for t in tasks)),
                     'detached_table_tasks': sum(t['kind'] == 'tables' and not t.get('core_node_ids') for t in tasks),
                     'mixed_asset_tasks': sum(bool(t['owned_node_ids']) and bool(t['owned_text_ids']) for t in tasks),
                     'staged_reading_tasks': sum(bool(t['reading_stages']) for t in tasks),
                     'asset_counts': {k: len(v) for k, v in processing_plan['ownership'].items()},
                     'evidence_chars_sum': sum(t['workload']['evidence_chars'] for t in tasks),
                     'evidence_chars_max': max((t['workload']['evidence_chars'] for t in tasks), default=0)}
    return {'case_id': case['case_id'], 'result_fingerprint': fingerprint(result), 'quality_scored': False,
            'baseline': sizes(case['baseline']['clusters']), 'candidate': sizes(result['clusters']),
            'documents': {'total': len(case['documents']), 'assigned': len(assigned),
                          'assignments': sum(c['documents'] for c in clusters),
                          'unassigned_ids': sorted({d['document_id'] for d in case['documents']} - assigned)},
            'coarse_candidates': len(result.get('domain_candidates', [])), 'clusters': clusters, 'cards': cards,
            'execution': execution,
            'notes': ['Counts and changes only; no quality score, acceptance threshold or winner.',
                      'Family/document routing may span clusters. Evidence character volume is not actual LLM cost.']}


def render_observations(report):
    lines = ['# 确定性首版：结果观察', '', '仅记录成员、归属和规模；不计算区分度、质量分数或卡片命中率。', '',
             '| 版本 | 核心簇数 | 最小 / 中位 / 最大表数 | 单表簇 |', '| --- | ---: | --- | ---: |']
    for label, key in [('旧基线', 'baseline'), ('确定性 v1', 'candidate')]:
        row = report[key]
        lines.append(f"| {label} | {row['clusters']} | {row['min']} / {row['median']} / {row['max']} | {row['singletons']} |")
    d = report['documents']
    lines += ['', f"文档对象 {d['total']}，已路由 {d['assigned']}，挂载总数 {d['assignments']}；粗业务候选 {report['coarse_candidates']}（非正式 Domain）。"]
    if report['execution']:
        e = report['execution']
        lines += ['', f"执行任务 {e['tasks']}；其中核心聚类任务 {e['core_tasks']}，无核心表的独立表任务 {e['detached_table_tasks']}。",
                  f"任务类型：{e['kinds']}；混合节点/文本主责 {e['mixed_asset_tasks']}；需分阶段读取 {e['staged_reading_tasks']}。",
                  f"唯一主责覆盖：{e['asset_counts']}。候选证据总字符 {e['evidence_chars_sum']:,}，单任务最大 {e['evidence_chars_max']:,}；不是实际模型消耗。"]
    lines += ['', '## 原试评场景在首版中的位置', '', '交集包含表主责与文档/脚本挂载，只用于打开具体材料讨论，不等于流程被正确合并。']
    for card in report['cards']:
        lines += ['', f"- {card['scenario_id']}：左侧关联 {len(card['left'])} 簇，右侧关联 {len(card['right'])} 簇，交集 {len(card['shared_clusters'])} 簇。",
                  f"  仅按卡片中明确的核心表：左侧 {card['core_node_clusters']['left']}，右侧 {card['core_node_clusters']['right']}；空列表表示该侧未选核心表。",
                  f"  左侧：{', '.join(card['left']) or '无'}；右侧：{', '.join(card['right']) or '无'}。"]
    lines += ['', '## 全部核心簇与旧簇对应', '']
    for c in report['clusters']:
        lines += [f"### {c['cluster_id']}（{len(c['tables'])} 表）", '',
                  f"旧簇构成：{c['old_memberships']}；脚本族 {c['families']}，文档 {c['documents']}。", '',
                  *['- ' + table for table in c['tables']], '']
    return '\n'.join(lines) + '\n'
