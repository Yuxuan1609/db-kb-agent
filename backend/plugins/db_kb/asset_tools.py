"""Explicit, validated read/mutate contracts; read dispatch can be isolated for QA."""
from __future__ import annotations

from functools import partial
import json

from core.tools.contracts import ToolArgumentError, validate_arguments
from .engine import get_kb_workspace
from .query_contracts import compatibility_schema, error_result, QueryError, requested_output_limit


def _string(**extra):
    return {'type': 'string', **extra}


def _strings():
    return {'type': 'array', 'items': {'type': 'string'}}


def _rows():
    return {'type': 'array', 'items': {'type': 'object'}}


_PAGE = {'offset': {'type': 'integer', 'minimum': 0},
         'limit': {'type': 'integer', 'minimum': 1, 'maximum': 100},
         'expected_catalog_fingerprint': _string()}
_SECTION = {'section': _string(), **_PAGE}
_EVIDENCE = {'include_evidence_locators': {'type': 'boolean'}}


def _schema(name, description, properties, required=()):
    return {'type': 'function', 'function': {'name': name, 'description': description,
        'parameters': {'type': 'object', 'properties': properties, 'required': list(required),
                       'additionalProperties': False}}}


READ_TOOL_SPECS = {
    'db_kb_get_catalog': _schema('db_kb_get_catalog', '读取当前Catalog约定、业务域和每域核心锚点。从这里开始导航。',
        {'top_n': {'type': 'integer', 'minimum': 0, 'maximum': 20},
         'include_meta': {'type': 'boolean'}, 'expected_catalog_fingerprint': _string()}),
    'db_kb_get_domain': _schema('db_kb_get_domain', '读取业务域综述、具名微卡片和文档导航；partial时按next_query续读。',
        {'domain_id': _string(), 'role_filter': _string(), **_SECTION}, ('domain_id',)),
    'db_kb_get_node': _schema('db_kb_get_node', '按节点ID、旧别名或唯一FQN/表名读取定义、变体、字段和具名血缘。大列表按section续读。',
        {'target': _string(), 'local_id': _string(), 'field_id': _string(), **_EVIDENCE, **_SECTION}, ('target',)),
    'db_kb_get_edge': _schema('db_kb_get_edge', '按边ID或两端身份读取加工/关联、字段映射和脚本依据；同端点多转换分别保留。',
        {'edge_id': _string(), 'from_node': _string(), 'to_node': _string(), **_EVIDENCE, **_SECTION}),
    'db_kb_get_text': _schema('db_kb_get_text', '读取文本正文、claims、挂载及脚本版本说明；源码预览按需，正文可按字符窗口续读。',
        {'text_id': _string(), 'include_raw_preview': {'type': 'boolean'}, **_SECTION,
         'body_offset': {'type': 'integer', 'minimum': 0},
         'body_limit': {'type': 'integer', 'minimum': 1, 'maximum': 50000}}, ('text_id',)),
    'db_kb_search': _schema('db_kb_search', '跨业务域、对象/字段、关系、独立文本多词加权检索；返回匹配理由和紧凑导航。',
        {'query': _string(minLength=1), 'domain_id': _string(), 'asset_kinds': _strings(),
         'role_filter': _string(), **_PAGE}, ('query',)),
    'db_kb_get_lineage_context': _schema('db_kb_get_lineage_context',
        '读取有界逻辑血缘上下文或exact_trace实证路径。精确模式要求to_target；unknown/partial不代表无路径。',
        {'target': _string(), 'mode': _string(enum=['logical_context', 'exact_trace']),
         'direction': _string(enum=['upstream', 'downstream', 'both']),
         'max_hops': {'type': 'integer', 'minimum': 0, 'maximum': 5}, 'to_target': _string(),
         'source_version_id': _string(), 'source_field': _string(), 'target_field': _string(),
         'pipeline_id': _string(), 'section': _string(), **_PAGE}, ('target',)),
    'db_kb_inspect_script': _schema('db_kb_inspect_script',
        '仅按登记脚本/关联表和代码版本读取原生SQL/Python行窗口；返回hash/行号，不执行代码，不接收任意文件路径。',
        {'script_id': _string(), 'target': _string(), 'version_id': _string(), 'keyword': _string(),
         'start_line': {'type': 'integer', 'minimum': 1},
         'line_limit': {'type': 'integer', 'minimum': 1, 'maximum': 200},
         'column_offset': {'type': 'integer', 'minimum': 0},
         'max_chars': {'type': 'integer', 'minimum': 1, 'maximum': 200000}, **_PAGE}),
}


