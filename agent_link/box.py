"""Mailbox folders: <repo>/hub (local PC) or <repo>/spoke (server), one Markdown file per message.

Used when a message cannot be pushed into an open session: the session is closed, push is not
available for it, or the push failed. Layout: <root>/<tool>-<name>/received/[read/]<file>.md, plus
<root>/<tool>-<name>/watch.pid while a session waits for mail with `agent-link wait-box`,
<root>/<tool>-<name>/watch.off when the user turned that watch off, and <root>/<tool>-<name>/watch.seen
with the unread files the Claude hook already woke the session for, and <root>/<tool>-<name>/watch.pending with
the messages it last handed over, until the next hook confirms they reached the session, and
<root>/<tool>-<name>/watch.session with the Claude process the hook last ran in (see session_alive). A folder no
registered session uses gets
<root>/<tool>-<name>/unregistered (see Box.tidy).
"""
import json
import os
from pathlib import Path
import re
import shutil
import signal
import time

from .protocol import parse_target

REPO_ROOT = Path(__file__).resolve().parents[1]


def default_box_root(role):
    return Path(os.environ.get('AGENT_HUB_BOX') or REPO_ROOT / role)


def _private(path):
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


class Box:
    def __init__(self, root):
        self.root = Path(root)

    def folder(self, agent):
        _, tool, name = parse_target(agent)
        return self.root / f'{tool}-{name}' / 'received'

    def put(self, message):
        folder = _private(self.folder(message['to']))
        stamp = re.sub(r'[^0-9]', '', message['created_at'])[:14]
        sender = message['from'].replace(':', '-')
        path = folder / f'{stamp[:8]}-{stamp[8:]}_{sender}_{message["id"][-8:]}.md'
        header = {'id': message['id'], 'from': message['from'], 'to': message['to'],
                  'type': message['type'], 'in_reply_to': message['in_reply_to'] or '', 'hops': message['hops'],
                  'created_at': message['created_at']}
        text = '---\n' + ''.join(f'{k}: {v}\n' for k, v in header.items()) + '---\n\n' + message['content'] + '\n'
        temporary = path.with_suffix('.tmp')
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, 'w') as handle:
            handle.write(text)
        os.replace(temporary, path)
        return path

    def unread(self, agent, limit=20):
        """Return unread messages oldest first and move them to received/read/."""
        return read_unread(self.folder(agent), limit)

    def tidy(self, in_use, read_days, unregistered_days, now=None):
        """Delete read messages older than `read_days` (since they were read) and the whole folder of a session
        unregistered `unregistered_days` ago. Unread messages of a registered session are never deleted.

        `in_use` holds the received/ folders of the registered sessions. A folder outside it gets an `unregistered`
        mark when first seen so; registering again (the same name) takes the folder back and drops the mark.
        """
        now = now or time.time()
        if not self.root.is_dir():
            return []
        removed = []
        for folder in sorted(self.root.iterdir()):
            received = folder / 'received'
            if folder.is_symlink() or not received.is_dir():
                continue
            mark = folder / 'unregistered'
            if received in in_use:
                mark.unlink(missing_ok=True)
            elif not mark.exists():
                mark.touch()
            elif mark.stat().st_mtime < now - unregistered_days * 86400:
                shutil.rmtree(folder)
                removed.append(folder.name)
                continue
            for path in (received / 'read').glob('*.md'):
                if path.stat().st_mtime < now - read_days * 86400:
                    path.unlink(missing_ok=True)
        return removed

    def count(self, agent):
        folder = self.folder(agent)
        return len(list(folder.glob('*.md'))) if folder.is_dir() else 0


def read_unread(folder, limit=20, keep=lambda message: False):
    """Unread messages of a received/ folder, oldest first, moved to received/read/ unless `keep(message)`."""
    folder = Path(folder)
    if not folder.is_dir():
        return []
    messages = []
    for path in sorted(folder.glob('*.md'))[:limit]:
        message = {**parse(path.read_text()), 'file': str(path)}
        if not keep(message):
            target = _private(folder / 'read') / path.name
            os.replace(path, target)
            os.utime(target)  # the read time: read messages are deleted read_retention_days after it
            message['file'] = str(target)
        messages.append(message)
    return messages


