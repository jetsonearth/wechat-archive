"""Synthetic images only. Never use a real account, index or credential file."""
import contextlib
import ctypes as C
import io
import json
import os
from pathlib import Path
import secrets
import struct
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from wxa import cli, image, media, paths
from wxa.keystore import write_private_json
from wxa.source import md5


JPEG = b'\xff\xd8\xff' + bytes(range(13)) + b'plain middle\xff\xd9'
PNG = b'\x89PNG\r\n\x1a\n' + bytes(range(80))
SAMPLES = {'jpg': JPEG, 'png': PNG, 'gif': b'GIF89a1234', 'webp': b'RIFFabcdWEBP!',
           'bmp': b'BM1234'}
V1 = (b'\x07\x08V1\x08\x07' + struct.pack('<IIB', 16, 2, 0)
      + bytes.fromhex('bcaccc18acdfc2edecb9eb9f2dc70738a4bd516ab4a5f4dae57b06e5e2ab7700')
      + b'plain middle\x77\x51')


def make_v2(payload, record, prefix=25, tail=9):
    # Independently pad the input and encrypt with CommonCrypto in no-padding mode.
    header = b'\x07\x08V2\x08\x07' + struct.pack('<IIB', prefix, tail, 0)
    body = b''
    if prefix:
        pad = 16 - prefix % 16
        data = payload[:prefix] + bytes([pad]) * pad
        buf = C.create_string_buffer(len(data))
        size = C.c_size_t
        written = size()
        encrypt = C.CDLL('/usr/lib/libSystem.B.dylib').CCCrypt
        status = encrypt(0, 0, 2, record['aes_key'].encode(), size(16), None, data,
                         size(len(data)), buf, size(len(buf)), C.byref(written))
        if status or written.value != len(data):
            raise RuntimeError('fixture encryption failed')
        body = buf.raw
    split = len(payload) - tail
    return header + body + payload[prefix:split] + bytes(b ^ record['xor_key'] for b in payload[split:])


class ImageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.home = self.root / 'home'
        for p in (patch.dict(os.environ, WX_HOME=str(self.home), HOME=str(self.root)),
                  patch.object(paths, 'XWECHAT', self.root / 'xwechat_files')):
            p.start()
            self.addCleanup(p.stop)
        self.cache = self.home / 'image_keys.json'
        self.record = dict(aes_key=secrets.token_hex(8), xor_key=secrets.randbelow(256),
                           legacy_xor_key=secrets.randbelow(255) + 1)
        self.src = self.root / 'photo.dat'

    def command(self, *argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = cli.main(list(map(str, argv)))
        return code, stdout.getvalue(), stderr.getvalue()

    def test_plain(self):
        for ext, data in SAMPLES.items():
            self.assertEqual(image.decrypt_bytes(data), (data, ext, 'plain'))
        self.assertFalse(self.home.exists())

    def test_legacy_with_supplied_credential(self):
        write_private_json(self.cache, {'test': self.record})
        for ext, data in SAMPLES.items():
            masked = bytes(b ^ self.record['legacy_xor_key'] for b in data)
            self.assertEqual(image.decrypt_bytes(masked, wxid='test'), (data, ext, 'legacy_xor'))

    @unittest.skipUnless(sys.platform == 'darwin', 'requires CommonCrypto')
    def test_v1_known_vector_with_full_padding_block(self):
        self.assertEqual(image.decrypt_bytes(V1), (JPEG, 'jpg', 'v1'))
        self.assertFalse(self.home.exists())

    @unittest.skipUnless(sys.platform == 'darwin', 'requires CommonCrypto')
    def test_v2_cached_account_and_segments(self):
        write_private_json(self.cache, {'wxid_demo': self.record})
        src = paths.XWECHAT / 'wxid_demo_abcd' / 'msg' / 'sample.dat'
        src.parent.mkdir(parents=True)
        for prefix, tail in ((25, 9), (32, 0), (0, 4), (0, 0), (88, 0)):
            encoded = make_v2(PNG, self.record, prefix, tail)
            src.write_bytes(encoded)
            result = image.decode_file(src, self.root)
            self.assertEqual(result['variant'], 'v2')
            self.assertEqual(Path(result['output']).read_bytes(), PNG)
            self.assertEqual(src.read_bytes(), encoded)

    def test_invalid_input_and_private_cache(self):
        for bad in (V1[:7], V1[:24], b'garbage', b''):
            with self.assertRaises(image.ImageError):
                image.decrypt_bytes(bad)
        self.src.write_bytes(make_v2(PNG, self.record, 0, 9))
        write_private_json(self.cache, {'unknown': self.record})
        self.cache.chmod(0o644)
        code, out, err = self.command('img', self.src, '-o', self.root, '--json')
        self.assertEqual((code, json.loads(out)), (1, []))
        self.assertTrue(err == 'wx img: input 1: image_keys.json must have private permissions (0600)\n')
        self.cache.chmod(0o600)
        self.cache.write_text('invalid json')
        with self.assertRaises(image.ImageError):
            image.decode_file(self.src, self.root)

    def test_cli_paths_and_json_no_index(self):
        self.src.write_bytes(PNG)
        second = self.root / 'second.dat'
        second.write_bytes(JPEG)
        with patch.object(cli.index, 'connect', side_effect=AssertionError):
            for dest in (str(self.root / 'out'), str(self.root / 'out.2') + '/', str(self.root)):
                code, out, err = self.command('img', self.src, '-o', dest, '--json')
                self.assertEqual((code, err), (0, ''))
                result = json.loads(out)
                target = Path(dest) / 'photo.png'
                self.assertEqual(result, [dict(input=str(self.src), output=str(target),
                                               bytes=len(PNG), format='png', variant='plain')])
                self.assertEqual(target.read_bytes(), PNG)
            target = self.root / 'nested' / 'custom.png'
            self.assertEqual(self.command('img', self.src, '-o', target), (0, f'{target}\n', ''))
            dest = self.root / 'batch.dir'
            code, out, err = self.command('img', self.src, second, '-o', dest)
            self.assertEqual((code, err), (0, ''))
            self.assertEqual(out.splitlines(), [str(dest / 'photo.png'), str(dest / 'second.jpg')])
            self.assertEqual((dest / 'second.jpg').read_bytes(), JPEG)
        self.assertFalse(self.home.exists())

    def test_cli_process_default_directory_and_partial_failure(self):
        self.src.write_bytes(PNG)
        result = subprocess.run([sys.executable, '-I', '-c',
                                 'import sys; sys.path.insert(0,sys.argv.pop(1)); '
                                 'from wxa.cli import main; sys.exit(main())',
                                 sys.path[0], 'img', 'missing.dat', self.src, '--json'],
                                cwd=self.root, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertTrue('input 1' in result.stderr)
        self.assertEqual(Path(json.loads(result.stdout)[0]['output']).read_bytes(), PNG)
        self.assertFalse(self.home.exists())

    def test_batch_duplicate_stems_do_not_overwrite(self):
        self.src.write_bytes(PNG)
        other = self.root / 'another' / self.src.name
        other.parent.mkdir()
        other.write_bytes(PNG + b'different')
        dest = self.root / 'output'
        code, out, err = self.command('img', self.src, other, '-o', dest, '--json')
        self.assertEqual((code, len(json.loads(out))), (1, 1))
        self.assertIn('overwrite', err)
        self.assertEqual((dest / 'photo.png').read_bytes(), PNG)

    def test_no_source_overwrite(self):
        self.src.write_bytes(PNG)
        link = self.root / 'output.png'
        link.symlink_to(self.src)
        for dest in (self.src, link, paths.XWECHAT / 'account' / 'out.png'):
            with self.assertRaises(image.ImageError):
                image.decode_file(self.src, dest)
        self.assertEqual(self.src.read_bytes(), PNG)
        self.assertFalse(paths.XWECHAT.exists())

    def test_wxgf_conversion_fallback_and_raw(self):
        nal = b'\x00\x00\x00\x01stream'
        data = b'wxgfmetadata' + nal
        self.src.write_bytes(data)
        with patch.object(image, '_ffmpeg', return_value='ffmpeg'), \
                patch.object(subprocess, 'run', side_effect=[
                    SimpleNamespace(returncode=0, stdout=b'bad'),
                    SimpleNamespace(returncode=0, stdout=JPEG)]) as run:
            result = image.decode_file(self.src, self.root)
            self.assertEqual(result['transcoded_from'], 'wxgf')
            self.assertEqual(result['format'], 'jpg')
            self.assertEqual(Path(result['output']).read_bytes(), JPEG)
            self.assertEqual([c.kwargs['input'] for c in run.call_args_list], [nal, data[4:]])
        with patch.object(image, '_ffmpeg', return_value=None) as locate:
            code, out, err = self.command('img', self.src, '--raw', '-o', self.root)
            self.assertEqual((code, err), (0, ''))
            self.assertEqual(Path(out.strip()).read_bytes(), data)
            locate.assert_not_called()
            with contextlib.redirect_stderr(io.StringIO()) as stream:
                self.assertEqual(image.decrypt_bytes(b'WXGFabc'), (b'WXGFabc', 'wxgf', 'plain'))
            self.assertIn('ffmpeg unavailable', stream.getvalue())

    def test_failed_conversion_preserves_bytes(self):
        data = b'WXGFheader\x00\x00\x01frame'
        with patch.object(image, '_ffmpeg', return_value='ffmpeg'), \
                patch.object(subprocess, 'run', return_value=SimpleNamespace(returncode=1)) as run, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(image.decrypt_bytes(data), (data, 'wxgf', 'plain'))
        self.assertEqual(run.call_args_list[0].kwargs['input'], b'\x00\x00\x01frame')
        self.assertEqual(run.call_count, 2)
        self.assertIn('keeping raw WXGF', err.getvalue())

    def test_message_commands_accept_decode_options(self):
        parser = cli.build_parser()
        for name in ('search', 'with', 'said', 'read', 'inbox'):
            args = [name, 'sample'] if name != 'inbox' else [name]
            parsed = parser.parse_args(args + ['--decode', '--decode-dir', 'exports'])
            self.assertTrue(parsed.decode)
            self.assertEqual(parsed.decode_dir, Path('exports'))

    def test_query_variants_reuse_and_failure(self):
        acct = SimpleNamespace(base=self.root, self_id='demo')
        folder = self.root / 'msg' / 'attach' / md5('chat') / '1970-01' / 'Img'
        folder.mkdir(parents=True)
        for suffix in ('_t.dat', '.dat', '_h.dat'):
            src = folder / ('hash' + suffix)
            src.write_bytes(PNG)
            self.assertEqual(media.locate(self.root, 'chat', 'hash', 1, 'image'), src)
        msg = dict(chat='Chat', chat_id='chat', ts=1, time='time', kind='image',
                   media='hash', sender='Chat', text='image', from_self=False)
        result = dict(messages=[msg])
        with patch.object(cli.index, 'connect'), patch.object(cli, 'get_account', return_value=acct), \
                patch.object(cli.query, 'read_chat', return_value=result):
            args = ['read', 'chat', '--no-sync', '--decode']
            _, out, err = self.command(*args, '--json')
            row = json.loads(out)['messages'][0]
            target = self.home / 'decoded' / 'hash_h.png'
            self.assertEqual((err, row['path'], row['decoded_path']), ('', str(src), str(target)))
            self.assertEqual(target.read_bytes(), PNG)
            os.utime(src, (1, 1))
            with patch.object(image, 'decode_file', side_effect=AssertionError) as decode:
                _, out, _ = self.command(*args, '--json', '--full')
                self.assertEqual(json.loads(out)['messages'][0]['decoded_path'], str(target))
                decode.assert_not_called()
            os.utime(target, (0, 0))
            src.write_bytes(JPEG)
            _, out, _ = self.command(*args)
            self.assertIn(str(target.with_suffix('.jpg')), out)
            src.write_bytes(b'broken')
            _, out, err = self.command(*args, '--json', '--decode-dir', self.root / 'other')
            row = json.loads(out)['messages'][0]
            self.assertEqual(row['path'], str(src))
            self.assertNotIn('decoded_path', row)
            self.assertIn('keeping original', err)


if __name__ == '__main__':
    unittest.main()