for _query_name in ('db_kb_search', 'db_kb_inspect_script', 'db_kb_get_lineage_context'):
    READ_TOOL_SPECS[_query_name] = compatibility_schema(_query_name)


def _projection(method, assets, **kwargs):
    from . import asset_projection
    return getattr(asset_projection, method)(assets, **kwargs)


def _query(method, assets, **kwargs):
    from . import asset_queries
    return getattr(asset_queries, method)(assets, **kwargs)


READ_METHODS = {f'db_kb_get_{kind}': partial(_projection, f'get_{kind}')
                for kind in ('catalog', 'domain', 'node', 'edge', 'text')}
READ_METHODS.update({'db_kb_search': partial(_query, 'search'),
                     'db_kb_get_lineage_context': partial(_query, 'get_lineage_context'),
                     'db_kb_inspect_script': partial(_query, 'inspect_script')})

_COMMON_WRITE = {'basis': _string(), 'evidence': _rows(), 'verification': {'type': 'object'},
                 'extensions': {'type': 'object'}, 'expected_catalog_fingerprint': _string()}
MUTATE_TOOL_SPECS = {
    'db_kb_mutate_catalog': _schema('db_kb_mutate_catalog', '维护当前Catalog约定或重绘派生视图。remove_meta必须指定meta_keys；不自动拆分已归并实体。',
        {'action': _string(enum=['upsert_meta', 'remove_meta', 'refresh_views']), 'title': _string(),
         'description': _string(), 'schema_equivalences': _rows(), 'time_variant_conventions': _rows(),
         'global_notes': _strings(), 'environment_notes': _strings(), 'meta_keys': _strings(),
         'expected_catalog_fingerprint': _string()}, ('action',)),
    'db_kb_mutate_domain': _schema('db_kb_mutate_domain', '增改/删除二级业务域索引，不删除一级资产。同组set与add/remove互斥。',
        {'action': _string(enum=['upsert', 'delete']), 'domain_id': _string(), 'name': _string(),
         'title': _string(), 'summary': _string(), 'basis': _string(), 'extensions': {'type': 'object'},
         **{f'{verb}_{key}': _strings() for key in ('node_ids', 'entry_node_ids', 'edge_ids', 'text_ids')
            for verb in ('set', 'add', 'remove')}, 'expected_catalog_fingerprint': _string()}, ('action', 'domain_id')),
    'db_kb_mutate_node': _schema('db_kb_mutate_node',
        '增改、受控归并或删除逻辑对象；name字段patch映射到稳定field_id。所有受影响锁需前端确认，失败不部分应用。',
        {'action': _string(enum=['upsert', 'merge', 'delete']), 'node_id': _string(),
         'object_type': _string(), 'fully_qualified_name': _string(), 'title': _string(),
         'business_definition': _string(), 'effect_outlook': {'type': ['object', 'string']},
         'position': {'type': 'object'}, 'object_meta': {'type': 'object'},
         'schemas': _strings(), 'physical_variants': _rows(), 'time_variants': _rows(),
         'fields_patch': _rows(), 'remove_fields': _strings(), 'domains': _strings(), 'domain_ids': _strings(),
         'target_node_id': _string(), 'source_node_ids': _strings(), 'identity_note': _string(),
         'clean_dangling_refs': {'type': 'boolean'}, **_COMMON_WRITE}, ('action',)),
    'db_kb_mutate_edge': _schema('db_kb_mutate_edge',
        '增改/删除加工或关联边；保留transformation、版本和多端关联，不按端点误并。',
        {'action': _string(enum=['upsert', 'delete']), 'edge_id': _string(), 'relation_kind': _string(enum=['lineage', 'association']),
         'from_node_id': _string(), 'to_node_id': _string(), 'node_ids': _strings(), 'transformation_id': _string(),
         'summary': _string(), 'join_logic': _string(), 'join_keys': {'type': 'array'}, 'cardinality': _string(),
         'effect_outlook': {'type': ['object', 'string']}, 'field_mappings_patch': _rows(),
         'remove_target_fields': _strings(), **_COMMON_WRITE}, ('action',)),
    'db_kb_mutate_text': _schema('db_kb_mutate_text',
        '增改/删除文本。kind开放；维护正文、原子断言、挂载和独立脚本版本，既有证据/扩展不丢失。',
        {'action': _string(enum=['upsert', 'delete']), 'text_id': _string(), 'kind': _string(), 'title': _string(),
         'body': _string(), 'status': _string(), 'domains': _strings(), 'domain_ids': _strings(),
         'claims_patch': _rows(), 'remove_claim_ids': _strings(), 'links': _rows(), 'add_links': _rows(),
         'remove_links': _rows(), 'remove_link_targets': _strings(), 'script_versions_patch': _rows(), **_COMMON_WRITE}, ('action',)),
}

