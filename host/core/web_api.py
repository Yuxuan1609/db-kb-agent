"""FastAPI app factory — REST + SSE for the web frontend.

Thin routes over SessionStore / TaskService / monitor / event_bus.
No business logic here.
"""
from __future__ import annotations
import asyncio
import json
from datetime import datetime
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request, Response, Query
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from core.event_bus import has_queue, wait_for as wait_for_events

_STATIC_DIR = Path(__file__).resolve().parent.parent / "web" / "static"
_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config.yaml"

_SSE_WAIT_TIMEOUT = 25.0
_SSE_MAX_IDLE_SECONDS = 1800.0
# queue 已关闭、不会再有新事件的状态 —— SSE 收到后即终态关流
_TERMINAL_STATUSES = {"done", "error", "cancelled", "paused", "failed_resumable", "superseded"}


def _get_store():
    from core.session import get_session_store
    return get_session_store()


def _get_service():
    from core.task_service import get_task_service
    return get_task_service()


def _strip_block(block: dict) -> dict:
    return {k: v for k, v in block.items() if k != "messages_json"}


def _store_call(fn, *args, **kwargs):
    from core.session import HeadsError, WorkspaceDirty
    try:
        return fn(*args, **kwargs)
    except WorkspaceDirty as e:
        raise HTTPException(409, str(e))
    except HeadsError as e:
        raise HTTPException(400, str(e))


def _require_head(store, session_id: str, head_id: str) -> dict:
    heads = store.list_heads(session_id)
    if head_id not in {h["id"] for h in heads["heads"]}:
        raise HTTPException(404, "head not found")
    return heads


def _require_block(store, session_id: str, block_id: str) -> None:
    if block_id not in {b["id"] for b in store.list_blocks(session_id)}:
        raise HTTPException(404, "block not found")


class CreateSessionRequest(BaseModel):
    name: str = ""


class QaConfigRequest(BaseModel):
    enabled: bool
    timeout: float = Field(default=300, gt=0, allow_inf_nan=False)


class SessionRoleRequest(BaseModel):
    role: str = ""


class QaAnswerRequest(BaseModel):
    answer: str = Field(min_length=1)


class SubmitMessageRequest(BaseModel):
    session_id: str | None = None
    content: str
    head_id: str | None = None
    attachments: list[str] = Field(default_factory=list)


class CreateHeadRequest(BaseModel):
    name: str
    block_ids: list[str] | None = None


class ArrangeHeadRequest(BaseModel):
    block_ids: list[str]


class CutRequest(BaseModel):
    name: str | None = None


class PatchBlockRequest(BaseModel):
    name: str | None = None
    description: str | None = None


class EditQueuedRequest(BaseModel):
    content: str


class RollbackRequest(BaseModel):
    head_id: str = ""
    task_id: str


class SaveLlmConfigRequest(BaseModel):
    text: str


class CompactConfigRequest(BaseModel):
    compact_max_input_tokens: int = Field(gt=0, strict=True)


class SaveLlmAssignmentRequest(BaseModel):
    assignments: dict[str, str]  # role 名；空字符串 = 移除该键（回落缺省）


_TOOL_CONSUMERS = ("compact", "custom_subagent")
_KNOWN_CONSUMERS = frozenset(
    ("l1", "default_tool") + _TOOL_CONSUMERS)


def _merge_assignment_text(text: str, assignments: dict[str, str], *,
                           section: str = "llm_assignment") -> str:
    """文本级合并 config.yaml 的 llm_assignment 节（保留注释与其他节）。

    assignments: {consumer: role}；role 空字符串 = 删除该键。
    节不存在时追加到文件末尾。
    """
    import re
    lines = text.splitlines()
    start = next((i for i, l in enumerate(lines)
                  if re.match(rf"^{re.escape(section)}\s*:", l)), None)
    key_re = re.compile(r"^(\s+)([A-Za-z_][\w-]*)\s*:")
    if start is None:
        block = [f"{section}:"] + [f"  {k}: {v}" for k, v in
                                       assignments.items() if v]
        return text.rstrip("\n") + "\n" + "\n".join(block) + "\n"
    end = start + 1
    while end < len(lines) and (lines[end].startswith((" ", "\t"))
                                or not lines[end].strip()):
        end += 1
    body = lines[start + 1:end]
    # Existing inline mappings are normalized only for the edited section.
    if lines[start].split(":", 1)[1].strip().startswith("{"):
        import yaml
        existing = yaml.safe_load(text).get(section) or {}
        for key, value in assignments.items():
            if value:
                existing[key] = yaml.safe_load(value)
            else:
                existing.pop(key, None)
        block = yaml.safe_dump({section: existing}, allow_unicode=True, sort_keys=False).rstrip("\n")
        return "\n".join(lines[:start] + [block] + lines[end:]) + "\n"
    out_body: list[str] = []
    pending = dict(assignments)
    last_key_idx = -1
    for line in body:
        m = key_re.match(line)
        if m and m.group(2) in pending:
            role = pending.pop(m.group(2))
            if role:
                out_body.append(f"{m.group(1)}{m.group(2)}: {role}")
                last_key_idx = len(out_body) - 1
            continue  # role 空 → 删除该键
        out_body.append(line)
        if m:
            last_key_idx = len(out_body) - 1
    new_lines = [f"  {k}: {v}" for k, v in pending.items() if v]
    if new_lines:
        out_body[last_key_idx + 1:last_key_idx + 1] = new_lines
    return "\n".join(lines[:start + 1] + out_body + lines[end:]) + "\n"


