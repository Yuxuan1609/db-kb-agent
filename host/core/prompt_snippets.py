"""snippet 启用状态：session-keyed 活内存，默认关、默认 anchor=system。
pin 注入开关：全局活内存（不落库、重启全开），默认开。"""
from __future__ import annotations

_states: dict[str, dict[str, dict]] = {}
_ANCHORS = ("system", "user")

_pin_states: dict[str, bool] = {}
_PIN_LAYERS = ("l2", "l3")


def get_session_snippets(session_id: str) -> dict:
    """{name: {"enabled": bool, "anchor": "system"|"user"}}（copy，无 session → {}）。"""
    return {n: dict(s) for n, s in _states.get(session_id, {}).items()}


def set_session_snippets(session_id: str, table: dict) -> None:
    """整表覆盖 {name: {"enabled", "anchor"}}；anchor 非法 → ValueError。"""
    clean = {}
    for name, s in table.items():
        anchor = s.get("anchor", "system")
        if anchor not in _ANCHORS:
            raise ValueError(f"invalid anchor: {anchor!r}")
        clean[name] = {"enabled": bool(s.get("enabled", False)),
                       "anchor": anchor}
    _states[session_id] = clean


def enabled_names(session_id: str, anchor: str) -> list[str]:
    """该 session 启用且锚点匹配的 snippet 名（名称序）。"""
    return sorted(n for n, s in _states.get(session_id, {}).items()
                  if s["enabled"] and s["anchor"] == anchor)


def get_pin_enabled(layer: str, name: str) -> bool:
    """该 pin 是否注入（活内存、默认开、重启全开）：无记录 → True。"""
    return _pin_states.get(f"{layer}/{name}", True)


def set_pin_enabled(layer: str, name: str, enabled: bool) -> None:
    """置 pin 注入开关（活内存，不持久化）；layer 非 l2/l3 → ValueError。"""
    if layer not in _PIN_LAYERS:
        raise ValueError(f"invalid layer: {layer}")
    _pin_states[f"{layer}/{name}"] = bool(enabled)


def clear_pin_state(layer: str, name: str) -> None:
    """删该 pin 开关记录（无记录静默）；pin 文件删除时调用，重建回默认开。"""
    _pin_states.pop(f"{layer}/{name}", None)


def clear_session(session_id: str) -> None:
    _states.pop(session_id, None)
