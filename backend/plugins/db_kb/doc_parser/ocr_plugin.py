"""Baidu OCR plugin. Credentials come from the environment or OCR.txt, never from source literals."""

from __future__ import annotations

import base64
import io
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

DEFAULT_CREDENTIALS = Path("OCR.txt")
FALLBACK_CREDENTIALS = Path(r"D:\skillproject\OCR.txt")


class OcrNotConfigured(RuntimeError):
    code = "ocr_not_configured"


class OcrFailed(RuntimeError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def parse_credential_text(text: str) -> tuple[str, str] | None:
    found = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        found[key.strip().lower().replace("-", "_")] = value.strip()
    api_key = found.get("api_key") or found.get("apikey")
    secret = found.get("secret_key") or found.get("secretkey")
    if api_key and secret:
        return api_key, secret
    return None


def load_credentials() -> tuple[str, str] | None:
    api_key = os.environ.get("BAIDU_OCR_API_KEY", "").strip()
    secret = os.environ.get("BAIDU_OCR_SECRET_KEY", "").strip()
    if api_key and secret:
        return api_key, secret
    configured = os.environ.get("BAIDU_OCR_CREDENTIALS_FILE", "").strip()
    candidates = [Path(configured)] if configured else [DEFAULT_CREDENTIALS, FALLBACK_CREDENTIALS]
    for path in candidates:
        if path.is_file():
            parsed = parse_credential_text(path.read_text(encoding="utf-8"))
            if parsed:
                return parsed
    return None


def redact(message: str, secrets: tuple[str, ...] = ()) -> str:
    cleaned = message
    for secret in secrets:
        if secret:
            cleaned = cleaned.replace(secret, "[redacted]")
    return cleaned


def _post(url: str, fields: dict, secrets: tuple[str, ...]) -> dict:
    payload = urlencode(fields).encode("ascii")
    request = Request(url, data=payload, headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urlopen(request, timeout=45) as response:
            import json
            result = json.load(response)
    except Exception as exc:
        raise OcrFailed("ocr_http_error", redact(str(exc), secrets)) from exc
    if "error_code" in result:
        raise OcrFailed("ocr_api_error", f"百度 OCR 错误 {result['error_code']}：{result.get('error_msg', '未知错误')}")
    return result


def render_page_png(pdf_path, page_number: int) -> bytes:
    poppler = shutil.which("pdftoppm")
    if poppler:
        with tempfile.TemporaryDirectory(prefix="term03-ocr-") as folder:
            prefix = str(Path(folder) / "page")
            subprocess.run(
                [poppler, "-f", str(page_number), "-l", str(page_number), "-singlefile", "-r", "150", "-png", str(pdf_path), prefix],
                check=True,
                capture_output=True,
            )
            return Path(prefix + ".png").read_bytes()
    try:
        import pypdfium2 as pdfium
    except ImportError as exc:
        raise OcrFailed("renderer_unavailable", "未找到 pdftoppm，且当前环境没有可选的 pypdfium2。") from exc
    document = pdfium.PdfDocument(str(pdf_path))
    try:
        page = document[page_number - 1]
        bitmap = page.render(scale=150 / 72)
        image = bitmap.to_pil()
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        page.close()
        return buffer.getvalue()
    except Exception as exc:
        raise OcrFailed("renderer_failed", f"PDF 页面渲染失败：{exc}") from exc
    finally:
        document.close()


class BaiduOcrPlugin:
    """Online general OCR. No dialogs. Missing credentials raise OcrNotConfigured."""

    name = "baidu_general"

    def recognize_page(self, pdf_path, page_number: int) -> dict:
        loaded = load_credentials()
        if not loaded:
            raise OcrNotConfigured("未配置 BAIDU_OCR_API_KEY / BAIDU_OCR_SECRET_KEY，且未找到 OCR 凭据文件")
        api_key, secret = loaded
        secrets = (api_key, secret)
        token = _post(
            "https://aip.baidubce.com/oauth/2.0/token",
            {"grant_type": "client_credentials", "client_id": api_key, "client_secret": secret},
            secrets,
        )
        access = token.get("access_token")
        if not access:
            raise OcrFailed("ocr_auth_failed", "百度 OCR 鉴权失败")
        image = base64.b64encode(render_page_png(pdf_path, page_number)).decode("ascii")
        result = _post(
            "https://aip.baidubce.com/rest/2.0/ocr/v1/general?" + urlencode({"access_token": access}),
            {"image": image, "detect_direction": "true"},
            secrets + (access,),
        )
        words = []
        for item in result.get("words_result") or []:
            text = item.get("words") or ""
            location = item.get("location") or {}
            box = None
            if {"left", "top", "width", "height"} <= set(location):
                left = float(location["left"])
                top = float(location["top"])
                box = [left, top, left + float(location["width"]), top + float(location["height"])]
            if text:
                words.append({"text": text, "bbox": box})
        if not words:
            raise OcrFailed("ocr_empty", "OCR 未识别到文字")
        return {"plugin": self.name, "text": "\n".join(item["text"] for item in words), "words": words}