class TestLlmRequest(BaseModel):
    role: str = "main"
    text: str = ""  # 未保存的 config 原文；空则用 config.yaml 现值


class UpdateSessionKbRequest(BaseModel):
    kb_expose: list[str] | None = None  # None=暴露全部可用库


class UpdateSessionHomeRequest(BaseModel):
    path: str  # 空串 = 重置为缺省


class CreateKbRequest(BaseModel):
    name: str


class SnippetStateItem(BaseModel):
    enabled: bool = False
    anchor: str = "system"


class PutSnippetsRequest(BaseModel):
    snippets: dict[str, SnippetStateItem]


class CreateSnippetRequest(BaseModel):
    name: str


class CreatePinRequest(BaseModel):
    layer: str
    name: str


class PatchPinRequest(BaseModel):
    content: str | None = None
    enabled: bool | None = None


def _pins_dir_checked(session_id: str, layer: str) -> Path:
    """session 404 预检 + layer 校验（400）后的全局 pin 目录。"""
    if _get_store().get_session(session_id) is None:
        raise HTTPException(404, "session not found")
    from core import prompt_loader
    try:
        return prompt_loader.pins_dir(layer)
    except ValueError:
        raise HTTPException(400, f"invalid layer: {layer}")


def _pin_file(d: Path, name: str) -> Path:
    """pin 文件路径；name 非法（_safe_name）→ 400。"""
    from core import prompt_loader
    try:
        safe = prompt_loader._safe_name(name)
    except prompt_loader.PromptMissingError as e:
        raise HTTPException(400, str(e))
    return d / (safe + ".md")


def _session_token_usage(store, session_id: str) -> dict:
    from core.config_loader import get_section
    from core.llm_client import estimate_tokens

    runtime = get_section("runtime", default={}) or {}
    context_limit = int(runtime.get("context_limit", 1_000_000) or 1_000_000)
    compact_ratio = float(runtime.get("compact_trigger_ratio", 0.7) or 0.7)

    summary, messages = store.assemble_l1_context(session_id)
    estimated_context_tokens = estimate_tokens(summary) + sum(
        estimate_tokens(m.get("content", ""))
        + estimate_tokens(m.get("reasoning") or "")
        + estimate_tokens(m.get("extra") or "")
        for m in messages
    )

    records = store.list_llm_records(session_id=session_id)
    done_records = [r for r in records if r.get("status") == "done"]
    total_prompt = sum(int(r.get("prompt_tokens") or 0) for r in done_records)
    total_completion = sum(int(r.get("completion_tokens") or 0) for r in done_records)
    main_records = [
        r for r in done_records
        if r.get("layer") in ("l1", "l0_5_1", None) and not r.get("background_task_id")
    ]
    last_main = main_records[-1] if main_records else None
    last_prompt = int((last_main or {}).get("prompt_tokens") or 0)
    last_completion = int((last_main or {}).get("completion_tokens") or 0)

    if last_main and not (summary and len(messages) == 0) and last_prompt > 0:
        context_tokens = last_prompt + last_completion
        context_source = "measured"
    else:
        context_tokens = estimated_context_tokens
        context_source = "estimated"

    return {
        "context_tokens": context_tokens,
        "estimated_context_tokens": estimated_context_tokens,
        "context_source": context_source,
        "context_limit": context_limit,
        "compact_trigger_ratio": compact_ratio,
        "last_prompt_tokens": last_prompt,
        "last_completion_tokens": last_completion,
        "total_prompt_tokens": total_prompt,
        "total_completion_tokens": total_completion,
        "total_tokens": total_prompt + total_completion,
        "call_count": len(done_records),
    }