class Stopped(Exception):
    """The waiter was asked to stop (SIGTERM from `stop_waiter`)."""


def move_box(old, new):
    """Carry a renamed session's mailbox (received/ folders) over to its new name, read and unread mail alike."""
    old, new = Path(old).parent, Path(new).parent
    if not old.is_dir() or old == new:
        return
    if not new.exists():
        os.replace(old, new)
        (new / 'watch.pid').unlink(missing_ok=True)
        return
    for sub in ('received', 'received/read'):
        if (old / sub).is_dir():
            target = _private(new / sub)
            for path in (old / sub).glob('*.md'):
                os.replace(path, target / path.name)
    if (old / 'watch.off').exists():
        (new / 'watch.off').touch()
    for path in sorted(old.rglob('*'), reverse=True):
        path.unlink() if path.is_file() else path.rmdir()
    old.rmdir()


def watch_files(folder):
    """(watch.pid, watch.off) next to a received/ folder."""
    parent = Path(folder).parent
    return parent / 'watch.pid', parent / 'watch.off'


def _seen_file(folder):
    return Path(folder).parent / 'watch.seen'


def note_handed_over(folder, messages, transcript):
    """Remember the messages the Claude hook just handed to its session (moved to read/ already), with where the
    session's transcript ended, so the next hook can check that they reached it (see recover_lost)."""
    try:
        offset = os.path.getsize(transcript) if transcript else None
    except OSError:
        offset = None
    if offset is None:
        return
    pending = {'transcript': str(transcript), 'offset': offset,
               'messages': [{'id': m['id'], 'file': Path(m['file']).name} for m in messages if m.get('id')]}
    _pending_file(folder).write_text(json.dumps(pending))


def recover_lost(folder):
    """Put back as unread the messages the last hook handed over that never reached the session.

    The hook moves messages to read/ and exits 2, and Claude Code then queues its text into the session, which
    the transcript records with the message IDs. A Claude process that is stopped (Ctrl+Z) or gone when the hook
    exits never takes it in. Returns the file names put back.
    """
    path = _pending_file(folder)
    try:
        pending = json.loads(path.read_text())
        with open(pending['transcript'], 'rb') as handle:
            handle.seek(int(pending.get('offset') or 0))
            text = handle.read().decode(errors='replace')
    except (OSError, ValueError, KeyError, TypeError):
        path.unlink(missing_ok=True)  # nothing to check against: as before, count it as delivered
        return []
    folder, restored = Path(folder), []
    for message in pending.get('messages') or []:
        source = folder / 'read' / str(message.get('file', ''))
        if str(message.get('id', '')) not in text and source.name.endswith('.md') and source.is_file():
            os.replace(source, folder / source.name)
            restored.append(source.name)
    path.unlink(missing_ok=True)
    if restored:
        seen_file = _seen_file(folder)
        try:
            seen = set(seen_file.read_text().split()) - set(restored)
            seen_file.write_text(''.join(f'{name}\n' for name in sorted(seen)))
        except OSError:
            pass
    return restored


def _session_file(folder):
    return Path(folder).parent / 'watch.session'


def process_start(pid):
    """When a process started (clock ticks since boot): tells it from a later process that got the same PID."""
    try:
        return Path(f'/proc/{pid}/stat').read_text().rsplit(')', 1)[1].split()[19]
    except (OSError, IndexError):
        return ''


