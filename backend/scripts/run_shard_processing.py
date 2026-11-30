"""Standalone Stage 2 semantic processing using the project's LLM configuration."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from plugins.db_kb.processing_runner import main


if __name__ == "__main__":
    main()
