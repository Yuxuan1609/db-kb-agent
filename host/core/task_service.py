"""Shared task lifecycle for interactive and structured experimental input.

Owns admission, observation/history assembly, execution snapshots, persistence,
pause/cancellation and event queues. All top-level chain calls use Executor.

Lifecycle: submit → 输入池排队（per-session 串行，不落任务行）→ 执行起点
落库建任务行（running）→ 终态。pause 仅作用于 running；排队条目可
revoke/edit，撤销无痕（无任务行残留）。paused/failed/interrupted 任务留在盘上，
同 session 下次执行时 supersede 并继承 checkpoints。
"""
from __future__ import annotations
import json
import copy
import logging
import threading
import uuid
from datetime import datetime

from core.checkpoint import pause_controller, SuspendSignal, CancelSignal
from core.compact import CompactError, compact_history
from core.config_loader import get_section
from core.event_bus import open_queue, close_queue, read as read_events, publish
from core.input_pool import get_input_pool
from core.llm_client import LLMUnavailable, estimate_tokens
from core.runtime_registry import get_chain
from core.session import WorkspaceDirty, get_session_store, resolve_session_home
from core.slash_commands import CommandResult, dispatch
from core.types import TaskObservation

logger = logging.getLogger(__name__)

_CONTINUABLE_STATUSES = {"paused", "failed_resumable", "interrupted"}


