from __future__ import annotations
import json
import logging
import uuid
import re as _re
from dataclasses import dataclass, field
from typing import Any, Callable

from core.tools.registry import ToolRegistry, resolve_execution
from core.checkpoint import AbortSignal, SuspendSignal
from core.llm_client import LLMUnavailable


_CAPTURE_STREAM_KEYS = {"l2_report": "reply"}

_EVENT_LAYER_NAMES = {"l1": "l0_5_1"}


def _event_layer(layer: str) -> str:
    return _EVENT_LAYER_NAMES.get(layer, layer)


_REASONING_MAX = 8000
_REASONING_HEAD = 2500
_REASONING_TAIL = 4500
_DRAFT_FLUSH_CHARS = 400
_EMPTY_REPLY_LIMIT = 3


def _truncate_reasoning(text: str) -> str:
    """尾部偏置截断：保留开头（初始规划）+ 结尾（最终结论），中间标注省略。"""
    if len(text) <= _REASONING_MAX:
        return text
    omitted = len(text) - _REASONING_HEAD - _REASONING_TAIL
    return (text[:_REASONING_HEAD]
            + f"\n...[省略 {omitted} 字符]...\n"
            + text[-_REASONING_TAIL:])


def _truncate_aged_tool_results(messages: list, boundaries: list[int],
                                current_turn: int, cfg: dict) -> None:
    """Tool result 滚动截断（就地修改 messages）。"""
    from core.query_context import current_query_policy
    if current_query_policy() is not None:
        return  # A scoped query policy owns the model view; preserve raw originals.
    from core.tool_output import truncate_tool_result

    after = cfg.get("after_turns", 2)
    tool_names = {tc["id"]: tc.get("function", {}).get("name", "")
                  for message in messages for tc in message.get("tool_calls", [])}
    starts = boundaries + [len(messages)]
    for i, m in enumerate(messages):
        if m.get("role") != "tool":
            continue
        name = tool_names.get(m.get("tool_call_id"), "")
        if name == "terminal":
            # Includes legacy full-size responses restored from a checkpoint.
            m["content"] = truncate_tool_result(m.get("content", ""), cfg, name)
            continue
        added_turn = None
        for t in range(len(starts)):
            lo = 0 if t == 0 else starts[t - 1]
            if lo <= i < starts[t]:
                added_turn = t
                break
        if added_turn is None or current_turn - added_turn <= after:
            continue
        m["content"] = truncate_tool_result(
            m.get("content", ""), cfg, name)


class CaptureStreamExtractor:
    """Incrementally extract the string value of a target key from streaming JSON.

    Handles JSON string escapes (\\n \\t \\r \\" \\\\ \\/). \\uXXXX escapes are
    passed through literally (documented limitation — DeepSeek emits raw UTF-8).
    Only extracts the FIRST occurrence of the key.
    """

    def __init__(self, key: str = "result"):
        self._pattern = _re.compile(r'"' + _re.escape(key) + r'"\s*:\s*"')
        self._pre_buf = ""
        self._in_value = False
        self._finished = False
        self._escape = False

    def feed(self, delta: str) -> str:
        out: list[str] = []
        for ch in delta:
            if self._finished:
                break
            if not self._in_value:
                self._pre_buf += ch
                m = self._pattern.search(self._pre_buf)
                if m:
                    self._in_value = True
                    self._pre_buf = ""
                elif len(self._pre_buf) > 64:
                    self._pre_buf = self._pre_buf[-64:]
                continue
            if self._escape:
                out.append(self._unescape(ch))
                self._escape = False
            elif ch == "\\":
                self._escape = True
            elif ch == '"':
                self._finished = True
            else:
                out.append(ch)
        return "".join(out)

    @staticmethod
    def _unescape(ch: str) -> str:
        return {"n": "\n", "t": "\t", "r": "\r",
                '"': '"', "\\": "\\", "/": "/", "u": "\\u"}.get(ch, ch)


@dataclass
class TurnState:
    messages: list[dict]
    stream_turn_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    turn_boundaries: list[int] = field(default_factory=list)
    turn_content: list[str] = field(default_factory=list)
    turn_reasoning: list[str] = field(default_factory=list)
    reasoning_parts: list[str] = field(default_factory=list)
    capture_extractors: dict[int, CaptureStreamExtractor] = field(default_factory=dict)
    empty_reply_streak: int = 0
    draft_id: Any = None
    draft_flushed: int = 0
    turn_msgs_start: int = 0

    def collected_reasoning(self) -> str:
        return _truncate_reasoning("".join(self.reasoning_parts))

    def begin_turn(self) -> None:
        self.stream_turn_id = uuid.uuid4().hex
        self.provider_metadata = {}
        self.capture_extractors.clear()
        self.turn_content.clear()
        self.turn_reasoning.clear()
        self.draft_id = None
        self.draft_flushed = 0
        self.turn_msgs_start = len(self.messages)


