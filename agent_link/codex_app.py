"""Create a named Codex thread through the local Codex app-server, for `agent-link codex register <name>`.

Codex has no flag that names a new session at start, and a new session's thread ID is not known until it
runs. The app-server daemon (the one `codex queue` uses) can do both: `thread/start` creates the thread and
returns its ID, `thread/name/set` gives it the name (as /rename would). `codex resume <ID>` then opens it.
`codex app-server proxy` carries a WebSocket session to the daemon over stdio; this speaks just enough of it.

A session opened with plain `codex` is a terminal on a thread that this daemon runs, so another client can act
on it: `start_turn` stops the turn that is running and starts one with a message (`codex queue` can only wait
for the turn to end), and `register_when_open` has the thread's agent-link MCP server register the session.
"""
import base64
import json
import os
from pathlib import Path
import re
import select
import struct
import subprocess
import time

THREAD_ID = re.compile(r'[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}\Z')


class CodexAppError(RuntimeError):
    pass


def check_thread_available(thread):
    """Probe Codex's existing writer lock without deleting it or loading the thread."""
    # Codex owns the authoritative lock; this is only an early, actionable
    # diagnostic. The CLI still checks it again when opening the conversation.
    try:
        import fcntl
    except ImportError:
        return
    home = Path(os.environ.get('CODEX_HOME') or Path.home() / '.codex')
    path = home / 'thread-writer-locks' / f'{thread}.lock'
    try:
        handle = path.open('rb')
    except FileNotFoundError:
        return
    with handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise CodexAppError(
                f'Codex thread {thread} is open in another app. Close that conversation '
                'in its owning Codex app (or exit that app with /quit), then retry. '
                'Switching threads may keep it open. Do not delete the writer-lock file '
                'or kill other Codex sessions to bypass it.') from None
        fcntl.flock(handle, fcntl.LOCK_UN)


