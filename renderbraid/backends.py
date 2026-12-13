"""Single-artifact adapters for operator-controlled renderers."""

import base64
import binascii
import http.client
import ipaddress
import json
import math
import os
from pathlib import Path
import re
import signal
import socket
import stat
import subprocess
import tempfile
import threading
import time
from urllib.parse import urlencode


MEDIA_EXTENSIONS = frozenset(
    'png jpg jpeg webp gif bmp tif tiff avif wav flac mp3 ogg opus m4a aac mp4 mov mkv webm avi'.split()
)
_MAX_BYTES = 1 << 30


def endpoint(url: str) -> tuple[str, int]:
    """Parse an origin, never a path, hostname or credential-bearing URL."""
    match = isinstance(url, str) and re.fullmatch(
        r'http://(\[[0-9a-fA-F:]+\]|[0-9.]+)(?::([0-9]{1,5}))?/?', url
    )
    if not match:
        raise ValueError('expected an HTTP loopback origin')
    address = ipaddress.ip_address(match[1].strip('[]'))
    port = int(match[2] or 80)
    if not address.is_loopback or not 0 < port <= 65535:
        raise ValueError('expected loopback address and valid port')
    return str(address), port


def _seeded(value, seed):
    if isinstance(value, dict):
        return {key: _seeded(item, seed) for key, item in value.items()}
    if isinstance(value, list):
        return [_seeded(item, seed) for item in value]
    return seed if value == '{seed}' else value


def _has_seed(value):
    if isinstance(value, dict):
        value = value.values()
    elif not isinstance(value, list):
        return value == '{seed}'
    return any(_has_seed(item) for item in value)


def _depends_on_seed(graph, output):
    # API-format edges are [node ID, output slot]. An unrelated seeded branch
    # does not invalidate the selected output's cache.
    pending = [output]
    visited = set()
    while pending:
        node = pending.pop()
        if node in visited:
            continue
        visited.add(node)
        inputs = graph[node]['inputs']
        if _has_seed(inputs):
            return True
        for value in inputs.values():
            if (isinstance(value, list) and len(value) == 2 and type(value[1]) is int
                    and isinstance(value[0], str) and value[0] in graph):
                pending.append(value[0])
    return False


def validate_worker(worker: dict) -> None:
    kind = worker.get('kind')
    if kind in ('comfy', 'sdwebui'):
        endpoint(worker.get('url'))
    elif kind != 'command' or 'url' in worker:
        raise ValueError('expected comfy, sdwebui or local command worker')
    recipes = worker.get('workloads')
    if not isinstance(recipes, dict) or not recipes:
        raise ValueError('expected workloads object')
    for recipe in recipes.values():
        if not isinstance(recipe, dict):
            raise ValueError('expected workload object')
        if kind == 'command':
            argv = recipe.get('argv')
            if (set(recipe) != {'argv'} or not isinstance(argv, list) or not argv
                    or not all(isinstance(a, str) and '\0' not in a for a in argv)
                    or not argv[0] or argv[0] in ('{output}', '{seed}') or '{output}' not in argv):
                raise ValueError('expected fixed executable and argv with a separate {output} token')
        elif kind == 'sdwebui':
            if set(recipe) != {'params'} or not isinstance(recipe['params'], dict):
                raise ValueError('expected sdwebui params object')
        else:
            graph = recipe.get('graph')
            node = recipe.get('node')
            field = recipe.get('field', 'images')
            if (recipe.keys() - {'graph', 'node', 'field'} or not isinstance(graph, dict)
                    or not isinstance(node, str) or not node or node not in graph
                    or not isinstance(field, str) or not field
                    or not all(isinstance(n, dict) and isinstance(n.get('inputs'), dict)
                               and isinstance(n.get('class_type'), str) and n['class_type']
                               for n in graph.values())):
                raise ValueError('expected Comfy API graph and output node/field')
            if not _depends_on_seed(graph, node):
                raise ValueError('Comfy output must depend on a {seed} token')


def _remaining(deadline):
    seconds = deadline - time.monotonic()
    if seconds <= 0:
        raise TimeoutError('render timed out')
    return seconds


def _interrupt(sock):
    # Socket timeouts alone reset whenever the server trickles another byte.
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass  # Already closed.


