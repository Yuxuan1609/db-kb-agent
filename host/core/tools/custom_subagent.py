"""custom_subagent — one-shot tasks or opt-in, session-owned in-memory conversations.

子 Agent 只处理主 Agent 提交的问题（可显式保留历史、无领域节点注入），
可用工具包含基础文件/终端工具（terminal + read_file/write_file/grep/edit）及宿主双挂载的插件工具。复用 SubAgent（sub_registry）
与现有注册函数，零重复实现。
"""
from __future__ import annotations
import json
import logging
import threading
import uuid

from core.tools.registry import PreparedCall

logger = logging.getLogger(__name__)

_SUB_TOOLS = {"terminal", "read_file", "write_file", "grep", "edit"}
_sub_tools_initialized = False
_history_lock = threading.RLock()
_histories: dict[str, dict] = {}


def _prepare_custom(args, context=None):
    from core.session import get_task_context, get_session_store, get_call_context
    from core.task_runner import validate_timeout
    if not isinstance(args, dict) or not isinstance(args.get("query"), str) or not args["query"].strip():
        raise ValueError("query required")
    validate_timeout(args.get("timeout"))
    if "max_turns" in args and (type(args["max_turns"]) is not int or args["max_turns"] < 1):
        raise ValueError("max_turns must be a positive integer")
    if "keep_alive" in args and not isinstance(args["keep_alive"], bool):
        raise ValueError("keep_alive must be boolean")
    agent_id = args.get("agent_id")
    if "agent_id" in args and (not isinstance(agent_id, str) or not agent_id.strip()):
        raise ValueError("agent_id must be a nonempty string")
    if agent_id and args.get("keep_alive") is False:
        raise ValueError("agent_id conflicts with keep_alive=false")
    if not agent_id and not args.get("keep_alive"):
        return PreparedCall()
    sid, _ = get_task_context()
    store = get_session_store()
    if not sid or store.get_session(sid) is None:
        raise ValueError("persistent custom_subagent requires a valid session")
    with _history_lock:
        fresh = not agent_id
        if fresh:
            agent_id = "agent_" + uuid.uuid4().hex
            record = {"agent_id": agent_id, "session_id": sid, "messages": [], "role": None,
                      "source": {k: v for k, v in get_call_context().items()
                                 if k in {"head_id", "head_name", "layer", "parent_task_id"}},
                      "deleted": False, "lease": None}
            _histories[agent_id] = record
        else:
            record = _histories.get(agent_id)
            if record is None or record["session_id"] != sid or record["deleted"]:
                raise ValueError("agent_id not found in this session (or process restarted)")
            if record["lease"] is not None:
                raise ValueError("agent is busy; wait for the current execution to finish")
        lease = object()
        record["lease"] = lease

    def finish(success):
        with _history_lock:
            if record["lease"] is not lease:
                return
            record["lease"] = None
            if record["deleted"] or (fresh and not success):
                _histories.pop(agent_id, None)
    prepared = PreparedCall(record, finish)
    # Do not hold the history lock during DB reads: delete_session takes DB then history.
    try:
        if store.get_session(sid) is None:
            raise ValueError("source session was deleted")
    except BaseException:
        prepared.finish(False)
        raise
    return prepared


def discard_session_agents(session_id: str) -> None:
    """Drop idle session histories; active calls finish before releasing theirs."""
    with _history_lock:
        for agent_id, record in list(_histories.items()):
            if record["session_id"] == session_id:
                record["deleted"] = True
                if record["lease"] is None:
                    _histories.pop(agent_id, None)

_SUB_SYSTEM = (
    "你是主 Agent 委派的子 Agent。处理当前委派；若上下文包含此前对话，沿用已有调查和工具结果。\n"
    "历史中的中断或未知结果不代表成功；涉及副作用时先核查实际状态，不盲目重复执行。\n"
    "可用工具：\n"
    "- terminal：执行 shell 命令\n"
    "- read_file：读取文件内容\n"
    "- write_file：写入/追加文件内容\n"
    "- grep：正则搜索文件内容\n"
    "- edit：传入 start_line/end_line/new_content 按行号替换，无需传旧文本；"
    "批量用 edits，所有范围先从同一修改前文件圈选再统一替换，增删不使同批行号漂移；"
    "重复文本仅修改选中位置，越界或重叠整批不写入；跨次调用需使用当前文件行号。\n"
    "- 已挂载的业务插件工具（如 db_kb_* 系列知识库读取、检索、源码探测与受控修订工具）：以当前传入的 tools 定义为准。\n"
    "内部工具同步执行，不返回 task_id；不要传 sync=false。\n"
    "处理 Catalog 分片时，先核对分片任务书。主代理串行模式由主代理亲自处理；若收到这种任务，"
    "将模式不符报告给主代理。允许子代理并行时，只处理分配给你的分片。"
    "有 TODO.md 时按本片清单逐批读取、保存草稿和证据位置，完成后提交一次并报告缺口。\n"
    "完成任务后用纯文本输出最终结论。"
)

