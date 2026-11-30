"""Standalone ask_user tool — supports Web QA channel and console/dialog fallback."""
from __future__ import annotations

import json
import logging
import threading

logger = logging.getLogger(__name__)

_ASK_USER_TIMEOUT_S = 300
_ask_user_timed_out: bool = False


def _reset_ask_user_state() -> None:
    global _ask_user_timed_out
    _ask_user_timed_out = False


ASK_USER_SCHEMA = {
    "type": "function",
    "function": {
        "name": "ask_user",
        "description": "向用户询问任务所需且无法从现有信息确定的内容；启用的 Web 会话通过独立 QA 通道等待答复。",
        "parameters": {
            "type": "object",
            "properties": {
                "question": {"type": "string", "description": "要问用户的问题"},
            },
            "required": ["question"],
        },
    },
}


def register_ask_user_tool(registry) -> None:
    from core.web_qa import enabled as web_qa_enabled
    registry.register(
        "ask_user",
        ASK_USER_SCHEMA,
        _ask_user_handler,
        toolset="core",
        check_fn=web_qa_enabled,
        force_sync=True,
    )


def _ask_user_handler(args: dict | None = None, **kwargs) -> str:
    global _ask_user_timed_out
    question = (args or {}).get("question", "")
    from core.session import get_call_context
    if get_call_context().get("web_qa"):
        from core.web_qa import ask
        return json.dumps(
            ask(question, (args or {}).get("timeout", kwargs.get("timeout"))),
            ensure_ascii=False,
        )
    if not question:
        return json.dumps({"response": "(no question)"})

    timeout = kwargs.get("timeout", _ASK_USER_TIMEOUT_S)
    cap = min(int(timeout), _ASK_USER_TIMEOUT_S)
    timeout_msg = json.dumps({
        "response": "",
        "error": (
            f"TIMEOUT: User did not respond within {cap} seconds. "
            "Do NOT call ask_user again in this session — make decisions "
            "with available information and other tools."
        ),
    })

    if _ask_user_timed_out:
        return timeout_msg

    try:
        import tkinter as tk
        root = tk.Tk()
        try:
            root.withdraw()
        finally:
            root.destroy()
        return _ask_user_dialog(question, timeout_msg, cap)
    except Exception:
        logger.exception("tkinter ask_user failed, falling back to console")
        return _ask_user_console(question, timeout_msg, cap)


def _ask_user_dialog(question: str, timeout_msg: str, cap: int = _ASK_USER_TIMEOUT_S) -> str:
    global _ask_user_timed_out
    result = {"response": ""}
    done = threading.Event()

    import tkinter as tk
    from tkinter import simpledialog

    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)

    def _on_timeout():
        root.destroy()
        done.set()

    root.after(cap * 1000, _on_timeout)
    response = simpledialog.askstring("Agent asks", question, parent=root)
    root.destroy()

    if not done.is_set():
        result["response"] = response or "(no response)"
        done.set()
        return json.dumps(result)

    _ask_user_timed_out = True
    return timeout_msg


def _ask_user_console(question: str, timeout_msg: str, cap: int = _ASK_USER_TIMEOUT_S) -> str:
    global _ask_user_timed_out
    result = [None]
    done = threading.Event()

    def _read_input():
        try:
            print(f"\n[Agent]: {question}")
            print(f"(timeout in {cap}s)")
            response = input("> ")
            if not done.is_set():
                result[0] = response or "(no response)"
            done.set()
        except Exception as e:
            if not done.is_set():
                result[0] = f"(input error: {e})"
            done.set()

    t = threading.Thread(target=_read_input, daemon=True)
    t.start()
    done.wait(timeout=cap)

    if not done.is_set():
        _ask_user_timed_out = True
        done.set()
        return timeout_msg

    response = result[0]
    if response is not None:
        return json.dumps({"response": response})
    return timeout_msg
