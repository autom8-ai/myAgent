"""Offline Python runner for the ADK agent. Standard library only.

Everything this process runs is untrusted. The boundary is the container (no secrets, no
network route, read-only root, no capabilities); the measures here keep one run from
affecting the next. They are not a sandbox on their own.
"""

import base64
import binascii
import contextlib
import ctypes
import json
import os
import re
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BODY_LIMIT = 24_000_000
CODE_LIMIT = 100_000
INPUT_FILES_LIMIT = 24
INPUT_BYTES_LIMIT = 16_000_000
STDOUT_LIMIT = 20_000
STDERR_LIMIT = 8_000
OUTPUT_FILES_LIMIT = 5
OUTPUT_FILE_LIMIT = 5_000_000
OUTPUT_BYTES_LIMIT = 8_000_000
MAX_TIMEOUT = 60
QUEUE_SECONDS = 20
MAX_WAITING = 3  # requests allowed to queue behind the running one
SCAN_LIMIT = 200  # directory entries examined in output/
OUTPUT_SUFFIXES = frozenset(
    {'.csv', '.docx', '.ics', '.jpg', '.jpeg', '.json', '.md', '.pdf', '.png', '.svg', '.txt', '.webp', '.xlsx'}
)
INPUT_NAME = re.compile(r'(?:tool_results/)?[A-Za-z0-9][A-Za-z0-9._-]{0,99}')
OUTPUT_NAME = re.compile(r'[A-Za-z0-9][A-Za-z0-9._ -]{0,99}')
CHILD = Path(__file__).resolve().with_name('child.py')
FONT_CACHE = Path('/opt/mpl')
_run_lock = threading.Lock()
_waiting = threading.BoundedSemaphore(MAX_WAITING)


class BadRequest(ValueError):
    pass


def parse_request(body):
    if not isinstance(body, dict):
        raise BadRequest('body')
    code, timeout, files = body.get('code'), body.get('timeout', 30), body.get('files', [])
    if not isinstance(code, str) or not code or len(code) > CODE_LIMIT:
        raise BadRequest('code')
    try:
        code.encode('utf-8')  # a lone surrogate cannot be written to the script file
    except UnicodeEncodeError:
        raise BadRequest('code') from None
    if type(timeout) is not int or not 1 <= timeout <= MAX_TIMEOUT:
        raise BadRequest('timeout')
    if not isinstance(files, list) or len(files) > INPUT_FILES_LIMIT:
        raise BadRequest('files')
    inputs, total = {}, 0
    for item in files:
        name = item.get('name') if isinstance(item, dict) else None
        if not isinstance(name, str) or not INPUT_NAME.fullmatch(name) or name in inputs:
            raise BadRequest('file_name')
        try:
            data = base64.b64decode(item.get('data_base64'), validate=True)
        except (TypeError, ValueError, binascii.Error):
            raise BadRequest('file_data') from None
        total += len(data)
        if total > INPUT_BYTES_LIMIT:
            raise BadRequest('files_too_large')
        inputs[name] = data
    return code, timeout, inputs


def _descendants(root):
    """PIDs below root, read from /proc. Processes started with `docker exec` are not below it."""
    children = {}
    for entry in os.listdir('/proc'):
        if not entry.isdigit():
            continue
        try:
            fields = Path('/proc', entry, 'stat').read_text().rsplit(')', 1)[1].split()
        except (OSError, IndexError):
            continue
        if fields[0] != 'Z':
            children.setdefault(int(fields[1]), []).append(int(entry))
    found, pending = [], [root]
    while pending:
        for pid in children.get(pending.pop(), []):
            found.append(pid)
            pending.append(pid)
    return found


def _signal(pid, number):
    with contextlib.suppress(OSError):
        os.kill(pid, number)


def sweep(group):
    """Kill everything the run started, including processes that left its process group."""
    with contextlib.suppress(OSError):
        os.killpg(group, signal.SIGKILL)
    if not os.path.isdir('/proc'):
        return
    for _ in range(50):
        pids = _descendants(os.getpid())
        if not pids:
            break
        for pid in pids:
            _signal(pid, signal.SIGSTOP)  # freeze first so nothing forks while being killed
        for pid in pids:
            _signal(pid, signal.SIGKILL)
        _reap()
        time.sleep(0.02)
    _reap()


def _reap():
    """Collect orphans reparented to this process when it is the container's PID 1."""
    if os.getpid() != 1:
        return
    try:
        while os.waitpid(-1, os.WNOHANG)[0]:
            pass
    except ChildProcessError:
        pass


