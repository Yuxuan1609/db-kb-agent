"""prompts/ 单源加载：无缓存读盘 + 启动校验 + snippet 扫描。"""
from __future__ import annotations
import logging
from pathlib import Path

logger = logging.getLogger(__name__)

_PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"
_REQUIRED = ("l1", "compact")


class PromptMissingError(Exception):
    pass


def _safe_name(name: str) -> str:
    if not name or ".." in name or "/" in name or "\\" in name:
        raise PromptMissingError(f"invalid prompt name: {name!r}")
    return name


def get_prompt(name: str) -> str:
    """读 prompts/{name}.md 全文。每次读盘无缓存。缺失/空 → PromptMissingError。"""
    path = _PROMPTS_DIR / (_safe_name(name) + ".md")
    if not path.is_file():
        raise PromptMissingError(f"missing prompt file: {path}")
    text = path.read_text(encoding="utf-8")
    if not text.strip():
        raise PromptMissingError(f"empty prompt file: {path}")
    return text


def list_prompts() -> list[dict]:
    """Enumerate the nine required base prompts; missing files have null metadata."""
    result = []
    for name in _REQUIRED:
        try:
            stat = (_PROMPTS_DIR / f"{name}.md").stat()
            size, mtime = stat.st_size, stat.st_mtime
        except FileNotFoundError:
            size = mtime = None
        result.append({"name": name, "size": size, "mtime": mtime})
    return result


def validate_all() -> None:
    """启动 fail-fast：九个必需文件存在且非空（snippets 不校验）。"""
    for name in _REQUIRED:
        get_prompt(name)


def list_snippets(dir: Path | None = None) -> list[dict]:
    """扫描 {dir}/*.md → [{name, size, mtime}]，文件名序。目录缺失 → []。
    dir 缺省为旧全局 prompts/snippets/（无生产调用方，仅兼容保留）。"""
    d = Path(dir) if dir is not None else _PROMPTS_DIR / "snippets"
    if not d.is_dir():
        return []
    out = []
    for p in sorted(d.glob("*.md"), key=lambda p: p.name):
        st = p.stat()
        out.append({"name": p.stem, "size": st.st_size,
                    "mtime": st.st_mtime})
    return out


def read_fragments(dir: Path) -> list[dict]:
    """扫描 {dir}/*.md → [{"name", "content", "size"}]（文件名序，一次 stat）。
    单文件 OSError/UnicodeDecodeError（含 glob 后消失）→ warning 跳过。
    目录缺失 → []。pin 片段目录读取唯一实现（L2/L3 Manager 与 web_api 共用）。"""
    d = Path(dir)
    if not d.is_dir():
        return []
    out = []
    for p in sorted(d.glob("*.md"), key=lambda p: p.name):
        try:
            out.append({"name": p.stem,
                        "content": p.read_text(encoding="utf-8"),
                        "size": p.stat().st_size})
        except (OSError, UnicodeDecodeError) as e:
            logger.warning("skip fragment %s: %s", p.name, e)
            continue
    return out


def read_snippet(name: str, dir: Path | None = None) -> str:
    """读 {dir}/{name}.md 全文；防路径穿越。缺失 → PromptMissingError。
    dir 缺省为旧全局 prompts/snippets/（无生产调用方，仅兼容保留）。"""
    d = Path(dir) if dir is not None else _PROMPTS_DIR / "snippets"
    path = d / (_safe_name(name) + ".md")
    if not path.is_file():
        raise PromptMissingError(f"missing snippet: {name}")
    return path.read_text(encoding="utf-8")


def create_snippet(name: str, dir: Path | None = None) -> Path:
    """新建 {dir}/{name}.md 空文件（目录缺失则建）。
    dir 缺省为旧全局 prompts/snippets/（无生产调用方，仅兼容保留）。
    名非法 / 已存在 → ValueError。返回创建的路径。"""
    try:
        safe = _safe_name(name)
    except PromptMissingError as e:
        raise ValueError(str(e)) from e
    d = Path(dir) if dir is not None else _PROMPTS_DIR / "snippets"
    d.mkdir(parents=True, exist_ok=True)
    path = d / (safe + ".md")
    if path.exists():
        raise ValueError(f"snippet already exists: {name!r}")
    path.touch()
    return path


def cognitive_dir(session_id: str) -> Path:
    """session 的 .cognitive 根目录：resolve_session_home(sid)/.cognitive。"""
    from core.session import resolve_session_home
    return resolve_session_home(session_id) / ".cognitive"


def snippets_dir(session_id: str) -> Path:
    """session 的 L1 snippet 目录：<home>/.cognitive/snippets。"""
    return cognitive_dir(session_id) / "snippets"


def pins_dir(layer: str) -> Path:
    """全局 pin 目录：<OS home>/.cognitive/pins/{layer}，跨 session 共享。
    layer 仅 l2/l3，非法 → ValueError。"""
    if layer not in ("l2", "l3"):
        raise ValueError(f"invalid layer: {layer}")
    return Path.home() / ".cognitive" / "pins" / layer


def inject_section(prose: str, heading: str, payload: str,
                   position: str = "after") -> str:
    """在 prose 中 heading 行处注入动态 payload（after=紧随 heading 行后 /
    before=heading 行前），heading 必须唯一否则 ValueError。
    节名锚点注入唯一 helper（决策：非通用模板引擎，节名定死）。"""
    if prose.count(heading) != 1:
        raise ValueError(f"heading not unique in prompt: {heading!r}")
    if position == "after":
        return prose.replace(heading, heading + "\n" + payload, 1)
    if position == "before":
        return prose.replace(heading, payload + "\n" + heading, 1)
    raise ValueError(f"unknown position: {position!r}")
