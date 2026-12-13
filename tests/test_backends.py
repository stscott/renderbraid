import base64
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
import wave
import zlib

from renderbraid.backends import endpoint, render, validate_worker


def png():
    def chunk(tag, data):
        return struct.pack('>I', len(data)) + tag + data + struct.pack('>I', zlib.crc32(tag + data))

    header = struct.pack('>IIBBBBB', 1, 1, 8, 2, 0, 0, 0)
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', header)
            + chunk(b'IDAT', zlib.compress(bytes(4))) + chunk(b'IEND', b''))


def wav():
    data = io.BytesIO()
    with wave.open(data, 'wb') as file:
        file.setparams((1, 2, 8000, 0, 'NONE', ''))
        file.writeframes(bytes(8))
    return data.getvalue()


@contextmanager
def renderer(replies, *, fallback=(500, b'', {})):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            body = self.rfile.read(int(self.headers.get('Content-Length', 0)))
            requests.append((self.command, self.path, json.loads(body) if body else None))
            reply = replies.pop(0) if replies else fallback
            if callable(reply):
                return reply(self)
            if isinstance(reply, dict):
                reply = 200, json.dumps(reply).encode(), {}
            code, data, headers = reply
            self.send_response(code)
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(data)

        do_POST = do_GET

    with HTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, args=(0.01,))
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}', requests
        finally:
            server.shutdown()
            thread.join()


def worker(kind, recipe, url=None):
    result = {'kind': kind, 'workloads': {'sample': recipe}}
    if url is not None:
        result['url'] = url
    return result


def comfy(url):
    graph = {'1': {'class_type': 'Generator', 'inputs': {'settings': [{'seed': '{seed}'}]}},
             '2': {'class_type': 'SaveAudio', 'inputs': {'audio': ['1', 0]}}}
    return worker('comfy', {'node': '2', 'field': 'audio', 'graph': graph}, url)


def history(**status):
    result = {'status_str': 'success', 'completed': True, **status}
    item = {'filename': 'take #1.wav', 'subfolder': 'a&b', 'type': 'temp'}
    return {'key': {'status': result, 'outputs': {'2': {'audio': [item]}}}}


def command(script, *args):
    return worker('command', {'argv': [sys.executable, '-c', script, '{output}', *args]})


class BackendTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.job = {'workload': 'sample', 'seed': 17}

    def test_loopback_origins_only(self):
        self.assertEqual(endpoint('http://[::1]/'), ('::1', 80))
        self.assertEqual(endpoint('http://127.1.2.3:08188'), ('127.1.2.3', 8188))
        for url in ('https://127.0.0.1', 'http://localhost', 'http://127.1', 'http://192.0.2.1',
                    'http://127.0.0.1:0', 'http://[::]', 'http://s:secret@127.0.0.1',
                    'http://127.0.0.1/path', 'http://127.0.0.1#', 'http://127.0.0.1\n'):
            with self.subTest(url=url), self.assertRaises(ValueError) as error:
                validate_worker(comfy(url))
            self.assertNotIn('secret', str(error.exception))

    def test_invalid_templates(self):
        url = 'http://127.0.0.1'
        unused = comfy(url)
        unused['workloads']['sample']['graph']['2']['inputs'] = {}
        for item in (unused, worker('sdwebui', {'params': []}, url),
                     worker('command', {'argv': 'run {output}'}),
                     worker('command', {'argv': ['run', '--out={output}']}),
                     worker('command', {'argv': ['{seed}', '{output}']})):
            with self.subTest(item=item), self.assertRaises(ValueError):
                validate_worker(item)

    def test_comfy_tracks_own_prompt_and_fetches_encoded_output(self):
        output = self.root / 'out.wav'
        with renderer([{'prompt_id': 'key'}, {}, history(), (200, wav(), {})]) as (url, calls):
            engine = comfy(url)
            render(engine, self.job, output, 3)
        self.assertEqual(output.read_bytes(), wav())
        method, path, body = calls[0]
        self.assertEqual((method, path), ('POST', '/prompt'))
        self.assertEqual(body['prompt']['1']['inputs']['settings'], [{'seed': 17}])
        self.assertEqual(engine, comfy(url))
        self.assertEqual(calls[1:3], [('GET', '/history/key', None)] * 2)
        view = urlsplit(calls[3][1])
        self.assertEqual(view.path, '/view')
        self.assertEqual(parse_qs(view.query), {'filename': ['take #1.wav'], 'type': ['temp'],
                                                'subfolder': ['a&b']})

    def test_comfy_rejects_failed_cached_missing_or_truncated_artifacts(self):
        cached = history(messages=[['execution_cached', {'nodes': ['2']}]])
        for entry, data, headers in ((cached, wav(), {}), (history(status_str='error'), wav(), {}),
                                     ({'key': {}}, wav(), {}), (history(), b'<html>error</html>', {}),
                                     (history(), wav()[:-1], {}),
                                     (history(), wav(), {'Content-Length': len(wav()) + 1})):
            with self.subTest(entry=entry, headers=headers), renderer([
                    {'prompt_id': 'key'}, entry, (200, data, headers)]) as (url, _):
                with self.assertRaises(RuntimeError):
                    render(comfy(url), self.job, self.root / 'out.wav', 3)
                self.assertEqual(list(self.root.iterdir()), [])

    def test_polling_has_one_deadline(self):
        with renderer([{'prompt_id': 'key'}], fallback={}) as (url, _):
            with self.assertRaises(TimeoutError):
                render(comfy(url), self.job, self.root / 'out.wav', 0.08)
        self.assertEqual(list(self.root.iterdir()), [])

    def test_stalled_headers_and_trickling_body_report_deadline(self):
        def stalled(handler):
            handler.connection.settimeout(1)
            handler.connection.recv(1)  # Wait for the client to close.

        def trickle(handler):
            handler.send_response(200)
            handler.send_header('Content-Length', '50')
            handler.end_headers()
            try:
                for _ in range(50):
                    handler.wfile.write(b' ')
                    time.sleep(0.02)
            except ConnectionError:
                pass  # Client reached its deadline.

        for respond in (stalled, trickle):
            with self.subTest(respond=respond), renderer([respond]) as (url, calls):
                started = time.monotonic()
                with self.assertRaises(TimeoutError):
                    render(worker('sdwebui', {'params': {}}, url), self.job, self.root / 'out.png', 0.15)
                self.assertLess(time.monotonic() - started, 0.8)
                self.assertEqual(len(calls), 1)
                self.assertEqual(list(self.root.iterdir()), [])

    def test_sdwebui_overrides_seed_without_mutating_template_or_using_proxy(self):
        encoded = base64.b64encode(png()).decode()
        params = {'seed': 9, 'args': ['{seed}', 'text {seed}']}
        output = self.root / 'out.png'
        with renderer([{'images': ['data:image/png;base64,' + encoded]}]) as (url, calls):
            with patch.dict(os.environ, http_proxy='http://127.0.0.1:1', no_proxy=''):
                render(worker('sdwebui', {'params': params}, url), self.job, output, 3)
        self.assertEqual(calls, [('POST', '/sdapi/v1/txt2img', {'seed': 17, 'args': [17, 'text {seed}']})])
        self.assertEqual(params['seed'], 9)
        self.assertEqual(output.read_bytes(), png())

    def test_rejects_bad_http_and_sdwebui_results_without_publishing(self):
        encoded = base64.b64encode(png()).decode()
        for reply in ((302, b'', {'Location': '/bad'}), (500, b'secret', {}),
                      (200, b'{}', {'Content-Length': 1 << 30}), (200, b'<html>', {}),
                      {'images': ['!']}, {'images': [encoded, encoded]},
                      {'images': [encoded], 'error': 'secret'},
                      {'images': [base64.b64encode(png()[:-2]).decode()]},
                      {'images': [base64.b64encode(b'<html>error</html>').decode()]}):
            with self.subTest(reply=reply), renderer([reply]) as (url, calls):
                with self.assertRaises(RuntimeError) as error:
                    render(worker('sdwebui', {'params': {}}, url), self.job, self.root / 'out.png', 3)
                self.assertNotIn('secret', str(error.exception))
                self.assertEqual(len(calls), 1)
                self.assertEqual(list(self.root.iterdir()), [])

    def test_command_private_output_literal_arguments_and_no_replace(self):
        output = self.root / 'out.png'
        script = ('import sys,pathlib; p=pathlib.Path(sys.argv[1]); '
                  'assert p.is_absolute() and sys.argv[2:]==["17", "$HOME", "--x={seed}"]; '
                  f'p.write_bytes({png()!r})')
        engine = command(script, '{seed}', '$HOME', '--x={seed}')
        render(engine, self.job, output, 3)
        self.assertEqual(output.read_bytes(), png())
        if os.name == 'posix':
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(FileExistsError):
            render(engine, self.job, output, 3)
        output.unlink()
        race = command(f'import sys,pathlib; pathlib.Path(sys.argv[1]).write_bytes({png()!r}); '
                       'pathlib.Path(sys.argv[2]).write_bytes(b"other")', str(output))
        with self.assertRaises(FileExistsError):
            render(race, self.job, output, 3)
        self.assertEqual(output.read_bytes(), b'other')

    def test_container_without_complete_media_payload_is_not_published(self):
        ftyp = struct.pack('>I4s4s', 12, b'ftyp', b'isom')
        truncated = ftyp + struct.pack('>I4s', 60, b'mdat') + bytes(12)
        empty_wave = b'RIFF' + struct.pack('<I', 36) + wav()[8:40] + bytes(4)
        for ext, data in (('mp4', truncated), ('wav', empty_wave), ('mp3', b'ID3' + bytes(40))):
            engine = command(f'import pathlib,sys; pathlib.Path(sys.argv[1]).write_bytes({data!r})')
            with self.subTest(ext=ext), self.assertRaises(RuntimeError):
                render(engine, self.job, self.root / f'out.{ext}', 3)
            self.assertEqual(list(self.root.iterdir()), [])

    @unittest.skipUnless(os.name == 'posix', 'POSIX process groups')
    def test_interrupt_reaps_detached_command(self):
        # Deliver a real SIGINT to a separate render client, never the test runner.
        script = ('import os,signal,sys,time,pathlib; '
                  'pathlib.Path(sys.argv[2]).write_text(str(os.getpid())); '
                  'os.kill(os.getppid(),signal.SIGINT); time.sleep(5)')
        pid_file = self.root / 'pid'
        engine = command(script, str(pid_file))
        output = self.root / 'out.png'
        client = f'''from pathlib import Path
from renderbraid.backends import render
try:
    render({engine!r}, {self.job!r}, Path({str(output)!r}), 3)
except KeyboardInterrupt:
    raise SystemExit(0)
raise SystemExit(1)
'''
        subprocess.run([sys.executable, '-B', '-c', client], check=True, timeout=4,
                       cwd=Path(__file__).resolve().parents[1])
        pid = int(pid_file.read_text())
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)
        self.assertEqual(list(self.root.iterdir()), [pid_file])

    def test_failed_commands_do_not_publish_partial_or_linked_files(self):
        output = self.root / 'out.png'
        source = self.root / 'source.png'
        source.write_bytes(png())
        for code in ('pass', 'p.write_bytes(b"junk")', 'p.write_bytes(b"")',
                     'p.symlink_to(sys.argv[2])', 'p.hardlink_to(sys.argv[2])',
                     f'p.write_bytes({png()!r}); sys.exit(2)'):
            engine = command('import pathlib,sys; p=pathlib.Path(sys.argv[1]); ' + code, str(source))
            with self.subTest(code=code), self.assertRaises((RuntimeError, OSError)):
                render(engine, self.job, output, 3)
            self.assertEqual(list(self.root.iterdir()), [source])
        started = time.monotonic()
        with self.assertRaises(TimeoutError):
            render(command('import time; time.sleep(5)'), self.job, output, 0.1)
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual(list(self.root.iterdir()), [source])