class TurnPersistence:
    """L1-only per-turn chat_messages draft upsert / tool-row persist."""

    def __init__(self, enabled: bool, session_id: str | None, task_id: str | None):
        self.enabled = enabled
        self._sid = session_id
        self._task_id = task_id

    def draft_upsert(self, state: TurnState, partial: bool, tool_calls=None,
                     content: str | None = None,
                     reasoning: str | None = None) -> None:
        if not self.enabled:
            return
        if (state.draft_id is None
                and not (state.turn_content or state.turn_reasoning
                         or content or reasoning or tool_calls)):
            return
        if content is None:
            content = "".join(state.turn_content)
        elif content and not isinstance(content, str):
            content = str(content)
        if reasoning is None:
            reasoning = "".join(state.turn_reasoning)
        elif reasoning and not isinstance(reasoning, str):
            reasoning = str(reasoning)
        extra = json.dumps({"stream_turn_id": state.stream_turn_id,
                            **({"tool_calls": tool_calls} if tool_calls else {}),
                            **getattr(state, "provider_metadata", {})}, ensure_ascii=False)
        from core.session import get_session_store
        store = get_session_store()
        if state.draft_id is None:
            state.draft_id = store.add_message(
                self._sid, "assistant", content, task_id=self._task_id,
                reasoning=reasoning or None, extra=extra, partial=partial)
        else:
            store.update_message(
                state.draft_id, content=content,
                reasoning=reasoning or None, extra=extra, partial=partial)
        state.draft_flushed = len(content) + len(reasoning)

    def maybe_flush_draft(self, state: TurnState) -> None:
        total = (sum(len(p) for p in state.turn_content)
                 + sum(len(p) for p in state.turn_reasoning))
        if total - state.draft_flushed >= _DRAFT_FLUSH_CHARS:
            self.draft_upsert(state, partial=True)

    def persist_tool_rows(self, new_msgs: list[dict],
                          names: dict[str, str]) -> None:
        if not self.enabled:
            return
        from core.session import get_session_store
        store = get_session_store()
        for m in new_msgs:
            if m.get("role") != "tool":
                continue
            tc_id = m.get("tool_call_id", "")
            store.add_message(
                self._sid, "tool", m.get("content", ""),
                task_id=self._task_id,
                extra=json.dumps(
                    {"tool_call_id": tc_id, "name": names.get(tc_id, "")},
                    ensure_ascii=False))

    def persist_context_notice(self, message: dict) -> None:
        """Keep framework observation/report notices in the same node transcript."""
        if self.enabled:
            from core.session import get_session_store
            get_session_store().add_message(self._sid, message['role'], message['content'],
                task_id=self._task_id, extra=json.dumps({'node_boundary': True}))


class StreamBridge:
    """Build stream_cb: pause check → SSE publish → draft flush → capture extract."""

    def __init__(self, task_id: str | None, layer: str,
                 capture_tools: set[str] | None,
                 persist: TurnPersistence):
        self._task_id = task_id
        self._layer = layer
        self._capture_tools = capture_tools
        self._persist = persist

    def make_callback(self, state: TurnState):
        if not self._task_id:
            return None
        from core.checkpoint import pause_controller as _pause_ctl
        from core.event_bus import publish as _publish_event

        def stream_cb(kind, payload):
            _pause_ctl.check(self._task_id)
            if kind == "token":
                state.turn_content.append(payload)
                if state.draft_id is None:
                    self._persist.draft_upsert(state, partial=True)
                _publish_event(self._task_id, "token",
                               {"layer": _event_layer(self._layer), "delta": payload, "turn_id": state.stream_turn_id,
                                "message_id": state.draft_id})
                self._persist.maybe_flush_draft(state)
            elif kind == "reasoning":
                state.reasoning_parts.append(payload)
                state.turn_reasoning.append(payload)
                if state.draft_id is None:
                    self._persist.draft_upsert(state, partial=True)
                _publish_event(self._task_id, "reasoning",
                               {"layer": _event_layer(self._layer), "delta": payload, "turn_id": state.stream_turn_id,
                                "message_id": state.draft_id})
                self._persist.maybe_flush_draft(state)
            elif kind == "tool_call_start":
                if self._capture_tools and payload["name"] in self._capture_tools:
                    state.capture_extractors[payload["index"]] = \
                        CaptureStreamExtractor(
                            _CAPTURE_STREAM_KEYS.get(payload["name"], "result"))
            elif kind == "tool_args":
                ext = state.capture_extractors.get(payload["index"])
                if ext is not None:
                    text = ext.feed(payload["delta"])
                    if text:
                        _publish_event(self._task_id, "token",
                                       {"layer": _event_layer(self._layer), "delta": text, "turn_id": state.stream_turn_id})
        return stream_cb


def _tool_result_payload(result, *, success=None, error=None):
    """Keep tool diagnostics when projecting capability/runner failures to JSON."""
    from core.task_runner import result_error
    data = getattr(result, "data", result)
    error = error or result_error(result)
    if success is None:
        success = not bool(error)
    if success:
        return data
    payload = dict(data) if isinstance(data, dict) else ({"data": data} if data is not None else {})
    payload["error"] = payload.get("error") or error or "tool failed"
    fallback = getattr(result, "fallback", None)
    if fallback is not None:
        payload.setdefault("fallback", fallback)
    return payload


