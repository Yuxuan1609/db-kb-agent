from __future__ import annotations
import json
import logging
import uuid

from core.types import TaskObservation

logger = logging.getLogger(__name__)


def extract_l1_action(notify_layers: dict) -> str | None:
    """Extract the final action text from L1's NOTIFY payload.

    Used by the shared Executor entry for interactive and experimental tasks.
    Returns None when L1 didn't produce a valid result.
    """
    l1_notify = notify_layers.get("l0_5_1", {})
    if l1_notify.get("done") and "result" in l1_notify:
        return l1_notify["result"]
    return None


class Executor:
    """Run the layer chain and expose L1's final action without another LLM call."""

    def __init__(self, layer_root):
        self._root = layer_root

    def execute(self, obs: TaskObservation, *, trace_id: str | None = None) -> dict:
        """Execute one action cycle through the cognitive chain.

        L1's decide() produces the final decision. Missing results raise RuntimeError;
        layer exceptions propagate unchanged.
        """
        session = obs.session or {}
        step = session.get("step_index", 0)
        domain = session.get("domain", "")
        logger.debug("══════ Step %d  [%s] ══════", step, domain)
        trace_id = trace_id or uuid.uuid4().hex[:12]
        from core.agent_context import reset_chain_call_counters
        reset_chain_call_counters(self._root)
        self._root.query(obs, trace_id=trace_id)
        notify_layers = self._root.collect_notify()
        from core.execution_context import current_decision_cycle
        cycle = current_decision_cycle()
        if cycle and cycle.closed:
            final = cycle.loop_result()
            return {"action_text": final["reply"], "notify_layers": notify_layers,
                    "decision_cycle": final["decision_cycle"]}

        # Use L1's result as the final action.
        # L1's decide() returns {done, result, reasoning} via NOTIFY.
        # Executor formats output without substantive reasoning.
        logger.debug("══════ Step %d  [%s] ══════", step, domain)
        logger.debug("── Assembled NOTIFY ──")
        for layer_name in ("l0_5_1", "l2", "l3"):
            layer_notify = notify_layers.get(layer_name, {})
            if not layer_notify:
                continue
            label = layer_name.replace("l0_5_1", "L1").replace("l2", "L2").replace("l3", "L3")
            logger.debug("  %s: %s", label, json.dumps(layer_notify, ensure_ascii=False, default=str))
        action_text = extract_l1_action(notify_layers)
        if action_text is None:
            raise RuntimeError("L1 did not provide a result")
        logger.debug("  Executor action: %s", action_text)

        result = {
            "action_text": action_text,
            "notify_layers": notify_layers,
        }

        return result
