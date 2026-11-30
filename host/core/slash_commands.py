"""Built-in system commands and their shared completion catalog."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from core.compact import CompactError
from core.llm_client import LLMUnavailable
from core.session import HeadsError, WorkspaceDirty


@dataclass(frozen=True)
class CommandResult:
    name: str
    session_id: str | None
    ok: bool
    message: str
    data: dict = field(default_factory=dict)


@dataclass(frozen=True)
class CommandSpec:
    name: str
    usage: str
    description: str
    handler: Callable


_commands: dict[str, CommandSpec] = {}


def register(spec: CommandSpec) -> None:
    if spec.name in _commands:
        raise ValueError(f"duplicate command: {spec.name}")
    _commands[spec.name] = spec


def list_commands() -> list[dict]:
    return [{"name": s.name, "usage": s.usage, "description": s.description}
            for s in _commands.values()]


def dispatch(text: str, *, store, session_id: str | None,
             compact: Callable | None) -> CommandResult | None:
    text = text.strip()
    if not text.startswith("/"):
        return None
    parts = text[1:].split(maxsplit=1)
    name = parts[0].lower() if parts else ""
    args = parts[1].strip() if len(parts) > 1 else ""
    actual = session_id if session_id and store.get_session(session_id) else None
    spec = _commands.get(name)
    if spec is None:
        choices = "、".join("/" + s["name"] for s in list_commands())
        return CommandResult(name, actual, False, f"未知命令。可用命令：{choices}")
    if actual is None:
        return CommandResult(name, None, False, "没有有效会话，请先选择或创建会话。")
    prefix = (f"当前头「{_current_head(store, actual)['name']}」："
              if name in {"cut", "compact"} else "")
    try:
        return spec.handler(store, actual, args, compact)
    except WorkspaceDirty:
        return CommandResult(name, actual, False,
                             prefix + "工作区忙碌（有未结束任务、排队输入或正在压缩），请稍后重试。")
    except (HeadsError, CompactError, LLMUnavailable) as exc:
        return CommandResult(name, actual, False, prefix + str(exc))


def _current_head(store, sid):
    info = store.list_heads(sid)
    return next(h for h in info["heads"] if h["id"] == info["current_id"])


def _metadata(block):
    return {k: v for k, v in block.items()
            if k not in {"messages_json", "summary_text", "blocks"}} if block else None


def _cut(store, sid, args, compact):
    head = _current_head(store, sid)
    block = store.cut(sid, args or None)
    message = f"当前头「{head['name']}」：" + (
        f"已切块「{block['name']}」" if block else "无新内容")
    return CommandResult("cut", sid, True, message,
                         {"head": head, "block": _metadata(block)})


def _compact(store, sid, args, compact):
    head = _current_head(store, sid)
    if store.is_workspace_dirty(sid):
        raise WorkspaceDirty(sid)
    count = compact(store, sid, args.strip('"').strip())
    summary, _ = store.assemble_l1_context(sid, head["id"])
    message = f"当前头「{head['name']}」：" + (
        f"已压缩 {count} 条消息" if count else "无可压缩的新内容")
    return CommandResult("compact", sid, True, message,
                         {"head": head, "count": count, "summary": summary})


def _head(store, sid, args, compact):
    info = store.list_heads(sid)
    if not args:
        rows = [f"{'●' if h['id'] == info['current_id'] else '○'} "
                f"{h['name']} [{h['id']}]（{len(h['block_ids'])} 块 / {h['open_count']} open）"
                for h in info["heads"]]
        return CommandResult("head", sid, True, "\n".join(rows),
                             {"action": "listed", **info})
    verb = args.split(maxsplit=1)
    if verb[0].lower() == "new":
        if len(verb) < 2 or not verb[1].strip():
            raise HeadsError("用法：/head new <名字>；名字不能为空")
        head = store.create_head(sid, verb[1].strip())
        return CommandResult("head", sid, True, f"已创建并切到头「{head['name']}」",
                             {"action": "created", "head": _metadata(head)})
    matches = [h for h in info["heads"] if h["name"] == args]
    if not matches:
        matches = [h for h in info["heads"] if h["id"].startswith(args)]
    if len(matches) != 1:
        message = "未找到对应头" if not matches else (
            "名字或 ID 前缀有歧义，请使用唯一 ID：\n" +
            "\n".join(f"{h['name']} [{h['id']}]" for h in matches))
        return CommandResult("head", sid, False, message, {"candidates": matches})
    head = matches[0]
    return CommandResult("head", sid, True,
                         f"已选择头「{head['name']}」，下次普通消息执行时切换。",
                         {"action": "selected", "head": head})


register(CommandSpec("compact", "/compact [方向]", "压缩实际当前头的上下文", _compact))
register(CommandSpec("cut", "/cut [名字]", "封口实际当前头的新增消息", _cut))
def _role(store, sid, args, compact):
    if not args:
        role = store.get_llm_role(sid)
        label = role or "配置默认"
        return CommandResult("role", sid, True, f"当前会话 role：{label}。下次 L1 请求生效。",
                             {"role": role})
    saved = store.set_llm_role(sid, args)
    label = saved["role"] or "配置默认"
    return CommandResult("role", sid, True, f"已保存 role：{label}。下次 L1 请求生效。", saved)


register(CommandSpec("head", "/head [名字或ID前缀] | /head new <名字>",
                     "列出头、选择待切换头或新建头", _head))
register(CommandSpec("role", "/role [名字|default]", "查看或设置当前会话的主 Agent role", _role))
