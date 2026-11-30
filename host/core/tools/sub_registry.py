"""Sub ToolRegistry + SubAgent base class for sub-agent tasks.

Two independent ToolRegistry instances (separate _entries, real isolation):
  - main           (ToolRegistry("main"))  — Agent tools (L1/L2/L3)
  - sub_registry   (ToolRegistry("sub"))   — Sub-Agent internal tools

SubAgent is a lightweight tool-loop agent:
  - No capture_tools (LLM stops calling tools = done)
  - No downward comm / layer routing
  - No LayerInjector (tools come from sub_registry directly)
"""
from __future__ import annotations
from core.llm_client import response_metadata
import copy
import json
import logging
from core.tools.registry import ToolRegistry

sub_registry = ToolRegistry("sub")
_SYNC_NOTE = "内部工具同步执行，不返回 task_id。"


def subagent_schemas(schemas: list[dict]) -> list[dict]:
    """Copy schemas for a SubAgent. Does not mutate the registry originals."""
    copied = copy.deepcopy(schemas)
    for schema in copied:
        props = schema.get("function", {}).get("parameters", {}).get("properties", {})
        props.pop("sync", None)
        description = schema.get("function", {}).get("description", "")
        if _SYNC_NOTE not in description:
            schema["function"]["description"] = (description + "\n" + _SYNC_NOTE).strip()
    return copied


class SubAgent:
    def __init__(self, name: str, llm_client):
        self._name = name
        self._llm = llm_client
        self._log = logging.getLogger(f"subagent.{name}")

    def run(self, system: str, user: str,
            tools: list[dict] | None = None,
            max_turns: int = 100, on_progress=None,
            empty_reply_retries: int = 0, history: list[dict] | None = None) -> dict:
        """Run one turn, optionally appending to an exclusively owned conversation."""
        messages = history if history is not None else []
        if not messages:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": user})
        try:
            from core.execution_context import independent_scene
            from core.session import call_scope, get_call_context
            with independent_scene(), call_scope({**get_call_context(), "agent": self._name}):
                return self._run(messages, tools, max_turns, on_progress, empty_reply_retries)
        except BaseException as exc:
            # A cancelled multi-tool reply must remain a valid message sequence.
            pending = {}
            for message in messages:
                if message["role"] == "assistant":
                    pending = {tc["id"]: tc for tc in message.get("tool_calls", [])}
                elif message["role"] == "tool":
                    pending.pop(message["tool_call_id"], None)
            for call_id in pending:
                messages.append({"role": "tool", "tool_call_id": call_id,
                                 "content": json.dumps({"error": "execution interrupted; result unknown or tool not executed; inspect state before retrying"})})
            messages.append({"role": "system", "content":
                             f"Previous execution interrupted ({type(exc).__name__}); completed tool results remain valid. Do not automatically repeat side effects."})
            raise

    def _run(self, messages, tools, max_turns, on_progress, empty_reply_retries):
        """Execute sub-agent task.

        Returns: {"content": str, "tool_results": [...], "turns": int, "finish_reason": str}
          - content: LLM final text output (when no tool_calls) or forced summary after max_turns
          - tool_results: list of {tool, args, result} per tool call
          - turns: main turns plus optional recovery calls (enabled mode includes forced summary)
          - empty_reply_retries: opt-in answer-only recovery; exhausted -> error/finish_reason=empty_reply
          - finish_reason: stop for a normal final answer, max_turns for forced summary
        """
        from core.session import report_tool_progress, get_task_context
        from core.checkpoint import pause_controller
        on_progress = on_progress or report_tool_progress
        self._log.info("SubAgent[%s] starting, max_turns=%d", self._name, max_turns)
        tool_results: list[dict] = []

        def finish(resp, turns, reason):
            retries = 0
            while empty_reply_retries and (not (resp.text or "").strip() or resp.tool_calls):
                if retries >= empty_reply_retries:
                    return {"content": "", "tool_results": tool_results, "turns": turns + retries,
                            "finish_reason": "empty_reply", "error": "empty reply after bounded recovery"}
                # Recovery is answer-only; never dispatch fresh side effects.
                messages.append({"role": "assistant", "content": resp.text or "", **response_metadata(resp)})
                messages.append({"role": "user", "content":
                    "上一轮未给出有效最终回复。请继续，基于已有信息给出明确回复；"
                    "信息不足也请说明缺口。不要再调用工具，不要重复已执行操作。"})
                pause_controller.check(get_task_context()[1])
                retries += 1
                on_progress({"phase": "progress", "action": "empty_reply_retry", "attempt": retries})
                resp = self._llm.chat(messages=messages, tools=None)
                pause_controller.check(get_task_context()[1])
            messages.append({"role": "assistant", "content": resp.text or "", **response_metadata(resp)})
            return {"content": resp.text or "", "tool_results": tool_results,
                    "turns": turns + retries, "finish_reason": reason}

        for turn in range(1, max_turns + 1):
            pause_controller.check(get_task_context()[1])
            resp = self._llm.chat(messages=messages, tools=tools)
            pause_controller.check(get_task_context()[1])

            if not resp.tool_calls:
                self._log.info("SubAgent[%s] finished, turns=%d", self._name, turn)
                return finish(resp, turn, "stop")

            messages.append({
                "role": "assistant",
                **response_metadata(resp),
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
            })

            for tc in resp.tool_calls:
                admission_error = None
                entry = sub_registry.resolve_entry(tc.function.name)
                try:
                    raw_args = json.loads(tc.function.arguments)
                except json.JSONDecodeError as exc:
                    raw_args = {}
                    if entry and entry.validate_args:
                        from core.tools.contracts import ToolArgumentError
                        admission_error = ToolArgumentError(f"Invalid JSON arguments: {exc}").payload
                self._log.debug("SubAgent[%s] dispatching tool=%s", self._name, tc.function.name)
                from core.tool_trace import execute_recorded
                def execute():
                    if admission_error:
                        return json.dumps(admission_error, ensure_ascii=False)
                    if isinstance(raw_args, dict) and raw_args.get("sync") is False:
                        payload = {"error": "内部工具不支持 sync=false，不会返回 task_id"}
                        if entry and entry.validate_args:
                            payload["error_code"] = "invalid_argument"
                        return json.dumps(payload, ensure_ascii=False)
                    return sub_registry.dispatch(tc.function.name, raw_args)
                result_str = execute_recorded(tc.function.name, raw_args,
                    execute,
                    tool_call_id=tc.id, agent=self._name)
                try:
                    result_data = json.loads(result_str) if isinstance(result_str, str) else result_str
                except json.JSONDecodeError:
                    result_data = {"raw": result_str}
                tool_results.append({
                    "tool": tc.function.name,
                    "args": raw_args,
                    "result": result_data,
                })
                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": result_str if isinstance(result_str, str) else json.dumps(result_str),
                })
                on_progress({"phase": "progress", "turn": turn, "action": tc.function.name})

        self._log.warning("SubAgent[%s] max_turns=%d exceeded, forcing summary", self._name, max_turns)
        summary_instruction = {
            "role": "system",
            "content": "达调用上限，基于已有信息给出最终答案",
        }
        messages.append(summary_instruction)
        try:
            pause_controller.check(get_task_context()[1])
            resp = self._llm.chat(messages=messages, tools=None)
            pause_controller.check(get_task_context()[1])
            return finish(resp, max_turns + (1 if empty_reply_retries else 0), "max_turns")
        finally:
            messages.remove(summary_instruction)
