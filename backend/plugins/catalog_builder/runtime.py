"""Bridge host identity/cancellation into existing Post-Shard model calls."""
from contextlib import contextmanager

from .settings import generation_role


class HostModelClient:
    """A transport context adapter, not an agent, scheduler or repair loop."""
    def __init__(self, role=None, timeout=180):
        from core.llm_factory import build_llm_client
        from core.session import get_task_context, get_call_context, get_running_task_id
        from core.round_tree import get_node_stack
        self.role = generation_role(role)
        self.client = build_llm_client(role=self.role)
        self.client.max_tokens = None
        self.timeout = timeout
        self.task = get_task_context()
        self.call = get_call_context()
        self.running = get_running_task_id()
        self.stack = list(get_node_stack() or [])

    def __getattr__(self, key):
        return getattr(self.client, key)

    def check(self):
        from core.checkpoint import pause_controller
        pause_controller.check(self.task[1])
        self._probe()

    def _probe(self):
        # execution_scope invokes this probe from pause_controller.check;
        # it must not call pause_controller.check recursively.
        from core.checkpoint import CancelSignal
        if self.call.get("background_task_id"):
            from core.task_runner import get_shared_runner
            task = get_shared_runner().check(self.call["background_task_id"])
            if task is not None and task.cancelled:
                raise CancelSignal(task.cancel_reason or "Host cancelled this phase")

    @contextmanager
    def scope(self):
        from core.session import get_task_context, set_task_context, get_running_task_id, set_running_task_id, call_scope
        from core.round_tree import get_node_stack, bind_node_stack
        from core.checkpoint import execution_scope
        previous_task, previous_running, previous_stack = get_task_context(), get_running_task_id(), get_node_stack()
        try:
            set_task_context(*self.task)
            set_running_task_id(self.running)
            bind_node_stack(self.stack)
            with call_scope(self.call), execution_scope(cancel_check=self._probe,
                    detached=bool(self.call.get("background_task_id"))):
                yield
        finally:
            set_task_context(*previous_task)
            set_running_task_id(previous_running)
            bind_node_stack(previous_stack)

    def chat(self, *args, **kwargs):
        with self.scope():
            self.check()
            kwargs["timeout"] = min(float(kwargs.get("timeout") or self.timeout), float(self.timeout))
            response = self.client.chat(*args, **kwargs)
            self.check()
            return response
