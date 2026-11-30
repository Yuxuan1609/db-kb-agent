"""Scoped model-view compaction of query results; durable originals stay intact."""
from __future__ import annotations

import copy
from contextvars import ContextVar
from dataclasses import dataclass, field
import hashlib
import json
import threading
import weakref


_COMPACTING = ContextVar('query_result_compacting', default=False)
_STATES = weakref.WeakKeyDictionary()
_INDEPENDENT = weakref.WeakKeyDictionary()
_LOCK = threading.RLock()
_NOTICE = ('[查询软上限] 本轮查询已达到软上限。不要继续扩展检索或遍历目录，'
           '依据已注入局势和已有查询结果，立即提交本轮游戏决策。'
           '信息不足以执行时明确报告缺口，不猜测状态或重放动作。'
           '查询摘要不改变此要求；原始结果仍保存在审计中。')
_TASK_NOTICE = ('[输入上下文软上限：估算值] 当前任务的输入已达到估算 token 软上限。'
                '复用已有材料和检索结果，收敛重复查询，完成当前复盘、扫描、检索或学习任务。'
                '明确缺失证据与不确定性，不编造内容；原始材料仍保存在审计中。')
_TOKEN_NOTICE = _NOTICE.replace('[查询软上限] 本轮查询已达到软上限。',
                                '[输入上下文软上限：估算值] 当前输入已达到估算 token 软上限。')


def default_query_policy(hard_bytes=300000, *, soft_tokens=None):
    """Return the approved STS defaults as a detached, freezeable generic policy."""
    policy = {'hard_bytes': hard_bytes, 'soft_request_bytes': int(hard_bytes * .8),
            'compact_request_bytes': int(hard_bytes * .9), 'soft_query_bytes': 65536,
            'compact_query_bytes': 98304, 'summary_bytes': 4096,
            'query_tools': ['sts_query', 'read_file', 'grep', 'terminal', 'web_search', 'tavily_search', 'kb_query']}
    if soft_tokens is not None:
        policy['soft_tokens'] = soft_tokens
        policy['query_tools'] += ['get', 'list_l2_items', 'list_l3_items', 'retrieval_maintain']
    return policy


def validate_query_policy(policy):
    """Reject malformed policies before a worker or a paid model request starts."""
    if policy is None:
        return
    keys = set(default_query_policy())
    if not isinstance(policy, dict) or set(policy) not in (keys, keys | {'soft_tokens'}):
        raise ValueError('query_context has unknown or missing fields')
    for key in set(policy) - {'query_tools'}:
        if type(policy[key]) is not int or policy[key] <= 0:
            raise ValueError('query_context ' + key + ' must be a positive integer')
    if not (policy['soft_request_bytes'] < policy['compact_request_bytes'] < policy['hard_bytes']
            and policy['soft_query_bytes'] < policy['compact_query_bytes']):
        raise ValueError('query_context thresholds must increase toward the hard limit')
    names = policy['query_tools']
    if (not isinstance(names, list) or not names or any(not isinstance(n, str) or not n for n in names)
            or 'sts_game' in names):
        raise ValueError('query_context requires query tools and must protect sts_game')


def current_query_policy():
    """Token policies also protect independent workers; legacy policies are scene-only."""
    from core.execution_context import current_execution, scene_execution
    snapshot = current_execution()
    policy = snapshot.tool_policy.get('query_context') if snapshot else None
    return policy if policy and ('soft_tokens' in policy or scene_execution()) else None


@dataclass
class _State:
    lock: threading.RLock = field(default_factory=threading.RLock)
    seen: set = field(default_factory=set)
    original_bytes: int = 0
    soft: bool = False
    summaries: dict = field(default_factory=dict)
    generation: int = 0


@dataclass(eq=False)
class _RequestBudget:
    """Independent model-request metadata, with no game action lease or persistence."""
    id: str
    metadata: dict = field(default_factory=dict)
    node_mode: bool = False
    reporting: bool = True

    def snapshot(self):
        return {'query_context': copy.deepcopy(self.metadata)}

    def update_query_context(self, value):
        self.metadata = copy.deepcopy(value)


