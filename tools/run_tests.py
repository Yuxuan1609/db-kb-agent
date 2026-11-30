"""Run offline regressions with inert credentials for client-construction tests."""
from pathlib import Path
import argparse
import os
import subprocess
import sys

PACKAGE = Path(__file__).resolve().parents[1]

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime', type=Path, default=PACKAGE / 'runtime')
    args, pytest_args = parser.parse_known_args()
    runtime = args.runtime.resolve()
    if not (runtime / 'tests').is_dir():
        parser.error('Run tools/assemble.py first')
    env = os.environ.copy()
    # These tests instantiate an SDK client without making HTTP requests.
    # Override real credentials only inside the test subprocess.
    env.update(DEEPSEEK_API_KEY='offline-test-placeholder',
               CATALOG_GENERATION_API_KEY='offline-test-placeholder',
               OPENAI_API_KEY='offline-test-placeholder',
               PYTHONDONTWRITEBYTECODE='1')
    raise SystemExit(subprocess.call([sys.executable, '-B', '-m', 'pytest', 'tests/', '-q', *pytest_args], cwd=runtime, env=env))
