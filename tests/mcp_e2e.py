"""Exercise MCP endpoints without printing credentials, content, or HTTP error bodies."""
import json
import sys
from pathlib import Path
import httpx

url = sys.argv[1].rstrip('/')
token = (Path.home() / '.config/wx-mcp/token').read_text().strip()
headers = {'Authorization': 'Bearer ' + token, 'Accept': 'application/json, text/event-stream'}
client = httpx.Client(timeout=180, follow_redirects=False, trust_env=False)

def rpc(method, params, seq):
    response = client.post(url, headers=headers, json={'jsonrpc': '2.0', 'id': seq, 'method': method, 'params': params})
    response.raise_for_status()
    value = response.json()
    if 'error' in value:
        raise AssertionError('MCP request failed: ' + method)
    return value['result']

try:
    for label, h in [('no token', {}), ('invalid token', {'Authorization': 'Bearer wrong'})]:
        response = client.post(url, headers=h, json={})
        assert response.status_code == 401
        print(label + ': 401 PASS')
    init = rpc('initialize', {'protocolVersion': '2025-03-26', 'capabilities': {}, 'clientInfo': {'name': 'wx-mcp-test', 'version': '1'}}, 1)
    assert init.get('protocolVersion')
    print('initialize: PASS')
    result = rpc('tools/list', {}, 2)
    names = {x['name'] for x in result['tools']}
    assert names == {'search', 'with', 'said', 'inbox', 'who', 'chats', 'read', 'status', 'get_file'}
    print('tools/list: PASS')
    result = rpc('tools/call', {'name': 'with', 'arguments': {'person': '吴一墨', 'since': '2d'}}, 3)
    assert not result.get('isError')
    data = result.get('structuredContent')
    if not isinstance(data, dict) or 'messages' not in data:
        data = json.loads(result['content'][0]['text'])
    assert isinstance(data.get('messages'), list) and 'error' not in data and 'ambiguous' not in data
    print('with: PASS, returned=' + str(len(data['messages'])))
    result = rpc('tools/call', {'name': 'get_file', 'arguments': {'path': '/etc/passwd'}}, 4)
    assert result.get('isError') is True
    print('get_file illegal path: DENIED PASS')
except Exception as exc:
    # Never include exception text, response bodies, paths supplied by a tool, or headers.
    print('FAIL: ' + type(exc).__name__, file=sys.stderr)
    sys.exit(1)
