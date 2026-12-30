"""Local image export. Source files are only opened for reading."""
from __future__ import annotations

import ctypes as C
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import struct
import subprocess
import sys
import tempfile

from . import paths
from .keystore import write_private_json


class ImageError(ValueError):
    """An image failure with a safe, non-sensitive explanation."""


_V1 = b'\x07\x08V1\x08\x07'
_V2 = b'\x07\x08V2\x08\x07'
_JPEG = b'\xff\xd8\xff'
_SIGNATURES = {
    'jpg': _JPEG,
    'png': b'\x89PNG\r\n\x1a\n',
    'gif': (b'GIF87a', b'GIF89a'),
    'bmp': b'BM',
    'wxgf': (b'wxgf', b'WXGF'),
}
_LEGACY_MAGICS = (
    b'\xff\xd8\xff',
    b'\x89PNG\r\n\x1a\n',
    b'GIF87a',
    b'GIF89a',
    b'RIFF',
    b'BM',
)
_KVCOMM_RE = re.compile(r'^key_(\d+)_.+\.statistic$', re.IGNORECASE)
_SUFFIXED_WXID_RE = re.compile(r'^(.+)_[0-9a-f]{4}$', re.IGNORECASE)
_MAX_CODE = 0xFFFFFFFF


def _format(data):
    for ext, magic in _SIGNATURES.items():
        if data.startswith(magic):
            return ext
    if data.startswith(b'RIFF') and data[8:12] == b'WEBP':
        return 'webp'
    return None


def _aes_decrypt(data, key, *, pkcs7=True):
    """CommonCrypto AES-128-ECB decryption (optional PKCS#7 unpadding)."""
    try:
        crypt = C.CDLL('/usr/lib/libSystem.B.dylib').CCCrypt
    except (AttributeError, OSError):
        raise ImageError('CommonCrypto is unavailable') from None
    ptr, size = C.c_void_p, C.c_size_t
    crypt.argtypes = [C.c_uint32, C.c_uint32, C.c_uint32, ptr, size, ptr,
                      ptr, size, ptr, size, C.POINTER(size)]
    crypt.restype = C.c_int32
    out = C.create_string_buffer(len(data) + 16)
    used = size()
    # kCCDecrypt=1, kCCAlgorithmAES=0, kCCOptionECBMode=2, kCCOptionPKCS7Padding=1
    opts = 2 | (1 if pkcs7 else 0)
    if crypt(1, 0, opts, key, len(key), None, data, len(data), out, len(out), C.byref(used)):
        raise ImageError('invalid encrypted image')
    return out.raw[:used.value]


def _account_id(src):
    if src is not None:
        for parent in Path(src).resolve().parents:
            if parent.parent.name == 'xwechat_files':
                return paths.self_id_from_dir(parent.name)
    try:
        return paths.current_account()['wxid']
    except RuntimeError:
        return 'unknown'


def _wxid_candidates(wxid, src):
    raw = []
    if wxid:
        raw.append(wxid)
    if src is not None:
        for parent in Path(src).resolve().parents:
            if parent.parent.name == 'xwechat_files':
                raw.append(paths.self_id_from_dir(parent.name))
                raw.append(parent.name)
                break
    try:
        acct = paths.current_account()
        raw.append(acct['wxid'])
        raw.append(acct['dir'].name)
    except RuntimeError:
        pass
    raw.append('unknown')
    out, seen = [], set()
    for val in raw:
        for candidate in (val, _SUFFIXED_WXID_RE.sub(r'\1', val)):
            c = str(candidate or '').strip()
            if c and c not in seen:
                seen.add(c)
                out.append(c)
    return out


def _kvcomm_dirs(src=None):
    override = os.environ.get('WECHAT_IMAGE_KVCOMM_DIR', '').strip()
    if override:
        return [Path(override).expanduser()]
    container = Path.home() / 'Library/Containers/com.tencent.xinWeChat/Data'
    dirs = [
        container / 'Documents/app_data/net/kvcomm',
        container / 'Library/Application Support/com.tencent.xinWeChat/xwechat/net/kvcomm',
        container / 'Library/Application Support/com.tencent.xinWeChat/net/kvcomm',
        container / 'Documents/xwechat/net/kvcomm',
    ]
    if src is not None:
        for parent in Path(src).resolve().parents:
            if parent.name.casefold() == 'xwechat_files':
                dirs.append(parent.parent / 'app_data/net/kvcomm')
                break
    seen, out = set(), []
    for d in dirs:
        s = str(d)
        if s not in seen:
            seen.add(s)
            out.append(d)
    return out