def _event(llm, cycle, kind, **details):
    callback = getattr(llm, 'query_context_event', None)
    if callback is not None:
        identity = ({'cycle_id': None, 'query_scope_id': cycle.id} if isinstance(cycle, _RequestBudget)
                    else {'cycle_id': cycle.id})
        callback({**identity, 'kind': kind, **details})


def _fail(llm, cycle, reason, **details):
    from core.checkpoint import SuspendSignal
    _event(llm, cycle, 'stopped', reason=reason, **details)
    callback = getattr(llm, 'context_fail_stop', None)
    if callback is not None:
        callback(reason)
    raise SuspendSignal('query context: ' + reason)


def _chunks(content, fits):
    """Split at Unicode character boundaries, checking each finalized request size."""
    start = 0
    while start < len(content):
        lo, hi = start + 1, len(content)
        if not fits(content[start:lo]):
            raise ValueError('compact request overhead leaves no room for query content')
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if fits(content[start:mid]):
                lo = mid
            else:
                hi = mid - 1
        # A one-character tail cannot have a nonempty, strictly shorter summary.
        # Share a small tail with the preceding chunk instead of creating it.
        if lo < len(content) and len(content) - lo < 1024 and lo - start > len(content) - lo:
            lo = start + (len(content) - start) // 2
        yield content[start:lo]
        start = lo


def _value_hash(value):
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(',', ':'))
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def _game_operations(before, after, path=()):
    """Lossless JSON changes, with ordered list edits or exact replacements."""
    if _value_hash(before) == _value_hash(after):
        return []
    if isinstance(before, dict) and isinstance(after, dict):
        operations = [{'op': 'remove', 'path': [*path, key]} for key in sorted(before.keys() - after.keys())]
        for key in sorted(after):
            if key not in before:
                operations.append({'op': 'set', 'path': [*path, key], 'value': copy.deepcopy(after[key])})
            else:
                operations.extend(_game_operations(before[key], after[key], (*path, key)))
        return operations
    if isinstance(before, list) and isinstance(after, list):
        operations = []
        for index in range(min(len(before), len(after))):
            operations.extend(_game_operations(before[index], after[index], (*path, index)))
        operations.extend({'op': 'remove', 'path': [*path, index]}
                          for index in range(len(before) - 1, len(after) - 1, -1))
        operations.extend({'op': 'set', 'path': [*path, index], 'value': copy.deepcopy(after[index])}
                          for index in range(len(before), len(after)))
        replacement = [{'op': 'set', 'path': list(path), 'value': copy.deepcopy(after)}]
        measure = lambda value: len(json.dumps(value, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))
        return operations if measure(operations) < measure(replacement) else replacement
    return [{'op': 'set', 'path': list(path), 'value': copy.deepcopy(after)}]


def restore_game_delta(base, frame):
    """Reconstruct and verify one model-view game delta against its previous JSON."""
    delta = frame['sts_game_delta']
    if delta.get('version') != 1 or _value_hash(base) != delta['base_value_sha256']:
        raise ValueError('game delta base differs from referenced frame')
    value = copy.deepcopy(base)
    for operation in delta['operations']:
        path = operation['path']
        if not path:
            if operation['op'] != 'set':
                raise ValueError('game delta cannot remove the root')
            value = copy.deepcopy(operation['value'])
            continue
        parent = value
        for key in path[:-1]:
            parent = parent[key]
        if operation['op'] == 'remove':
            del parent[path[-1]]
        elif operation['op'] == 'set':
            if isinstance(parent, list) and path[-1] == len(parent):
                parent.append(copy.deepcopy(operation['value']))
            else:
                parent[path[-1]] = copy.deepcopy(operation['value'])
        else:
            raise ValueError('unknown game delta operation')
    if _value_hash(value) != delta['source_value_sha256']:
        raise ValueError('game delta reconstructed value differs from source')
    return value