def _request(origin, path, deadline, *, payload=None, artifact=None, limit=16 << 20,
             json_type=dict):
    body = None if payload is None else json.dumps(payload, allow_nan=False).encode()
    conn = http.client.HTTPConnection(*origin, timeout=_remaining(deadline))
    try:
        conn.connect()
        timer = threading.Timer(_remaining(deadline), _interrupt, (conn.sock,))
        timer.start()
        try:
            conn.request('GET' if body is None else 'POST', path, body,
                         {} if body is None else {'Content-Type': 'application/json'})
            with conn.getresponse() as response:
                if response.status != 200:
                    raise RuntimeError(f'renderer HTTP status {response.status}')
                if response.length is not None and response.length > limit:
                    raise RuntimeError('renderer response exceeds size limit')
                if artifact is None:
                    data = response.read(limit + 1)
                    if len(data) > limit:
                        raise RuntimeError('renderer JSON exceeds size limit')
                else:
                    with artifact.open('xb') as target:
                        while chunk := response.read(256 << 10):
                            limit -= len(chunk)
                            if limit < 0:
                                raise RuntimeError('renderer artifact exceeds size limit')
                            target.write(chunk)
                if response.length:
                    _remaining(deadline)
                    raise RuntimeError('incomplete renderer response')
        finally:
            timer.cancel()
    except (http.client.HTTPException, OSError) as error:
        # Deadline shutdown can look like a reset, EOF or malformed headers.
        _remaining(deadline)
        if isinstance(error, http.client.HTTPException):
            raise RuntimeError('invalid renderer HTTP response') from None
        raise
    finally:
        conn.close()
    _remaining(deadline)
    if artifact is None:
        try:
            result = json.loads(data)
        except (ValueError, RecursionError):
            raise RuntimeError('invalid renderer JSON') from None
        if not isinstance(result, json_type) or (isinstance(result, dict) and result.get('error')):
            raise RuntimeError('renderer returned an error')
        return result


def _single(values):
    if not isinstance(values, list) or len(values) != 1:
        raise RuntimeError('expected exactly one renderer artifact')
    return values[0]


def _sdwebui(origin, recipe, seed, target, deadline):
    params = _seeded(recipe['params'], seed)
    params['seed'] = seed
    result = _request(origin, '/sdapi/v1/txt2img', deadline, payload=params, limit=128 << 20)
    image = _single(result.get('images'))
    if not isinstance(image, str):
        raise RuntimeError('expected base64 image')
    if image.startswith('data:image/'):
        image = image.partition(';base64,')[2]
    try:
        target.write_bytes(base64.b64decode(image, validate=True))
    except (ValueError, binascii.Error):
        raise RuntimeError('invalid base64 image') from None


def _comfy(origin, recipe, seed, target, deadline):
    prompt = _request(origin, '/prompt', deadline, payload={'prompt': _seeded(recipe['graph'], seed)})
    key = prompt.get('prompt_id')
    if not isinstance(key, str) or not re.fullmatch('[A-Za-z0-9_-]+', key) or prompt.get('node_errors'):
        raise RuntimeError('Comfy rejected prompt')
    while True:
        history = _request(origin, '/history/' + key, deadline)
        if key in history:
            break
        time.sleep(min(0.02, _remaining(deadline)))
    node = recipe['node']
    try:
        entry = history[key]
        status = entry['status']
        if status['status_str'] != 'success' or status['completed'] is not True:
            raise RuntimeError('Comfy render failed')
        for event, details in status.get('messages', []):
            if event == 'execution_cached' and node in details['nodes']:
                raise RuntimeError('Comfy reused cached output')
        item = _single(entry['outputs'][node][recipe.get('field', 'images')])
        query = {'filename': item['filename'], 'subfolder': item.get('subfolder', ''),
                 'type': item.get('type', 'output')}
    except (KeyError, TypeError, AttributeError, ValueError):
        raise RuntimeError('invalid Comfy history or missing output') from None
    if (not all(isinstance(v, str) for v in query.values()) or not query['filename']
            or query['type'] not in ('output', 'temp')):
        raise RuntimeError('invalid Comfy artifact descriptor')
    _request(origin, '/view?' + urlencode(query), deadline, artifact=target, limit=_MAX_BYTES)


def _command(recipe, seed, target, deadline):
    tokens = {'{output}': str(target), '{seed}': str(seed)}
    argv = [tokens.get(arg, arg) for arg in recipe['argv']]
    with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL, start_new_session=os.name == 'posix') as proc:
        try:
            code = proc.wait(timeout=_remaining(deadline))
        except BaseException as error:
            # The command has its own session and won't receive our Ctrl-C.
            if os.name == 'posix':
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                proc.kill()
            proc.wait()
            if isinstance(error, (subprocess.TimeoutExpired, TimeoutError)):
                raise TimeoutError('command render timed out') from None
            raise
        if code:
            raise RuntimeError(f'render command exited with status {code}')