def _kvcomm_codes(src=None):
    codes = set()
    for d in _kvcomm_dirs(src):
        if not d.is_dir():
            continue
        try:
            with os.scandir(d) as entries:
                for entry in entries:
                    try:
                        if not entry.is_file(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    m = _KVCOMM_RE.fullmatch(entry.name)
                    if m:
                        code = int(m.group(1))
                        if 0 < code <= _MAX_CODE:
                            codes.add(code)
        except OSError:
            continue
    return sorted(codes)


def _load_key_cache():
    cache = paths.home() / 'image_keys.json'
    if not cache.exists():
        return {}
    with cache.open('r', encoding='utf-8') as f:
        if os.fstat(f.fileno()).st_mode & 0o077:
            raise ImageError('image_keys.json must have private permissions (0600)')
        data = json.load(f)
    return data if isinstance(data, dict) else {}


def _save_key_cache(records):
    write_private_json(paths.home() / 'image_keys.json', records)


def _v2_block_matches(key, block0):
    if len(block0) < 16:
        return False
    try:
        pt0 = _aes_decrypt(block0[:16], key, pkcs7=False)
    except ImageError:
        return False
    return _format(pt0) is not None


def _derive_v2_from_kvcomm(block0, wxid, src):
    codes = _kvcomm_codes(src)
    if not codes:
        return None
    for candidate_wxid in _wxid_candidates(wxid, src):
        for code in codes:
            aes_str = hashlib.md5(f'{code}{candidate_wxid}'.encode('utf-8')).hexdigest()[:16]
            key = aes_str.encode('ascii')
            if _v2_block_matches(key, block0):
                return candidate_wxid, key, code & 0xFF
    return None


def _v2_credentials(block0, wxid, src):
    """Return verified (aes_key_bytes, xor_key_int) from cache or local kvcomm."""
    records = {}
    try:
        records = _load_key_cache()
    except ImageError:
        raise
    except (OSError, ValueError, TypeError):
        records = {}

    acct_key = wxid or _account_id(src)
    for k in dict.fromkeys([acct_key, *_wxid_candidates(wxid, src)]):
        rec = records.get(k)
        if not isinstance(rec, dict):
            continue
        tail = rec.get('xor_key')
        aes_val = rec.get('aes_key')
        if type(tail) is int and 0 <= tail <= 255 and isinstance(aes_val, str):
            try:
                key = aes_val.encode('ascii')
            except UnicodeEncodeError:
                continue
            if len(key) == 16 and (not block0 or _v2_block_matches(key, block0)):
                return key, tail

    if block0:
        derived = _derive_v2_from_kvcomm(block0, wxid, src)
        if derived is not None:
            matched_wxid, key, mask = derived
            rec = dict(records.get(acct_key) or {})
            rec['aes_key'] = key.decode('ascii')
            rec['xor_key'] = mask
            records[acct_key] = rec
            if matched_wxid != acct_key:
                mrec = dict(records.get(matched_wxid) or {})
                mrec['aes_key'] = key.decode('ascii')
                mrec['xor_key'] = mask
                records[matched_wxid] = mrec
            try:
                _save_key_cache(records)
            except OSError:
                pass
            return key, mask

    raise ImageError('unable to resolve V2 image key from cache or local kvcomm')


def _detect_legacy_xor_key(data):
    if len(data) < 12:
        return None
    head = data[:12]
    for magic in _LEGACY_MAGICS:
        k = head[0] ^ magic[0]
        decoded = bytes(b ^ k for b in head)
        if _format(decoded) is not None:
            return k
    return None


def _legacy_credentials(data, wxid, src):
    detected = _detect_legacy_xor_key(data)
    if detected is not None:
        return detected
    try:
        records = _load_key_cache()
        record = records[wxid or _account_id(src)]
        tail = record['legacy_xor_key']
        if type(tail) is int and 0 <= tail <= 255:
            return tail
    except ImageError:
        raise
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        pass
    raise ImageError('unknown image or missing legacy XOR key')


def _xor(data, key):
    return data.translate(bytes(i ^ key for i in range(256)))


def _unpack(data, wxid, src):
    if _format(data):
        return data, 'plain'
    sig = data[:6]
    if sig not in (_V1, _V2):
        key = _legacy_credentials(data, wxid, src)
        return _xor(data, key), 'legacy_xor'
    if len(data) < 15:
        raise ImageError('truncated image header')
    aes_size, xor_size = struct.unpack_from('<II', data, 6)
    end = 15 + ((aes_size // 16 + 1) * 16 if aes_size else 0)
    tail = len(data) - xor_size
    if end > tail:
        raise ImageError('truncated image payload')
    variant = 'v1' if sig == _V1 else 'v2'
    if not aes_size and not xor_size:
        return data[15:], variant
    if sig == _V1:
        key, mask = b'cfcd208495d565ef', 0x88
    else:
        block0 = data[15:31] if aes_size else b''
        key, mask = _v2_credentials(block0, wxid, src)
    prefix = _aes_decrypt(data[15:end], key, pkcs7=True) if aes_size else b''
    if len(prefix) != aes_size:
        raise ImageError('invalid image prefix length')
    return prefix + data[end:tail] + _xor(data[tail:], mask), variant


def _ffmpeg():
    for name in ('ffmpeg', '/opt/homebrew/bin/ffmpeg', '/usr/local/bin/ffmpeg'):
        binary = shutil.which(name)
        if binary:
            return binary
    return None


def _jpeg_frame(data):
    binary = _ffmpeg()
    if binary:
        cmd = [binary, '-loglevel', 'error', '-y', '-f', 'hevc', '-i', 'pipe:0',
               '-vframes', '1', '-q:v', '2', '-f', 'image2pipe', '-vcodec', 'mjpeg', 'pipe:1']
        start = re.compile(b'\x00\x00\x00?\x01').search(data, 4, 8192)
        offsets = (start.start(), 4) if start and start.start() != 4 else (4,)
        for offset in offsets:
            try:
                result = subprocess.run(cmd, input=data[offset:], stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL, timeout=30)
            except (OSError, subprocess.TimeoutExpired):
                break
            if result.returncode == 0 and result.stdout.startswith(_JPEG):
                return result.stdout
    reason = 'conversion failed' if binary else 'ffmpeg unavailable'
    print(f'wx: {reason}, keeping raw WXGF', file=sys.stderr)
    return None


def _decode(data, wxid, src, raw):
    payload, variant = _unpack(data, wxid, src)
    ext = _format(payload)
    if not ext:
        raise ImageError('unrecognized image format')
    if ext == 'wxgf' and not raw:
        jpeg = _jpeg_frame(payload)
        if jpeg:
            return jpeg, 'jpg', variant, 'wxgf'
    return payload, ext, variant, None


def decrypt_bytes(data: bytes, *, raw: bool = False, wxid: str | None = None,
                  src: Path | None = None) -> tuple[bytes, str, str]:
    """Return image contents, file extension and storage variant."""
    return _decode(data, wxid, src, raw)[:3]


def _write_export(src, dst, payload, reserved):
    # Never follow an output link into the account or truncate an input in place.
    target = dst.resolve()
    protected = {'xwechat_files', 'com.tencent.xinwechat'}
    if (protected.intersection(p.casefold() for p in target.parts)
            or dst.is_symlink() or (dst.exists() and dst.samefile(src))):
        raise ImageError('choose a separate destination outside WeChat')
    if reserved is not None and str(target).casefold() in reserved:
        raise ImageError('batch output would overwrite another image')
    dst.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = tempfile.NamedTemporaryFile(dir=dst.parent, delete=False)
    try:
        with tmp as f:
            f.write(payload)
        os.replace(tmp.name, dst)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
    if reserved is not None:
        reserved.add(str(target).casefold())


def decode_file(src: Path, dst: Path | None = None, *, raw: bool = False,
                wxid: str | None = None, as_dir: bool = False, reserved=None) -> dict:
    """Export one file and return JSON-ready metadata."""
    src = Path(src).expanduser()
    payload, ext, variant, converted = _decode(src.read_bytes(), wxid, src, raw)
    dst = Path(dst).expanduser() if dst is not None else Path.cwd()
    if as_dir or dst.is_dir():
        dst = dst / f'{src.stem}.{ext}'
    _write_export(src, dst, payload, reserved)
    info = dict(input=str(src), output=str(dst), format=ext, bytes=len(payload), variant=variant)
    if converted:
        info['transcoded_from'] = converted
    return info


def decoded_path(src, directory, wxid):
    """Reuse a completed, fresh export during message rendering."""
    modified = src.stat().st_mtime_ns
    for ext in (*_SIGNATURES, 'webp'):
        output = directory / f'{src.stem}.{ext}'
        if output.is_file() and not output.is_symlink() and output.stat().st_mtime_ns > modified:
            with output.open('rb') as f:
                if _format(f.read(12)) == ext:
                    return str(output)
    return decode_file(src, directory, wxid=wxid, as_dir=True)['output']
