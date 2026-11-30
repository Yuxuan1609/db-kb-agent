"""Web attachments: saved files/path references, transient L1 image content."""
from __future__ import annotations

import base64
from pathlib import Path, PureWindowsPath
import uuid
from typing import AsyncIterable

from core.session import get_session_store, resolve_session_home

MAX_IMAGE_BYTES = 10 * 1024 * 1024
MAX_IMAGES = 4
_IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                ".gif": "image/gif", ".webp": "image/webp"}


def _metadata(path: Path) -> dict:
    if not path.is_file():
        raise ValueError(f"文件不存在或不是普通文件：{path}")
    mime = _IMAGE_TYPES.get(path.suffix.lower(), "")
    size = path.stat().st_size
    if mime and size > MAX_IMAGE_BYTES:
        raise ValueError(f"图片超过 10 MiB：{path.name}")
    return {"path": str(path), "name": path.name, "size": size, "mime": mime}


async def save_upload(session_id: str, filename: str, chunks: AsyncIterable[bytes]) -> dict:
    """Atomically save a raw streamed file under the session home; return a reference."""
    if get_session_store().get_session(session_id) is None:
        raise KeyError(session_id)
    name = PureWindowsPath(filename).name
    if (not name or name in (".", "..") or name.endswith((".", " "))
            or any(c in name for c in '<>:"/\\|?*')
            or any(ord(c) < 32 for c in name)):
        raise ValueError("无效文件名")
    directory = resolve_session_home(session_id) / ".cognitive" / "uploads" / uuid.uuid4().hex
    directory.mkdir(parents=True)
    temporary = directory / "upload.part"
    target = directory / name
    try:
        size = 0
        with temporary.open("xb") as output:
            async for chunk in chunks:
                size += len(chunk)
                if name.lower().endswith(tuple(_IMAGE_TYPES)) and size > MAX_IMAGE_BYTES:
                    raise ValueError("图片超过 10 MiB")
                output.write(chunk)
        if get_session_store().get_session(session_id) is None:
            raise KeyError(session_id)
        temporary.replace(target)
        return _metadata(target)
    except BaseException:
        temporary.unlink(missing_ok=True)
        target.unlink(missing_ok=True)
        directory.rmdir()
        raise


def prepare_attachments(session_id: str, paths: list[str]) -> list[dict]:
    """Resolve user-supplied local files; retain metadata only, never image bytes."""
    home = resolve_session_home(session_id)
    result = []
    for value in paths:
        if not value.strip():
            raise ValueError("附件路径不能为空")
        path = Path(value.strip().strip('"')).expanduser()
        if not path.is_absolute():
            path = home / path
        result.append(_metadata(path.resolve()))
    if sum(bool(item["mime"]) for item in result) > MAX_IMAGES:
        raise ValueError("每次提交最多 4 张图片")
    return result


def attachment_text(text: str, attachments: list[dict]) -> str:
    """Compose persistent user text with image placeholders and actual file paths."""
    lines = [text] if text else []
    for item in attachments:
        label = f"[图片: {item['name']}]" if item["mime"] else f"[文件: {item['name']}]"
        lines.append(f"{label} {item['path']}")
    return "\n".join(lines)


def model_user_content(text: str, attachments: list[dict]) -> str | list[dict]:
    """Read images only for the current L1 invocation, without provider capability checks."""
    images = []
    for item in attachments:
        if not item["mime"]:
            continue
        with Path(item["path"]).open("rb") as source:
            data = source.read(MAX_IMAGE_BYTES + 1)
        if len(data) > MAX_IMAGE_BYTES:
            raise ValueError(f"图片超过 10 MiB：{item['name']}")
        encoded = base64.b64encode(data).decode("ascii")
        images.append({"type": "image_url", "image_url": {
            "url": f"data:{item['mime']};base64,{encoded}"}})
    return [{"type": "text", "text": text}, *images] if images else text