def _has_media_box(file, size, deadline):
    # ISO base media boxes include their header in the declared extent.
    offset = 0
    found = False
    while offset < size:
        _remaining(deadline)
        file.seek(offset)
        header = file.read(8)
        if len(header) < 8:
            return False
        length = int.from_bytes(header[:4], 'big')
        header_size = 8
        if length == 1:
            length = int.from_bytes(file.read(8), 'big')
            header_size = 16
        elif length == 0:
            length = size - offset
        if length < header_size or length > size - offset:
            return False
        if header[4:] == b'mdat' and length > header_size:
            found = True
        offset += length
    return found


def _has_wave_data(file, size, deadline):
    offset = 12
    while offset + 8 <= size:
        _remaining(deadline)
        file.seek(offset)
        header = file.read(8)
        length = int.from_bytes(header[4:], 'little')
        if header[:4] == b'data':
            return 0 < length <= size - offset - 8
        offset += 8 + length + (length % 2)
    return False


def _media_matches(file, size, ext, deadline):
    """Check container markers and extents, not codec-level decodability."""
    head = file.read(64)
    if len(head) < 12:
        return False
    file.seek(max(0, size - 16))
    tail = file.read(16)
    if ext == 'png':
        return (size > 57 and head.startswith(b'\x89PNG\r\n\x1a\n\0\0\0\rIHDR')
                and tail.endswith(b'\0\0\0\0IEND\xaeB`\x82'))
    if ext in ('jpg', 'jpeg'):
        return head.startswith(b'\xff\xd8\xff') and tail.endswith(b'\xff\xd9')
    if ext == 'gif':
        return head.startswith((b'GIF87a', b'GIF89a')) and tail.endswith(b';')
    if ext in ('wav', 'webp', 'avi'):
        tag = {'wav': b'WAVE', 'webp': b'WEBP', 'avi': b'AVI '}[ext]
        return (size > 20 and head.startswith(b'RIFF') and head[8:12] == tag
                and int.from_bytes(head[4:8], 'little') + 8 == size
                and (ext != 'wav' or _has_wave_data(file, size, deadline)))
    if ext == 'bmp':
        return size > 26 and head.startswith(b'BM') and int.from_bytes(head[2:6], 'little') == size
    if ext in ('tif', 'tiff'):
        return size > 16 and head.startswith((b'II*\0', b'MM\0*'))
    if ext in ('mp4', 'mov', 'avif', 'm4a'):
        return head[4:8] == b'ftyp' and _has_media_box(file, size, deadline)
    if ext in ('mkv', 'webm'):
        return size > 32 and head.startswith(b'\x1aE\xdf\xa3')
    if ext in ('ogg', 'opus'):
        return size > 27 and head.startswith(b'OggS\0')
    if ext == 'flac':
        return size > 42 and head.startswith(b'fLaC')
    if ext == 'mp3':
        if head.startswith(b'ID3'):
            offset = 0
            for byte in head[6:10]:
                if byte >= 128:
                    return False
                offset = offset * 128 + byte
            file.seek(10 + offset)
            head = file.read(4)
        return len(head) >= 4 and head[0] == 255 and head[1] & 0xe6 == 0xe2
    return ext == 'aac' and head[0] == 255 and head[1] & 0xf6 == 0xf0


def render(worker: dict, job: dict, output: Path, timeout: float) -> None:
    """Stage privately on the destination filesystem; publish without replacement."""
    if not math.isfinite(timeout) or timeout <= 0 or timeout > threading.TIMEOUT_MAX:
        raise ValueError('invalid render timeout')
    deadline = time.monotonic() + timeout
    seed = job.get('seed')
    ext = output.suffix[1:].lower()
    if type(seed) is not int or seed < 0 or ext not in MEDIA_EXTENSIONS:
        raise ValueError('expected nonnegative seed and supported media extension')
    validate_worker(worker)
    recipe = worker['workloads'].get(job.get('workload'))
    if recipe is None:
        raise ValueError('unsupported workload')
    if os.path.lexists(output):
        raise FileExistsError(output)
    with tempfile.TemporaryDirectory(dir=output.absolute().parent) as staging:
        target = Path(staging) / ('artifact.' + ext)
        if worker['kind'] == 'command':
            _command(recipe, seed, target, deadline)
        else:
            backend = _comfy if worker['kind'] == 'comfy' else _sdwebui
            backend(endpoint(worker['url']), recipe, seed, target, deadline)
        info = target.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not 0 < info.st_size <= _MAX_BYTES:
            raise RuntimeError('expected one nonempty regular artifact up to 1 GiB')
        with target.open('rb') as file:
            if not _media_matches(file, info.st_size, ext, deadline):
                raise RuntimeError(f'invalid or incomplete {ext} artifact')
        target.chmod(0o600)
        _remaining(deadline)
        os.link(target, output)