CUSTOM_SUBAGENT_SCHEMA = {
    "type": "function",
    "function": {
        "name": "custom_subagent",
        "description": (
            "委派独立子任务，默认一次性。keep_alive=true 创建进程内持续代理；"
            "后续用 agent_id+query 续接，同 session 可跨头，忙时拒绝，重启失效。"
            "可用工具包含 terminal + 文件读写（read_file/write_file/grep/edit）及宿主双挂载的插件工具（如 db_kb_* 系列）。"
            "适合需要多步 shell/文件操作的独立子任务。"
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "要子 Agent 执行的任务描述（自然语言，自包含）",
                },
                "role": {
                    "type": "string",
                    "description": "新建省略用 custom_subagent 配置；续接省略沿用上次 role，显式指定后续也沿用；不继承主 Agent role",
                },
                "keep_alive": {"type": "boolean", "description": "新建时显式 true 保留历史，首次失败废弃；默认 false 一次性"},
                "agent_id": {"type": "string", "description": "此前成功创建的代理 ID；续接时与新 query 一起传入，不可与 keep_alive=false 同用"},
                "max_turns": {"type": "integer", "minimum": 1,
                              "description": "本次委派的工具循环回合数；省略使用所选role的subagent_max_turns，再回退100；不是token上限"},
                "timeout": {"type": "number", "exclusiveMinimum": 0,
                            "description": "宿主任务超时秒数；省略用工具配置，当前默认2400秒"},
                "sync": {
                    "type": "boolean",
                    "description": "true=等待最终结果（默认）；false=后台执行并返回 task_id，由 collect_tasks 领取",
                },
            },
            "required": ["query"],
            "additionalProperties": False,
        },
    },
}


def register_custom_subagent(registry):
    registry.register(
        "custom_subagent",
        CUSTOM_SUBAGENT_SCHEMA,
        _custom_subagent_handler,
        toolset="core",
        sync=True,
        tool_spec="primary",
        prepare_fn=_prepare_custom,
    )


def _ensure_sub_tools():
    """确保固定工具集已注册到 sub 实例。隔离后 sub 看不见主表，
    terminal/read_file/grep/edit/write_file 缺失时补注册到 sub。
    sub 与 main 均可注册 write_file。幂等执行，不覆盖既有实现。"""
    global _sub_tools_initialized
    if _sub_tools_initialized:
        return
    from core.tools.sub_registry import sub_registry
    registered = {d["function"]["name"]
                  for d in sub_registry.get_definitions()}
    if "terminal" not in registered:
        from core.tools.terminal_tool import register_terminal_tool
        register_terminal_tool(sub_registry)
    if "read_file" not in registered:
        from core.tools.file_tools import register_read_file
        register_read_file(sub_registry)
    if "write_file" not in registered:
        from core.tools.file_tools import register_write_file
        register_write_file(sub_registry)
    if "grep" not in registered:
        from core.tools.file_tools import register_grep
        register_grep(sub_registry)
    if "edit" not in registered:
        from core.tools.file_tools import register_edit
        register_edit(sub_registry)
    _sub_tools_initialized = True


def _custom_subagent_handler(args: dict | None = None, prepared_call=None, **kwargs) -> str:
    query = (args or {}).get("query", "")
    if not query:
        return json.dumps({"error": "query required"})
    owned, success = prepared_call is None, False
    try:
        if owned:
            prepared_call = _prepare_custom(args or {})
        record = prepared_call.state
        from core.llm_factory import build_llm_client
        from core.config_loader import get_llm_role, get_section
        from core.tools.sub_registry import SubAgent, sub_registry

        _ensure_sub_tools()
        from core.config_loader import resolve_explicit_role
        requested = (args or {}).get("role")
        requested = requested or (record["role"] if record else None)
        selected = resolve_explicit_role(requested, "custom_subagent") if requested else get_llm_role("custom_subagent")
        llm = build_llm_client(temperature=0.1, role=selected)
        turns = (args or {}).get("max_turns", get_section(selected + "_llm", "subagent_max_turns", default=100))
        if type(turns) is not int or turns < 1:
            raise ValueError("subagent_max_turns must be a positive integer")
        if record is not None:
            record["role"] = selected
        from core.tools.sub_registry import subagent_schemas
        from core.plugin_registry import get_plugin_tool_names
        allowed_sub_tools = _SUB_TOOLS | get_plugin_tool_names()
        tools = subagent_schemas(sub_registry.get_definitions(allowed_sub_tools))
        from core.tools.file_tools import describe_working_directory
        for tool in tools:
            if tool["function"]["name"] == "terminal":
                tool["function"]["description"] += "\n" + describe_working_directory()
        agent = SubAgent("custom", llm)
        result = agent.run(_SUB_SYSTEM, query, tools=tools, max_turns=turns,
                           empty_reply_retries=2,
                           **({"history": record["messages"]} if record is not None else {}))
        success = not bool(result.get("error"))
        return json.dumps({
            "content": result["content"],
            "tool_results": result["tool_results"],
            "turns": result["turns"],
            "finish_reason": result.get("finish_reason"),
            "role": selected,
            **({"agent_id": record["agent_id"]} if record is not None and success else {}),
            **({"error": result["error"]} if result.get("error") else {}),
        }, ensure_ascii=False)
    except Exception as e:
        from core.checkpoint import SuspendSignal
        from core.llm_client import LLMUnavailable
        if isinstance(e, (SuspendSignal, LLMUnavailable)):
            raise
        logger.exception("custom_subagent failed")
        return json.dumps({"error": str(e)})
    finally:
        if owned and prepared_call is not None:
            prepared_call.finish(success)
