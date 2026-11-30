"""Web UI entry — FastAPI + uvicorn (Gradio 后继，并行过渡期）。"""
from __future__ import annotations
import socket
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


def next_free_port(host: str, start: int, attempts: int = 20) -> int:
    """Return start, or the next free TCP port on host if start is occupied."""
    for port in range(start, start + attempts):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind((host, port))
            except OSError:
                continue
            return port
    raise OSError(f"{host}:{start}-{start + attempts - 1} 均被占用")


def main():
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()

    import os
    os.chdir(PROJECT_ROOT)  # 锚定 cwd：所有相对路径（logs/、data/ 等）与启动目录无关

    if os.environ.get("COGNITIVE_LLM") == "dump":
        from scripts.prompt_dump_llm import install
        install()

    from core.layers.logging_setup import (
        install_routing_handlers, register_session_log_dir)
    from core.setup import setup_executor
    from core.session import get_session_store
    from core.config_loader import get_section

    install_routing_handlers()
    chain, executor = setup_executor(PROJECT_ROOT)
    from core.task_tracking import install_task_tracking
    install_task_tracking()
    from core.prompt_loader import validate_all
    validate_all()
    store = get_session_store()
    # 懒回收 closed 超期 session（DB 级联 + log_dir）
    retention = int(get_section("runtime", default={}).get(
        "session_retention_days", 90))
    reaped = store.reap_closed_sessions(retention)
    if reaped:
        print(f"[web_app] 回收过期 closed session: {len(reaped)} 个")
    # 恢复已有 session 的日志路由（进程重启场景）
    for s in store.list_sessions(include_closed=False):
        if s.get("log_dir"):
            register_session_log_dir(s["id"], Path(s["log_dir"]))
    # 重启后默认绑定最近活跃的可见 session
    import core.session as session_mod
    visible = store.list_sessions(include_closed=False)
    if visible and session_mod.get_active_session() is None:
        session_mod.set_active_session(visible[0]["id"])

    requested = args.port or get_section("runtime", default={}).get("web_port", 8002)
    port = next_free_port(args.host, int(requested))
    if port != requested:
        print(f"[web_app] {args.host}:{requested} 已被占用，改用 {port}")

    import uvicorn
    from core.web_api import create_app
    uvicorn.run(create_app(), host=args.host, port=port)


if __name__ == "__main__":
    main()