class AppServer:
    def __init__(self, executable='codex', timeout=30):
        self.process = subprocess.Popen([executable, 'app-server', 'proxy'], stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.timeout, self.next_id = timeout, 1
        try:
            key = base64.b64encode(os.urandom(16)).decode()
            self._write(f'GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
                        f'Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n'.encode())
            head = b''
            while not head.endswith(b'\r\n\r\n'):
                head += self._read(1)
            if b' 101 ' not in head.split(b'\r\n', 1)[0]:
                raise CodexAppError('the Codex app-server refused the connection: ' + head.split(b'\r\n', 1)[0].decode())
            self.call('initialize', {'clientInfo': {'name': 'agent-link', 'version': '1'}})
            self._send({'jsonrpc': '2.0', 'method': 'initialized'})
        except BaseException:
            self.close()
            raise

    def _write(self, data):
        try:
            self.process.stdin.write(data)
            self.process.stdin.flush()
        except OSError:
            raise CodexAppError(self._failure()) from None

    def _read(self, size):
        data = b''
        deadline = time.monotonic() + self.timeout
        while len(data) < size:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not select.select([self.process.stdout], [], [], remaining)[0]:
                raise CodexAppError('timed out waiting for the Codex app-server')
            chunk = os.read(self.process.stdout.fileno(), size - len(data))
            if not chunk:
                raise CodexAppError(self._failure())
            data += chunk
        return data

    def _failure(self):
        try:
            self.process.wait(timeout=2)
            detail = self.process.stderr.read().decode(errors='replace').strip()
        except subprocess.TimeoutExpired:
            detail = ''
        return ('cannot reach the Codex app-server daemon' + (f': {detail[-300:]}' if detail else '')
                + '. Start it with `codex app-server daemon start` and try again.')

    def _send(self, message):
        data, mask = json.dumps(message).encode(), os.urandom(4)
        size = len(data)
        if size < 126:
            head = bytes([0x81, 0x80 | size])
        elif size < 1 << 16:
            head = bytes([0x81, 0x80 | 126]) + struct.pack('>H', size)
        else:
            head = bytes([0x81, 0x80 | 127]) + struct.pack('>Q', size)
        self._write(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def _receive(self):
        first, second = self._read(2)
        size = second & 0x7f
        if size == 126:
            size = struct.unpack('>H', self._read(2))[0]
        elif size == 127:
            size = struct.unpack('>Q', self._read(8))[0]
        return first & 0x0f, self._read(size)

    def call(self, method, params):
        ident, self.next_id = self.next_id, self.next_id + 1
        self._send({'jsonrpc': '2.0', 'id': ident, 'method': method, 'params': params})
        while True:
            opcode, payload = self._receive()
            if opcode == 8:
                raise CodexAppError('the Codex app-server closed the connection')
            if opcode != 1:
                continue
            message = json.loads(payload)
            if message.get('id') != ident:
                continue  # notifications about other work on the daemon
            if 'error' in message:
                raise CodexAppError(f'{method}: {message["error"].get("message", message["error"])}')
            return message.get('result') or {}

    def close(self):
        self.process.kill()
        self.process.wait()
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            stream.close()

    def status(self, thread):
        """'idle' or 'active' for a thread the daemon runs; 'notLoaded' for any other (also one it cannot read)."""
        try:
            result = self.call('thread/read', {'threadId': thread, 'includeTurns': False})
        except CodexAppError:
            return 'notLoaded'
        return ((result.get('thread') or {}).get('status') or {}).get('type') or 'notLoaded'

    def active_turn(self, thread):
        """ID of the turn that is running in the thread, or None."""
        turns = self.call('thread/turns/list', {'threadId': thread, 'limit': 3}).get('data') or []
        return next((turn['id'] for turn in turns if turn.get('status') == 'inProgress'), None)

    def wait_idle(self, thread, limit):
        deadline = time.monotonic() + limit
        while self.status(thread) == 'active' and time.monotonic() < deadline:
            time.sleep(0.1)

    def release_thread(self, thread):
        """Wait for the daemon to relinquish its writer lock before a CLI resumes it."""
        self.call('thread/unsubscribe', {'threadId': thread})
        deadline = time.monotonic() + self.timeout
        while True:
            result = self.call('thread/read', {'threadId': thread, 'includeTurns': False})
            if result['thread']['status']['type'] == 'notLoaded':
                return
            if time.monotonic() >= deadline:
                raise CodexAppError(f'Codex thread {thread} is still loaded in the app-server; '
                                    'wait for it to close before resuming it')
            time.sleep(0.05)


def start_turn(thread, text, interrupt, executable='codex', timeout=10):
    """Start a turn with `text` in a thread that the daemon runs, now. Returns 'interrupted' or 'started'.

    `interrupt` stops the turn that is running first. A command that turn was waiting for keeps running in the
    background (Codex lists it under /ps), so stopping a turn does not kill a long job. After an interrupt Codex
    holds back the thread's queue (`codex queue`) until a turn ends, so the message is started as a turn itself;
    that also puts it ahead of what is queued, which follows when the turn ends.

    None means `codex queue` is the way to deliver: the daemon does not run the thread (a terminal that runs its
    own engine, or a closed session), or a turn is running and `interrupt` is off.
    """
    if not THREAD_ID.fullmatch(thread or ''):
        return None  # a /rename name: only `codex queue` resolves it
    server = AppServer(executable, timeout)
    try:
        status = server.status(thread)
        if status not in ('idle', 'active'):
            return None
        turn = server.active_turn(thread) if status == 'active' else None
        if turn and not interrupt:
            return None
        if turn:
            try:
                server.call('turn/interrupt', {'threadId': thread, 'turnId': turn})
            except CodexAppError:
                pass  # the turn ended by itself meanwhile
            server.wait_idle(thread, 5)
        # While a turn runs (one that started this instant), turn/start adds the text to that turn instead.
        server.call('turn/start', {'threadId': thread, 'input': [{'type': 'text', 'text': text}]})
        return 'interrupted' if turn else 'started'
    finally:
        server.close()


def thread_loaded(thread, executable='codex'):
    """Whether the daemon runs the thread now (a terminal opened with plain `codex` has it open, or just had)."""
    try:
        server = AppServer(executable, 10)
    except (CodexAppError, OSError):
        return False
    try:
        return server.status(thread) != 'notLoaded'
    finally:
        server.close()


def register_when_open(thread, name='', executable='codex', wait=180, pause=1.0):
    """Register a session with agent-link once a terminal has its thread open in the daemon.

    The daemon starts a thread's MCP servers only when one of their tools is first used and passes them no hint
    from the command line, so the launcher asks for the `register` call itself. True when the call went through.
    """
    arguments = {'thread_id': thread, **({'name': name} if name else {})}
    deadline, server, failures = time.monotonic() + wait, None, 0
    try:
        while time.monotonic() < deadline and failures < 10:  # the daemon was up a moment ago: 10 misses, it is gone
            try:
                server = server or AppServer(executable, 20)
                if server.status(thread) != 'notLoaded':
                    result = server.call('mcpServer/tool/call', {'threadId': thread, 'server': 'agent-link',
                                                                 'tool': 'register', 'arguments': arguments})
                    return not result.get('isError')
                failures = 0
            except (CodexAppError, OSError):
                failures += 1
                if server:
                    server.close()
                server = None
            time.sleep(pause)
        return False
    finally:
        if server:
            server.close()


def create_named_thread(name, cwd, executable='codex'):
    """A new, empty Codex thread in `cwd` named `name`; returns its ID."""
    server = AppServer(executable)
    try:
        # Disconnecting the proxy alone leaves the daemon holding the writer lock
        # for its idle grace period (normally 60s), racing the CLI's resume.
        thread = server.call('thread/start', {
            'cwd': str(cwd), 'config': {'thread_unload_delay_secs': 0},
        })['thread']['id']
        try:
            server.call('thread/name/set', {'threadId': thread, 'name': name})
        finally:
            server.release_thread(thread)
        return thread
    finally:
        server.close()