def remove_tree(path):
    """Delete a directory even if the run removed permissions inside it or nested it deeper than PATH_MAX.

    Works through directory file descriptors, so path length does not matter, and never follows links.
    """
    with contextlib.suppress(OSError):
        os.chmod(path, 0o700)
    try:
        for _, dirs, _, fd in os.fwalk(path, topdown=True):
            for name in dirs:
                with contextlib.suppress(OSError):
                    if stat.S_ISDIR(os.lstat(name, dir_fd=fd).st_mode):
                        os.chmod(name, 0o700, dir_fd=fd)  # before the walk opens it
    except OSError:
        pass
    shutil.rmtree(path, ignore_errors=True)


def clear_ipc():
    """Remove System V shared memory, queues and semaphores, and POSIX queues, left by a run.

    These outlive the process that made them and are readable by the next run's user.
    """
    if sys.platform != 'linux':
        return
    libc = ctypes.CDLL(None, use_errno=True)
    for table, remove in (
        ('shm', lambda i: libc.shmctl(i, 0, None)),
        ('msg', lambda i: libc.msgctl(i, 0, None)),
        ('sem', lambda i: libc.semctl(i, 0, 0)),
    ):  # IPC_RMID is 0 for all three
        try:
            rows = Path('/proc/sysvipc', table).read_text().splitlines()[1:]
        except OSError:
            continue
        for row in rows:
            fields = row.split()
            if len(fields) > 1 and fields[1].isdigit():
                remove(int(fields[1]))
    with contextlib.suppress(OSError):
        for entry in os.scandir('/dev/mqueue'):
            with contextlib.suppress(OSError):
                os.unlink(entry.path)


def wipe_shared():
    """In the container, clear every writable location so nothing carries into the next run."""
    if os.getpid() != 1:
        return  # never wipe a developer machine
    for base in ('/tmp', '/dev/shm'):
        try:
            entries = list(os.scandir(base))
        except OSError:
            continue
        for entry in entries:
            if entry.is_dir(follow_symlinks=False):
                remove_tree(entry.path)
            else:
                with contextlib.suppress(OSError):
                    os.unlink(entry.path)
    clear_ipc()
    for base in ('/tmp', '/dev/shm', '/dev/mqueue'):
        try:
            leftover = next(os.scandir(base), None)
        except OSError:
            continue
        if leftover is not None:
            # Something survived the wipe. Exit so Docker restarts the container with fresh tmpfs mounts.
            print(json.dumps({'event': 'wipe_failed'}), flush=True)
            os._exit(1)


def _read_capped(path, limit):
    with open(path, 'rb') as handle:
        data = handle.read(limit * 4 + 1)
    text = data.decode('utf-8', errors='replace')
    return text if len(text) <= limit else text[:limit] + '\n[output truncated]'


