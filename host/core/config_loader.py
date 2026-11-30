"""Shared config loader — reads config.yaml once, provides sections."""
from __future__ import annotations

from pathlib import Path
import copy
import logging
import sys
import yaml

logger = logging.getLogger(__name__)

_config: dict | None = None
_config_path: Path | None = None
_project_root: Path | None = None
_runtime_workspace: Path | None = None


def read_config_file(path: Path | str) -> dict:
    """Read an independent configuration without rebinding the host singleton."""
    with Path(path).expanduser().open(encoding="utf-8") as stream:
        parsed = yaml.load(stream, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader)) or {}
    if not isinstance(parsed, dict):
        raise ValueError("configuration must be a mapping")
    return parsed


def get_config_path() -> Path:
    """Return the configuration source selected at runtime initialization."""
    return _config_path or Path(__file__).resolve().parent.parent / "config.yaml"


def get_runtime_workspace() -> Path | None:
    """Return the independent writable workspace, or None for ordinary setup."""
    return _runtime_workspace


def configure_runtime_paths(workspace: Path | str, *, project_root: Path | str | None = None,
                            config_path: Path | str | None = None) -> None:
    """Bind one experiment's storage before stores, chain or log handlers exist.

    Provider/tool settings stay in the source config. Only writable data/KB/log
    paths are overlaid in memory; credentials/config files are never copied.
    """
    global _config, _config_path, _project_root, _runtime_workspace
    writable = Path(workspace).expanduser().resolve()
    source_root = Path(project_root or Path(__file__).resolve().parent.parent).expanduser().resolve()
    source_config = Path(config_path or source_root / "config.yaml").expanduser().resolve()
    if _runtime_workspace is not None:
        if (writable, source_root, source_config) != (_runtime_workspace, _project_root, _config_path):
            raise RuntimeError("this process already uses another runtime workspace or configuration")
        return
    # Imports alone do not initialize storage. Reject live global resources rather
    # than rebinding them and sending later writes to a different experiment.
    consumers = (
        ("core.session", "_store"), ("core.runtime_registry", "_chain"),
        ("core.layers.logging_setup", "_routing_handlers"),
        ("core.input_pool", "_pool"), ("core.task_runner", "_runner"),
    )
    for module_name, attribute in consumers:
        module = sys.modules.get(module_name)
        if module is not None and getattr(module, attribute, None):
            raise RuntimeError(f"initialize experiment storage before {module_name}.{attribute}; use a separate process")
    with source_config.open(encoding="utf-8") as stream:
        parsed = yaml.safe_load(stream) or {}
    if not isinstance(parsed, dict):
        raise ValueError("runtime configuration must be a mapping")
    effective = copy.deepcopy(parsed)
    effective["paths"] = dict(effective.get("paths") or {})
    effective["paths"].update({"data_dir": str(writable / "data"),
                                "log_dir": str(writable / "logs")})
    effective["knowledge"] = dict(effective.get("knowledge") or {})
    effective["knowledge"].update({"default_path": str(writable / "data" / "knowledge"),
                                    "named_dir": str(writable / "data" / "kb")})
    _config, _config_path = effective, source_config
    _project_root, _runtime_workspace = source_root, writable


def load_config(path: Path | str | None = None) -> dict:
    """Load config.yaml once, return the full dict."""
    global _config, _config_path
    if _config is not None:
        return _config
    if path is None:
        path = get_config_path()
    _config_path = Path(path)
    with open(_config_path, encoding="utf-8") as f:
        _config = yaml.safe_load(f) or {}
    return _config


def get_paths() -> dict:
    """解析 `paths:` 配置节，相对项目根的路径统一转绝对 Path。

    vendor_dir/model_dir 可配置为 null（无 vendored 依赖/本地模型时回退）。
    返回 {vendor_dir, model_dir, data_dir, log_dir}，键值均为 Path | None。
    """
    cfg = load_config().get("paths") or {}
    root = _project_root or Path(__file__).resolve().parent.parent

    def _abs(key: str, default: str):
        v = cfg.get(key, default)
        if v is None:
            return None
        p = Path(v)
        return p if p.is_absolute() else root / p

    return {
        "vendor_dir": _abs("vendor_dir", "vendor"),
        "model_dir": _abs("model_dir", "embeddinggemma"),
        "data_dir": _abs("data_dir", "data"),
        "log_dir": _abs("log_dir", "logs"),
    }


def get_section(*keys, default=None):
    """Traverse nested keys, return the subtree or default.

    get_section('runtime') → config['runtime']
    get_section('l3', 'match_scores') → config['l3']['match_scores']
    """
    cfg = load_config()
    for k in keys:
        if not isinstance(cfg, dict):
            return default
        cfg = cfg.get(k)
        if cfg is None:
            return default
    return cfg


# 层消费者：缺省 main；其余（工具）缺省走 default_tool → auxiliary
_LAYER_CONSUMERS = frozenset({"l1", "l2", "l3"})


def get_llm_role(consumer: str) -> str:
    """消费者 → LLM role 解析（config.yaml llm_assignment 节）。

    role 对应 `<role>_llm` provider 配置节（可任意扩展，缺省回退 main_llm）。
    分配优先级：llm_assignment[consumer] > 层消费者缺省 main /
    工具消费者缺省 llm_assignment["default_tool"]（再缺省 auxiliary）。
    """
    assign = get_section("llm_assignment", default={}) or {}
    if not isinstance(assign, dict):
        return "main" if consumer in _LAYER_CONSUMERS else "auxiliary"
    role = assign.get(consumer)
    if role:
        return str(role)
    if consumer in _LAYER_CONSUMERS:
        return "main"
    return str(assign.get("default_tool") or "auxiliary")


def resolve_explicit_role(role: str, consumer: str) -> str:
    """Resolve an explicit override without failing the request.

    Unknown names warn and fall back to the consumer assignment, then main.
    """
    requested = str(role or "").strip()
    raw = _config if _config is not None else load_config()
    if requested and isinstance(raw, dict) and f"{requested}_llm" in raw:
        return requested
    fallback = get_llm_role(consumer)
    if isinstance(raw, dict) and raw and f"{fallback}_llm" not in raw and "main_llm" in raw:
        fallback = "main"
    logger.warning("unknown llm role %r for %s; using %s", requested, consumer, fallback)
    return fallback
