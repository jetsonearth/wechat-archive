"""Authenticated, loopback-only Streamable HTTP adapter for the local wx CLI."""
import base64
import hmac
import json
import mimetypes
import os
from pathlib import Path
import stat
import subprocess
import threading
from typing import Literal

from mcp.server.fastmcp import FastMCP
from mcp.types import BlobResourceContents, EmbeddedResource, ToolAnnotations
from starlette.responses import PlainTextResponse
import uvicorn

from wxa import paths

TOKEN_PATH = Path.home() / '.config/wx-mcp/token'
WX = Path.home() / '.local/bin/wx'
MAX_FILE_BYTES = 10 * 1024 * 1024
_seen_paths: set[str] = set()
_seen_lock = threading.Lock()

mcp = FastMCP('wx read-only', stateless_http=True, json_response=True, host='127.0.0.1')
READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)


def media_roots():
    account = paths.current_account()['dir'].resolve()
    base = account / 'msg'
    # Reject redirected media roots, including a symlinked msg directory.
    return [root for root in (base / name for name in ('file', 'attach', 'video'))
            if root.resolve() == root]


def allowed_file(path):
    candidate = Path(path)
    if not candidate.is_absolute():
        raise ValueError('An absolute media path is required')
    resolved = candidate.resolve(strict=True)
    roots = media_roots()
    if not any(resolved.is_relative_to(root) and resolved != root for root in roots):
        raise ValueError('Path is outside the permitted WeChat media directories')
    return resolved


def remember_paths(result):
    if isinstance(result, dict):
        value = result.get('path')
        if isinstance(value, str):
            try:
                resolved = allowed_file(value)
                with _seen_lock:
                    _seen_paths.add(str(resolved))
            except (OSError, ValueError, RuntimeError):
                pass
        for value in result.values():
            remember_paths(value)
    elif isinstance(result, list):
        for value in result:
            remember_paths(value)


