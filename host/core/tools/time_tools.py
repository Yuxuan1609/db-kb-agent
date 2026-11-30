"""System wall-clock queries and interruptible relative waits; no scheduler."""
from datetime import datetime, timezone
import time

from core.checkpoint import execution_scope, pause_controller
from core.session import get_task_context


def _clock_handler(args=None, **kwargs) -> dict:
    now = datetime.now(timezone.utc)
    local = now.astimezone()
    return {"local_time": local.isoformat(), "utc_time": now.isoformat(),
            "timezone": local.tzname(), "unix_seconds": now.timestamp()}


def _timed_sleep_handler(args, timeout=None, **kwargs) -> dict:
    seconds = args["seconds"]
    started = time.monotonic()
    deadline = started + seconds
    with execution_scope(timeout=timeout):
        while True:
            pause_controller.check(get_task_context()[1])
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            time.sleep(min(0.1, remaining))
    return {"completed": True, "requested_seconds": seconds,
            "elapsed_seconds": time.monotonic() - started}


def register_time_tools(registry) -> None:
    registry.register("clock", {
        "type": "function",
        "function": {
            "name": "clock",
            "description": "查询运行机器的系统当前时间：带时区的本地时间、UTC、时区名称及Unix秒时间戳。同步返回。",
            "parameters": {"type": "object", "properties": {}},
        },
    }, _clock_handler, toolset="core", execution="main", validate_args=True)
    registry.register("timed_sleep", {
        "type": "function",
        "function": {
            "name": "timed_sleep",
            "description": (
                "同步休眠指定秒数后返回，可为0或小数；等待期间不调用模型。"
                "响应暂停/取消及现有任务和工具超时；长等待需相应调大timeout。"
                "始终同步，不返回后台task_id，sync=false也不会后台执行。复杂定时或周期调度用脚本。"
            ),
            "parameters": {"type": "object", "properties": {
                "seconds": {"type": "number", "minimum": 0, "description": "休眠秒数，非负有限数，可为小数"},
            }, "required": ["seconds"]},
        },
    }, _timed_sleep_handler, toolset="core", execution="main", validate_args=True)