for tool_name, requirements in {
    'db_kb_mutate_node': {'merge': ['target_node_id', 'source_node_ids'], 'delete': ['node_id']},
    'db_kb_mutate_edge': {'delete': ['edge_id']},
    'db_kb_mutate_text': {'delete': ['text_id']},
    'db_kb_mutate_catalog': {'remove_meta': ['meta_keys']},
}.items():
    MUTATE_TOOL_SPECS[tool_name]['function']['parameters']['allOf'] = [
        {'if': {'properties': {'action': {'const': action}}}, 'then': {'required': required}}
        for action, required in requirements.items()]


def invoke_read(name, assets, args):
    """No access to workspace switching, global registry or filesystem tools."""
    if name not in READ_METHODS:
        raise PermissionError(f'Read-only Catalog dispatcher refuses {name}')
    validate_arguments(READ_TOOL_SPECS[name], args)
    return READ_METHODS[name](assets, **args)


def describe_candidates(assets, candidates):
    result = []
    for identity in candidates:
        if identity in assets.nodes:
            raw = assets.nodes[identity].raw
            obj = raw.get('object', {})
            result.append({'node_id': identity, 'name': obj.get('fully_qualified_name') or obj.get('name') or identity,
                           'title': raw.get('title', ''), 'object_type': obj.get('type')})
        elif identity in assets.texts:
            raw = assets.texts[identity].raw
            result.append({'text_id': identity, 'title': raw.get('title', identity), 'kind': raw.get('kind')})
        elif identity in assets.edges:
            raw = assets.edges[identity].raw
            result.append({'edge_id': identity, 'kind': raw['kind'],
                           'from_node_id': raw.get('from_node_id'), 'to_node_id': raw.get('to_node_id'),
                           'summary': str(raw.get('summary', ''))[:150]})
        else:
            result.append({'field_id': identity})
    return result


def handle(name, args=None, **kwargs):
    args = args if args is not None else {}
    try:
        schema = (READ_TOOL_SPECS | MUTATE_TOOL_SPECS)[name]
        validate_arguments(schema, args)
        workspace = get_kb_workspace()
        if name in READ_METHODS:
            result = invoke_read(name, workspace._require_assets(), args)
        else:
            payload = dict(args)
            action = payload.pop('action')
            kind = name.removeprefix('db_kb_mutate_')
            result = getattr(workspace, 'mutate_' + kind)(action, **payload)
    except ToolArgumentError as exc:
        if name in {'db_kb_search', 'db_kb_inspect_script', 'db_kb_get_lineage_context'}:
            result = error_result(QueryError('invalid_arguments', 'Invalid query arguments', exc.payload), requested_output_limit(args))
        else:
            result = {'status': 'error', **exc.payload}
    except (ValueError, KeyError, RuntimeError, OSError) as exc:
        code = ('ambiguous_identity' if hasattr(exc, 'candidates') else
                'stale_catalog' if type(exc).__name__ == 'StaleCatalogError' else
                'not_found' if isinstance(exc, KeyError) else 'invalid_request')
        result = {'status': 'error', 'error_code': code, 'error': str(exc)}
        if hasattr(exc, 'candidates'):
            result['candidates'] = describe_candidates(workspace._require_assets(), exc.candidates)
    return json.dumps(result, ensure_ascii=False, separators=(',', ':'))


NEW_DB_KB_TOOLS = [(name, schema, partial(handle, name))
                   for name, schema in (READ_TOOL_SPECS | MUTATE_TOOL_SPECS).items()]