def _lossless_game_frames(messages, calls):
    frames = []
    for index, message in enumerate(messages):
        call_id = message.get('tool_call_id')
        content = message.get('content')
        if (message.get('role') != 'tool' or calls.get(call_id, {}).get('name') != 'sts_game'
                or not isinstance(content, str)):
            continue
        try:
            value = json.loads(content)
            if not isinstance(value, dict) or 'sts_game_delta' in value:
                continue
            value_hash = _value_hash(value)
        except (ValueError, TypeError):
            continue
        frames.append((index, call_id, content, value, value_hash))
    converted = []
    # First and latest full frames are protected. Every delta references the
    # preceding original value, so a reader can deterministically walk the chain.
    for previous, current in zip(frames, frames[1:-1]):
        index, call_id, content, value, value_hash = current
        _, base_call_id, base_content, base_value, base_hash = previous
        delta = {'sts_game_delta': {
            'version': 1, 'base_tool_call_id': base_call_id,
            'base_sha256': hashlib.sha256(base_content.encode('utf-8')).hexdigest(),
            'base_value_sha256': base_hash, 'tool_call_id': call_id,
            'source_sha256': hashlib.sha256(content.encode('utf-8')).hexdigest(),
            'source_value_sha256': value_hash, 'original_bytes': len(content.encode('utf-8')),
            'operations': _game_operations(base_value, value)}, 'original_preserved_in_audit': True}
        replacement = json.dumps(delta, ensure_ascii=False, allow_nan=False, separators=(',', ':'))
        if len(replacement.encode('utf-8')) < len(content.encode('utf-8')):
            if restore_game_delta(base_value, delta) != value:
                raise ValueError('game delta roundtrip failed')
            messages[index]['content'] = replacement
            converted.append({'tool_call_id': call_id, 'source_sha256': delta['sts_game_delta']['source_sha256'],
                              'original_bytes': len(content.encode('utf-8')),
                              'result_bytes': len(replacement.encode('utf-8'))})
    return converted


def encode_game_observations(observations: list[dict]) -> list[dict]:
    """Copy a node's visible observations with lossless middle-fact deltas.

    Row indices, identities, state_ids and audit references never change. First
    and latest facts remain complete; source pointers still address the original
    full material, not the transport-only delta operations.
    """
    result = copy.deepcopy(observations)
    messages, calls, positions = [], {}, []
    for index, row in enumerate(result):
        if not isinstance(row, dict) or not isinstance(row.get('facts'), dict):
            continue
        call_id = f'observation:{index}:{row.get("id", "")}'
        try:
            content = json.dumps(row['facts'], ensure_ascii=False, allow_nan=False, separators=(',', ':'))
        except (TypeError, ValueError):
            continue
        calls[call_id] = {'name': 'sts_game'}
        messages.append({'role': 'tool', 'tool_call_id': call_id, 'content': content})
        positions.append(index)
    _lossless_game_frames(messages, calls)
    for position, message in zip(positions, messages):
        encoded = json.loads(message['content'])
        if 'sts_game_delta' in encoded:
            delta = encoded['sts_game_delta']
            base_index = int(delta['base_tool_call_id'].split(':', 2)[1])
            delta.update(reference_kind='node_observation', observation_index=position,
                         base_observation_index=base_index,
                         source_pointer=f'/observations/{position}/facts',
                         base_pointer=f'/observations/{base_index}/facts')
            result[position]['facts'] = encoded
    return result


def model_view_node_material(material: dict) -> dict:
    """Create a reversible model view; full source evidence remains authoritative."""
    result = copy.deepcopy(material)
    observations = result.get('observations')
    if not isinstance(observations, list):
        return result
    result['observations'] = encode_game_observations(observations)
    result['model_view'] = {
        'format': 'lossless-game-delta-v1',
        'first_and_latest_facts_full': True,
        'source_indices_preserved': True,
        'instructions': ('中间 observations[i].facts.sts_game_delta 是确定性无损变化。按 base_observation_index '
                         '从前一完整或已还原 facts 顺序应用 operations：set 替换 path 指定值，'
                         'remove 删除键或列表索引；列表索引从0开始，set 于列表末尾表示追加。'
                         '未列出的字段沿用 base，不能视为缺失。base/source_value_sha256 校验还原值。'
                         '证据引用仍使用原始完整材料 /observations/i/facts/... 路径与原观察身份，'
                         '不得引用模型视图 operations 路径；当前及基础快照保持完整。'),
    }
    return result