def hook_session_pid():
    """The Claude Code process that runs this hook: our parent, or its parent when a shell runs the command."""
    parent = os.getppid()
    try:
        if b'wait-box' in Path(f'/proc/{parent}/cmdline').read_bytes():
            return int(Path(f'/proc/{parent}/stat').read_text().rsplit(')', 1)[1].split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return parent


def note_session(folder, pid=None):
    """The Claude hook leaves the process it runs in, every time it starts (SessionStart and after each turn)."""
    pid = pid or hook_session_pid()
    try:
        _private(Path(folder).parent)
        _session_file(folder).write_text(f'{pid} {process_start(pid)}\n')
    except OSError:
        pass


def session_alive(folder):
    """PID of the live Claude process whose hook last ran for this mailbox, or None.

    That process is the open session, whatever became of its MCP server: between the hook waking it and the end
    of that turn no waiter runs, and the session is busy with the message it was woken for.
    """
    try:
        pid, _, started = _session_file(folder).read_text().strip().partition(' ')
        pid = int(pid)
        os.kill(pid, 0)
    except (OSError, ValueError):
        return None
    return pid if process_start(pid) == started else None


def _pending_file(folder):
    return Path(folder).parent / 'watch.pending'


def _unread(folder):
    folder = Path(folder)
    return {p.name for p in folder.glob('*.md')} if folder.is_dir() else set()


def waiter_alive(folder):
    """PID of another live `wait-box` watching this received/ folder, or None."""
    lock, _ = watch_files(folder)
    try:
        pid = int(lock.read_text())
        os.kill(pid, 0)
        cmdline = Path(f'/proc/{pid}/cmdline')
        if cmdline.exists() and b'wait-box' not in cmdline.read_bytes():
            return None  # the PID was reused by something else
    except (OSError, ValueError):
        return None
    return pid if pid != os.getpid() else None


def stop_waiter(folder):
    """Stop the live waiter of this folder, if any, and return its PID."""
    pid = waiter_alive(folder)
    if pid:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            return None
    return pid


def set_watch_enabled(folder, enabled):
    """Remember the user's choice; turning the watch off also stops a running waiter."""
    _, off = watch_files(folder)
    if enabled:
        off.unlink(missing_ok=True)
        return None
    _private(off.parent)
    off.touch()
    return stop_waiter(folder)


def watch_enabled(folder):
    return not watch_files(folder)[1].exists()


def wait_for_mail(folder, interval=2.0, sleep=time.sleep, new_only=False, deadline=None):
    """Block until the received/ folder holds an unread message and return (count, None).

    Return (0, pid) at once when another live waiter already watches this folder, so a session
    that arms the watch twice keeps one. The folder may not exist yet (no mail so far).
    With `new_only` (the Claude hook), wait for mail the session was not woken for before: unread files
    it already heard about stay unread until it reads them, and must not wake it again and again.
    Raise Stopped on SIGTERM, which `stop_waiter` sends. Return (0, None) when no mail came by `deadline` (time.time()).
    """
    folder = Path(folder)
    lock, _ = watch_files(folder)
    other = waiter_alive(folder)
    if other:
        return 0, other

    def stop(*_):
        raise Stopped()

    previous = signal.signal(signal.SIGTERM, stop)
    _private(folder.parent)
    lock.write_text(f'{os.getpid()}\n')
    seen = set()
    if new_only:
        try:
            seen = set(_seen_file(folder).read_text().split())
        except OSError:
            pass
    try:
        while True:
            unread = _unread(folder)
            if unread - seen:
                if new_only:
                    _seen_file(folder).write_text(''.join(f'{name}\n' for name in sorted(unread)))
                return len(unread), None
            seen &= unread  # read messages leave received/; forget them
            if deadline is not None and time.time() >= deadline:
                return 0, None
            sleep(interval)
    finally:
        signal.signal(signal.SIGTERM, previous)
        try:
            if int(lock.read_text()) == os.getpid():
                lock.unlink()
        except (OSError, ValueError):
            pass


def parse(text):
    _, header, body = text.split('---\n', 2)
    fields = dict(line.split(': ', 1) for line in header.splitlines() if ': ' in line)
    return {**fields, 'content': body.removeprefix('\n').removesuffix('\n')}
