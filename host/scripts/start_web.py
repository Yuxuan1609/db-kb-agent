"""启动 Web UI。用法：

    python scripts/start_web.py              正常模式（真实 LLM）
    python scripts/start_web.py --dump       prompt dump 模式（stub LLM，终端打印累积 prompt）
    python scripts/start_web.py --dump --port 8003
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dump", action="store_true",
                        help="prompt dump 模式：stub LLM，不调真实 API")
    parser.add_argument("--port", type=int, default=None)
    parser.add_argument("--host", default="127.0.0.1")
    args = parser.parse_args()

    if args.dump:
        os.environ["COGNITIVE_LLM"] = "dump"

    argv = ["web_app.py", "--host", args.host]
    if args.port:
        argv += ["--port", str(args.port)]
    sys.argv = argv

    from scripts.web_app import main as web_main
    web_main()


if __name__ == "__main__":
    main()
