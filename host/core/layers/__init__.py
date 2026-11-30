"""Layer package — single-layer L1 orchestrator chain."""
from __future__ import annotations

from core.layers.base import LayerManager, LayerAgent
from core.layers.comm import UpwardComm, DownwardComm
from core.layers.l0_5_1.manager import L0_5_1Manager, L1Agent


def build_chain(philosophy=None, flexible_knowledge=None, skill_layer=None,
                auxiliary_llm=None,
                knowledge_stores: dict | None = None,
                layer_llms: dict | None = None) -> L0_5_1Manager:
    """Build the single-layer L1 orchestrator node.

     Extra arguments (philosophy, flexible_knowledge, skill_layer, knowledge_stores)
    are accepted as optional no-ops for backward compatibility with existing tests.
    """
    from core.layers.comm import UpwardComm as CommUp, DownwardComm as CommDown

    _llms = layer_llms or {}
    l1_llm = _llms.get("l1", auxiliary_llm)
    l1 = L0_5_1Manager(
        philosophy=philosophy,
        auxiliary_llm=l1_llm,
        downstream=None,
        upward=CommUp("l0_5_1"),
        downward=CommDown("l0_5_1"),
    )
    return l1


__all__ = [
    "LayerManager",
    "LayerAgent",
    "UpwardComm",
    "DownwardComm",
    "L0_5_1Manager",
    "L1Agent",
    "build_chain",
]