class TaskService:
    def __init__(self):
        self._config_lock = threading.RLock()
        self._session_defaults = {}
        self._continuations = {}
        self._closing_sessions = set()

    def configure_session(self, session_id, *, profile=None, extra_tools=(),
                          prompt_fragments=(), episode_id=None):
        """Freeze session defaults without modifying the shared tool registry."""
        from core.execution_context import freeze_execution
        store = get_session_store()
        if store.get_session(session_id) is None:
            raise KeyError(f"unknown session {session_id}")
        snapshot = freeze_execution(profile, extra_tools=extra_tools,
                                    prompt_fragments=prompt_fragments,
                                    episode_id=episode_id,
                                    home=str(resolve_session_home(session_id)))
        with self._config_lock:
            if session_id in self._closing_sessions:
                raise RuntimeError("session is closing")
            store.update_session(session_id, execution_json=json.dumps(
                snapshot.to_dict(), ensure_ascii=False))
            self._session_defaults[session_id] = snapshot
        return snapshot

    def release_session(self, session_id):
        """Release defaults after the owner has waited for all execution to exit."""
        with self._config_lock:
            self._session_defaults.pop(session_id, None)
            self._closing_sessions.add(session_id)
            store = get_session_store()
            for task in store.list_tasks(session_id):
                self._continuations.pop(task["id"], None)

    def submit_observation(self, session_id, observation, *, profile=None,
                           extra_tools=(), prompt_fragments=(), head_id=None,
                           resume_of=None, execution_hooks=None):
        """Submit a frozen structured task; no slash, attachments or active switch."""
        from core.execution_context import freeze_execution
        store = get_session_store()
        session = store.get_session(session_id)
        if not session or session["status"] != "active":
            raise ValueError("an active session is required")
        if not isinstance(observation, TaskObservation):
            raise TypeError("observation must be TaskObservation")
        if execution_hooks is not None and (not isinstance(execution_hooks, dict)
                or set(execution_hooks) - {"action_boundary", "finish_report"}
                or any(not callable(value) for value in execution_hooks.values())):
            raise ValueError("invalid execution hooks")
        obs = copy.deepcopy(observation)
        obs.session = dict(obs.session or {})
        obs.session["id"] = session_id
        with self._config_lock:
            if session_id in self._closing_sessions:
                raise RuntimeError("session is closing")
            default = self._session_defaults.get(session_id)
            if default is None and session.get("execution_json") and profile is None:
                raise RuntimeError("session execution bindings must be rebound after restart")
            if resume_of and profile is None and not extra_tools and not prompt_fragments:
                default = self._continuations.get(resume_of, default)
            if profile is None and not extra_tools and not prompt_fragments and default:
                snapshot = default
                episode = obs.session.get("episode_id", default.episode_id)
                if episode != default.episode_id:
                    raise ValueError("episode differs from the bound session defaults")
            else:
                snapshot = freeze_execution(
                    profile if profile is not None else default,
                    extra_tools=extra_tools, prompt_fragments=prompt_fragments,
                    episode_id=obs.session.get("episode_id", default.episode_id if default else None),
                    home=str(resolve_session_home(session_id)))
            obs.session["enable_learning"] = snapshot.learning_enabled
            if snapshot.episode_id is not None:
                obs.session["episode_id"] = snapshot.episode_id
            from core.execution_context import decision_cycle_policy
            if decision_cycle_policy(snapshot):
                if resume_of:
                    supplied = obs.session.get("decision_cycle_id")
                    previous = self._validate_resume(store, session_id, resume_of, head_id, snapshot,
                                                     decision_cycle_id=supplied)
                    identity = json.loads(previous.get("obs_json") or "{}").get("session", {}).get("decision_cycle_id")
                    if supplied is not None and supplied != identity and obs.state.get("environment_token") is None:
                        raise ValueError("a new decision cycle requires verified fresh environment facts")
                    obs.session["decision_cycle_id"] = supplied or identity
                else:
                    obs.session.setdefault("decision_cycle_id", uuid.uuid4().hex)
            tid = uuid.uuid4().hex[:12]
            content = str(obs.state.get("current", obs.meta))
            pool = get_input_pool()
            with store._write_lock, pool._cond:
                if resume_of:
                    self._validate_resume(store, session_id, resume_of, head_id, snapshot,
                                          decision_cycle_id=obs.session.get("decision_cycle_id"))
                store.add_message(session_id, "user", content, task_id=tid,
                                  extra=json.dumps({"structured_observation": True}))
                open_queue(tid, maxlen=65536, session_id=session_id)
                try:
                    self._enqueue(tid, session_id, obs, content, head_id,
                                  kind="observation", snapshot=snapshot, resume_of=resume_of,
                                  execution_hooks=execution_hooks)
                except Exception:
                    for message in store.get_messages(session_id):
                        if message.get("task_id") == tid:
                            store.delete_message(message["id"])
                    close_queue(tid)
                    raise
            return tid

    @staticmethod
    def _validate_resume(store, session_id, resume_of, head_id, snapshot, *, decision_cycle_id=None):
        previous = store.get_task(resume_of)
        head = head_id or store.get_session(session_id)["current_head_id"]
        if (not previous or previous["session_id"] != session_id
                or previous["type"] != "top"
                or previous["status"] not in _CONTINUABLE_STATUSES
                or previous.get("head_id") != head):
            raise ValueError("resume requires a continuable task in the same session/head")
        configuration = json.loads(previous.get("execution_json") or "{}")
        if configuration.get("digest", "") != (snapshot.digest if snapshot else ""):
            raise ValueError("resume execution configuration/episode differs or bindings are missing")
        from core.execution_context import decision_cycle_policy
        if decision_cycle_policy(snapshot):
            observation = json.loads(previous.get("obs_json") or "{}")
            cycle = observation.get("state", {}).get("decision_cycle", {})
            same_cycle = decision_cycle_id in (None, observation.get("session", {}).get("decision_cycle_id"))
            node = cycle.get("mode") == "node"
            if (cycle.get("status") == "in_flight"
                    or (same_cycle and cycle.get("status") == "returned" and not node)
                    or (same_cycle and node and cycle.get("phase") in {"completed", "stopped"})):
                raise ValueError("an attempted action cannot be replayed; start from verified fresh facts")
        return previous

    def rollback(self, session_id: str, head_id: str, task_id: str) -> dict:
        """Rollback an explicit last-open target; retain the slot until its handler exits."""
        store, pool = get_session_store(), get_input_pool()
        with store._write_lock, pool._cond:
            item = next((it for it in pool._items.values()
                         if it["task_id"] == task_id and it["session_id"] == session_id), None)
            result = store.rollback_task(session_id, head_id, task_id,
                                         running=bool(item and item["status"] == "running"))
            if not result["ok"]:
                return result
            if item and item["status"] == "queued":
                pool.revoke(item["input_id"])
            if result["status"] == "cancelling":
                pause_controller.cancel(task_id)
            else:
                self._continuations.pop(task_id, None)
            publish(task_id, "status", {"status": result["status"], "rolled_back": True})
            close_queue(task_id)
            return result

    # ── submit ──
    def submit(self, session_id: str | None, user_input: str,
               head_id: str | None = None,
               attachments: list[str] | None = None) -> str | CommandResult:
        """普通输入返回 task_id；单动作会话聊天排队为补充要求，由控制器采纳。
        系统命令返回 CommandResult，不创建/激活会话。
        head_id：执行时切换到该头（排队 payload 只记 id 不冻历史，
        换头在执行时先 auto-cut 封口落旧头再翻转）。"""
        store = get_session_store()
        import core.session as session_mod
        active = session_mod.get_active_session()
        if attachments and user_input.startswith("/"):
            raise ValueError("系统命令不能带附件；请单独发送命令或附件")
        command = dispatch(user_input, store=store, session_id=session_id or active,
                           compact=self._compact_session)
        if command is not None:
            return command
        if not session_id:
            # submit 绑定 active session；无 active 时建新的并绑定
            session_id = active
        if session_id and session_id != active:
            if store.get_session(session_id) is None:
                session_id = None
            else:
                self.activate(session_id)  # submit 即切换（pause busy + 清排队）
        if not session_id or store.get_session(session_id) is None:
            session_id = self._create_session(store)
            self.activate(session_id)  # tears down old busy work
        with self._config_lock:
            if session_id in self._closing_sessions:
                raise RuntimeError("session is closing")
            snapshot = self._session_defaults.get(session_id)
            if snapshot is None and store.get_session(session_id).get("execution_json"):
                raise RuntimeError("session execution bindings must be rebound after restart")
        from core.attachments import prepare_attachments, attachment_text
        refs = prepare_attachments(session_id, attachments or [])
        current = attachment_text(user_input, refs)
        if not current.strip():
            raise ValueError("content or attachments required")
        try:
            from core.execution_context import decision_cycle_policy
            if not decision_cycle_policy(snapshot):
                self._auto_compact_if_needed(store, session_id)
        except (CompactError, LLMUnavailable, WorkspaceDirty):
            logger.warning("auto compact skipped", exc_info=True)
        task_id = uuid.uuid4().hex[:12]
        obs = TaskObservation(
            meta="",
            state={
                "current": current,
                "attachments": refs,
                "available_kbs": self._session_kb_expose(store, session_id),
            },
            session={
                "id": session_id,
                "domain": "interaction",
                "enable_learning": snapshot.learning_enabled if snapshot else True,
            },
        )
        # Publishing a queued input and its message is atomic to request-boundary consumption.
        pool = get_input_pool()
        with self._config_lock, store._write_lock, pool._cond:
            if session_id in self._closing_sessions:
                raise RuntimeError("session is closing")
            store.add_message(session_id, "user", current, task_id=task_id,
                              extra=json.dumps({"user_input": True}))
            open_queue(task_id, maxlen=65536, session_id=session_id)
            try:
                self._enqueue(task_id, session_id, obs, user_input, head_id=head_id,
                              snapshot=snapshot)
            except Exception:
                for message in store.get_messages(session_id):
                    if message.get("task_id") == task_id:
                        store.delete_message(message["id"])
                close_queue(task_id)
                raise
        return task_id

    # ── queue control (queued items only, no task row yet) ──
    def revoke_queued(self, task_id: str) -> bool:
        """撤销未执行的排队输入：出池 + 删 user 消息行。
        任务行执行时才落库，排队撤销无痕（不留 cancelled）。"""
        store, pool = get_session_store(), get_input_pool()
        with store._write_lock, pool._cond:
            item = self._find_pool_item(pool, task_id)
            if item is None or not pool.revoke(item["input_id"]):
                return False
            for m in store.get_messages(item["session_id"]):
                if m.get("task_id") == task_id and m["role"] == "user":
                    store.delete_message(m["id"])
        publish(task_id, "status", {"status": "cancelled"})
        close_queue(task_id)
        return True

    def edit_queued(self, task_id: str, content: str) -> bool:
        """Edit only unconsumed inputs under the same locks as L1 consumption."""
        store, pool = get_session_store(), get_input_pool()
        with store._write_lock, pool._cond:
            item = self._find_pool_item(pool, task_id)
            if item is None:
                return False
            obs = item["payload"]["obs"]
            from core.attachments import attachment_text
            current = attachment_text(content, obs.state.get("attachments", []))
            obs.state["current"] = current
            if not pool.edit(item["input_id"], content,
                             payload={**item["payload"], "obs": obs}):
                return False
            for m in store.get_messages(item["session_id"]):
                if m.get("task_id") == task_id and m["role"] == "user":
                    store.update_message(m["id"], content=current)
        return True

    def _consume_inputs(self, session_id: str, task_id: str, head_id: str) -> list[dict]:
        """Adopt same-head FIFO inputs at a L1 request or controlled-cycle start."""
        store, pool = get_session_store(), get_input_pool()
        with store._write_lock, pool._cond:
            pause_controller.check(task_id)
            row = store.get_task(task_id)
            session = store.get_session(session_id)
            if (not row or row["status"] != "running" or store.is_rolled_back(task_id)
                    or not session or session["current_head_id"] != head_id):
                return []
            chosen = []
            running_digest = json.loads(row.get("execution_json") or "{}").get("digest", "")
            for item in pool.list_queued(session_id):
                if item["kind"] != "chat" or item["payload"].get("head_id") not in (None, head_id):
                    break  # A cross-head input is an ordering barrier.
                scope = item["payload"].get("snapshot")
                if (scope.digest if scope else "") != running_digest:
                    break
                chosen.append(item)
            if not chosen:
                return []
            from core.attachments import model_user_content
            # Read before commit: unreadable images must not silently consume an input.
            messages = [{"role": "user", "content": model_user_content(
                it["payload"]["obs"].state["current"],
                it["payload"]["obs"].state.get("attachments", []))} for it in chosen]
            store._consume_queued_inputs(
                session_id, task_id, head_id, [it["task_id"] for it in chosen])
            from core.execution_context import current_decision_cycle
            if current_decision_cycle():
                observation = json.loads(row.get("obs_json") or "{}")
                observation.setdefault("state", {})["user_constraints"] = self._cycle_constraints(
                    store, session_id, head_id, excluded={it["task_id"] for it in pool.list_queued(session_id)}
                    - {it["task_id"] for it in chosen})
                store.update_task(task_id, obs_json=json.dumps(observation, ensure_ascii=False))
            # Commit first: a write failure must leave the input queue untouched.
            for item in chosen:
                pool.revoke(item["input_id"])
                publish(item["task_id"], "status", {
                    "status": "superseded", "parent_task_id": task_id,
                    "input_consumed": True})
                close_queue(item["task_id"])
            return messages

    @staticmethod
    def _find_pool_item(pool, task_id: str) -> dict | None:
        for item in pool.list_queued():
            if item["task_id"] == task_id:
                return item
        return None

    def _enqueue(self, task_id: str, session_id: str,
                 obs: TaskObservation, content: str,
                 head_id: str | None = None, *, kind="chat", snapshot=None,
                 resume_of=None, execution_hooks=None) -> None:
        pool = get_input_pool()
        pool.register_handler(kind, self._chat_handler, serial_group="root-chain")
        from core.execution_context import decision_cycle_policy
        pool.submit(session_id, kind, content, task_id=task_id,
                    payload={"obs": obs, "head_id": head_id,
                             "snapshot": snapshot, "resume_of": resume_of,
                             "execution_hooks": execution_hooks or {},
                             "defer_execution": kind == "chat" and bool(decision_cycle_policy(snapshot))})

    def _chat_handler(self, item: dict) -> None:
        store, pool = get_session_store(), get_input_pool()
        task_id = item["task_id"]
        try:
            from core.execution_context import bind_execution
            with bind_execution(item["payload"].get("snapshot"),
                                decision_cycle_id=(item["payload"]["obs"].session or {}).get("decision_cycle_id"),
                                **item["payload"].get("execution_hooks", {})):
                # Admission already holds the shared root slot, before any preparation.
                with store._write_lock, pool._cond:
                    if store.is_rolled_back(task_id):
                        return
                    try:
                        obs = self._prepare_chat(item)
                    except Exception as exc:
                        self._fail_before_execute(store, task_id, item["session_id"],
                                                  item["payload"]["obs"], str(exc))
                        return
                if obs is None:
                    return
                from core.session import set_task_context, clear_task_context, set_running_task_id
                set_task_context(item["session_id"], task_id)
                set_running_task_id(task_id)
                try:
                    self._execute(task_id, item["session_id"], obs,
                                  structured=item["kind"] == "observation")
                finally:
                    clear_task_context()
                    set_running_task_id("")
        finally:
            with self._config_lock, store._write_lock:
                row = store.get_task(task_id)
                if row and row["status"] in _CONTINUABLE_STATUSES:
                    self._continuations[task_id] = item["payload"].get("snapshot")
                else:
                    self._continuations.pop(task_id, None)
            if store.is_rolled_back(task_id):
                store.update_task(task_id, status="cancelled")
            pause_controller.clear(task_id)
            # A deleted session may finish a previously entered layer call late.
            with store._write_lock:
                if store.get_session(item["session_id"]) is None:
                    from core.round_tree import discard_round_history
                    discard_round_history(item["session_id"])

    def _prepare_chat(self, item: dict) -> TaskObservation | None:
        """输入池 worker 回调：执行起点落库建任务行（running）→ _execute。

        排队期间不落任务行；supersede/checkpoint 继承在执行时按最新
        continuable 前驱处理（排队期间不 supersede，撤销不伤前驱）。
        payload 带 head_id 且 ≠ 当前头：先 auto-cut（封口落旧头，本任务
        user 行除外）→ 翻转 + reset_round_history(session_id) 再
        assemble；未知头/脏 → 任务 error 不切。
        """
        task_id = item["task_id"]
        session_id = item["session_id"]
        obs = item["payload"]["obs"]
        head_id = item["payload"].get("head_id")
        store = get_session_store()
        if head_id is not None:
            heads = store.list_heads(session_id)
            if head_id != heads["current_id"]:
                if head_id not in {h["id"] for h in heads["heads"]}:
                    self._fail_before_execute(
                        store, task_id, session_id, obs,
                        f"unknown head {head_id}")
                    return
                try:
                    store.cut(session_id, exclude_task_id=task_id)
                except WorkspaceDirty as e:
                    self._fail_before_execute(
                        store, task_id, session_id, obs, str(e))
                    return
                try:
                    store._set_current_head(session_id, head_id)
                    from core.round_tree import reset_round_history
                    reset_round_history(session_id)
                except Exception as e:
                    # cut 已提交不回滚（已接受的崩溃窗口）；失败须可见
                    logger.exception("head switch failed after cut "
                                     "(task %s)", task_id)
                    self._fail_before_execute(
                        store, task_id, session_id, obs, str(e))
                    return
        summary, messages = store.assemble_l1_context(session_id)
        excluded = {task_id, *(it["task_id"] for it in get_input_pool().list_queued(session_id))}
        prior = [m for m in messages if m.get("task_id") not in excluded]
        scope = item["payload"].get("snapshot")
        from core.execution_context import current_decision_cycle
        cycle = current_decision_cycle()
        if cycle:
            obs.session["decision_cycle_id"] = cycle.id
            # Durable open state distinguishes a failed model before any action
            # from missing gate evidence. claim() persists in_flight before send.
            obs.state.setdefault("decision_cycle", cycle.snapshot())
            obs.state.pop("history_messages", None)
        else:
            obs.state["history"] = self._format_history(summary, prior)
            obs.state["history_messages"] = self._build_history_messages(prior)
            obs.session["step_index"] = len(prior) // 2
        obs.state["home_directory"] = (scope.home if scope and scope.home
                                       else str(resolve_session_home(session_id)))
        store.register_task(
            task_id, session_id, "top",
            obs_json=json.dumps(
                {"meta": obs.meta, "state": obs.state, "session": obs.session},
                ensure_ascii=False),
            execution_json=json.dumps(item["payload"]["snapshot"].to_dict(), ensure_ascii=False)
            if item["payload"].get("snapshot") else None,
            head_id=store.get_session(session_id)["current_head_id"])
        snapshot = item["payload"].get("snapshot")
        if item["kind"] == "observation":
            resume_of = item["payload"].get("resume_of")
            predecessor = self._validate_resume(store, session_id, resume_of,
                                                 head_id, snapshot,
                                                 decision_cycle_id=cycle.id if cycle else None) if resume_of else None
        else:
            predecessor = None if cycle else self._latest_continuable(store, session_id, snapshot=snapshot,
                                                   head_id=store.get_session(session_id)["current_head_id"])
        if predecessor is not None:
            previous = json.loads(predecessor.get("obs_json") or "{}")
            previous_obs = previous.get("state", {})
            same_cycle = cycle is None or previous.get("session", {}).get("decision_cycle_id") == cycle.id
            if cycle and same_cycle:
                cycle.restore(previous_obs.get("decision_cycle"))
                matching = {t["id"] for t in store.list_tasks(session_id)
                            if json.loads(t.get("obs_json") or "{}").get("session", {}).get("decision_cycle_id") == cycle.id}
                obs.state["history_messages"] = self._build_history_messages(
                    [message for message in prior if message.get("task_id") in matching])
            if not same_cycle:
                store.delete_checkpoints(predecessor["id"])
            for name in ("environment_token", "state_id", "state_token"):
                if (name in obs.state and obs.state.get(name) != previous_obs.get(name)
                        and not (cycle and cycle.node_mode and same_cycle)):
                    store.delete_checkpoints(predecessor["id"])
                    if cycle:
                        obs.state.pop("history_messages", None)
                    break
            store.transfer_checkpoints(predecessor["id"], task_id)
            if cycle:
                # Store exactly the continuation or fresh input actually passed to the chain.
                store.update_task(task_id, obs_json=json.dumps(
                    {"meta": obs.meta, "state": obs.state, "session": obs.session}, ensure_ascii=False))
            store.update_task(predecessor["id"], status="superseded")
            self._continuations.pop(predecessor["id"], None)
        store.update_task(task_id, status="running")
        if cycle:
            # Controller observations own the next cycle. Parked human inputs never
            # start a separate root, but keep the same edit/revoke/adoption contract.
            head = store.get_session(session_id)["current_head_id"]
            self._consume_inputs(session_id, task_id, head)
            constraints = self._cycle_constraints(store, session_id, head,
                excluded={it["task_id"] for it in get_input_pool().list_queued(session_id)})
            obs.state["user_constraints"] = constraints
            description = obs.state.setdefault("task_description", obs.meta)
            obs.meta = description + ("\n\n[有效用户补充要求]\n" + "\n".join(
                value["content"] for value in constraints) if constraints else "")
            store.update_task(task_id, obs_json=json.dumps(
                {"meta": obs.meta, "state": obs.state, "session": obs.session}, ensure_ascii=False))
        publish(task_id, "status", {"status": "running"})
        return obs

    @staticmethod
    def _cycle_constraints(store, session_id, head_id, *, excluded=()) -> list[dict]:
        """Keep only marked human inputs, independently of discarded Agent turns."""
        tasks = {task["id"]: task for task in store.list_tasks(session_id)
                 if task.get("head_id") == head_id and not task.get("rollback_head_id")}
        values = {}
        for task in tasks.values():
            observation = json.loads(task.get("obs_json") or "{}")
            for value in observation.get("state", {}).get("user_constraints", []):
                values[value["source_id"]] = value
        for message in store.get_messages(session_id):
            if message.get("role") != "user" or message.get("task_id") in excluded:
                continue
            extra = _parse_extra(message)
            if not extra.get("user_input"):
                continue
            owner = message.get("task_id")
            if owner not in tasks:
                continue
            source = str(extra.get("input_task_id") or owner or message["id"])
            values[source] = {"source_id": source, "content": message["content"]}
        return list(values.values())

    @staticmethod
    def _fail_before_execute(store, task_id: str, session_id: str,
                             obs: TaskObservation, error: str) -> None:
        """执行前失败（未知 head_id / 切头时脏工作区）：落任务行直接
        error 终态，不切头不执行。"""
        from core.execution_context import current_execution
        snapshot = current_execution()
        session = store.get_session(session_id)
        store.register_task(
            task_id, session_id, "top",
            obs_json=json.dumps(
                {"meta": obs.meta, "state": obs.state,
                 "session": obs.session},
                ensure_ascii=False),
            execution_json=json.dumps(snapshot.to_dict(), ensure_ascii=False) if snapshot else None,
            head_id=(session or {}).get("current_head_id"))
        store.update_task(task_id, status="error",
                          result_summary=error[:500])
        publish(task_id, "status", {"status": "error",
                                    "error": error[:200]})
        close_queue(task_id)

    # ── pause ──
    def pause(self, task_id: str) -> bool:
        task = get_session_store().get_task(task_id)
        if task is None or task["status"] != "running":
            return False
        pause_controller.set(task_id)
        return True

    def abort(self, task_id: str) -> bool:
        """Abandon this running task's synchronous wait, then use pause recovery."""
        store = get_session_store()
        with store._write_lock:
            task = store.get_task(task_id)
            if task is None or task["status"] != "running":
                return False
            pause_controller.abort(task_id)
            return True

    def cancel(self, task_id: str) -> dict:
        """Revoke queued work or request cancellation; never confuse request with exit."""
        if self.revoke_queued(task_id):
            return {"status": "cancelled", "exited": True}
        store, pool = get_session_store(), get_input_pool()
        with store._write_lock, pool._cond:
            task = store.get_task(task_id)
            active = any(it["task_id"] == task_id for it in pool._items.values())
            if active and task and task["status"] not in {"running", "cancelling"}:
                if task["status"] in _CONTINUABLE_STATUSES:
                    store.delete_checkpoints(task_id)
                    store.update_task(task_id, status="cancelled")
                    return {"status": "cancelled", "exited": False}
                return {"status": task["status"], "exited": False}
            if active or (task and task["status"] in {"running", "cancelling"}):
                pause_controller.cancel(task_id)
                if task:
                    store.update_task(task_id, status="cancelling")
                publish(task_id, "status", {"status": "cancelling"})
                return {"status": "cancelling", "exited": False}
            if task and task["status"] in _CONTINUABLE_STATUSES:
                store.delete_checkpoints(task_id)
                store.update_task(task_id, status="cancelled")
                self._continuations.pop(task_id, None)
                publish(task_id, "status", {"status": "cancelled"})
                close_queue(task_id)
                return {"status": "cancelled", "exited": True}
            return {"status": task["status"] if task else "unknown", "exited": not active}

    # ── activate（单活跃绑定切换）──
    def activate(self, session_id: str) -> bool:
        """绑定唯一 active session。切换时：旧 active 的 running 任务 pause，
        排队输入一并撤销（无痕）。查看历史不走这里（纯前端行为）。"""
        import core.session as session_mod
        store = get_session_store()
        if store.get_session(session_id) is None:
            return False
        old = session_mod.get_active_session()
        if old == session_id:
            return True
        if old:
            for item in list(self.list_queued(old)):
                self.revoke_queued(item["task_id"])
            for t in store.list_tasks(old):
                if t["status"] == "running" and t["type"] == "top":
                    self.pause(t["id"])
        session_mod.set_active_session(session_id)
        return True

    def unbind_if_active(self, session_id: str) -> None:
        """删除 session 前：若它是当前 active，先清排队/pause running 再解绑。"""
        import core.session as session_mod
        if session_mod.get_active_session() != session_id:
            return
        store = get_session_store()
        for item in list(self.list_queued(session_id)):
            self.revoke_queued(item["task_id"])
        for t in store.list_tasks(session_id):
            if t["status"] == "running" and t["type"] == "top":
                self.pause(t["id"])
        session_mod.set_active_session(None)

    # ── query ──
    def status(self, task_id: str) -> dict | None:
        task = get_session_store().get_task(task_id)
        if task is None:
            pool = get_input_pool()
            with pool._cond:
                item = next((it for it in pool._items.values() if it["task_id"] == task_id), None)
                if item:
                    return {"id": task_id, "session_id": item["session_id"],
                            "status": "queued", "type": "top"}
            return None
        if task.get("result_json"):
            task["result"] = json.loads(task["result_json"])
            task["action_text"] = task["result"].get("action_text", "")
        return task

    def session_of(self, task_id: str) -> str | None:
        """task_id → session_id；任务行未落库（排队中）时查输入池。"""
        task = get_session_store().get_task(task_id)
        if task is not None:
            return task["session_id"]
        pool = get_input_pool()
        with pool._lock:
            for it in pool._items.values():
                if it["task_id"] == task_id:
                    return it["session_id"]
        return None

    def events(self, task_id: str, since_seq: int = 0) -> list[dict]:
        return read_events(task_id, since_seq)

    def list_queued(self, session_id: str | None = None) -> list[dict]:
        """输入池中未执行的排队条目（供前端输入队列面板）。"""
        return get_input_pool().list_queued(session_id)

    # ── internals ──
    def _create_session(self, store) -> str:
        from core.config_loader import get_paths
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        log_dir = get_paths()["log_dir"] / "interaction" / stamp
        log_dir.mkdir(parents=True, exist_ok=True)
        s = store.create_session("默认 Session", log_dir=str(log_dir))
        try:
            from core.layers.logging_setup import register_session_log_dir
            register_session_log_dir(s["id"], log_dir)
        except ImportError:
            pass
        return s["id"]

    def _execute(self, task_id: str, session_id: str,
                 obs: TaskObservation, *, structured: bool = False) -> None:
        store = get_session_store()
        try:
            from core.execution_context import current_decision_cycle
            cycle = current_decision_cycle()
            if cycle:
                from core.task_runner import get_shared_runner
                runner = get_shared_runner()
                # Also cover callers using TaskService directly instead of the facade.
                while pending := runner.wait_session(session_id, 0):
                    pause_controller.check(task_id)
                    for child in pending:
                        runner.cancel(child, reason="previous decision cycle ended")
                    runner.wait_session(session_id, 0.1)
            pause_controller.check(task_id)
            chain = get_chain()
            if chain is None:
                raise RuntimeError("chain not registered — call setup_executor first")
            from core.executor import Executor
            from core.session import call_scope
            head_id = store.get_session(session_id)["current_head_id"]
            from core.llm_client import role_scope
            from core.config_loader import resolve_explicit_role
            def selected_role():
                selected = store.get_llm_role(session_id)
                return resolve_explicit_role(selected, "l1") if selected else ""
            context = {"web_qa": not structured}
            context["terminal_environment"] = dict(obs.state.get("terminal_environment") or {})
            if not structured or cycle:
                context["before_l1_request"] = lambda: self._consume_inputs(session_id, task_id, head_id)
            with role_scope("l1", selected_role), call_scope(context):
                result = Executor(chain).execute(obs, trace_id=task_id)
            pause_controller.check(task_id)
            reply = result["action_text"]
            # L1 逐轮落库已含最终回复；无落库（异常路径等）才补写
            with store._write_lock:
                pause_controller.check(task_id)
                if not store.has_task_assistant_message(task_id):
                    store.add_message(session_id, "assistant", reply, task_id=task_id)
                store.update_task(task_id, status="done", progress=100.0,
                                  result_summary=reply[:500],
                                  result_json=json.dumps(result, ensure_ascii=False, default=str))
                store.delete_checkpoints(task_id)
            publish(task_id, "status", {"status": "done"})
            close_queue(task_id)
        except CancelSignal:
            store.delete_checkpoints(task_id)
            store.update_task(task_id, status="cancelled")
            publish(task_id, "status", {"status": "cancelled"})
            close_queue(task_id)
        except SuspendSignal:
            store.finalize_task_drafts(task_id)
            store.update_task(task_id, status="paused")
            publish(task_id, "status", {"status": "paused"})
            close_queue(task_id)
        except LLMUnavailable as e:
            store.finalize_task_drafts(task_id, interrupted=bool(cycle))
            if e.transient:
                store.update_task(task_id, status="failed_resumable",
                                  result_summary=str(e)[:500])
                publish(task_id, "status",
                        {"status": "failed_resumable", "error": str(e)[:200]})
                close_queue(task_id)
            else:
                store.update_task(task_id, status="error",
                                  result_summary=str(e)[:500])
                store.delete_checkpoints(task_id)
                publish(task_id, "status",
                        {"status": "error", "error": str(e)[:200]})
                close_queue(task_id)
        except Exception as e:
            logger.exception("task %s failed", task_id)
            store.finalize_task_drafts(task_id)
            store.update_task(task_id, status="error",
                              result_summary=str(e)[:500])
            store.delete_checkpoints(task_id)
            publish(task_id, "status",
                    {"status": "error", "error": str(e)[:200]})
            close_queue(task_id)
        finally:
            pause_controller.clear(task_id)

    # ── compact ──
    @staticmethod
    def _session_kb_expose(store, session_id: str) -> list[str]:
        """保留兼容字段，具体知识库路由由插件层管理。"""
        row = store.get_session(session_id)
        raw = (row or {}).get("kb_expose")
        if raw:
            try:
                names = json.loads(raw)
                if isinstance(names, list) and names:
                    return [str(n) for n in names]
            except (TypeError, ValueError):
                pass
        return []

    def _compact_session(self, store, session_id: str,
                         direction: str = "") -> int:
        """头级 compact：cut 封口当前头 open → 当前头排列无 full 块
        no-op 返回 0；排列内全部 summary 块文本（按序 \\n\\n 拼接）为
        prev_summary，full 块原文经 compact_history 压成新摘要 → 成功：
        新 summary 独立一等块，当前头排列原位覆盖为 [新块]（不删被压
        full 块、不归档、不写 system 行）。脏工作区 WorkspaceDirty 由
        compact_scope/cut 抛出（手动路径 slash dispatch 捕获；自动路径
        _auto_compact_if_needed 先判脏跳过）；compact_history 抛
        CompactError/LLMUnavailable 时头排列不改写，异常冒泡给调用方。
        压缩期间禁止该会话切头，等待 LLM 不持写锁，finally 解除保护。
        返回被压消息条数。"""
        with store.compact_scope(session_id):
            blocks = store._current_head_blocks(session_id)
            prev_parts: list[str] = []
            messages: list[dict] = []
            for b in blocks:
                if b["kind"] == "summary":
                    if b["summary_text"]:
                        prev_parts.append(b["summary_text"])
                    continue
                if b["kind"] == "full":
                    messages.extend(json.loads(b["messages_json"]))
            if not messages:
                return 0
            summary = compact_history(
                messages, "\n\n".join(prev_parts), direction)
            store._write_compact_summary(session_id, summary)
            return len(messages)

    def _auto_compact_if_needed(self, store, session_id: str) -> None:
        """提交前唯一自动触发：assemble 当前头（summary 块 + full 块 +
        open）估算超过 context_limit × compact_trigger_ratio 时先压缩
        再提交。脏工作区静默跳过（新语义：自动 compact 不碰脏 session，
        手动 /compact 的脏处理由调用方负责）。"""
        runtime = get_section("runtime", default={})
        ratio = float(runtime.get("compact_trigger_ratio", 0.7))
        context_limit = int(runtime.get("context_limit", 1_000_000))
        if store.is_workspace_dirty(session_id):
            return
        summary, messages = store.assemble_l1_context(session_id)
        est = estimate_tokens(summary) + sum(
            estimate_tokens(m.get("content", ""))
            + estimate_tokens(m.get("reasoning") or "")
            + estimate_tokens(m.get("extra") or "")
            for m in messages)
        if est > context_limit * ratio:
            self._compact_session(store, session_id)

    @staticmethod
    def _latest_continuable(store, session_id: str, *, snapshot=None, head_id=None) -> dict | None:
        tasks = [t for t in store.list_tasks(session_id)
                 if t["type"] == "top" and t["status"] in _CONTINUABLE_STATUSES
                 and t.get("head_id") == head_id
                 and json.loads(t.get("execution_json") or "{}").get("digest", "")
                 == (snapshot.digest if snapshot else "")]
        return max(tasks, key=lambda t: t["created_at"], default=None)

    @staticmethod
    def _format_history(summary: str, messages: list[dict]) -> str:
        """注入 L1 的历史文本：仅 compact 摘要。近期对话改由
        history_messages 原生消息注入（reasoning/tool_calls 完整回传），
        不再文本化重复。messages 参数保留兼容，不再使用。"""
        if summary and summary.strip():
            return f"[此前对话摘要]\n{summary}"
        return ""

    @staticmethod
    def _build_history_messages(messages: list[dict]) -> list[dict]:
        """chat_messages 行 → 原生 LLM 消息（DeepSeek 跨轮回传规范）。

        - 跳过 system 行（compact 提示）与 partial 草稿行
        - assistant: content + reasoning_content + tool_calls（extra JSON）
        - tool: tool_call_id + content；非最近任务的 tool 结果按
          runtime.tool_result_truncate 配置生成结构化历史预览（跨轮老化）
        - assistant 的 tool_calls 若有 id 无对应 tool 响应 → 剥离该 id
          （capture 轮无 tool 响应，API 要求每个 tool_call 必须有响应）
        """
        runtime = get_section(
            "runtime", "tool_result_truncate", default={}) or {}
        from core.tool_output import truncate_tool_result
        from core.query_context import current_query_policy
        preserve_query_originals = current_query_policy() is not None
        last_task = None
        for m in reversed(messages):
            if m.get("task_id"):
                last_task = m["task_id"]
                break
        out: list[dict] = []
        open_call_ids: set[str] = set()  # 已出现的前置 tool_call id
        tool_names: dict[str, str] = {}
        for m in messages:
            if m.get("partial") or _parse_extra(m).get('interrupted_draft'):
                continue
            role = m["role"]
            if role == "user":
                out.append({"role": "user", "content": m["content"]})
            elif role == "assistant":
                tcs = _parse_extra(m).get("tool_calls")
                # 空 assistant 行（暂停于 reasoning 阶段落库：content 空、
                # 仅 reasoning、无 tool_calls）跳过——API 400: content or
                # tool_calls must be set（reasoning_content 不算）
                if not m["content"] and not tcs:
                    continue
                msg: dict = {"role": "assistant",
                             "content": m["content"] or None}
                if m.get("reasoning"):
                    msg["reasoning_content"] = m["reasoning"]
                native_parts = _parse_extra(m).get("google_parts")
                if isinstance(native_parts, list) and native_parts:
                    msg["google_parts"] = native_parts
                    msg["google_call_ids"] = _parse_extra(m).get("google_call_ids", [])
                if tcs:
                    msg["tool_calls"] = tcs
                    open_call_ids.update(tc["id"] for tc in tcs)
                    tool_names.update((tc["id"], tc.get("function", {}).get("name", "")) for tc in tcs)
                out.append(msg)
            elif role == "tool":
                extra = _parse_extra(m)
                tc_id = extra.get("tool_call_id", "")
                # 孤儿 tool 行（前置 assistant tool_calls 缺失，如旧脏数据）
                # 跳过——否则 API 400: tool_call_id is not found
                if tc_id not in open_call_ids:
                    continue
                content = m["content"] or ""
                name = tool_names.get(tc_id, "")
                if not preserve_query_originals and (name == "terminal" or m.get("task_id") != last_task):
                    content = truncate_tool_result(content, runtime, name)
                out.append({"role": "tool",
                            "tool_call_id": tc_id,
                            "content": content})
        # 配对校验：tool_call 无响应的 id 从 assistant.tool_calls 剥离
        unanswered: list[str] = []
        for msg in out:
            if msg["role"] == "assistant" and msg.get("tool_calls"):
                unanswered.extend(tc["id"] for tc in msg["tool_calls"])
            elif msg["role"] == "tool" and msg["tool_call_id"] in unanswered:
                unanswered.remove(msg["tool_call_id"])
        if unanswered:
            for msg in out:
                if msg["role"] == "assistant" and msg.get("tool_calls"):
                    kept = [tc for tc in msg["tool_calls"]
                            if tc["id"] not in unanswered]
                    if kept:
                        msg["tool_calls"] = kept
                    else:
                        del msg["tool_calls"]
            # 剥离后 content 为空且无 tool_calls 的 assistant 同样非法
            # （如 capture 轮），整行移除
            out = [m for m in out
                   if not (m["role"] == "assistant"
                           and not m.get("content")
                           and not m.get("tool_calls"))]
        return out


def _parse_extra(m: dict) -> dict:
    """解析 chat_messages.extra JSON 元数据（转发 session.parse_message_extra）。"""
    from core.session import parse_message_extra
    return parse_message_extra(m)


_service: TaskService | None = None


def get_task_service() -> TaskService:
    """Global singleton TaskService."""
    global _service
    if _service is None:
        _service = TaskService()
    return _service
