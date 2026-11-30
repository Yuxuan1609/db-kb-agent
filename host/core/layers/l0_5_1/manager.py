from __future__ import annotations
import logging
from typing import Any
from core.layers.base import LayerManager, LayerAgent
from core.layer_message import LayerMessage

logger = logging.getLogger("l0_5_1")


def _read_enabled_snippets(session_id: str, anchor: str) -> str:
    """该 session 启用且锚点匹配的 snippet 全文按名序拼接；缺失文件跳过。
    snippet 目录 = <session home>/.cognitive/snippets。"""
    if not session_id:
        return ""
    from core.prompt_loader import (
        PromptMissingError, read_snippet, snippets_dir)
    from core.prompt_snippets import enabled_names
    d = snippets_dir(session_id)
    parts = []
    for name in enabled_names(session_id, anchor):
        try:
            parts.append(read_snippet(name, dir=d))
        except (PromptMissingError, OSError, UnicodeDecodeError) as e:
            logger.warning("skip snippet %s: %s", name, e)
            continue
    return "\n\n".join(parts)


class L1Agent(LayerAgent):
    """L1 主控 Agent — 单层主控编排与工具循环。

    System prompt 承载主控职责说明、基础工具规则与启用的 system snippets。
    User prompt 承载当前任务、工作目录、插件动态上下文、当前输入与对话历史。
    最终输出直接以纯文本流式回复。
    """

    MAX_LOOPS = 1

    def __init__(self, llm_client, philosophy=None,
                 knowledge_stores: dict | None = None):
        super().__init__(llm_client, logger)
        self._philosophy = philosophy

    def _build_system_prompt(self, static_context: str = "",
                              session_id: str = "") -> str:
        """Build system prompt: L1 identity + base prompt + tool guidance + snippets."""
        extra = f"\n{static_context}\n" if static_context else ""
        from core.prompt_loader import get_prompt
        from core.layers.base import _TOOL_RULES, _LAYER_CRITERION_L1
        prose = get_prompt("l1")
        snippets = _read_enabled_snippets(session_id, "system")
        appendix = f"\n[附加指引]\n{snippets}" if snippets else ""
        return (
            f"## 主控 Agent 职责\n"
            f"- L1（你）：{_LAYER_CRITERION_L1}。\n\n"
            f"{prose}\n{_TOOL_RULES}\n"
            f"本次最多 {self._max_tool_turns} 轮工具调用；达到上限后将要求基于已有信息总结。\n"
            f"{extra}"
            f"{appendix}"
        )

    def _build_user_context(self, state: dict, meta: str = "",
                            session_id: str = "") -> str:
        """Build user prompt body: task input (meta) + plugin context + home + current + history."""
        current = state.get("current", "")
        history = state.get("history", "")

        task_section = f"[任务]\n{meta}\n\n" if meta else ""

        from core.plugin_registry import collect_plugin_prompt_context
        plugin_ctx = collect_plugin_prompt_context(session_id)
        plugin_section = f"{plugin_ctx}\n\n" if plugin_ctx else ""

        from core.tools.file_tools import describe_working_directory
        home_section = describe_working_directory(session_id)
        snippets = _read_enabled_snippets(session_id, "user")
        snippet_section = f"[附加上下文]\n{snippets}\n\n" if snippets else ""
        return (
            f"{task_section}"
            f"{plugin_section}"
            f"{home_section}"
            f"{snippet_section}"
            f"[当前局面]\n{current}\n\n"
            f"[对局历史]\n{history or '（无）'}"
        )

    def decide(self, meta: str, state: dict, history: list,
               tools: list[dict] | None = None, layer: str = "l1",
               session_id: str = "") -> dict:
        """Single decision step for L1 tool loop."""
        system = self._build_system_prompt(session_id=session_id)
        user = self._build_user_context(state, meta=meta, session_id=session_id)

        from core.attachments import model_user_content
        user = model_user_content(user, state.get("attachments", []))

        base_tools = self._get_tools(layer) or []
        self._log.debug("  tools: %s", [t["function"]["name"] for t in base_tools])
        result = self._call_llm(
            system, user, tools=base_tools or None,
            layer=layer,
            history=state.get("history_messages"),
            tools_provider=lambda: self._get_tools(layer) or [],
        )
        if not result.get("done"):
            raw = result.get("_raw") or result.get("result") or result.get("reply") or ""
            if raw:
                return {"done": True, "result": str(raw), "reasoning": "direct reply", "queries": []}
        return result


class L0_5_1Manager(LayerManager):
    """L1 主控 Manager — wraps L1Agent."""

    def __init__(self, philosophy=None, auxiliary_llm=None,
                 downstream: LayerManager | None = None,
                 upward=None, downward=None,
                 knowledge_stores: dict | None = None):
        super().__init__("l0_5_1", downstream=None, upward=upward, downward=downward)
        self._philosophy = philosophy
        self._agent = L1Agent(auxiliary_llm, philosophy=philosophy,
                              knowledge_stores=knowledge_stores) if auxiliary_llm else None
        self._l1_notify: dict | None = None

    def query(self, msg: LayerMessage | Any, trace_id: str = "") -> None:
        self._l1_notify = None
        obs, trace_id = self._unwrap_obs(msg, upward=self._upward, trace_id=trace_id)
        meta = obs.meta

        if self._agent is None:
            logger.warning("L1Agent not initialized (no auxiliary_llm), skipping")
            self._l1_notify = {"done": False, "reasoning": "no agent"}
            return

        state = dict(obs.state or {})

        from core.round_tree import DecisionNode, get_round_history, push_node, pop_node
        l1_node = DecisionNode(layer="l0_5_1", query=meta, result="", reasoning="")
        push_node(l1_node)
        try:
            logger.debug("── L1 decide ──")
            tools = self._agent._get_tools("l1") if self._agent else None
            result = self._agent.decide(
                meta=meta, state=state, history=[],
                tools=tools, layer="l1",
                session_id=(obs.session or {}).get("id", ""),
            )
            logger.debug("  result: done=%s result=%s",
                         result.get("done"), str(result.get("result", ""))[:2000])

            l1_node.result = result.get("result", "")
            l1_node.reasoning = result.get("reasoning", "")
        finally:
            pop_node()
        get_round_history().push(l1_node)

        self._l1_notify = {
            "done": result.get("done", False),
            "result": result.get("result", ""),
            "reasoning": result.get("reasoning", ""),
        }

    def notify(self, msg: LayerMessage | Any = None, trace_id: str = "") -> dict:
        """Return L1's latest decision notify payload for Executor.collect_notify()."""
        return dict(self._l1_notify or {})
