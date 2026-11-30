from __future__ import annotations
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, Callable

from core.layer_message import LayerMessage
from core.layers.comm import UpwardComm, DownwardComm
from core.layers.tool_loop import (  # noqa: F401 — re-export for tests
    CaptureStreamExtractor, ToolLoopOrchestrator,
    _event_layer, _truncate_reasoning, _truncate_aged_tool_results,
    _REASONING_MAX, _REASONING_HEAD, _REASONING_TAIL, _DRAFT_FLUSH_CHARS,
    _indent,
)


_TOOL_RULES = (
    "## 工具调用规则\n"
    "- 只调用当前 tools 列表中的工具，参数按 schema 填写；未提供的工具不能调用。\n"
    "- 外层工具默认同步等待实际退出；schema 含 sync 时，sync=false 返回 task_id 后在后台继续。"
    "子代理内部工具同步执行，不返回 task_id。record_learning、kb_fill_gap 默认异步。"
    "强制同步的工具不能改成异步；同轮调用是否并行由工具执行策略决定。\n"
    "- 异步结果不自动注入、不唤起下一轮；check_task 在 task 字段中返回目标任务的状态、错误和摘要，"
    "collect_tasks 不传 task_ids 列本 session 摘要，传 task_ids 读取已完成任务的完整结果，"
    "可重复读取；未完成不阻塞。两种查询均立即同步返回，不传 sync，不会创建后台查询任务。"
    "需要依据后台结果形成结论时，先领取完整结果，不能只凭状态或摘要判断。\n"
    "- 同 session 可跨父任务、跨头领取，核对来源头；不同 session 隔离。"
    "父任务结束不终止后台任务，未取得成功结果不能宣称完成。\n"
    "- timeout 为正数秒，可覆盖工具默认值；从实际执行计时，超时请求协作取消，退出前仍占槽。\n"
    "- 支持 role 的委派工具默认省略该参数，使用目标代理的配置；有明确需要时才指定已知的配置角色名，"
    "不要猜测角色名或其模型能力。role 是模型配置选择，不是提示词身份；"
    "覆盖仅影响本次目标代理，不自动向更下层继承，主 Agent 的 session role 也不自动传给子代理。\n"
    "- grep 的 count 只表示已返回条数；truncated=true 表示结果不完整，应缩小路径或搜索条件继续查询，"
    "不能据此声称已完整扫描。区分工具错误与正常无结果。\n"
    "- 依赖前序结果的调用分轮执行。多个子代理共用文件访问，由主代理明确分工、"
    "路径和输出，避免互相覆盖；不假设存在文件隔离或自动冲突解决。\n"
    "- Web session 开启且 tools 提供 ask_user 时，可直接经独立 QA 通道向用户提问，"
    "无需逐层转述；等待受 timeout 和所属执行生命周期约束。未启用时不要调用。\n"
)

# 三层认知架构判据（不含「（你）」标注；各 manager 在本层条目上自行加）
_LAYER_CRITERION_L1 = "管理行为准则，负责顶层任务拆解与最终决策"
_LAYER_CRITERION_L2 = (
    "管理概率性知识卡片，负责相关知识检索与技能调度。"
    "可调用环境允许的工具执行具体操作。"
)
_LAYER_CRITERION_L3 = (
    "管理 SKILL.md 技能，负责标准化流程执行。"
    "可调用环境允许的工具执行具体操作。"
)


@dataclass
class CaptureToolDef:
    """Declarative definition of a capture tool for Agent decide()."""
    name: str
    description: str
    done: bool
    schema: dict

    def to_openai_tool(self) -> dict:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.schema,
            },
        }