def collect_outputs(directory):
    """Regular files the run left in output/. Links, folders and unlisted types are skipped."""
    files, skipped, total = [], [], 0
    try:
        if not stat.S_ISDIR(os.lstat(directory).st_mode):
            return files, skipped
        with os.scandir(directory) as scan:
            entries = sorted((e for _, e in zip(range(SCAN_LIMIT + 1), scan, strict=False)), key=lambda e: e.name)
    except OSError:
        return files, skipped
    if len(entries) > SCAN_LIMIT:
        skipped.append(f'more than {SCAN_LIMIT} entries: the rest were not examined')
        entries = entries[:SCAN_LIMIT]
    for entry in entries:
        name = entry.name
        label = name.encode('ascii', 'replace').decode()[:100]
        if not OUTPUT_NAME.fullmatch(name) or Path(name).suffix.lower() not in OUTPUT_SUFFIXES:
            skipped.append(f'{label}: name or type not allowed')
            continue
        try:
            fd = os.open(entry.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except OSError:
            skipped.append(f'{label}: not a readable regular file')
            continue
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            os.close(fd)
            skipped.append(f'{label}: not a regular file')
            continue
        with os.fdopen(fd, 'rb') as handle:
            data = handle.read(OUTPUT_FILE_LIMIT + 1)
        if len(files) >= OUTPUT_FILES_LIMIT or len(data) > OUTPUT_FILE_LIMIT or total + len(data) > OUTPUT_BYTES_LIMIT:
            skipped.append(f'{label}: over the file count or size limit')
            continue
        total += len(data)
        files.append({'name': name, 'data_base64': base64.b64encode(data).decode()})
    return files, skipped


def run_code(code, timeout, inputs):
    wipe_shared()
    work = Path(tempfile.mkdtemp(prefix='run-'))
    try:
        for folder in ('input/tool_results', 'output', 'tmp', 'mpl'):
            (work / folder).mkdir(parents=True)
        if FONT_CACHE.is_dir():
            shutil.copytree(FONT_CACHE, work / 'mpl', dirs_exist_ok=True)
        for name, data in inputs.items():
            (work / 'input' / name).write_bytes(data)
        (work / 'main.py').write_text(code, encoding='utf-8')
        # Built from scratch: the run inherits nothing from this process's environment.
        env = {
            'PATH': '/usr/local/bin:/usr/bin:/bin',
            'HOME': str(work),
            'TMPDIR': str(work / 'tmp'),
            'LANG': 'C.UTF-8',
            'MPLBACKEND': 'Agg',
            'MPLCONFIGDIR': str(work / 'mpl'),
            'OPENBLAS_NUM_THREADS': '2',
            'OMP_NUM_THREADS': '2',
        }
        timed_out = False
        # Output goes to files, so a noisy run cannot exhaust this process's memory or hold a pipe open.
        with open(work / '.stdout', 'wb') as out, open(work / '.stderr', 'wb') as err:
            process = subprocess.Popen(
                [sys.executable, '-I', str(CHILD), str(timeout), 'main.py'],
                cwd=work,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=out,
                stderr=err,
                start_new_session=True,
            )
            try:
                process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                timed_out = True
            finally:
                sweep(process.pid)
                process.wait()
        stdout = _read_capped(work / '.stdout', STDOUT_LIMIT) if _plain(work / '.stdout') else ''
        stderr = _read_capped(work / '.stderr', STDERR_LIMIT) if _plain(work / '.stderr') else ''
        files, skipped = ([], []) if timed_out else collect_outputs(work / 'output')
        # The sweep may already have collected the process, which leaves no usable status.
        return {
            'exit_code': -9 if timed_out else process.returncode,
            'timed_out': timed_out,
            'stdout': stdout,
            'stderr': stderr,
            'files': files,
            'skipped_files': skipped[:10],
        }
    finally:
        remove_tree(work)
        wipe_shared()


def _plain(path):
    """The run owns its work folder, so it may have replaced a capture file with a link or a pipe."""
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def from_this_container(handler):
    """True when the caller's address is one of this container's own (loopback or its network address).

    The container has no CAP_NET_RAW, so a run cannot spoof another source address.
    """
    peer = handler.client_address[0]
    if peer.startswith('127.') or peer == '::1':
        return True
    try:
        return peer in {info[4][0] for info in socket.getaddrinfo(socket.gethostname(), None)}
    except OSError:
        return True  # cannot tell: refuse


class Handler(BaseHTTPRequestHandler):
    timeout = 30  # socket reads

    def log_message(self, *args):
        pass  # requests carry user data

    def _reply(self, status, body):
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        if self.path != '/health':
            return self._reply(404, {'error': 'not_found'})
        return self._reply(200, {'status': 'ok'})

    def do_POST(self):
        if self.path != '/run':
            return self._reply(404, {'error': 'not_found'})
        if from_this_container(self):
            # Code running here shares this network namespace and could queue more code behind itself.
            return self._reply(403, {'error': 'forbidden'})
        try:
            length = int(self.headers.get('Content-Length', ''))
        except ValueError:
            return self._reply(411, {'error': 'length_required'})
        if not 0 < length <= BODY_LIMIT:
            return self._reply(413, {'error': 'request_too_large'})
        try:
            code, timeout, inputs = parse_request(json.loads(self.rfile.read(length)))
        except (ValueError, UnicodeDecodeError, RecursionError):
            return self._reply(400, {'error': 'invalid_request'})
        if not _waiting.acquire(blocking=False):
            return self._reply(429, {'error': 'busy'})
        try:
            acquired = _run_lock.acquire(timeout=QUEUE_SECONDS)
        finally:
            _waiting.release()
        if not acquired:
            return self._reply(429, {'error': 'busy'})
        try:
            started = time.monotonic()
            result = run_code(code, timeout, inputs)
            # Counts and timings only, never code, output or file names.
            print(
                json.dumps(
                    {
                        'event': 'run',
                        'duration_ms': round((time.monotonic() - started) * 1000),
                        'exit_code': result['exit_code'],
                        'timed_out': result['timed_out'],
                        'inputs': len(inputs),
                        'outputs': len(result['files']),
                    }
                ),
                flush=True,
            )
        except Exception as error:  # noqa: BLE001 - any failure of one run becomes a 500; the server keeps serving
            print(json.dumps({'event': 'run_failed', 'error': type(error).__name__}), flush=True)
            return self._reply(500, {'error': 'run_failed'})
        finally:
            _run_lock.release()
        return self._reply(200, result)


def protect_self():
    """Stop code running as the same user from attaching to this process or reading its memory."""
    if sys.platform != 'linux':
        return
    if ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0) != 0:  # PR_SET_DUMPABLE = 0
        raise OSError(ctypes.get_errno(), 'prctl failed')


def main():
    protect_self()
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    # No SIGTERM handler: as PID 1 the default action is ignored, so a run cannot stop the server.
    # `docker stop` falls back to SIGKILL after its timeout (the deployment sets a short one).
    ThreadingHTTPServer(('0.0.0.0', int(os.environ.get('RUNNER_PORT', '8080'))), Handler).serve_forever()


if __name__ == '__main__':
    main()
