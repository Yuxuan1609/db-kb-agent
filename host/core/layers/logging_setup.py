"""Per-layer logging — session-routed file logging for layer agents.

Routing handler dispatches records to per-session log dirs based on
thread-local task context. Records without context go to the default dir.
"""
import logging
import copy
from datetime import datetime, timezone
import shutil
import threading
from pathlib import Path

_MAX_LOG_SESSIONS = 20
_LAYER_LOGGERS = ("l0_5_1", "l2", "l3", "core.executor")


class _ContextFormatter(logging.Formatter):
    """Prefix every physical line, including prompt bodies and tracebacks."""

    def format(self, record):
        stamp = datetime.fromtimestamp(record.created, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        prefix = (f"{stamp} {record.levelname} {record.name} "
                  f"session={record.session_id} task={record.task_id} "
                  f"call={record.call_id} background={record.background_id} | ")
        return "\n".join(prefix + line for line in super().format(record).split("\n"))


def _rotate_log_dir(log_dir: Path, max_sessions: int = _MAX_LOG_SESSIONS):
    """Keep only the last max_sessions timestamped subdirectories in log_dir."""
    if not log_dir.exists():
        return
    subdirs = sorted(
        [d for d in log_dir.iterdir() if d.is_dir()],
        key=lambda d: d.name, reverse=True,
    )
    for d in subdirs[max_sessions:]:
        shutil.rmtree(d, ignore_errors=True)


class _SessionRoutingHandler(logging.Handler):
    """Route records to per-session FileHandlers by thread-local context."""

    def __init__(self, filename: str):
        super().__init__()
        from core.config_loader import get_paths
        self._filename = filename
        self._dirs: dict[str, Path] = {
            "default": get_paths()["log_dir"] / "interaction" / "default"}
        self._handlers: dict[str, logging.FileHandler] = {}
        self._lock = threading.Lock()

    def register_dir(self, key: str, log_dir: Path) -> None:
        with self._lock:
            self._dirs[key] = Path(log_dir)
            old = self._handlers.pop(key, None)
            if old is not None:
                old.close()

    def _handler_for(self, key: str) -> logging.FileHandler:
        h = self._handlers.get(key)
        if h is None:
            d = self._dirs.get(key) or self._dirs["default"]
            d.mkdir(parents=True, exist_ok=True)
            h = logging.FileHandler(str(d / self._filename), encoding="utf-8")
            h.setLevel(logging.DEBUG)
            h.setFormatter(_ContextFormatter("%(message)s"))
            self._handlers[key] = h
        return h

    def emit(self, record: logging.LogRecord) -> None:
        try:
            from core.session import get_task_context, get_call_context
            session_id, task_id = get_task_context()
            context = get_call_context()
            record = copy.copy(record)
            record.session_id, record.task_id = session_id or "-", task_id or "-"
            record.call_id = context.get("record_id") or context.get("tool_call_id") or "-"
            record.background_id = context.get("background_task_id") or "-"
            with self._lock:
                h = self._handler_for(session_id or "default")
                h.emit(record)
        except Exception:
            self.handleError(record)


_routing_handlers: dict[str, _SessionRoutingHandler] = {}


def install_routing_handlers() -> None:
    """Attach session-routing handlers to layer loggers (idempotent)."""
    for noisy in ("httpx", "httpcore", "openai", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    for lg_name in _LAYER_LOGGERS:
        if lg_name in _routing_handlers:
            continue
        lg = logging.getLogger(lg_name)
        lg.setLevel(logging.DEBUG)
        lg.propagate = False
        rh = _SessionRoutingHandler(f"{lg_name.replace('core.', '')}.log")
        lg.addHandler(rh)
        _routing_handlers[lg_name] = rh


def register_session_log_dir(session_id: str, log_dir: Path) -> None:
    """Route logs for a session to its own directory."""
    install_routing_handlers()
    for rh in _routing_handlers.values():
        rh.register_dir(session_id, Path(log_dir))


def unregister_session_log_dir(session_id: str) -> None:
    """Release a closed/failed session's routing directory and open file handles."""
    for rh in _routing_handlers.values():
        with rh._lock:
            rh._dirs.pop(session_id, None)
            handler = rh._handlers.pop(session_id, None)
            if handler is not None:
                handler.close()


def setup_layer_logging(log_dir: Path):
    """Set the DEFAULT log dir (no session context: CLI / game scripts)."""
    log_dir = Path(log_dir)
    log_dir.mkdir(parents=True, exist_ok=True)
    _rotate_log_dir(log_dir.parent, _MAX_LOG_SESSIONS)
    install_routing_handlers()
    for rh in _routing_handlers.values():
        rh.register_dir("default", log_dir)
