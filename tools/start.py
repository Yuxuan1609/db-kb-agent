"""Start the existing host from an assembled runtime."""
from pathlib import Path
import argparse
import os
import sys

PACKAGE = Path(__file__).resolve().parents[1]

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime', type=Path, default=PACKAGE / 'runtime')
    parser.add_argument('--demo', choices=('dispatch', 'settlement'), default='dispatch')
    parser.add_argument('--host', default='127.0.0.1')
    parser.add_argument('--port', type=int, default=8093)
    parser.add_argument('--dump', action='store_true', help='Existing offline stub; does not generate real knowledge')
    args = parser.parse_args()
    root = args.runtime.expanduser().resolve()
    if not (root / 'core').is_dir() or not (root / 'config.yaml').is_file():
        parser.error('Run tools/assemble.py first')
    os.chdir(root)
    sys.path.insert(0, str(root))
    sys.dont_write_bytecode = True
    from plugins.db_kb.engine import get_kb_workspace
    workspace = get_kb_workspace()
    demo = 'kb' if args.demo == 'dispatch' else 'catalogs/settlement_kb'
    workspace.set_kb_root(root / 'docs/examples/material_driven_kb_v2' / demo)
    workspace.sync_from_disk()
    sys.argv = ['start_web.py', '--host', args.host, '--port', str(args.port)] + (['--dump'] if args.dump else [])
    from scripts.start_web import main as start
    start()

if __name__ == '__main__':
    main()