def _snippets_view(session_id: str | None) -> dict:
    from core import prompt_loader, prompt_snippets
    if not session_id:
        return {"snippets": []}
    state = prompt_snippets.get_session_snippets(session_id)
    d = prompt_loader.snippets_dir(session_id)
    return {"snippets": [
        {"name": f["name"], "size": f["size"], "mtime": f["mtime"],
         "enabled": state.get(f["name"], {}).get("enabled", False),
         "anchor": state.get(f["name"], {}).get("anchor", "system")}
        for f in prompt_loader.list_snippets(dir=d)]}


def create_app() -> FastAPI:
    app = FastAPI(title="Cognitive Agent")

    @app.middleware("http")
    async def revalidate_assets(request: Request, call_next):
        asset = request.url.path == "/" or (request.url.path.startswith("/static/")
                    and request.url.path.endswith((".html", ".js", ".css")))
        if asset and "if-none-match" in request.headers:
            # ETag takes precedence over date validators, including same-second edits.
            request.scope["headers"] = [(k, v) for k, v in request.scope["headers"]
                                        if k.lower() != b"if-modified-since"]
        response = await call_next(request)
        if asset:
            response.headers["Cache-Control"] = "no-cache"
        return response

    @app.get("/")
    def index():
        return FileResponse(str(_STATIC_DIR / "index.html"))

    @app.get("/api/sessions")
    def list_sessions():
        import core.session as session_mod
        return {"sessions": _get_store().list_sessions(include_closed=False),
                "active_id": session_mod.get_active_session()}

    @app.post("/api/sessions", status_code=201)
    def create_session(req: CreateSessionRequest):
        store = _get_store()
        name = req.name.strip() or f"Session {datetime.now().strftime('%H:%M')}"
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        from core.config_loader import get_paths
        log_dir = get_paths()["log_dir"] / "interaction" / stamp
        log_dir.mkdir(parents=True, exist_ok=True)
        s = store.create_session(name, log_dir=str(log_dir))
        from core.layers.logging_setup import register_session_log_dir
        register_session_log_dir(s["id"], log_dir)
        _get_service().activate(s["id"])  # 新建即绑定 active
        return s

    @app.post("/api/sessions/{session_id}/activate")
    def activate_session(session_id: str):
        if not _get_service().activate(session_id):
            raise HTTPException(404, "session not found")
        return {"ok": True, "active_id": session_id}

    @app.get("/api/sessions/{session_id}")
    def get_session(session_id: str):
        s = _get_store().get_session(session_id)
        if s is None:
            raise HTTPException(404, "session not found")
        return {**s, "token_usage": _session_token_usage(_get_store(), session_id)}

    @app.delete("/api/sessions/{session_id}")
    def delete_session(session_id: str):
        store = _get_store()
        if store.get_session(session_id) is None:
            raise HTTPException(404, "session not found")
        _get_service().unbind_if_active(session_id)
        store.delete_session(session_id)
        return {"ok": True}

    # Dedicated QA transport, scoped to the originating session and question.
    @app.get("/api/sessions/{session_id}/qa/config")
    def get_qa_config(session_id: str):
        try:
            return _get_store().get_qa_config(session_id)
        except KeyError:
            raise HTTPException(404, "session not found")

    @app.get("/api/sessions/{session_id}/llm-role")
    def get_session_llm_role(session_id: str):
        try:
            return {"role": _get_store().get_llm_role(session_id), "effective": "next_l1_request"}
        except KeyError:
            raise HTTPException(404, "session not found")

    @app.put("/api/sessions/{session_id}/llm-role")
    def set_session_llm_role(session_id: str, req: SessionRoleRequest):
        try:
            return _get_store().set_llm_role(session_id, req.role)
        except KeyError:
            raise HTTPException(404, "session not found")

    @app.put("/api/sessions/{session_id}/qa/config")
    def set_qa_config(session_id: str, req: QaConfigRequest):
        try:
            return _get_store().set_qa_config(session_id, req.enabled, req.timeout)
        except KeyError:
            raise HTTPException(404, "session not found")

    @app.get("/api/sessions/{session_id}/qa/questions")
    def list_qa_questions(session_id: str):
        get_qa_config(session_id)  # also validates ownership still exists
        return {"questions": _get_store().list_qa_questions(session_id)}

    @app.post("/api/sessions/{session_id}/qa/questions/{question_id}/answer")
    def answer_qa_question(session_id: str, question_id: str, req: QaAnswerRequest):
        store = _get_store()
        get_qa_config(session_id)
        if store.get_qa_question(session_id, question_id) is None:
            raise HTTPException(404, "question not found in session")
        try:
            accepted = store.finish_qa_question(session_id, question_id, "answered", req.answer)
        except ValueError as exc:
            raise HTTPException(400, str(exc))
        if not accepted:
            raise HTTPException(409, "question is already closed or expired")
        return {"ok": True}

    # ── 基底 prompts ──
    @app.get("/api/prompts")
    def list_prompts():
        from core.prompt_loader import list_prompts as enumerate_prompts
        return enumerate_prompts()

    @app.get("/api/prompts/{name}")
    def read_prompt(name: str):
        from core.prompt_loader import list_prompts, get_prompt, PromptMissingError
        if name not in {row["name"] for row in list_prompts()}:
            raise HTTPException(404, "unknown base prompt")
        try:
            return {"name": name, "content": get_prompt(name)}
        except PromptMissingError as exc:
            raise HTTPException(404, str(exc))

    @app.patch("/api/sessions/{session_id}/home")
    def update_session_home(session_id: str, req: UpdateSessionHomeRequest):
        store = _get_store()
        if store.get_session(session_id) is None:
            raise HTTPException(404, "session not found")
        raw = req.path.strip()
        home = str(Path(raw).expanduser().resolve()) if raw else ""
        store.update_session(session_id, home_directory=home)
        return {"ok": True, "home_directory": home}

    @app.get("/api/sessions/{session_id}/messages")
    def get_messages(session_id: str, limit: int | None = None,
                     head_id: str | None = None, before: int | None = Query(None, ge=0)):
        store = _get_store()
        if store.get_session(session_id) is None:
            raise HTTPException(404, "session not found")
        if head_id is not None:
            _require_head(store, session_id, head_id)
        summary, messages = store.assemble_l1_context(session_id, head_id)
        latest_message_id = max((m["id"] for m in messages if isinstance(m.get("id"), int)), default=0)
        total = len(messages)
        end = min(before, total) if before is not None else total
        start = max(0, end - limit) if limit is not None and limit > 0 else (end if limit is not None else 0)
        messages = messages[start:end]
        rows: list[dict] = []
        if summary and (before is None or start == 0):
            rows.append({"id": "summary", "role": "system",
                         "content": "[此前对话摘要]\n" + summary})
        rows.extend(messages)
        return {"messages": rows, "has_more": start > 0, "next_before": start if start else None,
                "total": total, "head_id": head_id or store.get_session(session_id)["current_head_id"],
                "latest_message_id": latest_message_id}

    # ── context heads / blocks ──
    @app.get("/api/sessions/{session_id}/heads")
    def list_heads(session_id: str):
        store = _get_store()
        if store.get_session(session_id) is None:
            raise HTTPException(404, "session not found")
        return store.list_heads(session_id)

    @app.post("/api/sessions/{session_id}/heads", status_code=201)
    def create_head(session_id: str, req: CreateHeadRequest):
        store = _get_store()
        if store.get_session(session_id) is None:
            raise HTTPException(404, "session not found")
        if not req.name.strip():
            raise HTTPException(400, "head name must not be empty")
        head = _store_call(store.create_head, session_id, req.name,
                           req.block_ids)
        if "blocks" in head:
            head["blocks"] = [_strip_block(b) for b in head["blocks"]]
        return head

    @app.put("/api/sessions/{session_id}/heads/{head_id}/blocks")
    def arrange_head(session_id: str, head_id: str, req: ArrangeHeadRequest,
                     response: Response):
        store = _get_store()
        if store.get_session(session_id) is None:
            raise HTTPException(404, "session not found")
        _require_head(store, session_id, head_id)
        result = _store_call(store.arrange_head, session_id, head_id,
                             req.block_ids)
        if result.get("created_new_head"):
            response.status_code = 201
            if "blocks" in result:
                result["blocks"] = [_strip_block(b)
                                    for b in result["blocks"]]
        return result

    @app.delete("/api/sessions/{session_id}/heads/{head_id}")
    def delete_head(session_id: str, head_id: str):
        store = _get_store()
        if store.get_session(session_id) is None:
            raise HTTPException(404, "session not found")
        heads = _require_head(store, session_id, head_id)
        if head_id == heads["current_id"]:
            raise HTTPException(409, "cannot delete current head")
        _store_call(store.delete_head, session_id, head_id)
        return {"ok": True}

    @app.post("/api/sessions/{session_id}/cut")
    def cut(session_id: str, req: CutRequest):
        store = _get_store()
        if store.get_session(session_id) is None:
            raise HTTPException(404, "session not found")
        block = _store_call(store.cut, session_id, req.name)
        return {"block": _strip_block(block) if block else None}

    @app.get("/api/sessions/{session_id}/blocks")
    def list_blocks(session_id: str):
        store = _get_store()
        if store.get_session(session_id) is None:
            raise HTTPException(404, "session not found")
        return {"blocks": store.list_blocks(session_id)}

    @app.patch("/api/sessions/{session_id}/blocks/{block_id}")
    def patch_block(session_id: str, block_id: str, req: PatchBlockRequest):
        store = _get_store()
        if store.get_session(session_id) is None:
            raise HTTPException(404, "session not found")
        _require_block(store, session_id, block_id)
        block = _store_call(store.update_block_meta, session_id, block_id,
                            req.name, req.description)
        return _strip_block(block)

    @app.delete("/api/sessions/{session_id}/blocks/{block_id}")
    def delete_block(session_id: str, block_id: str):
        store = _get_store()
        if store.get_session(session_id) is None:
            raise HTTPException(404, "session not found")
        _require_block(store, session_id, block_id)
        return _store_call(store.delete_block, session_id, block_id)

    @app.get("/api/sessions/{session_id}/tasks")
    def get_tasks(session_id: str):
        store = _get_store()
        if store.get_session(session_id) is None:
            raise HTTPException(404, "session not found")
        from core.monitor import task_list
        return {"tasks": task_list(session_id)}

    # ── prompt snippets（文件化：<home>/.cognitive/snippets/*.md） ──
    @app.get("/api/sessions/{session_id}/snippets")
    def get_session_snippets(session_id: str):
        if _get_store().get_session(session_id) is None:
            raise HTTPException(404, "session not found")
        from core import prompt_loader, prompt_snippets
        state = prompt_snippets.get_session_snippets(session_id)
        d = prompt_loader.snippets_dir(session_id)
        rows = []
        for f in prompt_loader.list_snippets(dir=d):
            try:
                content = prompt_loader.read_snippet(f["name"], dir=d)
            except (prompt_loader.PromptMissingError, OSError,
                    UnicodeDecodeError):
                content = ""
            rows.append({
                "name": f["name"],
                "path": f".cognitive/snippets/{f['name']}.md",
                "enabled": state.get(f["name"], {}).get("enabled", False),
                "anchor": state.get(f["name"], {}).get("anchor", "system"),
                "size": f["size"],
                "content": content,
            })
        return {"snippets": rows, "snippets_dir": str(d)}

    @app.post("/api/sessions/{session_id}/snippets", status_code=201)
    def create_session_snippet(session_id: str, req: CreateSnippetRequest):
        if _get_store().get_session(session_id) is None:
            raise HTTPException(404, "session not found")
        from core import prompt_loader
        try:
            path = prompt_loader.create_snippet(
                req.name, dir=prompt_loader.snippets_dir(session_id))
        except ValueError as e:
            raise HTTPException(400, str(e))
        return {"ok": True, "name": path.stem,
                "path": f".cognitive/snippets/{path.name}"}

    @app.put("/api/sessions/{session_id}/snippets")
    def put_snippets(session_id: str, req: PutSnippetsRequest):
        if _get_store().get_session(session_id) is None:
            raise HTTPException(404, "session not found")
        from core import prompt_snippets
        try:
            prompt_snippets.set_session_snippets(
                session_id,
                {n: s.model_dump() for n, s in req.snippets.items()})
        except ValueError as e:
            raise HTTPException(400, str(e))
        return _snippets_view(session_id)

    # ── submit / task detail / actions ──
    @app.get("/api/commands")
    def command_catalog():
        from core.slash_commands import list_commands
        return list_commands()

    @app.post("/api/sessions/{session_id}/uploads", status_code=201)
    async def upload_file(session_id: str, request: Request, filename: str = Query(min_length=1)):
        from core.attachments import save_upload
        try:
            return await save_upload(session_id, filename, request.stream())
        except KeyError as exc:
            raise HTTPException(404, "session not found") from exc
        except (ValueError, OSError) as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/messages", status_code=201)
    def submit_message(req: SubmitMessageRequest):
        content = req.content.strip()
        if not content and not req.attachments:
            raise HTTPException(400, "content or attachments required")
        svc = _get_service()
        try:
            task_id = svc.submit(req.session_id, content, head_id=req.head_id,
                                 **({"attachments": req.attachments} if req.attachments else {}))
        except (ValueError, OSError) as exc:
            raise HTTPException(400, str(exc)) from exc
        from core.slash_commands import CommandResult
        if isinstance(task_id, CommandResult):
            return {"task_id": None, "session_id": task_id.session_id,
                    "command": {"name": task_id.name, "ok": task_id.ok,
                                "message": task_id.message, "data": task_id.data}}
        # 任务行执行时才落库；排队期间 session_id 由 service 反查（池内条目）
        return {"task_id": task_id,
                "session_id": req.session_id or svc.session_of(task_id)}

    @app.post("/api/sessions/{session_id}/rollback")
    def rollback_task(session_id: str, req: RollbackRequest):
        s = _get_store().get_session(session_id)
        if s is None:
            raise HTTPException(404, "session not found")
        try:
            return _get_service().rollback(session_id, req.head_id or s["current_head_id"], req.task_id)
        except KeyError as exc:
            raise HTTPException(404, "session not found") from exc
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/api/async-tasks")
    def list_async_tasks(status: str | None = None, session_id: str | None = None,
                         offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=200)):
        from dataclasses import asdict
        from core.task_runner import get_shared_runner
        rows = []
        runner = get_shared_runner()
        for task in runner.list_tasks(status=status, session_id=session_id):
            row = asdict(task)
            row["result_summary"] = str(row.pop("result"))[:500]
            row["metadata"].pop("progress_events", None)
            rows.append(row)
        rows.sort(key=lambda row: row["created_at"], reverse=True)
        return {"tasks": rows[offset:offset + limit], "total": len(rows), "offset": offset,
                "limit": limit, "retention_seconds": runner.retention_seconds,
                "cleanup_interval": runner.cleanup_interval}

    @app.get("/api/tool-calls")
    def list_tool_calls(session_id: str | None = None, task_id: str | None = None,
                        background_task_id: str | None = None,
                        offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=200),
                        task_ids: str | None = None):
        from core.tool_trace import list_call_records
        return list_call_records(session_id, task_id, background_task_id, offset, limit,
                                 task_ids=task_ids.split(",") if task_ids else None)

    @app.get("/api/tool-calls/{record_id}")
    def get_tool_call(record_id: str, field: str = Query("arguments", pattern="^(arguments|result)$"),
                      offset: int = Query(0, ge=0), limit: int = Query(50000, ge=1, le=100000)):
        from core.tool_trace import get_call_record
        record = get_call_record(record_id)
        if record is None:
            raise HTTPException(404, "调用详情不可用（尚未记录、已过期或服务已重启）")
        raw = record.get(field + "_json")
        value = json.loads(raw) if raw is not None else None
        content = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, indent=2)
        summary = {k: v for k, v in record.items() if k not in ("arguments_json", "result_json")}
        return {"call": summary, "field": field, "text": content[offset:offset + limit],
                "total_chars": len(content), "offset": offset,
                "next_offset": offset + limit if offset + limit < len(content) else None}

    @app.get("/api/async-tasks/{task_id}")
    def get_async_task(task_id: str):
        from dataclasses import asdict
        from core.task_runner import get_shared_runner
        task = get_shared_runner().check(task_id)
        if task is None:
            raise HTTPException(404, "task not found")
        return {"task": asdict(task)}

    @app.post("/api/async-tasks/{task_id}/cancel")
    def cancel_async_task(task_id: str):
        from dataclasses import asdict
        from core.task_runner import get_shared_runner
        runner = get_shared_runner()
        if runner.check(task_id) is None:
            raise HTTPException(404, "task not found")
        accepted = runner.cancel(task_id)
        return {"ok": accepted, "task": asdict(runner.check(task_id))}

    @app.post("/api/tasks/{task_id}/pause")
    def pause_task(task_id: str):
        if not _get_service().pause(task_id):
            raise HTTPException(409, "task not running")
        return {"ok": True}

    @app.post("/api/tasks/{task_id}/abort")
    def abort_task(task_id: str):
        if not _get_service().abort(task_id):
            raise HTTPException(409, "task not running")
        return {"ok": True}

    # ── input queue (queued tasks: view/edit/revoke) ──
    @app.get("/api/sessions/{session_id}/queue")
    def list_queue(session_id: str):
        if _get_store().get_session(session_id) is None:
            raise HTTPException(404, "session not found")
        items = _get_service().list_queued(session_id)
        return {"items": [{k: it[k] for k in
                           ("input_id", "task_id", "kind", "content",
                            "enqueued_at") if k in it}
                          for it in items]}

    @app.patch("/api/tasks/{task_id}")
    def edit_queued_task(task_id: str, req: EditQueuedRequest):
        if not _get_service().edit_queued(task_id, req.content):
            raise HTTPException(409, "task not queued")
        return {"ok": True}

    @app.post("/api/tasks/{task_id}/revoke")
    def revoke_queued_task(task_id: str):
        if not _get_service().revoke_queued(task_id):
            raise HTTPException(409, "task not queued")
        return {"ok": True}

    # ── SSE events ──
    @app.get("/api/tasks/{task_id}/events")
    async def task_events(task_id: str, request: Request):
        # 排队任务尚未落库（执行时才建行），凭事件队列存在放行
        if _get_store().get_task(task_id) is None and not has_queue(task_id):
            raise HTTPException(404, "task not found")

        async def gen():
            last_seq = 0
            last_event_id = request.headers.get("last-event-id")
            if last_event_id:
                try:
                    last_seq = int(last_event_id)
                except ValueError:
                    last_seq = 0
            idle = 0.0
            while True:
                events, closed = await asyncio.to_thread(
                    wait_for_events, task_id, last_seq, _SSE_WAIT_TIMEOUT)
                terminal = False
                for e in events:
                    last_seq = e["seq"]
                    yield (
                        f"id: {e['seq']}\n"
                        f"event: {e['type']}\n"
                        f"data: {json.dumps(e['data'], ensure_ascii=False)}\n\n"
                    )
                    if (e["type"] == "status"
                            and e["data"].get("status") in _TERMINAL_STATUSES):
                        terminal = True
                if closed and not events and not has_queue(task_id):
                    yield 'event: replay_unavailable\ndata: {"reason":"expired_or_removed"}\n\n'
                    return
                if terminal or (closed and not events):
                    return
                if events:
                    idle = 0.0
                else:
                    yield ": keepalive\n\n"
                    idle += _SSE_WAIT_TIMEOUT
                    if idle >= _SSE_MAX_IDLE_SECONDS:
                        return
                if await request.is_disconnected():
                    return

        return StreamingResponse(gen(), media_type="text/event-stream")

    # ── trace ──
    @app.get("/api/sessions/{session_id}/trace")
    def get_trace(session_id: str, task_id: str = "", lines: int = 50):
        store = _get_store()
        session = store.get_session(session_id)
        if session is None:
            raise HTTPException(404, "session not found")
        result: dict = {"task": None, "sub_tasks": [],
                        "decision_tree": [], "logs": {}}
        if task_id:
            from core.monitor import task_detail, task_list
            task = task_detail(task_id)
            if task is None or task.get("session_id") != session_id:
                raise HTTPException(404, "task not found")
            result["task"] = task
            result["sub_tasks"] = task_list(session_id, parent_task_id=task_id)
        from core.monitor import decision_tree, log_tail
        result["decision_tree"] = [
            n.to_dict() for n in decision_tree(session_id)]
        if task_id:
            result["event_replay_available"] = has_queue(task_id)
            from core.token_stats import get_usage, has_usage
            result["usage"] = get_usage(task_id) if has_usage(task_id) else None
            from core.config_loader import get_section
            result["context_limit"] = get_section(
                "runtime", default={}).get("context_limit", 1000000)
        log_dir = session.get("log_dir") or ""
        result["logs"] = {
            layer: log_tail(log_dir, layer, lines=lines)
            for layer in ("l0_5_1", "executor")
        }
        return result

    # Global compact limit: persist one scalar, apply to the next compact call.
    @app.get("/api/runtime/compact-config")
    def get_compact_config():
        from core.config_loader import get_section
        return {"compact_max_input_tokens": get_section(
            "runtime", "compact_max_input_tokens", default=850000)}

    @app.put("/api/runtime/compact-config")
    def set_compact_config(req: CompactConfigRequest):
        import os
        import tempfile
        import yaml
        from core import config_loader
        original = _CONFIG_PATH.read_text(encoding="utf-8")
        try:
            parsed = yaml.safe_load(original)
            if not isinstance(parsed, dict) or not isinstance(parsed.get("runtime", {}), dict):
                raise ValueError("runtime 必须是配置对象")
            updated = _merge_assignment_text(original, {
                "compact_max_input_tokens": str(req.compact_max_input_tokens),
            }, section="runtime")
            expected = dict(parsed)
            expected["runtime"] = dict(parsed.get("runtime", {}),
                                       compact_max_input_tokens=req.compact_max_input_tokens)
            if yaml.safe_load(updated) != expected:
                raise ValueError("无法仅更新压缩上限，请检查 runtime 配置格式")
        except (yaml.YAMLError, ValueError) as exc:
            raise HTTPException(400, str(exc))
        fd, name = tempfile.mkstemp(dir=_CONFIG_PATH.parent, suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(updated)
                f.flush()
                os.fsync(f.fileno())
            Path(name).replace(_CONFIG_PATH)
        finally:
            Path(name).unlink(missing_ok=True)
        config_loader._config = expected
        config_loader._config_path = _CONFIG_PATH
        return {"compact_max_input_tokens": req.compact_max_input_tokens,
                "note": "已保存全局压缩上限，下次压缩生效"}

    # ── LLM 配置（路由到 config.yaml 原文） ──
    @app.get("/api/llm/config")
    def get_llm_config():
        return {"text": _CONFIG_PATH.read_text(encoding="utf-8")}

    @app.post("/api/llm/config")
    def save_llm_config(req: SaveLlmConfigRequest):
        import yaml
        try:
            parsed = yaml.safe_load(req.text)
        except yaml.YAMLError as e:
            raise HTTPException(400, f"YAML 解析失败: {e}")
        if not isinstance(parsed, dict) or "main_llm" not in parsed:
            raise HTTPException(400, "配置必须包含 main_llm 节")
        tmp = _CONFIG_PATH.with_suffix(".yaml.tmp")
        tmp.write_text(req.text, encoding="utf-8")
        tmp.replace(_CONFIG_PATH)
        return {"ok": True, "note": "sub-agent 立即生效；主链/Executor 需重启"}

    # ── LLM role 分配（结构化编辑 config.yaml llm_assignment 节） ──
    @app.get("/api/llm/assignment")
    def get_llm_assignment():
        from core.config_loader import load_config, get_llm_role, get_section
        cfg = load_config()
        roles = sorted(k[:-4] for k in cfg
                       if isinstance(k, str) and k.endswith("_llm"))
        assign = get_section("llm_assignment", default={}) or {}
        consumers = [{"name": n, "kind": "layer", "role": get_llm_role(n),
                      "explicit": n in assign}
                     for n in ("l1",)]
        consumers.append({"name": "default_tool", "kind": "default",
                          "role": str(assign.get("default_tool") or "auxiliary"),
                          "explicit": "default_tool" in assign})
        consumers += [{"name": n, "kind": "tool", "role": get_llm_role(n),
                       "explicit": n in assign} for n in _TOOL_CONSUMERS]
        return {"roles": roles, "consumers": consumers}

    @app.post("/api/llm/assignment")
    def save_llm_assignment(req: SaveLlmAssignmentRequest):
        import yaml
        unknown = set(req.assignments) - _KNOWN_CONSUMERS
        if unknown:
            raise HTTPException(400, f"未知消费者: {sorted(unknown)}")
        raw = yaml.safe_load(_CONFIG_PATH.read_text(encoding="utf-8")) or {}
        roles = {k[:-4] for k in raw
                 if isinstance(k, str) and k.endswith("_llm")}
        for role in req.assignments.values():
            if role and role not in roles:
                raise HTTPException(400, f"未知 role: {role}（可用: {sorted(roles)}，读自 {_CONFIG_PATH}）")
        text = _merge_assignment_text(
            _CONFIG_PATH.read_text(encoding="utf-8"), req.assignments)
        try:
            yaml.safe_load(text)
        except yaml.YAMLError as e:
            raise HTTPException(500, f"合并后 YAML 非法: {e}")
        tmp = _CONFIG_PATH.with_suffix(".yaml.tmp")
        tmp.write_text(text, encoding="utf-8")
        tmp.replace(_CONFIG_PATH)
        from core import config_loader
        config_loader._config = None  # 使新分配对工具立即生效
        return {"ok": True, "note": "工具立即生效；层/Executor 需重启"}

    @app.post("/api/llm/test")
    def test_llm(req: TestLlmRequest):
        import time
        import yaml
        try:
            if req.text.strip():
                raw = yaml.safe_load(req.text)
                if not isinstance(raw, dict):
                    raise HTTPException(400, "配置文本不是有效的 YAML 字典")
            else:
                raw = yaml.safe_load(_CONFIG_PATH.read_text(encoding="utf-8"))
        except yaml.YAMLError as e:
            raise HTTPException(400, f"YAML 解析失败: {e}")
        from core.llm_factory import _build_from_raw
        try:
            llm = _build_from_raw(raw, role=req.role)
        except Exception as e:
            return {"ok": False, "error": f"client 构建失败: {e}"}
        start = time.time()
        try:
            resp = llm.chat(
                messages=[{"role": "user", "content": "ping，请回复 ok"}],
                **({} if getattr(getattr(llm, "_client", None), "protocol", None) == "google" else {"max_tokens": 16}))
        except Exception as e:
            return {"ok": False, "model": llm.model,
                    "latency_ms": int((time.time() - start) * 1000),
                    "error": str(e)[:500]}
        return {"ok": True, "model": llm.model,
                "latency_ms": int((time.time() - start) * 1000),
                "reply": (resp.text or "")[:100],
                "prompt_tokens": resp.prompt_tokens,
                "completion_tokens": resp.completion_tokens}

    from core.plugin_registry import mount_plugin_web_routes
    mount_plugin_web_routes(app)

    app.mount("/static", StaticFiles(directory=str(_STATIC_DIR)), name="static")
    return app