class LayerAgent(ABC):
    """Common base for all layer LLM agents.

    _call_llm() delegates to ToolLoopOrchestrator (multi-turn tool loop).
    Output is always a parsed JSON dict.
    """

    def __init__(self, llm_client, log: logging.Logger):
        self._llm = llm_client
        self._log = log
        self._injector = None
        self._context = None
        from core.config_loader import get_section
        self._max_tool_turns = get_section('runtime', default={}).get('max_tool_turns', 100)

    def set_injector(self, injector):
        """Attach a LayerInjector for tool calling capability."""
        self._injector = injector

    def set_context(self, ctx) -> None:
        self._context = ctx

    def _get_tools(self, layer: str) -> list[dict] | None:
        """Return tools for the given layer, filtered by per-layer allowlist
        (tools.yaml → injector) then per-env policy (ctx → AgentContext)."""
        if self._injector is None:
            return None
        getter = getattr(self._injector, "get_tools_for_layer", None)
        if getter is None:
            return None
        tools = getter(layer)
        if not tools:
            return None
        from core.execution_context import effective_agent_context
        ctx = effective_agent_context(getattr(self, '_context', None))
        if ctx is not None:
            tools = ctx.resolve(tools)
        return tools if tools else None

    def _selected_llm(self, layer: str):
        from core.config_loader import get_llm_role
        from core.llm_client import current_role
        from core.llm_factory import build_llm_client
        override = current_role(layer) or current_role(getattr(self, "name", ""))
        if not override or override == get_llm_role(layer):
            return self._llm
        # Read/write the role and client as one pair: concurrent sessions may differ.
        cached = getattr(self, "_role_client", None)
        if cached and cached[0] == override:
            return cached[1]
        client = build_llm_client(role=override, temperature=self._llm.temperature)
        self._role_client = (override, client)
        return client

    def _call_llm(self, system: str, user: str | list[dict],
                  tools: list[dict] | None = None,
                  layer: str = "",
                  capture_tools: set[str] | None = None,
                  history: list[dict] | None = None,
                  tools_provider: Callable[[], list[dict]] | None = None,
                  empty_reply_retries: int = 0) -> dict:
        """Call LLM via ToolLoopOrchestrator. schema 参数已删除。"""
        from core.execution_context import append_prompt_fragments
        system, user = append_prompt_fragments(system, user, layer)
        return ToolLoopOrchestrator(self).run(
            system, user, tools=tools, layer=layer,
            capture_tools=capture_tools, history=history,
            tools_provider=tools_provider, empty_reply_retries=empty_reply_retries)

    @abstractmethod
    def decide(self, **kwargs) -> dict:
        """Single decision step — called once by Manager.query()."""
        ...


class LayerManager(ABC):
    """Abstract base for all layer Manager agents."""

    def __init__(self, name: str, downstream: LayerManager | None = None,
                 upward: UpwardComm | None = None,
                 downward: DownwardComm | None = None):
        self.name = name
        self._downstream = downstream
        self._upward = upward or UpwardComm(name)
        self._downward = downward or DownwardComm(name)

    @abstractmethod
    def notify(self) -> Any:
        ...

    def query(self, msg: LayerMessage | Any, trace_id: str = "") -> None:
        if isinstance(msg, LayerMessage):
            data = self._upward.receive(msg)
            if not trace_id:
                trace_id = msg.trace_id
        else:
            data = msg

        if self._downstream:
            q_msg = self._downward.wrap_query(
                payload=data,
                source=self.name,
                target=self._downstream.name,
                trace_id=trace_id,
            )
            self._downstream.query(q_msg, trace_id)

    @staticmethod
    def _unwrap_obs(msg: LayerMessage | Any, upward=None, trace_id: str = "") -> tuple:
        from core.types import TaskObservation
        if isinstance(msg, LayerMessage):
            data = upward.receive(msg) if upward else msg.payload
            if not trace_id:
                trace_id = msg.trace_id
        else:
            data = msg
        if isinstance(data, dict):
            data = TaskObservation(**data)
        return data, trace_id

    def collect_notify(self) -> dict:
        result: dict = {}
        result[self.name] = self.notify()
        if self._downstream:
            result.update(self._downstream.collect_notify())
        return result