def _summarize(content, *, name, arguments, evidence_ref, target, hard):
    from core.compact import build_query_compact_messages, compact_query_result, CompactError
    from core.config_loader import get_llm_role, get_section
    from core.llm_client import estimate_request_tokens
    from core.llm_factory import build_llm_client
    token = _COMPACTING.set(True)
    client = None
    try:
        client = build_llm_client(role=get_llm_role('compact'))
        limit = min(hard, getattr(client, 'request_json_limit', hard))
        token_limit = get_section('runtime', 'compact_max_input_tokens', default=850000)
        if type(token_limit) is not int or token_limit <= 0:
            raise CompactError('compact_max_input_tokens must be a positive integer')
        def fits(text):
            messages = build_query_compact_messages(text, name=name, arguments=arguments,
                                                    evidence_ref=evidence_ref, target_bytes=target)
            params = client.build_request_params(messages)
            return (client.request_json_bytes(params) <= limit
                    and estimate_request_tokens(params) <= token_limit)
        current = content
        # Each pass strictly reduces bytes. No paid retry of a non-shrinking summary.
        while True:
            parts = list(_chunks(current, fits))
            summaries = [compact_query_result(part, name=name, arguments=arguments,
                         evidence_ref=evidence_ref, target_bytes=target, llm=client) for part in parts]
            joined = '\n'.join(summaries)
            if len(joined.encode('utf-8')) >= len(current.encode('utf-8')):
                raise CompactError('query compact did not reduce content')
            if len(parts) == 1 and len(joined.encode('utf-8')) <= target:
                return joined
            current = joined
    finally:
        _COMPACTING.reset(token)
        if client is not None:
            client._client.close()


def _save_state(llm, cycle, state, **details):
    from core.checkpoint import SuspendSignal
    try:
        cycle.update_query_context({
            'seen': [list(key) for key in state.seen], 'original_bytes': state.original_bytes,
            'soft': state.soft, 'generation': state.generation,
            'summaries': [{'key': list(key), 'content': content} for key, content in state.summaries.items()],
            **details})
    except SuspendSignal:
        raise
    except Exception as error:
        _fail(llm, cycle, 'query_context_evidence_error', error=str(error))


def _compact_candidate(llm, cycle, state, messages, candidate, policy, hard):
    from core.checkpoint import SuspendSignal
    index, key, name, arguments, original = candidate
    if key in state.summaries or len(original.encode('utf-8')) < 1024:
        return
    target = policy['summary_bytes']
    reference = {'tool_call_id': key[1], 'source_sha256': key[2], 'original_bytes': len(original.encode('utf-8'))}
    try:
        summary = _summarize(original, name=name, arguments=arguments, evidence_ref=reference,
                             target=target, hard=hard)
    except SuspendSignal:
        raise
    except Exception as error:
        _fail(llm, cycle, 'query_compact_failed', error=str(error), **reference)
    replacement = json.dumps({'query_compact': reference, 'summary': summary,
                              'original_metadata': _query_metadata(original),
                              'original_preserved_in_audit': True}, ensure_ascii=False, separators=(',', ':'))
    if len(replacement.encode('utf-8')) >= len(original.encode('utf-8')):
        _fail(llm, cycle, 'query_compact_not_smaller', **reference)
    state.summaries[key] = replacement
    messages[index]['content'] = replacement
    _event(llm, cycle, 'compacted', **reference, result_bytes=len(replacement.encode('utf-8')))
    _save_state(llm, cycle, state)


