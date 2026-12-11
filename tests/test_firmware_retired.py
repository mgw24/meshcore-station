"""Ensure browser flashing cannot be accidentally reintroduced."""
from pathlib import Path
import ast

ROOT = Path(__file__).resolve().parents[1]

def read(path):
    return (ROOT / path).read_text(encoding='utf-8')

def test_no_firmware_routes_or_browser_calls():
    tree = ast.parse(read('station/web.py'))
    routes = [
        d.args[0].value
        for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        for d in node.decorator_list if isinstance(d, ast.Call) and d.args
        and isinstance(d.args[0], ast.Constant) and isinstance(d.args[0].value, str)
        and isinstance(d.func, ast.Attribute)
        and isinstance(d.func.value, ast.Name) and d.func.value.id == 'app'
    ]
    assert not any(r.startswith('/api/firmware') for r in routes)
    assert '/api/status' in routes
    assert '/api/channels' in routes
    js = read('static/app.js')
    assert '/api/firmware' not in js
    assert 'firmware-jobs' not in js
    assert 'firmware-form' not in js
    assert "request('/api/status')" in js
    html = read('static/index.html')
    assert 'data-view="firmware"' not in html
    assert 'id="view-firmware"' not in html
    assert 'data-view="monitor"' in html

def test_no_agent_install_or_mount():
    assert not (ROOT / 'firmware-agent/agent.py').exists()
    assert not (ROOT / 'firmware-agent/meshcore-firmware-agent.service').exists()
    assert 'adafruit-nrfutil' not in read('scripts/install.sh')
    assert 'meshcore-firmware-agent' not in read('scripts/install.sh')
    assert '/spool' not in read('compose.yaml')
    assert 'SPOOL_DIR' not in read('station/web.py')
    assert 'systemctl disable --now meshcore-firmware-agent.service' in read('RELEASE-0.9.1.md')
