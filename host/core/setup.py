# core/setup.py
"""Shared executor/chain setup — used by both CLI and Web UI."""
from __future__ import annotations
from pathlib import Path
from typing import Any

from core.env_loader import load_env
from core.llm_factory import build_llm_client
from core.chain_factory import build_default_chain
from core.executor import Executor
from core.runtime_registry import register_runtime


def setup_executor(project_root: Path | None = None, *, workspace: Path | None = None,
                   config_path: Path | None = None, seed: bool = False,
                   layer_llms: dict | None = None, auxiliary_llm=None) -> tuple[Any, Any]:
    """Create and wire llm → L1 chain → executor. Returns (chain, executor)."""
    if project_root is None:
        project_root = Path(__file__).resolve().parent.parent
    project_root = Path(project_root).resolve()
    source_config = Path(config_path or project_root / "config.yaml").resolve()
    if workspace is None:
        from core.config_loader import get_runtime_workspace
        if get_runtime_workspace() is not None:
            raise RuntimeError("an experiment runtime is already initialized; reuse its explicit workspace")
    if workspace is not None:
        from core.config_loader import configure_runtime_paths
        configure_runtime_paths(workspace, project_root=project_root, config_path=source_config)
        from core.runtime_registry import get_chain, get_executor
        existing_chain, existing_executor = get_chain(), get_executor()
        if existing_chain is not None and existing_executor is not None:
            return existing_chain, existing_executor
    elif config_path is not None:
        from core.config_loader import load_config
        load_config(source_config)
    load_env(project_root)

    from core.layers.logging_setup import install_routing_handlers
    install_routing_handlers()

    from core.config_loader import get_llm_role
    consumers = ("l1",)
    clients = {}
    resolved_llms = dict(layer_llms or {})
    for c in consumers:
        if c in resolved_llms:
            continue
        if auxiliary_llm is not None:
            resolved_llms[c] = auxiliary_llm
            continue
        r = get_llm_role(c)
        if r not in clients:
            clients[r] = build_llm_client(source_config, role=r)
        resolved_llms[c] = clients[r]
    kwargs = {}
    if workspace is not None:
        from core.config_loader import get_paths
        kwargs["data_dir"] = get_paths()["data_dir"]
    chain = build_default_chain(
        Path(workspace) if workspace is not None else project_root,
        seed=seed,
        auxiliary_llm=auxiliary_llm if auxiliary_llm is not None else resolved_llms["l1"],
        layer_llms=resolved_llms,
        **kwargs,
    )
    executor = Executor(layer_root=chain)
    register_runtime(chain, executor)
    return chain, executor
