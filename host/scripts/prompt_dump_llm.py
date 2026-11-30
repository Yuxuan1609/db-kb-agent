"""Stub LLM：打印每次调用实际生效的 prompt（只看本轮，不累积）。

用途：自己在终端看 L1 实际吃到了什么 prompt。不调真实 API。

启动（必须在 setup_executor 之前 install，web_app 已接好环境变量）：

    COGNITIVE_LLM=dump python scripts/start_web.py --dump

每次 chat()：
- stdout 只打出**本次调用**的 system/user 段（分节标注、带 call #），不累积历史调用
- 普通调用：回复就是这份 dump
- json_mode：包成 {"done": true, "result": dump, ...} 让 agent 循环能结束
"""
from __future__ import annotations

import json
import os

from core.llm_client import LLMClient, LLMResponse


class PromptDumpLLM(LLMClient):
    def __init__(self):
        super().__init__(PromptDumpLLM, "dump")
        self.model = "dump"
        self.calls = 0

    def chat(self, messages: list, tools: list | None = None,
             json_mode: bool = False, **kwargs) -> LLMResponse:
        self.calls += 1
        systems, users = [], []
        for m in messages:
            role = m.get("role")
            if role not in ("system", "user"):
                continue
            content = m.get("content") or ""
            if isinstance(content, list):
                content = json.dumps(content, ensure_ascii=False)
            (systems if role == "system" else users).append(content)
        sections = ([f"[system #{i}]\n{c}" for i, c in enumerate(systems, 1)]
                    + [f"[user #{i}]\n{c}" for i, c in enumerate(users, 1)])
        dump = (f"===== prompt dump call #{self.calls} "
                f"({len(systems)} system msgs, {len(users)} user msgs) =====\n"
                + "\n\n".join(sections))
        print(dump, flush=True)
        if json_mode:
            text = json.dumps({
                "done": True,
                "result": dump,
                "reasoning": "prompt-dump stub",
            }, ensure_ascii=False)
        else:
            text = dump
        return LLMResponse(text=text, tool_calls=[])


def install() -> PromptDumpLLM:
    stub = PromptDumpLLM()
    import core.llm_factory as lf
    lf.build_llm_client = lambda *a, **k: stub
    return stub


if os.environ.get("COGNITIVE_LLM") == "dump":
    install()
