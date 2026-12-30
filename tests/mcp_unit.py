"""Synthetic adapter and media security checks; no private WeChat data."""
import base64
import json
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

from wx_mcp import server

with tempfile.TemporaryDirectory() as tmp:
    base = Path(tmp) / 'account'
    media = base / 'msg/file/2026-01'
    media.mkdir(parents=True)
    sample = media / 'test.pdf'
    sample.write_bytes(b'%PDF-synthetic')
    secret = Path(tmp) / 'outside.txt'
    secret.write_text('synthetic secret')
    with patch.object(server.paths, 'current_account', return_value={'dir': base}):
        server._seen_paths.clear()
        for path in (str(sample), str(secret)):
            try:
                server.get_file(path)
                raise AssertionError('unseen or external file accepted')
            except ValueError:
                pass
        server.remember_paths({'messages': [{'path': str(sample)}]})
        result = server.get_file(str(sample))
        assert base64.b64decode(result.resource.blob) == b'%PDF-synthetic'
        link = media / 'escape'
        link.symlink_to(secret)
        try:
            server.get_file(str(link))
            raise AssertionError('symlink escaped media directory')
        except ValueError:
            pass
        sample.write_bytes(b'x' * (server.MAX_FILE_BYTES + 1))
        try:
            server.get_file(str(sample))
            raise AssertionError('oversized file accepted')
        except ValueError:
            pass
        print('media allowlist, returned-path requirement, symlink, size: PASS')

    completed = subprocess.CompletedProcess([], 0, stdout=json.dumps({'messages': []}), stderr='')
    with patch.object(server.subprocess, 'run', return_value=completed) as run:
        with patch.object(server, 'remember_paths'):
            server.run_wx('search', '-value;echo NOT_RUN', since='2d', full=True)
        args = run.call_args.args[0]
        assert args[1:] == ['search', '--json', '--quiet', '--since', '2d', '--full', '--', '-value;echo NOT_RUN']
        assert run.call_args.kwargs.get('shell', False) is False
        print('subprocess arguments and shell isolation: PASS')