class ToolDispatcher:
    """Gate env policy, classify by ToolEntry.execution, dispatch mixed."""

    def __init__(self, agent, layer: str, task_id: str | None, log: logging.Logger):
        self._agent = agent
        self._layer = layer
        self._task_id = task_id
        self._log = log

    def gate(self, tc, messages: list) -> bool:
        """Return True if the call is allowed; otherwise append error tool msg."""
        from core.execution_context import effective_agent_context
        ctx = effective_agent_context(getattr(self._agent, "_context", None))
        if ctx is None:
            return True
        name = tc.function.name
        if ctx.allowed_tools is not None and name not in ctx.allowed_tools:
            messages.append({
                "role": "tool",
                "tool_call_id": tc.id,
                "content": json.dumps({"error": f"Tool '{name}' not available in this environment"}),
            })
            self._log.warning("  ├─ blocked by env policy: %s", name)
            messages[-1]["content"] = self._record_rejection(tc, messages[-1]["content"], True) or messages[-1]["content"]
            return False
        if ctx.denied_tools and name in ctx.denied_tools:
            messages.append({
                "role": "tool",
                "tool_call_id": tc.id,
                "content": json.dumps({"error": f"Tool '{name}' not available in this environment"}),
            })
            self._log.warning("  ├─ blocked by env policy: %s", name)
            messages[-1]["content"] = self._record_rejection(tc, messages[-1]["content"], True) or messages[-1]["content"]
            return False
        if hasattr(ctx, "check_call_limit") and not ctx.check_call_limit(name):
            limit_desc = ""
            for gname, (max_calls, tools) in getattr(ctx, "call_groups", {}).items():
                if name in tools:
                    limit_desc = f" (group '{gname}' max {max_calls} calls/step)"
                    break
            if not limit_desc:
                limit_desc = f" (max {ctx.call_limits.get(name, 0)} calls/step)"
            messages.append({
                "role": "tool",
                "tool_call_id": tc.id,
                "content": json.dumps({"error": f"Tool '{name}' call limit reached for this step{limit_desc}"}),
            })
            self._log.warning("  ├─ blocked by call limit: %s%s", name, limit_desc)
            messages[-1]["content"] = self._record_rejection(tc, messages[-1]["content"], True) or messages[-1]["content"]
            return False
        return True

    def _record_rejection(self, tc, content, finish_action=False):
        from core.tool_trace import execute_recorded
        def reject():
            from core.execution_context import current_decision_cycle
            cycle = current_decision_cycle()
            if finish_action and cycle and cycle.matches(tc.function.name, tc.function.arguments):
                payload = json.loads(content)
                payload["execution_status"] = "not_sent"
                # The action gate needs this invocation's durable audit identity;
                # claim inside execute_recorded's call_scope, never before it.
                self._finish_action_rejection(tc, payload)
                return payload
            return content
        recorded = execute_recorded(tc.function.name, tc.function.arguments, reject,
                                    tool_call_id=tc.id, identity=self._identity(tc))
        return json.dumps(recorded, ensure_ascii=False) if isinstance(recorded, dict) else recorded

    def classify(self, executable_calls) -> tuple[list, list, list]:
        from core.execution_context import current_decision_cycle
        cycle = current_decision_cycle()
        main_calls, batch_calls, async_calls = [], [], []
        registry = ToolRegistry()
        for tc in executable_calls:
            try:
                raw_args = json.loads(tc.function.arguments) if tc.function.arguments else {}
            except json.JSONDecodeError:
                raw_args = {}
            entry = registry.resolve_entry(tc.function.name, self._layer)
            policy = "main" if cycle and cycle.matches(tc.function.name, raw_args) else resolve_execution(entry, raw_args)
            if policy == "main":
                main_calls.append(tc)
            elif policy == "async":
                async_calls.append(tc)
            else:
                batch_calls.append(tc)
        return main_calls, batch_calls, async_calls

    def dispatch(self, main_calls, batch_calls, async_calls,
                 messages: list, *, visible_context=None) -> int:
        from core.event_bus import publish as _publish_event
        async_dispatched = 0
        async_dispatched += self._run_main(main_calls, messages, _publish_event, visible_context)
        async_dispatched += self._run_async(async_calls, messages, visible_context)
        self._run_batch(batch_calls, messages, _publish_event, visible_context)
        return async_dispatched

    def _identity(self, tc):
        import uuid
        from core.session import get_task_context, get_session_store, get_call_context
        sid, parent = get_task_context()
        session = get_session_store().get_session(sid) if sid else None
        head_id = (session or {}).get("current_head_id")
        head_name = None
        if session:
            heads = get_session_store().list_heads(sid)["heads"]
            head_name = next((h["name"] for h in heads if h["id"] == head_id), None)
        context = {k: v for k, v in get_call_context().items() if k != "before_l1_request"}
        return {**context, "record_id": uuid.uuid4().hex, "parent_record_id": context.get("record_id"),
                "session_id": sid, "session_name": (session or {}).get("name"),
                "head_id": head_id, "head_name": head_name, "parent_task_id": parent,
                "message_id": getattr(self, "_message_id", None),
                "stream_turn_id": getattr(self, "_stream_turn_id", None),
                "layer": _event_layer(self._layer), "tool_call_id": tc.id,
                "name": tc.function.name, "web_qa": bool(get_call_context().get("web_qa"))}

    def _prepare_call(self, tc):
        entry = ToolRegistry().resolve_entry(tc.function.name, self._layer)
        if entry is None or (entry.prepare_fn is None and not entry.validate_args):
            return None
        self._timeout(tc)
        return self._agent._injector.prepare_tool_call(
            self._layer, tc.function.name, tc.function.arguments)

    def _reject_preparation(self, tc, messages, error):
        entry = ToolRegistry().resolve_entry(tc.function.name, self._layer)
        if entry and entry.validate_args:
            from core.tools.contracts import error_payload, ToolArgumentError
            if isinstance(error, (ValueError, TypeError, AttributeError)) and not isinstance(error, ToolArgumentError):
                error = ToolArgumentError(str(error))
            payload = error_payload(error)
        else:
            payload = {"error": str(error)}
        content = json.dumps(payload, ensure_ascii=False)
        recorded = self._record_rejection(tc, content, True)
        messages.append({"role": "tool", "tool_call_id": tc.id, "content": recorded or content})

    def _finish_action_rejection(self, tc, payload):
        from core.execution_context import current_decision_cycle
        cycle = current_decision_cycle()
        try:
            arguments = json.loads(tc.function.arguments or "{}")
        except ValueError:
            return
        if cycle and cycle.claim(tc.function.name, arguments):
            cycle.finish(payload)

    def reject_unexecuted(self, tc, messages, reason="Decision cycle has ended"):
        payload = {"error": reason + "; call not executed",
                   "error_code": "decision_cycle_closed", "execution_status": "not_sent"}
        content = json.dumps(payload, ensure_ascii=False)
        messages.append({"role": "tool", "tool_call_id": tc.id, "content": content})
        self._record_rejection(tc, content)

    @staticmethod
    def _cycle_closed():
        from core.execution_context import current_decision_cycle
        cycle = current_decision_cycle()
        return bool(cycle and (cycle.closed or (cycle.node_mode and cycle.action_pending)))

    def _execute_call(self, tc, identity, prepared=None, visible_context=None):
        from core.tool_trace import execute_recorded
        from core.checkpoint import pause_controller
        def execute():
            pause_controller.check(self._task_id)
            return self._agent._injector.execute_tool_call(
                self._layer, tc.function.name, tc.function.arguments)
        from contextlib import nullcontext
        from core.agent_context import bind_visible_context
        with bind_visible_context(visible_context), prepared.bind() if prepared else nullcontext():
            return execute_recorded(tc.function.name, tc.function.arguments, execute,
                                    tool_call_id=tc.id, identity=identity)

    @staticmethod
    def _timeout(tc):
        from capability.tool_capability import _get_tool_timeout
        from core.task_runner import validate_timeout
        try:
            args = json.loads(tc.function.arguments or "{}")
        except json.JSONDecodeError:
            args = {}
        return validate_timeout(args.get("timeout", _get_tool_timeout(tc.function.name))
                                if isinstance(args, dict) else _get_tool_timeout(tc.function.name))

    def _run_main(self, calls, messages, publish, visible_context=None) -> int:
        for tc in calls:
            if self._cycle_closed():
                self.reject_unexecuted(tc, messages)
                continue
            try:
                prepared = self._prepare_call(tc)
            except (SuspendSignal, LLMUnavailable):
                raise
            except Exception as exc:
                self._reject_preparation(tc, messages, exc)
                continue
            success = False
            try:
                result = self._execute_call(tc, self._identity(tc), prepared, visible_context)
                from core.task_runner import result_error
                success = not bool(result_error(result))
            finally:
                if prepared:
                    prepared.finish(success)
            messages.append({"role": "tool", "tool_call_id": tc.id,
                             "content": json.dumps(_tool_result_payload(result, success=success), ensure_ascii=False)})
        return 0

    def _run_async(self, calls, messages, visible_context=None) -> int:
        from core.task_runner import get_shared_runner
        runner = get_shared_runner()
        dispatched = 0
        for tc in calls:
            if self._cycle_closed():
                self.reject_unexecuted(tc, messages)
                continue
            identity = self._identity(tc)
            name, arguments = tc.function.name, tc.function.arguments
            prepared = None
            try:
                timeout = self._timeout(tc)
                prepared = self._prepare_call(tc)
                kwargs = {"on_done": prepared.finish} if prepared else {}
                tid = runner.submit(name,
                    lambda c=tc, i=identity, p=prepared: self._execute_call(c, i, p, visible_context),
                    metadata=identity, timeout=timeout, **kwargs)
            except (SuspendSignal, LLMUnavailable):
                if prepared:
                    prepared.finish(False)
                raise
            except Exception as exc:
                if prepared:
                    prepared.finish(False)
                self._reject_preparation(tc, messages, exc)
                continue
            dispatched += 1
            messages.append({"role": "tool", "tool_call_id": tc.id,
                             "content": json.dumps({"task_id": tid, "status": runner.check(tid).status})})
        return dispatched

    def _run_batch(self, calls, messages, publish, visible_context=None) -> None:
        if not calls:
            return
        if self._cycle_closed():
            for tc in calls:
                self.reject_unexecuted(tc, messages)
            return
        batch = []
        try:
            self._dispatch_batch(calls, messages, batch, visible_context)
        except AbortSignal:
            # Runner owns submitted calls until actual exit; queued calls were cancelled.
            # Preparation-time control failures are released inside _dispatch_batch.
            batch.clear()
            raise
        finally:
            # Also cover failures while preparing later calls or entering the runner.
            # Submitted calls have already exited; their leases are idempotently finished.
            for call in batch:
                if call.get("on_done"):
                    call["on_done"](False)

    def _dispatch_batch(self, calls, messages, batch, visible_context=None):
        from core.task_runner import get_shared_runner
        from core.session import get_task_context
        for tc in calls:
            identity = self._identity(tc)
            try:
                timeout = self._timeout(tc)
                prepared = self._prepare_call(tc)
            except (SuspendSignal, LLMUnavailable):
                for call in batch:
                    if call.get("on_done"):
                        call["on_done"](False)
                raise
            except Exception as exc:
                self._reject_preparation(tc, messages, exc)
                continue
            batch.append({"id": tc.id, "tool": tc.function.name, "timeout": timeout,
                          **({"on_done": prepared.finish} if prepared else {}),
                          "exec": lambda c=tc, i=identity, p=prepared: self._execute_call(c, i, p, visible_context)})
        outcomes = get_shared_runner().run_sync_batch(batch, context=get_task_context())
        for outcome in outcomes:
            raw = outcome["data"]
            content = _tool_result_payload(raw, success=outcome["success"], error=outcome.get("error"))
            messages.append({"role": "tool", "tool_call_id": outcome["id"],
                             "content": json.dumps(content, ensure_ascii=False)})


