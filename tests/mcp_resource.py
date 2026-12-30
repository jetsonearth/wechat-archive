import base64, tempfile
from pathlib import Path
from unittest.mock import patch
from starlette.testclient import TestClient
from wx_mcp import server
with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    account = root / 'account'
    media = account / 'msg/file/2026-01'
    media.mkdir(parents=True)
    file = media / 'synthetic.pdf'
    file.write_bytes(b'%PDF-synthetic')
    token_file = root / 'token'
    token_file.write_text('synthetic-test-token')
    with patch.object(server.paths, 'current_account', return_value={'dir': account}), patch.object(server, 'TOKEN_PATH', token_file):
        server.remember_paths({'path': str(file)})
        with TestClient(server.BearerAuth(server.mcp.streamable_http_app()), base_url='http://127.0.0.1:8765') as client:
            result = client.post('/mcp', headers={'Authorization':'Bearer synthetic-test-token', 'Accept':'application/json, text/event-stream'}, json={'jsonrpc':'2.0', 'id':1, 'method':'tools/call', 'params':{'name':'get_file', 'arguments':{'path':str(file)}}}).json()
            assert not result['result'].get('isError')
            content = result['result']['content']
            assert any(x.get('type') == 'resource' and base64.b64decode(x['resource']['blob']) == b'%PDF-synthetic' for x in content)
print('MCP embedded binary resource: PASS')