def _prepare_token_request(llm, cycle, state, prepared, calls, candidates, policy, hard):
    from core.execution_context import scene_execution
    from core.llm_client import estimate_request_tokens
    messages, soft = prepared['messages'], policy['soft_tokens']
    estimated = estimate_request_tokens(prepared)
    size = llm.request_json_bytes(prepared)
    triggered = state.soft or estimated >= soft
    if triggered:
        if not state.soft:
            _event(llm, cycle, 'soft_limit', estimated_input_tokens=estimated,
                   soft_tokens=soft, estimate_source='heuristic', request_bytes=size)
        state.soft = True
        notice = _TOKEN_NOTICE if scene_execution() is not None and not cycle.reporting else _TASK_NOTICE
        messages.append({'role': 'user', 'content': notice})
    needed = estimated >= soft or size > hard
    if needed and cycle.node_mode:
        try:
            changes = _lossless_game_frames(messages, calls)
        except (TypeError, ValueError) as error:
            _fail(llm, cycle, 'game_delta_evidence_error', error=str(error))
        for change in changes:
            _event(llm, cycle, 'game_delta', **change)

    def pressure():
        return estimate_request_tokens(prepared) >= soft or llm.request_json_bytes(prepared) > hard

    needed = pressure()
    if needed:
        protected = copy.deepcopy(prepared)
        for index, _, _, _, original in candidates:
            protected['messages'][index]['content'] = json.dumps(
                {'original_metadata': _query_metadata(original)}, ensure_ascii=False, separators=(',', ':'))
        protected_size = llm.request_json_bytes(protected)
        if protected_size > hard:
            _fail(llm, cycle, 'request_json_byte_budget', request_bytes=llm.request_json_bytes(prepared),
                  hard_bytes=hard, protected_bytes=protected_size, protected_or_exhausted=True)
    _save_state(llm, cycle, state)
    for candidate in sorted(candidates, key=lambda item: len(item[-1]), reverse=True):
        if not needed:
            break
        _compact_candidate(llm, cycle, state, messages, candidate, policy, hard)
        needed = pressure()
    size, estimated = llm.request_json_bytes(prepared), estimate_request_tokens(prepared)
    if size > hard:
        _fail(llm, cycle, 'request_json_byte_budget', request_bytes=size, hard_bytes=hard,
              protected_or_exhausted=True)
    if estimated >= soft:
        _event(llm, cycle, 'soft_exhausted', estimated_input_tokens=estimated,
               soft_tokens=soft, estimate_source='heuristic', request_bytes=size,
               protected_or_exhausted=True)
    _save_state(llm, cycle, state, estimated_input_tokens=estimated, estimate_source='heuristic')
    return prepared