class ToolLoopOrchestrator:
    """Turn loop + empty-reply retry + max_turns fallback + final parse."""

    def __init__(self, agent):
        self._agent = agent
        self._log = agent._log
        self._llm = agent._llm
        self._max_tool_turns = agent._max_tool_turns

    @staticmethod
    def _consume_inputs(messages: list[dict], persist: TurnPersistence) -> None:
        """The Web service supplies the boundary hook; lower layers never consume."""
        if persist.enabled:
            from core.session import get_call_context
            callback = get_call_context().get("before_l1_request")
            if callback is not None:
                messages.extend(callback())

    def _chat(self, **kwargs):
        """Select the scoped client immediately before every actual model request."""
        llm = (self._agent._selected_llm(self._layer)
               if hasattr(self._agent, "_selected_llm") else self._llm)
        return llm.chat(**kwargs)

    def _advance_node(self, state, persist, layer):
        """Consume a persisted action result, then open another action or request a report."""
        from core.execution_context import capture_execution, normalize_layer
        scope = capture_execution()
        cycle = scope.decision_cycle if scope else None
        if not cycle or not cycle.node_mode:
            return
        if normalize_layer(layer) != 'l1':
            return  # L1 persists and acknowledges even when a delegated layer acted.
        if cycle.action_pending:
            if scope.action_boundary is None:
                raise RuntimeError('node execution has no rebound action boundary')
            saved_action = cycle.snapshot()
            from core.session import get_session_store
            record = get_session_store().get_call_record(saved_action.get('tool_record_id'))
            call_id = record.get('tool_call_id') if record else None
            if not record:
                raise RuntimeError('settled node action audit is missing; cannot acknowledge or replay')
            if not call_id or not any(message.get('role') == 'tool' and message.get('tool_call_id') == call_id
                                      for message in state.messages):
                # Recovery may have excluded an incomplete assistant/tool pair.
                # The durable action receipt supplies facts without executing the tool again.
                receipt = {'role': 'user', 'content': '[已对账动作结果]\n' + json.dumps({
                    'action_id': saved_action.get('action_id'), 'tool_record_id': saved_action.get('tool_record_id'),
                    'arguments': saved_action.get('arguments'), 'result': saved_action.get('result')},
                    ensure_ascii=False, separators=(',', ':'))}
                state.messages.append(receipt)
                persist.persist_context_notice(receipt)
            boundary = scope.action_boundary(cycle)
            cycle.record_automatic_actions(boundary.get('automatic_actions'))
            status = boundary.get('status')
            if status not in {'continue', 'report', 'stop'}:
                raise ValueError('invalid node action boundary result')
            observation = boundary.get('model_observation')
            if observation is not None:
                message = {'role': 'user', 'content': '[动作后可见观察]\n' + json.dumps(
                    observation, ensure_ascii=False, separators=(',', ':'))}
                state.messages.append(message)
                persist.persist_context_notice(message)
            if status == 'continue':
                cycle.acknowledge_action()
                scope.context.reset_call_counters()
            elif status == 'report':
                cycle.request_report(reason=boundary.get('reason', 'node_changed'),
                    facts=boundary.get('facts') or {}, node_id=boundary.get('node_id'),
                    node_material=boundary.get('node_material'))
            else:
                cycle.stop(boundary.get('reason') or 'node_boundary_error')
        if cycle.reporting and normalize_layer(layer) == 'l1':
            existing = scope.finish_report(None) if scope.finish_report is not None else None
            if existing is not None:
                cycle.finish_report(existing['report'], metadata=existing)
                return
            marker = '[节点结束复盘 ' + str(cycle.snapshot().get('node_id')) + ']'
            if not any(message.get('role') == 'user' and str(message.get('content', '')).startswith(marker)
                       for message in state.messages):
                saved = cycle.snapshot()
                from core.query_context import model_view_node_material
                material = model_view_node_material(saved.get('node_material') or {})
                notice = marker + '\n游戏动作已结束。根据本节点实际事实输出唯一JSON对象，字段为' \
                    'node_id、reasoning、situation、actions、results、lessons_and_gaps、handoff。' \
                    '前六项为字符串；handoff含plans、hypotheses、cautions、learned_item_ids四个字符串数组。' \
                    'reasoning是公开决策说明，四问分别说明处境、实际动作、实际结果、经验与缺口。' \
                    'learned_item_ids仅填本节点实际采用的知识条目ID，未采用则为空；不要用卡牌或遗物名称代替。' \
                    '区分主观判断和事实，未知保持未知。无需再调用游戏动作。\n' + json.dumps({
                        'node_id': saved.get('node_id'), 'reason': saved.get('boundary_reason'),
                        'material': material}, ensure_ascii=False, separators=(',', ':'))
                message = {'role': 'user', 'content': notice}
                state.messages.append(message)
                persist.persist_context_notice(message)

    @staticmethod
    def _finish_node_reply(text):
        from core.execution_context import capture_execution
        scope = capture_execution()
        cycle = scope.decision_cycle if scope else None
        if not cycle or not cycle.node_mode:
            return None
        if not cycle.reporting:
            raise ValueError('node Agent returned before an observed node boundary')
        if scope.finish_report is None:
            raise RuntimeError('node execution has no rebound report handler')
        report = json.loads(text)
        metadata = scope.finish_report(report)
        cycle.finish_report(report, metadata=metadata)
        return cycle.loop_result()

    def run(self, system: str, user: str | list[dict],
            tools: list[dict] | None = None,
            layer: str = "",
            capture_tools: set[str] | None = None,
            history: list[dict] | None = None,
            tools_provider: Callable[[], list[dict]] | None = None,
            empty_reply_retries: int = 0) -> dict:
        self._layer = layer
        messages: list[dict] = [{"role": "system", "content": system}]
        if history:
            messages.extend(history)
        messages.append({"role": "user", "content": user})

        self._log.debug("  ── system ──\n%s", _indent(str(messages[0]["content"]), 4))
        logged_user = (user if isinstance(user, str) else "\n".join(
            p.get("text", "[图片]") for p in user))
        self._log.debug("  ── user ──\n%s", _indent(logged_user, 4))

        from core.session import get_task_context as _get_task_ctx
        from core.checkpoint import (pause_controller as _pause_ctl,
                                     SuspendSignal as _SuspendSignal)
        from core.llm_client import LLMUnavailable
        _ctx_sid, _ctx_task_id = _get_task_ctx()
        _persist_on = bool(_ctx_sid and _ctx_task_id and layer == "l1")
        persist = TurnPersistence(_persist_on, _ctx_sid, _ctx_task_id)
        state = TurnState(messages=messages)
        stream_cb = StreamBridge(
            _ctx_task_id, layer, capture_tools, persist).make_callback(state)
        dispatcher = ToolDispatcher(self._agent, layer, _ctx_task_id, self._log)

        from core.config_loader import get_section as _get_section
        _trunc_cfg = _get_section(
            "runtime", "tool_result_truncate", default={}) or {}

        from itertools import count
        from core.execution_context import current_decision_cycle
        initial_cycle = current_decision_cycle()
        node_mode = bool(initial_cycle and initial_cycle.node_mode)
        turns = count(1) if node_mode else range(1, self._max_tool_turns + 1)
        decision_turns, decision_epoch = 0, None
        for turn in turns:
            from core.execution_context import current_decision_cycle
            cycle = current_decision_cycle()
            self._advance_node(state, persist, layer)
            if cycle and cycle.closed:
                return cycle.loop_result()
            if cycle and cycle.node_mode:
                if cycle.action_pending and layer not in {'l1', 'l0_5_1'}:
                    return cycle.loop_result()
                epoch = (len(cycle.snapshot().get('actions') or []), cycle.reporting)
                if epoch != decision_epoch:
                    decision_epoch, decision_turns = epoch, 0
                decision_turns += 1
                if decision_turns > self._max_tool_turns:
                    raise RuntimeError('node decision tool loop limit reached before a settled action or report')
            _pause_ctl.check(_ctx_task_id)
            _truncate_aged_tool_results(messages, state.turn_boundaries, turn, _trunc_cfg)
            state.turn_boundaries.append(len(messages))
            state.begin_turn()
            self._log.debug("  ── turn %d/%d (messages=%d) ──",
                            turn, self._max_tool_turns, len(messages))
            turn_tools = tools_provider() if tools_provider is not None else tools
            if cycle and cycle.reporting:
                turn_tools = None
            if turn_tools:
                tool_names = [t["function"]["name"] for t in turn_tools]
                self._log.debug("  ── tools: %s ──", ", ".join(tool_names))
            try:
                self._consume_inputs(state.messages, persist)
                resp = self._chat(
                    messages=messages,
                    json_mode=False,
                    tools=turn_tools,
                    stream_callback=stream_cb,
                )
                from core.llm_client import response_metadata
                state.provider_metadata = response_metadata(resp)
            except (_SuspendSignal, LLMUnavailable):
                # Keep an incomplete action-cycle stream marked until TaskService
                # finalizes it for audit and excludes it from model recovery.
                persist.draft_upsert(state, partial=bool(current_decision_cycle()))
                raise
            from core.token_stats import record_usage as _record_usage
            _record_usage(_ctx_task_id, resp.prompt_tokens, resp.completion_tokens,
                          session_id=_ctx_sid)

            if resp.has_tool_calls and self._agent._injector and layer:
                result = self._handle_tool_turn(
                    resp, state, persist, dispatcher, capture_tools, layer)
                if result is not None:
                    if (empty_reply_retries and not (result.get("_error") or result.get("error"))
                            and not str(result.get("reply") or "").strip()):
                        return self._recover_empty_reply(state, persist, stream_cb, capture_tools,
                                                         turn_tools, _ctx_task_id, empty_reply_retries)
                    return result
                continue

            text = resp.text if hasattr(resp, "text") else str(resp)
            if cycle and cycle.node_mode:
                if layer not in {'l1', 'l0_5_1'}:
                    return {'done': True, 'reply': text, 'result': text, '_raw': text}
                try:
                    node_result = self._finish_node_reply(text)
                except (ValueError, TypeError) as error:
                    # One repair request stays in this Agent and cannot send a game action.
                    if getattr(state, 'node_report_repairs', 0):
                        raise ValueError('node report invalid after one correction: ' + str(error)) from error
                    state.node_report_repairs = 1
                    message = {'role': 'user', 'content': '[节点报告修正] ' + str(error) +
                        '。若节点仍在进行，请继续工具决策；若已结束，按节点结束复盘要求只输出合法JSON。'}
                    state.messages.append({'role': 'assistant', 'content': text or ''})
                    state.messages.append(message)
                    persist.persist_context_notice(message)
                    continue
                persist.draft_upsert(state, partial=False, content=text,
                                     reasoning=getattr(resp, 'reasoning', ''))
                return node_result
            if not (text or "").strip():
                if empty_reply_retries:
                    state.messages.append({"role": "assistant", "content": text or ""})
                    return self._recover_empty_reply(state, persist, stream_cb, capture_tools,
                                                     turn_tools, _ctx_task_id, empty_reply_retries)
                state.empty_reply_streak += 1
                if state.empty_reply_streak < _EMPTY_REPLY_LIMIT:
                    self._log.warning(
                        "  ── empty reply (turn %d, streak %d/%d) — injecting continuation ──",
                        turn, state.empty_reply_streak, _EMPTY_REPLY_LIMIT)
                    messages.append({
                        "role": "assistant",
                        "content": "",
                        **({"reasoning_content": resp.reasoning} if getattr(resp, "reasoning", "") else {}),
                    })
                    messages.append({
                        "role": "user",
                        "content": "[系统] 你上一轮输出为空，请继续：调用工具执行，或直接给出最终结论。",
                    })
                    continue
                self._log.warning(
                    "  ── empty reply accepted after %d consecutive empty turns ──",
                    state.empty_reply_streak)
            else:
                state.empty_reply_streak = 0
            persist.draft_upsert(state, partial=False, content=text,
                                 reasoning=getattr(resp, "reasoning", ""))
            self._log.debug("  ── final answer (turn %d, messages=%d) ──\n%s",
                            turn, len(messages), _indent(text[:500], 4))
            return {"done": True, "reply": text, "result": text,
                    "reasoning": state.collected_reasoning(), "_raw": text}

        from core.execution_context import current_decision_cycle
        final_cycle = current_decision_cycle()
        if final_cycle and final_cycle.node_mode:
            raise RuntimeError('node tool loop limit reached before a valid node report')
        result = self._forced_summary(state, persist, stream_cb, capture_tools, _ctx_task_id)
        if (empty_reply_retries and not (result.get("_error") or result.get("error"))
                and not str(result.get("reply") or "").strip()):
            state.messages.append({"role": "assistant", "content": result.get("reply") or ""})
            return self._recover_empty_reply(state, persist, stream_cb, capture_tools,
                                             tools, _ctx_task_id, empty_reply_retries)
        return result

    def _recover_empty_reply(self, state, persist, stream_cb, capture_tools,
                             tools, task_id, attempts):
        """Answer/report-only recovery in the existing transcript; no tool dispatch."""
        from core.checkpoint import pause_controller, SuspendSignal
        from core.llm_client import LLMUnavailable
        from core.session import get_task_context
        from core.token_stats import record_usage
        report_tools = [t for t in (tools or [])
                        if t.get("function", {}).get("name") in (capture_tools or set())]
        for attempt in range(attempts):
            # Complete any capture or rejected tool calls so the next request is valid.
            tail = state.messages[state.turn_msgs_start:]
            answered = {m.get("tool_call_id") for m in tail if m.get("role") == "tool"}
            for message in list(tail):
                if message.get("role") != "assistant":
                    continue
                for call in message.get("tool_calls") or []:
                    if call["id"] not in answered:
                        state.messages.append({"role": "tool", "tool_call_id": call["id"],
                            "content": '{"error":"final reply required; call not executed"}'})
                        answered.add(call["id"])
            state.messages.append({"role": "user", "content":
                "上一轮未给出有效最终回复。请继续，基于已有信息给出明确回复或最终 report；"
                "信息不足也请说明缺口。不要调用普通工具，不要重复已执行操作。"})
            state.begin_turn()
            pause_controller.check(task_id)
            try:
                self._consume_inputs(state.messages, persist)
                resp = self._chat(messages=state.messages, json_mode=False,
                                      tools=report_tools or None, stream_callback=stream_cb)
                pause_controller.check(task_id)
            except (SuspendSignal, LLMUnavailable):
                from core.execution_context import current_decision_cycle
                persist.draft_upsert(state, partial=bool(current_decision_cycle()))
                raise
            record_usage(task_id, resp.prompt_tokens, resp.completion_tokens,
                         session_id=get_task_context()[0])
            message = {"role": "assistant", "content": resp.text or ""}
            from core.llm_client import response_metadata
            state.provider_metadata = response_metadata(resp)
            message.update(state.provider_metadata)
            if resp.reasoning:
                message["reasoning_content"] = resp.reasoning
            if resp.tool_calls:
                message["tool_calls"] = [{"id": tc.id, "type": "function",
                    "function": {"name": tc.function.name, "arguments": tc.function.arguments}}
                    for tc in resp.tool_calls]
            state.messages.append(message)
            persist.draft_upsert(state, partial=False, content=resp.text or "",
                                 reasoning=resp.reasoning, tool_calls=message.get("tool_calls"))
            if not resp.tool_calls and (resp.text or "").strip():
                return {"done": True, "reply": resp.text, "result": resp.text,
                        "reasoning": state.collected_reasoning(), "_raw": resp.text}
            reports = [tc for tc in resp.tool_calls if tc.function.name in (capture_tools or set())]
            if reports and len(reports) == len(resp.tool_calls):
                if len(reports) > 1:
                    self._log.warning("Multiple capture reports (%d); using the last report %s",
                                      len(reports), reports[-1].id)
                result = None
                for report in reports:
                    result = self._capture_record(report)
                if isinstance(result, dict) and isinstance(result.get("reply"), str) and result["reply"].strip():
                    result["_capture_tool"] = reports[-1].function.name
                    return result
            self._log.warning("Empty final reply recovery %d/%d did not produce a reply",
                              attempt + 1, attempts)
        return {"_error": "empty reply after bounded recovery", "reply": "", "reasoning": state.collected_reasoning()}

    def _handle_tool_turn(self, resp, state: TurnState, persist: TurnPersistence,
                          dispatcher: ToolDispatcher, capture_tools, layer):
        tool_names = [tc.function.name for tc in resp.tool_calls]
        self._log.debug("  ├─ tool_calls (%d): %s", len(tool_names), ", ".join(tool_names))
        assistant_msg: dict = {
            "role": "assistant",
            "content": resp.text or None,
            "tool_calls": [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.function.name,
                        "arguments": tc.function.arguments,
                    },
                }
                for tc in resp.tool_calls
            ],
        }
        if resp.reasoning:
            assistant_msg["reasoning_content"] = resp.reasoning
        from core.llm_client import response_metadata
        state.provider_metadata = response_metadata(resp)
        assistant_msg.update(state.provider_metadata)
        from core.agent_context import freeze_visible_context
        model_messages = getattr(resp, "request_messages", None)
        # Alternate/test clients use the supplied messages; production LLMClient
        # returns the actual view after query compaction/provider preparation.
        if not isinstance(model_messages, list):
            model_messages = state.messages
        visible_context = freeze_visible_context([*model_messages, assistant_msg], layer)
        state.messages.append(assistant_msg)
        persist.draft_upsert(state, partial=False,
                             tool_calls=assistant_msg["tool_calls"],
                             content=resp.text or "",
                             reasoning=resp.reasoning)
        dispatcher._message_id = state.draft_id
        dispatcher._stream_turn_id = state.stream_turn_id

        executable_calls = []
        capture_call = None
        capture_count = 0
        from core.execution_context import current_decision_cycle
        cycle = current_decision_cycle()
        action_call = next((tc for tc in resp.tool_calls
                            if cycle and cycle.matches(tc.function.name, tc.function.arguments)), None)
        for tc in resp.tool_calls:
            if action_call is not None and tc is not action_call:
                dispatcher.reject_unexecuted(tc, state.messages,
                                             "An action must be submitted alone")
                continue
            if capture_tools and tc.function.name in capture_tools:
                capture_count += 1
                capture_call = tc
            else:
                if dispatcher.gate(tc, state.messages):
                    executable_calls.append(tc)

        main_calls, batch_calls, async_calls = dispatcher.classify(executable_calls)
        async_dispatched = dispatcher.dispatch(
            main_calls, batch_calls, async_calls, state.messages, visible_context=visible_context)

        if async_dispatched:
            pending_text = (f"[Pending async tasks: {async_dispatched}. "
                            "Use collect_tasks to retrieve results.]")
            state.messages.append({"role": "system", "content": pending_text})

        persist.persist_tool_rows(
            state.messages[state.turn_msgs_start + 1:],
            {tc.id: tc.function.name for tc in resp.tool_calls})
        self._advance_node(state, persist, layer)
        if cycle and cycle.closed:
            return cycle.loop_result()
        if cycle and cycle.node_mode and cycle.action_pending and layer not in {'l1', 'l0_5_1'}:
            return cycle.loop_result()
        if cycle and cycle.reporting and layer not in {'l1', 'l0_5_1'}:
            return cycle.loop_result()
        if capture_call is not None:
            if capture_count > 1:
                self._log.warning("Multiple capture reports (%d); using the last report %s",
                                  capture_count, capture_call.id)
            self._log.debug("  ═══ capture tool '%s' ═══\n%s",
                            capture_call.function.name,
                            _indent(capture_call.function.arguments, 4))
            parsed = None
            for report in resp.tool_calls:
                if report.function.name in capture_tools:
                    parsed = self._capture_record(report)
            if isinstance(parsed, dict):
                parsed["_capture_tool"] = capture_call.function.name
                return parsed
            return {"_raw": capture_call.function.arguments,
                    "_capture_tool": capture_call.function.name}
        return None

    def _capture_record(self, tc):
        """Record report parsing without changing the last-report selection rule."""
        from core.tool_trace import execute_recorded
        try:
            return execute_recorded(tc.function.name, tc.function.arguments,
                lambda: json.loads(tc.function.arguments), tool_call_id=tc.id,
                layer=_event_layer(self._layer))
        except json.JSONDecodeError:
            self._log.warning("capture_tool arguments not valid JSON")
            return None

    def _forced_summary(self, state: TurnState, persist: TurnPersistence,
                        stream_cb, capture_tools, task_id) -> dict:
        from core.checkpoint import SuspendSignal as _SuspendSignal
        from core.llm_client import LLMUnavailable
        self._log.warning("Max tool call turns (%d) exceeded, messages=%d — asking for summary",
                          self._max_tool_turns, len(state.messages))
        try:
            state.messages.append({
                "role": "user",
                "content": "[系统] 你已达到工具调用次数上限，不可以再调用工具。请基于对话中已获取的信息，直接以纯文本形式给出最终答案。",
            })
            state.begin_turn()
            try:
                self._consume_inputs(state.messages, persist)
                resp = self._chat(messages=state.messages, json_mode=False, tools=None,
                                      stream_callback=stream_cb)
            except (_SuspendSignal, LLMUnavailable):
                from core.execution_context import current_decision_cycle
                persist.draft_upsert(state, partial=bool(current_decision_cycle()))
                raise
            from core.token_stats import record_usage as _record_usage
            from core.session import get_task_context
            _record_usage(task_id, resp.prompt_tokens, resp.completion_tokens,
                          session_id=get_task_context()[0])
            from core.llm_client import response_metadata
            state.provider_metadata = response_metadata(resp)
            persist.draft_upsert(state, partial=False, content=resp.text or "",
                                 reasoning=getattr(resp, "reasoning", ""))
            text = resp.text if hasattr(resp, "text") else str(resp)
            self._log.debug("  ── forced summary (messages=%d) ──\n%s",
                            len(state.messages), _indent(text[:800], 4))
            return {"done": True, "reply": text, "result": text,
                    "reasoning": state.collected_reasoning()}
        except (_SuspendSignal, LLMUnavailable):
            raise
        except Exception as e:
            self._log.warning("Final summary call also failed: %s", e)
            return {"_raw": "max_tool_turns", "_error": f"tool call loop exceeded: {e}"}


def _indent(text: str, spaces: int) -> str:
    prefix = " " * spaces
    return prefix + text.replace("\n", "\n" + prefix)
