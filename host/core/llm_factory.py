"""Shared LLM client factory — builds from the selected effective configuration."""
import os
from pathlib import Path

from core.env_loader import load_env as _load_env_default

# provider 默认值（均为 OpenAI 兼容协议；custom 必须显式写 base_url）
_PROVIDER_DEFAULTS = {
    "deepseek": {"base_url": "https://api.deepseek.com", "api_key_env": "DEEPSEEK_API_KEY"},
    "openai": {"base_url": "https://api.openai.com", "api_key_env": "OPENAI_API_KEY"},
    "custom": {},
}


def build_llm_client(config_path: Path | None = None, model=None,
                     temperature: float = 0.1, role: str = "main") -> "LLMClient":
    """Build an LLMClient from the selected configuration + .env.

    The active experiment's selected path uses its effective in-memory config,
    including provider overlays. Other explicit paths and normal app clients
    continue reading their source file.

    Args:
        config_path: Path to config.yaml. Auto-detected if None.
        model: Override model name from config. None = use config value.
        temperature: LLM temperature.
        role: "main"（层链）或 "auxiliary"（sub-agent 直建 client），
            对应 config.yaml 的 main_llm / auxiliary_llm 节。
    """
    from core.config_loader import get_config_path, get_runtime_workspace, load_config, read_config_file
    if config_path is None:
        config_path = get_config_path()
    config_path = Path(config_path)

    project_root = config_path.parent
    _load_env_default(project_root)

    if get_runtime_workspace() is not None and config_path.resolve() == get_config_path().resolve():
        raw = load_config()
    else:
        raw = read_config_file(config_path)
    return _build_from_raw(raw, role=role, model=model, temperature=temperature)


def _build_from_raw(raw: dict, role: str = "main", model=None,
                    temperature: float = 0.1) -> "LLMClient":
    """Build an LLMClient from an already-parsed config dict.

    与 build_llm_client 的区别仅在于配置来源（dict vs 文件）——
    供 web_api 的 LLM 配置测试端点用未保存的文本配置直建 client。
    """
    import httpx
    from openai import OpenAI

    from core.llm_client import LLMClient

    cfg = raw.get(f"{role}_llm") or raw.get("main_llm", {})

    provider = cfg.get("provider", "deepseek")
    protocol = cfg.get("protocol", "openai")
    if protocol not in {"openai", "google"}:
        raise ValueError(f"unsupported LLM protocol: {protocol}")
    defaults = ({"base_url": "https://generativelanguage.googleapis.com/v1beta", "api_key_env": "GEMINI_API_KEY"}
                if protocol == "google" else _PROVIDER_DEFAULTS.get(provider, {}))
    base_url = cfg.get("base_url") or defaults.get("base_url", "https://api.deepseek.com")
    api_key_env = cfg.get("api_key_env") or defaults.get("api_key_env", "DEEPSEEK_API_KEY")
    api_key = cfg.get("api_key") or os.environ.get(api_key_env, "")
    if not api_key:
        raise ValueError(
            f"Missing API key for role '{role}' (provider={provider}): "
            f"set {api_key_env} in .env or environment variables (or run with --dump for offline UI preview)."
        )
    if protocol == "google":
        if not (model or cfg.get("model")):
            raise ValueError("Google native protocol requires an explicit model")
        from core.google_native import GoogleNativeClient
        oai = GoogleNativeClient(base_url=base_url, api_key=api_key,
                                 thinking_config=cfg.get("thinking_config"))
    else:
        oai = OpenAI(base_url=base_url, api_key=api_key,
                     timeout=httpx.Timeout(cfg.get("request_timeout_seconds", 600.0), connect=30.0), max_retries=0)

    retry = {**(raw.get("runtime", {}).get("llm_retry") or {}), **(cfg.get("llm_retry") or {})}
    llm = LLMClient(
        oai, model or cfg.get("model", "deepseek-v4-flash"),
        retry_attempts=retry.get("attempts"),
        retry_base_delay=retry.get("base_delay"),
        retry_max_delay=retry.get("max_delay"))
    llm.temperature = temperature
    mt = cfg.get("max_tokens")
    if mt is not None:
        llm.max_tokens = mt
    if cfg.get("thinking", False):
        llm.thinking_enabled = True
        effort = cfg.get("thinking_effort", "high")
        llm.thinking_effort = effort
    return llm
