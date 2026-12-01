"""Offline delivery checks. Never calls a model or executes SQL."""
from pathlib import Path
import argparse
import sys
import os
import json

PACKAGE = Path(__file__).resolve().parents[1]

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--runtime', type=Path, default=PACKAGE / 'runtime')
    parser.add_argument('--report', type=Path)
    args = parser.parse_args()
    root = args.runtime.resolve()
    report_path = args.report.resolve() if args.report else None
    os.chdir(root)
    sys.path.insert(0, str(root))
    sys.dont_write_bytecode = True
    from core.prompt_loader import validate_all
    validate_all()
    from core.config_loader import load_config
    cfg = load_config()
    assert cfg['plugins'] == ['db_kb', 'catalog_builder']
    assert len(cfg['catalog_library']['roots']) == 2
    assert all(not value.get('api_key') for key, value in cfg.items() if key.endswith('_llm'))
    from plugins.db_kb.asset_loader import load_knowledge_assets
    from plugins.db_kb.asset_views import render_asset_views
    from plugins.db_kb.engine import get_kb_workspace
    from plugins.db_kb.frontend_catalogs import list_frontend_catalogs
    demos = []
    for rel in cfg['catalog_library']['roots']:
        path = root / rel
        assets = load_knowledge_assets(path)
        assert assets is not None
        pages = render_asset_views(assets)
        assert all((path / name).read_text(encoding='utf-8') == content for name, content in pages.items())
        demos.append({'catalog_id': assets.metadata.get('catalog_id'), 'nodes': len(assets.nodes), 'edges': len(assets.edges), 'texts': len(assets.texts), 'source_versions': len(assets.source_versions), 'derived_pages': len(pages)})
    ws = get_kb_workspace()
    ws.set_kb_root(root / cfg['catalog_library']['roots'][0])
    ws.sync_from_disk()
    assert len(list_frontend_catalogs(ws)['catalogs']) == 2
    from core.plugin_registry import mount_plugin_tools, get_registered_plugins
    from core.tools.registry import ToolRegistry
    main_registry, sub_registry = ToolRegistry(), ToolRegistry('sub')
    mounted = mount_plugin_tools(main_registry, sub_registry)
    assert {'db_kb', 'catalog_builder'} <= set(get_registered_plugins())
    assert {'catalog_builder', 'catalog_finalize', 'db_kb_search'} <= mounted
    from core.web_api import create_app
    from fastapi.testclient import TestClient
    with TestClient(create_app()) as client:
        assert client.get('/').status_code == 200
        assert client.get('/api/plugins/db_kb/catalogs').status_code == 200
        for rel in cfg['catalog_library']['roots']:
            response = client.post('/api/plugins/db_kb/sync', json={'catalog_root': str(root / rel)})
            assert response.status_code == 200, response.text
        index = (root / 'web/static/index.html').read_text(encoding='utf-8')
        import re
        for asset in re.findall(r'(?:src|href)="(/static/[^\"]+)"', index):
            assert client.get(asset).status_code == 200, asset
    warnings = []
    try:
        from plugins.db_kb.doc_parser.docx_parse import parse_docx
        from plugins.db_kb.doc_parser.pdf_parse import open_pdf
    except (ImportError, OSError) as exc:
        warnings.append(f"Full Word/PDF parser unavailable ({type(exc).__name__}). Basic readers will be tried per document.")
    import plugins.db_kb.sql_structure
    result = {'status': 'passed', 'llm_calls': 0, 'sql_executions': 0, 'demos': demos, 'mounted_tools': sorted(mounted), 'checks': ['base prompts', 'two demo catalogs', 'derived views', 'dual plugin mounts', 'HTTP root/static/catalog/switch', 'SQL parser import'], 'warnings': warnings}
    if not warnings:
        result['checks'].append('DOCX/PDF parser imports')
    if report_path:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps(result, ensure_ascii=False, indent=2))

if __name__ == '__main__':
    main()
