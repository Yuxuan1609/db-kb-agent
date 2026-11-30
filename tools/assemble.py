"""Assemble component sources into a new writable runtime. Standard library only."""
from pathlib import Path
import argparse
import shutil
import json
import hashlib

PACKAGE = Path(__file__).resolve().parents[1]

def verify_package():
    manifest = json.loads((PACKAGE / 'manifest.json').read_text(encoding='utf-8'))
    if not manifest['files']:
        raise SystemExit('Package manifest has not been finalized')
    for item in manifest['files']:
        file = PACKAGE / item['path']
        if not file.is_file() or hashlib.sha256(file.read_bytes()).hexdigest() != item['sha256']:
            raise SystemExit('Package checksum mismatch: ' + item['path'])

def assemble(target):
    target = Path(target).expanduser().resolve()
    if target == PACKAGE or target in PACKAGE.parents:
        raise SystemExit('Target must not contain the delivery package')
    if target.is_relative_to(PACKAGE) and target.parts[len(PACKAGE.parts)] != 'runtime':
        raise SystemExit('Within the package, only runtime/ may be used')
    if target.exists() and any(target.iterdir()):
        raise SystemExit('Target is nonempty; choose a new runtime to protect existing configuration/data')
    verify_package()
    target.mkdir(parents=True, exist_ok=True)
    def tree(source, dest):
        shutil.copytree(PACKAGE / source, target / dest, dirs_exist_ok=True)
    for component in ('host', 'backend'):
        for name in ('core', 'capability', 'prompts', 'plugins', 'config', 'scripts'):
            if (PACKAGE / component / name).is_dir():
                tree(component + '/' + name, name)
    tree('frontend/app', 'web/app')
    tree('frontend/static', 'web/static')
    tree('docs/reference', 'docs')
    tree('validation/tests', 'tests')
    tree('demos/dispatch/catalog', 'docs/examples/material_driven_kb_v2/kb')
    tree('demos/settlement/catalog', 'docs/examples/material_driven_kb_v2/catalogs/settlement_kb')
    tree('demos/dispatch/materials', 'docs/examples/material_driven_kb_v2/materials')
    shutil.copy2(PACKAGE / 'demos/README.source.md', target / 'docs/examples/material_driven_kb_v2/README.md')
    shutil.copy2(PACKAGE / 'configuration/config.example.yaml', target / 'config.yaml')
    shutil.copy2(PACKAGE / 'configuration/.env.example', target / '.env.example')
    shutil.copy2(PACKAGE / 'configuration/pyproject.toml', target / 'pyproject.toml')
    for rel in ('README.md', 'AGENTS.md', '.gitignore'):
        shutil.copy2(PACKAGE / 'docs/source' / rel, target / rel)
    shutil.copy2(PACKAGE / 'host/requirements.txt', target / 'requirements-host.txt')
    shutil.copy2(PACKAGE / 'backend/requirements.txt', target / 'requirements-backend.txt')
    (target / 'requirements.txt').write_text('-r requirements-host.txt\n-r requirements-backend.txt\n', encoding='utf-8')
    # Keep the dev version aligned with the package-level install entry.
    dev = (PACKAGE / 'requirements-dev.txt').read_text(encoding='utf-8')
    (target / 'requirements-dev.txt').write_text(dev, encoding='utf-8')
    for name in ('data', 'logs', 'session-home'):
        (target / name).mkdir(exist_ok=True)
    print('Runtime assembled: ' + str(target))
    return target

if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--target', type=Path, default=PACKAGE / 'runtime')
    assemble(parser.parse_args().target)
