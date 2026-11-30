"""Google generateContent transport behind the shared LLMClient interface.

Only public thought text is surfaced as reasoning. Opaque provider parts are
retained for signature replay; they are never interpreted as instructions.
"""
from __future__ import annotations

import copy
import json
from types import SimpleNamespace as NS
from urllib.parse import quote
import uuid

import httpx


class GoogleResponseError(ValueError):
    def __init__(self, error):
        self.status_code = error.get("code", 500) if isinstance(error, dict) else 500
        super().__init__("Google API error: " + json.dumps(error, ensure_ascii=False))


class GoogleNativeClient:
    protocol = "google"

    def __init__(self, *, base_url: str, api_key: str, thinking_config=None):
        self.base_url = base_url.rstrip("/")
        self.thinking_config = copy.deepcopy(thinking_config or {})
        self._client = httpx.Client(timeout=httpx.Timeout(600.0, connect=30.0),
                                    headers={"x-goog-api-key": api_key})
        self.chat = NS(completions=self)

    def build_request(self, params: dict) -> httpx.Request:
        """Build the actual native request, also used for offline size checks."""
        contents, systems, names = [], [], {}
        for message in params.get("messages", []):
            role, content = message.get("role"), message.get("content")
            if role in {"system", "developer"}:
                systems.extend(self._text_parts(content))
                continue
            if role == "tool":
                call_id = message.get("tool_call_id", "")
                name, native_id = names.get(call_id, (message.get("name"), None))
                if not name:
                    raise ValueError(f"Google functionResponse has no matching call: {call_id}")
                try:
                    result = json.loads(content) if isinstance(content, str) else content
                except ValueError:
                    result = content
                response = {"name": name, "response": result if isinstance(result, dict) else {"result": result}}
                if native_id:
                    response["id"] = native_id
                parts = [{"functionResponse": response}]
                native_role = "user"
            else:
                native_role = "model" if role == "assistant" else "user"
                saved = message.get("google_parts")
                parts = copy.deepcopy(saved) if isinstance(saved, list) and saved else self._text_parts(content)
                # History repair can remove an unanswered call. Do not reinsert
                # it from opaque provider metadata on the next native request.
                ids = iter(message.get("google_call_ids") or [])
                kept_ids = {call["id"] for call in message.get("tool_calls") or []}
                if message.get("google_call_ids"):
                    parts = [part for part in parts if "functionCall" not in part or next(ids, None) in kept_ids]
                elif not kept_ids:
                    parts = [part for part in parts if "functionCall" not in part]
                native_calls = [p["functionCall"] for p in parts if "functionCall" in p]
                for index, call in enumerate(message.get("tool_calls") or []):
                    fn = call.get("function") or {}
                    native = native_calls[index] if index < len(native_calls) else None
                    names[call["id"]] = (fn.get("name"), native.get("id") if native else None)
                    if not saved:
                        arguments = fn.get("arguments") or "{}"
                        parts.append({"functionCall": {"name": fn["name"], "args": json.loads(arguments)}})
            if not parts:
                continue
            # Parallel results must occupy the same user content.
            if contents and contents[-1]["role"] == native_role:
                contents[-1]["parts"].extend(parts)
            else:
                contents.append({"role": native_role, "parts": parts})
        generation = {}
        for source, target in (("temperature", "temperature"), ("max_tokens", "maxOutputTokens"),
                               ("top_p", "topP"), ("stop", "stopSequences")):
            if source in params:
                generation[target] = params[source]
        if params.get("response_format", {}).get("type") == "json_object":
            generation["responseMimeType"] = "application/json"
        thinking = copy.deepcopy(self.thinking_config)
        if (params.get("extra_body") or {}).get("thinking", {}).get("type") == "enabled":
            thinking.setdefault("includeThoughts", True)
        if thinking:
            generation["thinkingConfig"] = thinking
        body = {"contents": contents}
        if systems:
            body["systemInstruction"] = {"parts": systems}
        if generation:
            body["generationConfig"] = generation
        declarations = []
        for tool in params.get("tools") or []:
            fn = tool.get("function", tool)
            declarations.append({"name": fn["name"], **({"description": fn["description"]} if fn.get("description") else {}),
                                 "parametersJsonSchema": fn.get("parameters", {"type": "object"})})
        if declarations:
            body["tools"] = [{"functionDeclarations": declarations}]
        choice = params.get("tool_choice")
        if choice:
            config = ({"mode": {"auto": "AUTO", "required": "ANY", "none": "NONE"}[choice]}
                      if isinstance(choice, str) else {"mode": "ANY", "allowedFunctionNames": [choice["function"]["name"]]})
            body["toolConfig"] = {"functionCallingConfig": config}
        extra = copy.deepcopy(params.get("extra_body") or {})
        extra.pop("thinking", None)
        body.update(extra)
        operation = "streamGenerateContent" if params.get("stream") else "generateContent"
        url = f"{self.base_url}/models/{quote(params['model'].removeprefix('models/'), safe='')}:{operation}"
        if params.get("stream"):
            url += "?alt=sse"
        return self._client.build_request("POST", url, json=body,
                                          headers=params.get("extra_headers"),
                                          **({"timeout": params["timeout"]} if "timeout" in params else {}))

    @staticmethod
    def _text_parts(content):
        if isinstance(content, str):
            return [{"text": content}] if content else []
        parts = []
        for item in content or []:
            if item.get("type") == "text":
                parts.append({"text": item["text"]})
            elif item.get("type") == "image_url":
                image = item["image_url"]
                url = image.get("url") if isinstance(image, dict) else image
                if url.startswith("data:") and ";base64," in url:
                    mime, data = url[5:].split(";base64,", 1)
                    parts.append({"inlineData": {"mimeType": mime, "data": data}})
                else:
                    raise ValueError("Google native images require inline base64 data")
            else:
                raise ValueError(f"Unsupported Google native content part: {item.get('type')}")
        return parts

    def request_json_bytes(self, params):
        return len(self.build_request(params).content)

    def create(self, **params):
        request = self.build_request(params)
        response = self._client.send(request, stream=bool(params.get("stream")))
        try:
            response.raise_for_status()
        except httpx.HTTPStatusError:
            try:
                response.read()
                try:
                    error = response.json().get("error", {})
                    if not isinstance(error, dict):
                        error = {"message": str(error)}
                except ValueError:
                    error = {"message": response.text[:2000]}
                error["code"] = response.status_code
            finally:
                response.close()
            raise GoogleResponseError(error)
        if params.get("stream"):
            return self._stream(response)
        try:
            data = response.json()
            parts, usage = self._response(data)
            text, reasoning, calls = self._parts(parts)
            return NS(choices=[NS(message=NS(content=text, reasoning_content=reasoning,
                                            tool_calls=calls, google_parts=parts))], usage=usage)
        finally:
            response.close()

    @staticmethod
    def _response(data):
        if data.get("error"):
            raise GoogleResponseError(data["error"])
        candidates = data.get("candidates") or []
        if not candidates and not data.get("usageMetadata"):
            raise ValueError("Google response has no candidate: " + json.dumps(data.get("promptFeedback", {})))
        candidate = candidates[0] if candidates else {}
        reason = candidate.get("finishReason")
        if reason and reason not in {"STOP", "MAX_TOKENS"}:
            raise ValueError(f"Google generation stopped: {reason}")
        if reason == "MAX_TOKENS":
            raise ValueError("Google generation exceeded max output tokens; response is incomplete")
        raw = data.get("usageMetadata") or {}
        output = raw.get("candidatesTokenCount")
        thoughts = raw.get("thoughtsTokenCount")
        usage = NS(prompt_tokens=raw.get("promptTokenCount"),
                   completion_tokens=(output + (thoughts or 0)) if output is not None else None)
        return copy.deepcopy(candidate.get("content", {}).get("parts") or []), usage

    @staticmethod
    def _parts(parts):
        text, reasoning, calls = [], [], []
        for part in parts:
            if "text" in part:
                (reasoning if part.get("thought") else text).append(part["text"])
            if "functionCall" in part:
                fn = part["functionCall"]
                calls.append(NS(id=fn.get("id") or "google_" + uuid.uuid4().hex,
                                function=NS(name=fn["name"], arguments=json.dumps(fn.get("args", {}), ensure_ascii=False))))
        return "".join(text), "".join(reasoning), calls

    def _stream(self, response):
        index, finished, seen = 0, False, False
        def event(lines):
            nonlocal index, finished, seen
            if not lines:
                return NS(choices=[], usage=None, control=True)
            data = json.loads("\n".join(lines))
            parts, usage = self._response(data)
            seen = seen or bool(data.get("candidates"))
            finished = finished or bool((data.get("candidates") or [{}])[0].get("finishReason"))
            text, reasoning, calls = self._parts(parts)
            deltas = []
            for call in calls:
                deltas.append(NS(index=index, id=call.id, function=call.function))
                index += 1
            return NS(choices=[NS(delta=NS(content=text, reasoning_content=reasoning, tool_calls=deltas))]
                      if parts else [], usage=usage, google_parts=parts)
        try:
            lines = []
            for line in response.iter_lines():
                if not line:
                    yield event(lines)
                    lines = []
                elif line.startswith("data:"):
                    lines.append(line[5:].lstrip())
            if lines:
                yield event(lines)
            if not seen or not finished:
                raise httpx.RemoteProtocolError("Google stream ended without a terminal finishReason")
        finally:
            response.close()

    def close(self):
        self._client.close()