def prepare_query_request(llm, params):
    """Copy only model-visible query bodies before transport; never replay tools."""
    if _COMPACTING.get():
        return params
    policy = current_query_policy()
    from core.execution_context import current_decision_cycle, current_execution, current_layer, scene_execution
    cycle = current_decision_cycle()
    if policy is None:
        return params
    validate_query_policy(policy)
    if 'soft_tokens' in policy and (cycle is None or scene_execution() is None):
        from core.session import get_task_context
        identity = (current_execution().digest, *get_task_context())
        with _LOCK:
            budgets = _INDEPENDENT.setdefault(llm, {})
            cycle = budgets.setdefault(identity, _RequestBudget('request:' + str(identity)))
    elif cycle is None:
        return params
    with _LOCK:
        state = _STATES.get(cycle)
        if state is None:
            saved = cycle.snapshot().get('query_context') or {}
            state = _State(seen={tuple(key) for key in saved.get('seen', [])},
                           original_bytes=saved.get('original_bytes', 0), soft=saved.get('soft', False),
                           summaries={tuple(row['key']): row['content'] for row in saved.get('summaries', [])},
                           generation=saved.get('generation', 0))
            _STATES[cycle] = state
    with state.lock:
        saved = cycle.snapshot().get('query_context') or {}
        generation = saved.get('generation', 0)
        if generation != state.generation:
            state.generation = generation
            state.original_bytes, state.soft = 0, False
        prepared = copy.deepcopy(params)
        messages = prepared['messages']
        calls = {}
        candidates = []
        for index, message in enumerate(messages):
            if message.get('role') == 'assistant':
                for call in message.get('tool_calls') or []:
                    calls[call.get('id')] = call.get('function') or {}
            if message.get('role') != 'tool':
                continue
            call_id = message.get('tool_call_id')
            function = calls.get(call_id, {})
            name, content = function.get('name'), message.get('content')
            if name not in policy['query_tools'] or not isinstance(content, str):
                continue
            digest = hashlib.sha256(content.encode('utf-8')).hexdigest()
            key = (current_layer(), call_id, digest)
            if key not in state.seen:
                state.seen.add(key)
                state.original_bytes += len(content.encode('utf-8'))
            if key in state.summaries:
                message['content'] = state.summaries[key]
            candidates.append((index, key, name, function.get('arguments', ''), content))
        hard = min(policy['hard_bytes'], getattr(llm, 'request_json_limit', policy['hard_bytes']))
        if 'soft_tokens' in policy:
            return _prepare_token_request(llm, cycle, state, prepared, calls, candidates, policy, hard)
        soft_limit = min(policy['soft_request_bytes'], int(hard * .8))
        compact_limit = min(policy['compact_request_bytes'], int(hard * .9))
        size = llm.request_json_bytes(prepared)
        if state.soft or state.original_bytes >= policy['soft_query_bytes'] or size >= soft_limit:
            if not state.soft:
                state.soft = True
                _event(llm, cycle, 'soft_limit', original_query_bytes=state.original_bytes, request_bytes=size)
            messages.append({'role': 'user', 'content': _NOTICE})
        _save_state(llm, cycle, state)
        def query_bytes():
            return sum(len(messages[index]['content'].encode('utf-8')) for index, *_ in candidates)
        size = llm.request_json_bytes(prepared)
        needed = size >= compact_limit or query_bytes() >= policy['compact_query_bytes']
        if needed:
            protected = copy.deepcopy(prepared)
            for index, _, _, _, original in candidates:
                protected['messages'][index]['content'] = json.dumps(
                    {'original_metadata': _query_metadata(original)}, ensure_ascii=False, separators=(',', ':'))
            protected_size = llm.request_json_bytes(protected)
            if protected_size > hard:
                _fail(llm, cycle, 'request_json_byte_budget', request_bytes=size, hard_bytes=hard,
                      protected_bytes=protected_size, protected_or_exhausted=True)
        for candidate in sorted(candidates, key=lambda item: len(item[-1]), reverse=True):
            if not needed:
                break
            _compact_candidate(llm, cycle, state, messages, candidate, policy, hard)
            size = llm.request_json_bytes(prepared)
            needed = size >= compact_limit or query_bytes() >= policy['compact_query_bytes']
        size = llm.request_json_bytes(prepared)
        if size > hard:
            _fail(llm, cycle, 'request_json_byte_budget', request_bytes=size, hard_bytes=hard,
                  protected_or_exhausted=True)
        return prepared


def _query_metadata(content):
    """Keep transport/error/unknown/path metadata exact, independent of the summary."""
    try:
        value = json.loads(content)
    except (ValueError, TypeError):
        return {}
    keys = {'status', 'success', 'error', 'error_code', 'execution_status', 'returncode', 'exit_code',
            'return_code', 'timed_out', 'stderr', 'unknown', 'missing_fields', 'missing_definitions',
            'path', 'file', 'filename', 'truncated', 'context_truncation', 'usage_source',
            'id', 'name', 'domain', 'type', 'count', 'limit', 'candidate_limit'}
    def pick(body):
        if not isinstance(body, dict):
            return {}
        result = {key: copy.deepcopy(item) for key, item in body.items() if key in keys or key.endswith('_ref')}
        if isinstance(body.get('data'), dict):
            data = pick(body['data'])
            if data:
                result['data'] = data
        for key in ('items', 'matched'):
            if isinstance(body.get(key), list):
                result[key] = [pick(item) for item in body[key]]
        return result
    return {'items': [pick(item) for item in value]} if isinstance(value, list) else pick(value)