def run_wx(command, positional=None, **options):
    args = [str(WX), command, '--json', '--quiet']
    # Explicit options prevent argument injection and ensure zero shell interpretation.
    for key, value in options.items():
        if value is None or value is False:
            continue
        flag = '--' + key.replace('_', '-')
        args.append(flag)
        if value is not True:
            args.append(str(value))
    if positional is not None:
        args.extend(['--', positional])
    try:
        proc = subprocess.run(args, capture_output=True, text=True, timeout=120, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RuntimeError('wx could not complete the request') from exc
    if proc.returncode:
        raise RuntimeError('wx failed; check local readiness with wx doctor')
    try:
        result = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError('wx returned invalid JSON') from exc
    remember_paths(result)
    return result


@mcp.tool(name='search', annotations=READ_ONLY)
def search(keyword: str, person: str | None = None, chat: str | None = None,
           since: str | None = None, until: str | None = None, limit: int | None = None,
           media: bool = False, kind: str | None = None, full: bool = False, no_sync: bool = False) -> dict:
    """Search WeChat messages by keyword."""
    return run_wx('search', keyword, person=person, chat=chat, since=since, until=until, limit=limit, media=media, kind=kind, full=full, no_sync=no_sync)


@mcp.tool(name='with', annotations=READ_ONLY)
def with_person(person: str, groups: bool = False, since: str | None = None,
                until: str | None = None, limit: int | None = None, media: bool = False,
                kind: str | None = None, full: bool = False, no_sync: bool = False) -> dict:
    """Read the conversation with a person."""
    return run_wx('with', person, groups=groups, since=since, until=until, limit=limit, media=media, kind=kind, full=full, no_sync=no_sync)


@mcp.tool(name='said', annotations=READ_ONLY)
def said(person: str, since: str | None = None, until: str | None = None,
         limit: int | None = None, media: bool = False, kind: str | None = None,
         full: bool = False, no_sync: bool = False) -> dict:
    """Read what a person said across chats."""
    return run_wx('said', person, since=since, until=until, limit=limit, media=media, kind=kind, full=full, no_sync=no_sync)


@mcp.tool(name='inbox', annotations=READ_ONLY)
def inbox(since: str | None = None, until: str | None = None, limit: int | None = None,
          media: bool = False, kind: str | None = None, full: bool = False, no_sync: bool = False) -> dict:
    """Read saved messages."""
    return run_wx('inbox', since=since, until=until, limit=limit, media=media, kind=kind, full=full, no_sync=no_sync)


@mcp.tool(name='who', annotations=READ_ONLY)
def who(person: str, limit: int | None = None, no_sync: bool = False) -> list:
    """Resolve a contact."""
    return run_wx('who', person, limit=limit, no_sync=no_sync)


@mcp.tool(name='chats', annotations=READ_ONLY)
def chats(kind: Literal['group', 'friend'] | None = None, query: str | None = None,
          limit: int | None = None, show_id: bool = False, no_sync: bool = False) -> list:
    """List chats."""
    return run_wx('chats', kind=kind, query=query, limit=limit, show_id=show_id, no_sync=no_sync)


@mcp.tool(name='read', annotations=READ_ONLY)
def read(chat: str, since: str | None = None, until: str | None = None, limit: int | None = None,
         media: bool = False, kind: str | None = None, full: bool = False, no_sync: bool = False) -> dict:
    """Read a chat by its exact id."""
    return run_wx('read', chat, since=since, until=until, limit=limit, media=media, kind=kind, full=full, no_sync=no_sync)


@mcp.tool(name='status', annotations=READ_ONLY)
def status(no_sync: bool = False) -> dict:
    """Read archive status."""
    return run_wx('status', no_sync=no_sync)


@mcp.tool(name='get_file', annotations=READ_ONLY)
def get_file(path: str) -> EmbeddedResource:
    """Return a file path previously returned by a wx media query (maximum 10 MiB)."""
    try:
        resolved = allowed_file(path)
        with _seen_lock:
            if str(resolved) not in _seen_paths:
                raise ValueError('Path was not returned by a media query in this server session')
        # Walk from the validated root with O_NOFOLLOW to prevent symlink races.
        root = next(r for r in media_roots() if resolved.is_relative_to(r))
        parts = resolved.relative_to(root).parts
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            for part in parts[:-1]:
                new_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                os.close(fd)
                fd = new_fd
            file_fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
            try:
                info = os.fstat(file_fd)
                if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_FILE_BYTES:
                    raise ValueError('File must be regular and at most 10 MiB')
                with os.fdopen(file_fd, 'rb') as stream:
                    file_fd = -1
                    data = stream.read(MAX_FILE_BYTES + 1)
                if len(data) > MAX_FILE_BYTES:
                    raise ValueError('File exceeds 10 MiB')
            finally:
                if file_fd != -1:
                    os.close(file_fd)
        finally:
            os.close(fd)
    except (OSError, RuntimeError, ValueError, StopIteration) as exc:
        raise ValueError('File unavailable or access denied') from exc
    return EmbeddedResource(type='resource', resource=BlobResourceContents(
        uri=resolved.as_uri(), mimeType=mimetypes.guess_type(resolved.name)[0] or 'application/octet-stream',
        blob=base64.b64encode(data).decode('ascii')))


class BearerAuth:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return
        headers = [v for k, v in scope['headers'] if k.lower() == b'authorization']
        try:
            token = TOKEN_PATH.read_bytes().strip()
            valid = bool(token) and len(headers) == 1 and hmac.compare_digest(headers[0], b'Bearer ' + token)
        except OSError:
            valid = False
        if not valid:
            await PlainTextResponse('Unauthorized', status_code=401, headers={'WWW-Authenticate': 'Bearer'})(scope, receive, send)
            return
        await self.app(scope, receive, send)


def main():
    # No access log: requests and authorization headers must never be logged.
    uvicorn.run(BearerAuth(mcp.streamable_http_app()), host='127.0.0.1', port=8765, access_log=False)


if __name__ == '__main__':
    main()
