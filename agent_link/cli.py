"""The `agent-link` command: `agent-link hub ...` on the local PC, the other subcommands on each server."""
import argparse
import asyncio
import json
import os
from pathlib import Path, PurePosixPath
import secrets
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import time
import uuid

from .box import (REPO_ROOT, Box, Stopped, default_box_root, note_handed_over, note_session, read_unread, recover_lost,
                  wait_for_mail, watch_enabled)
from .client import SpokeClient
from .endpoint import relay
from .hub import CONNECT_TIMEOUT, Hub, HubStore, SSHTransport, close_process, handshake, hub_identity, transport_for
from .protocol import NAME, PROTOCOL_VERSION, ProtocolError, check_name
from . import service
from .spoke import Spoke, SpokeStore
from .state import Config, default_socket, private_directory, state_root, stderr_log


def emit(value):
    print(json.dumps(value, ensure_ascii=False, indent=2), flush=True)


async def ask(socket_path, op, **fields):
    client = SpokeClient(socket_path)
    try:
        await client.connect()
    except OSError:
        raise SystemExit(f'agent-link daemon is not running at {socket_path}') from None
    try:
        return await client.request(op, **fields)
    finally:
        await client.close()


async def run_forever(start, close):
    await start()
    try:
        await asyncio.Event().wait()
    finally:
        await close()


# ---- local PC (hub) ---------------------------------------------------------------------------------
def ssh_options(alias, ssh_config=None):
    argv = ['ssh'] + (['-F', ssh_config] if ssh_config else []) + ['-G', alias]
    result = subprocess.run(argv, capture_output=True, text=True, timeout=10)
    if result.returncode:
        raise SystemExit(f'ssh -G {alias} failed: {result.stderr.strip()}')
    options = {}
    for line in result.stdout.splitlines():
        key, _, value = line.partition(' ')
        options.setdefault(key, []).append(value)
    return options


def preflight(alias, ssh_config=None):
    """DNS -> TCP before any SSH (5). Through ProxyJump/ProxyCommand only SSH itself can tell."""
    options = ssh_options(alias, ssh_config)
    host, port = options['hostname'][0], int(options['port'][0])
    jump = [v for k in ('proxyjump', 'proxycommand') for v in options.get(k, []) if v != 'none']
    steps = {'hostname': host, 'port': port}
    if jump:
        steps['dns'] = steps['tcp'] = 'skipped (proxy)'
        return steps, options
    try:
        socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        steps['dns'] = 'ok'
    except OSError as error:
        raise SystemExit(f'DNS failed for {host}: {error}. Nothing was changed.') from None
    try:
        socket.create_connection((host, port), timeout=CONNECT_TIMEOUT).close()
        steps['tcp'] = 'ok'
    except OSError as error:
        raise SystemExit(f'TCP {host}:{port} failed: {error}. Nothing was changed.') from None
    return steps, options


def explain_ssh_failure(stderr):
    if 'Host key verification failed' in stderr or 'REMOTE HOST IDENTIFICATION HAS CHANGED' in stderr:
        return 'host key is not trusted. Verify the fingerprint out of band and add it to known_hosts; it is never accepted automatically.'
    if 'Permission denied' in stderr:
        return 'SSH key authentication failed (BatchMode, no passwords).'
    if 'No such file' in stderr or 'not found' in stderr:
        return 'remote path not found. Check --remote-path (absolute path of agent-link on the server).'
    return 'SSH failed: ' + stderr.strip()[-300:]


# setup.sh links agent-link into ~/.local/bin wherever the clone lives; a non-interactive SSH shell
# may not have that on PATH, so check it explicitly. The first executable match wins.
SEARCH = ('"$(command -v agent-link 2>/dev/null)"', '"$HOME/.local/bin/agent-link"')


def remote_up_command(remote_path, host_name):
    up = ['up', '--json', '--invite'] + (['--host-name', host_name] if host_name else [])
    if remote_path:
        return shlex.join([remote_path] + up)
    args = shlex.join(up)
    return (f'for p in {" ".join(SEARCH)}; do if [ -n "$p" ] && [ -x "$p" ]; then '
            f'exec "$(readlink -f "$p")" {args}; fi; done; echo agent-link-not-found >&2; exit 3')


def remote_up(alias, remote_path, host_name, ssh_config=None):
    """One SSH call: find agent-link, start its daemon if needed, issue a one-use invitation.

    The code arrives on this pipe and stays in memory: never printed, logged or put in argv/env.
    """
    argv = SSHTransport(alias, '/', ssh_config=ssh_config).argv()
    argv[-1] = remote_up_command(remote_path, host_name)
    result = subprocess.run(argv, capture_output=True, text=True, timeout=60)
    if 'agent-link-not-found' in result.stderr:
        raise SystemExit(f'agent-link is not installed on {alias} (no agent-link on PATH or in ~/.local/bin). '
                         'On the server, in any folder, run:\n'
                         '  git clone https://github.com/parktune/agent-link.git && cd agent-link && ./setup.sh\n'
                         'or, if it is already cloned, run ./setup.sh in that clone (it links agent-link), '
                         'or pass --remote-path.')
    if result.returncode:
        raise SystemExit(f'{alias}: ' + explain_ssh_failure(result.stderr))
    try:
        return json.loads(result.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise SystemExit(f'{alias}: unexpected output from agent-link up') from None


async def one_shot(transport, frame):
    reader, writer, process = await asyncio.wait_for(transport.open(), CONNECT_TIMEOUT)
    try:
        return await handshake(reader, writer, frame)
    except ProtocolError as error:
        stderr = (await process.stderr.read()).decode(errors='replace') if process.stderr else ''
        raise SystemExit(f'{error.code}: {error.detail or explain_ssh_failure(stderr)}') from None
    finally:
        await close_process(writer, process)


def authorized_keys_line(options, remote_path, remote_socket):
    command = shlex.join([remote_path, 'endpoint'] + (['--socket', remote_socket] if remote_socket else []))
    for identity in options.get('identityfile', []):
        public = Path(os.path.expanduser(identity) + '.pub')
        if public.exists():
            return f'restrict,command="{command}" {public.read_text().strip()}'
    return f'restrict,command="{command}" <hub public key>'


def say(text):
    print(text, flush=True)


async def add_host(args, store):
    if args.remote_path and not args.remote_path.startswith('/'):
        raise SystemExit('--remote-path must be an absolute path on the server')
    if any(record['alias'] == args.alias for record in store.hosts()):
        raise SystemExit(f'{args.alias} is already registered (agent-link hub hosts); remove-host first to redo it')
    host_name = args.name or (args.alias if NAME.fullmatch(args.alias) else None)
    steps, options = preflight(args.alias, args.ssh_config)
    say(f'[1/4] {args.alias}: DNS {steps["dns"]}, TCP {steps["tcp"]}')
    remote = remote_up(args.admin_alias or args.alias, args.remote_path, host_name, args.ssh_config)
    remote_path = args.remote_path or remote['path']
    started = {None: 'already running', 'systemd': 'started (systemd user service)',
               'background': 'started (background process; add a systemd user service to survive reboots)'}
    say(f'[2/4] server daemon {started.get(remote["started"], remote["started"])} at {remote_path}')
    token = secrets.token_urlsafe(32)
    transport = SSHTransport(args.alias, remote_path, args.remote_socket, args.ssh_config)
    enrolled = await one_shot(transport, {'op': 'enroll', 'code': remote['code'], 'token': token, 'hub': hub_identity()})
    name = check_name(enrolled.get('host', ''), 'host')
    if store.host(name):
        raise SystemExit(f'host name {name} is already registered; remove-host first')
    store.add_host(name, args.alias, remote_path, token, args.remote_socket, ssh_config=args.ssh_config)
    hello = await one_shot(transport, {'op': 'hello', 'v': PROTOCOL_VERSION, 'token': token, 'hub': hub_identity(),
                                       'host': name})
    if hello.get('op') != 'hello_ok':
        raise SystemExit('Token check after enrollment failed')
    say(f'[3/4] enrolled as host "{name}" (token verified)')
    how = None if service.alive() else service.start('hub')
    await ask(default_socket(), 'reload')
    connected = False
    for _ in range(50):
        hosts = (await ask(default_socket(), 'hosts'))['hosts']
        if any(h['name'] == name and h.get('connected') for h in hosts):
            connected = True
            break
        await asyncio.sleep(0.2)
    say(f'[4/4] hub {"started and " if how else ""}{"connected to" if connected else "connecting to"} {name}')
    say(f'\nDone. Sessions on that server have IDs like {name}:claude:<name>.')
    say('Optional hardening: on the server, give a dedicated account this authorized_keys line:\n  '
        + authorized_keys_line(options, remote_path, args.remote_socket))


def add_host_args(alias, ssh_config=None):
    return argparse.Namespace(alias=alias, name=None, remote_path=None, remote_socket=None, admin_alias=None,
                              ssh_config=ssh_config)


def remote_revoke(record):
    """Run `agent-link revoke` on the server over SSH. Returns None on success, else why it failed."""
    argv = transport_for(record).argv()
    argv[-1] = shlex.join([record['remote_path'], 'revoke'])
    try:
        result = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        return 'SSH timed out'
    if result.returncode:
        return explain_ssh_failure(result.stderr)
    try:
        json.loads(result.stdout)['revoked_tokens']
    except (ValueError, KeyError, TypeError):
        return 'unexpected output (a forced command in authorized_keys?)'
    return None


def unpair_host(store, record):
    """Forget the server on the hub first (so the link stays down), then delete the hub token on the server."""
    store.remove_host(record['name'])
    try:
        asyncio.run(ask(default_socket(), 'reload'))
    except SystemExit:
        pass
    failure = remote_revoke(record)
    if failure:
        say(f'removed from the hub; revoke on {record["alias"]} failed: {failure}\n'
            f'  run `agent-link revoke` on {record["alias"]} yourself.')
        return 'removed (server revoke failed)'
    say('removed from the hub and revoked on the server')
    return 'removed'


def confirm(question):
    try:
        return input(f'{question} [y/N] ').strip().lower() in ('y', 'yes')
    except EOFError:
        return False


def offline_sessions(info, only_host=None):
    """Closed sessions that can be unregistered now, and the hosts skipped because they are not connected.

    `info` is the `status` reply. On the hub every host is known with its connection; on a server the other hosts
    come from the hub's directory, which marks the sessions of disconnected hosts `reachable: false`, and nothing
    beyond this server is touched while the hub itself is out of reach.
    """
    if info.get('role') == 'hub':
        connected = {h['name'] for h in info.get('hosts') or [] if h.get('connected')} | {info.get('host')}
        agents = info.get('agents') or []
    else:
        connected = {info.get('host')}
        agents = list(info.get('agents') or [])
        if info.get('hub_connected'):
            agents += info.get('others') or []
            connected |= {a.get('host') for a in agents if a.get('reachable') is not False}
        else:
            agents += [a for a in info.get('others') or [] if a.get('host') != info.get('host')]
    closed, skipped = [], set()
    for agent in agents:
        if agent.get('status') == 'online' or (only_host and agent.get('host') != only_host):
            continue
        if agent.get('host') in connected and agent.get('reachable') is not False:
            closed.append(agent['id'])
        else:
            skipped.add(agent.get('host'))
    return sorted(closed), sorted(h for h in skipped if h)


def unregister_offline(args):
    info = asyncio.run(ask(default_socket(), 'status'))
    closed, skipped = offline_sessions(info, args.host)
    for host in skipped:
        reason = 'not connected' if info.get('role') == 'hub' or info.get('hub_connected') else 'the hub is not reachable'
        print(f'{host}: {reason}, skipped')
    if not closed:
        print('no closed sessions to unregister' + (f' on {args.host}' if args.host else ''))
        return 0
    print(f'{len(closed)} closed session(s):')
    for identifier in closed:
        print(f'  {identifier}')
    if args.dry_run:
        return 0
    if not args.yes and not confirm(f'Unregister these {len(closed)} session(s)?'):
        print('nothing unregistered')
        return 1
    failed = 0
    for identifier in closed:
        try:
            reply = asyncio.run(ask(default_socket(), 'remove', target=identifier))
            print(f'unregistered {reply["removed"]} ({reply.get("was", "")})')
        except ProtocolError as error:
            failed += 1
            print(f'{identifier}: {error.code}: {error.detail}')
    return 1 if failed else 0


def discover_hosts(args, store):
    from .discover import pick, ssh_hosts
    hosts = ssh_hosts(args.ssh_config)
    records = {record['alias']: record for record in store.hosts()}
    registered, removing = set(records), []
    if args.hosts:
        known = {h['alias'] for h in hosts}
        chosen = [a.strip() for a in args.hosts.split(',') if a.strip()]
        unknown = [a for a in chosen if a not in known]
        if unknown:
            raise SystemExit(f'not in SSH config: {", ".join(unknown)}')
        chosen = [a for a in chosen if a not in registered]
    else:
        if not hosts:
            raise SystemExit('No Host entries found in ' + (args.ssh_config or '~/.ssh/config'))
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            raise SystemExit('discover needs a terminal; use --hosts alias1,alias2 instead')
        picked = pick(hosts, registered)
        if picked is None:
            say('Cancelled. Nothing was changed.')
            return 0
        chosen, removing = picked
    if not chosen and not removing:
        say('Nothing selected. Nothing was changed.')
        return 0
    if removing and not confirm(f'Disconnect {", ".join(removing)}? Sessions there can no longer be reached.'):
        say('Cancelled. Nothing was changed.')
        return 0
    results = {}
    for alias in removing:
        say(f'\n=== {alias} (remove) ===')
        results[alias] = unpair_host(store, records[alias])
    for alias in chosen:
        say(f'\n=== {alias} ===')
        try:
            asyncio.run(add_host(add_host_args(alias, args.ssh_config), store))
            results[alias] = 'connected'
        except SystemExit as error:
            say(f'failed: {error}')
            results[alias] = f'failed: {str(error).splitlines()[0]}'
    say('\nSummary:')
    for alias, outcome in results.items():
        say(f'  {alias}: {outcome}')
    return 0 if all(v in ('connected', 'removed') for v in results.values()) else 1


def run_hub(args):
    if args.command in ('up', 'serve', 'add-host', 'discover'):
        require_role('hub', getattr(args, 'force', False))
    root = private_directory(state_root() / 'hub')
    if args.command == 'up':
        restarted = service.alive()  # require_role made sure that what runs here is a hub
        if restarted:
            stop_running()
        emit({'hub': service.start('hub', force=args.force), 'restarted': restarted})
        return 0
    if args.command == 'serve':
        config = Config.load()
        hub = Hub(config, root, stderr_log(root / 'hub.log'), default_box_root('hub'))
        socket_path = args.socket or default_socket()
        try:
            asyncio.run(run_forever(lambda: hub.start(socket_path), hub.close))
        except KeyboardInterrupt:
            pass
        return 0
    store = HubStore(root / 'hub.sqlite3')
    if args.command == 'add-host':
        asyncio.run(add_host(args, store))
    elif args.command == 'discover':
        return discover_hosts(args, store)
    elif args.command == 'remove-host':
        if not store.remove_host(args.host):
            raise SystemExit(f'unknown host {args.host}')
        try:
            asyncio.run(ask(default_socket(), 'reload'))
        except SystemExit:
            pass
        emit({'removed': args.host, 'note': f'Also run `agent-link revoke` on {args.host}; SSH keys are managed separately.'})
    elif args.command == 'hosts':
        reply = asyncio.run(ask(default_socket(), 'hosts'))
        print(reply['pid']) if args.pid else emit(reply['hosts'])
    elif args.command == 'agents':
        emit(asyncio.run(ask(default_socket(), 'list', filter=args.filter))['agents'])
    elif args.command == 'log':
        emit(asyncio.run(ask(default_socket(), 'recent', limit=args.limit))['messages'])
    return 0


# ---- server (spoke daemon) ------------------------------------------------------------------------------
def configured_host_name():
    path = state_root() / 'config.toml'
    if not path.exists():
        return None
    import tomllib
    with path.open('rb') as handle:
        return tomllib.load(handle).get('host_name') or None


def daemon_host_name(store, flag=None):
    """Host name for this server's daemon: config.toml `host_name`, else the name it was paired under, else
    --host-name (the hub's suggestion at first pairing), else None (the short hostname)."""
    return configured_host_name() or store.paired_host() or flag or None


def stop_running(wait=15):
    """Stop what runs on this machine's socket (hub or daemon, systemd service or background process)."""
    try:
        pid = asyncio.run(ask(default_socket(), 'status'))['pid']
    except ProtocolError:  # hubs before 0.5.6 do not answer status, but report their pid with hosts
        pid = asyncio.run(ask(default_socket(), 'hosts'))['pid']
    os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + wait
    while service.alive():
        if time.monotonic() > deadline:
            raise SystemExit(f'agent-link (pid {pid}) did not stop')
        time.sleep(0.1)


def running_role():
    """'hub' or 'spoke' for what answers on this machine's socket, else None."""
    if not service.alive():
        return None
    try:
        info = asyncio.run(ask(default_socket(), 'status'))
    except ProtocolError:
        return 'hub'  # hubs before 0.5.6 do not answer status
    return info.get('role') or ('spoke' if 'hub_connected' in info else 'hub')


def _count(path, query):
    if not path.exists():
        return 0
    import sqlite3
    db = sqlite3.connect(f'file:{path}?mode=ro', uri=True)
    try:
        return db.execute(query).fetchone()[0]
    except sqlite3.Error:
        return 0
    finally:
        db.close()


def state_role():
    """What this machine's saved state says it is: 'hub' (it has paired servers), 'spoke' (a hub token), else None."""
    if _count(state_root() / 'hub' / 'hub.sqlite3', 'SELECT COUNT(*) FROM hosts'):
        return 'hub'
    if _count(state_root() / 'spoke' / 'spoke.sqlite3', 'SELECT COUNT(*) FROM tokens'):
        return 'spoke'
    return None


def machine_role():
    """What this machine is set up as: running, else from its state (paired servers, or a hub token)."""
    return running_role() or state_role()


WRONG_ROLE = {
    'hub': ('This machine is the agent-link hub (the local PC). `agent-link up` and `daemon` are for servers; '
            'use `agent-link hub up` here.'),
    'spoke': ('This machine is an agent-link server (its daemon is paired with a hub). The hub runs on the local PC; '
              'use `agent-link up` here.'),
}
ROLE_NAME = {'hub': 'hub', 'spoke': 'server daemon'}


def require_role(wanted, force=False):
    """Keep `agent-link up` off the hub's PC and `agent-link hub ...` off a server: one socket, one role.

    --force overrides what the saved state says, never what runs: `up` would stop the hub that holds the socket
    (and `hub up` the server daemon), and leave this machine with neither.
    """
    other = 'hub' if wanted == 'spoke' else 'spoke'
    running = running_role()
    if running == other:
        raise SystemExit(f'{WRONG_ROLE[other]} The {ROLE_NAME[other]} is running, and --force does not stop it: '
                         f'stop it yourself first (`systemctl --user disable --now agent-link-{other}`, or end the '
                         'pid that `agent-link status --json` shows) if this machine is to change its role.')
    if not running and not force and state_role() == other:
        raise SystemExit(f'{WRONG_ROLE[other]} Pass --force only if this machine is to change its role.')


def claude_hook_watch(socket_path=None, wait_registration=60, interval=2.0):
    """The Claude Code hook (asyncRewake) behind the mailbox watch.

    Claude Code runs it in the background at SessionStart and after every turn (Stop). For a session that is
    registered with mailbox delivery and has its watch on, it waits for mail the session was not woken for yet
    and exits 2 with one line on stderr, which wakes the session. Every other case ends at once with 0.
    """
    try:
        hook = json.loads(sys.stdin.read() or '{}')
    except ValueError:
        return 0
    session_id = hook.get('session_id') if isinstance(hook, dict) else None
    socket_path = socket_path or default_socket()
    if not session_id or not service.alive(socket_path):
        return 0
    # A session opened with `agent-link claude resume` registers itself a few seconds after it starts.
    deadline = time.monotonic() + (wait_registration if hook.get('hook_event_name') == 'SessionStart' else 0)
    while True:
        try:
            agent = asyncio.run(ask(socket_path, 'lookup', session_id=session_id)).get('agent')
        except (SystemExit, ProtocolError):
            return 0
        if agent or time.monotonic() >= deadline:
            break
        time.sleep(interval)
    from .claude_hooks import RENEW_BEFORE, TIMEOUT
    renew_at = time.time() + TIMEOUT - RENEW_BEFORE  # before Claude Code ends this hook at its timeout
    box = None
    while True:
        if not agent or agent.get('tool') != 'claude' or agent.get('delivery') != 'box' or not agent.get('box'):
            return 0
        if Path(agent['box']) == box:
            return 0  # stopped for good: the watch was turned off or the session withdrawn
        box = Path(agent['box'])
        note_session(box)  # the daemon tells from it that this session is open, even without its MCP server
        if not watch_enabled(box):
            return 0
        recover_lost(box)  # what the last hook handed over but the session never took in is unread again
        try:
            count, other = wait_for_mail(box, interval, new_only=True, deadline=renew_at)
            break
        except Stopped:
            pass  # after a /rename the session has a new box: look it up again
        try:
            agent = asyncio.run(ask(socket_path, 'lookup', session_id=session_id)).get('agent')
        except (SystemExit, ProtocolError):
            return 0
    if other:
        return 0
    print(hook_wake_text(box, hook.get('transcript_path')) if count else RENEW_TEXT, file=sys.stderr, flush=True)
    return 2


RENEW_TEXT = ('agent-link: no new message. The mailbox watch reached its time limit and starts again after this turn. '
              'Nothing to do: call no tool and answer with at most one short line.')


HOOK_MESSAGES, HOOK_CHARS = 5, 4000  # what the wake-up text carries; the rest stays for check_box


def hook_wake_text(box, transcript=None):
    """The wake-up text: the new messages themselves, so the session needs no check_box call.

    Up to HOOK_MESSAGES messages are moved to read/ and included in full; a longer message is cut and left
    unread, and so are messages beyond the limit, for check_box.
    """
    from .inject import codex_envelope
    messages = read_unread(box, HOOK_MESSAGES, keep=lambda m: len(m.get('content', '')) > HOOK_CHARS)
    note_handed_over(box, [m for m in messages if len(m.get('content', '')) <= HOOK_CHARS], transcript)
    left = len(list(Path(box).glob('*.md')))
    blocks = []
    for message in messages:
        if len(message.get('content', '')) > HOOK_CHARS:
            message = {**message, 'content': message['content'][:HOOK_CHARS] + '\n[... cut here; the full text '
                       'is still unread: read it with check_box]'}
        blocks.append(codex_envelope({**message, 'in_reply_to': message.get('in_reply_to') or None}))
    head = (f'agent-link: {len(messages)} new message(s) for this session' +
            (f'; {left} more unread in the mailbox, read them with check_box' if left else '') +
            '. The user sees only a short notice of this, so show each to the user as one line "from <sender> '
            '(<type>): <the message word for word if it is short, else a one-line summary>", then handle it as the '
            'agent-link skill says (section 4).')
    return '\n\n'.join([head, *blocks])


def spoke_store():
    return SpokeStore(private_directory(state_root() / 'spoke') / 'spoke.sqlite3')


def run_spoke(args):
    if args.command == 'wait-box' and args.hook:
        return claude_hook_watch(args.socket, interval=args.interval)
    if args.command == 'wait-box':
        if not args.box:
            raise SystemExit('wait-box needs --box (or --hook)')
        try:
            count, other = wait_for_mail(args.box, args.interval)
        except Stopped:
            print(f'agent-link: watch on {args.box} stopped', flush=True)
            return 0
        if other:
            print(f'agent-link: {args.box} is already watched (pid {other}); nothing to do', flush=True)
        else:
            print(f'agent-link: {count} unread message(s) in {args.box}; read them with /agent-link', flush=True)
        return 0
    if args.command == 'endpoint':
        return asyncio.run(relay(args.socket or default_socket()))
    if args.command in ('up', 'daemon'):
        require_role('spoke', args.force)
    store = spoke_store()
    if args.command == 'up':
        how = None
        # `up` restarts a running daemon. With --invite (hub add-host) it only starts a stopped one: a daemon that
        # is not paired yet would come back under the hub's suggested name and drop the sessions of its old one.
        restarted = service.alive() and not args.invite
        if restarted:
            stop_running()
        if not service.alive():
            how = service.start('spoke', host_name=daemon_host_name(store, args.host_name), force=args.force)
        info = asyncio.run(ask(default_socket(), 'status'))
        result = {'host': info['host'], 'path': service.executable('agent-link'), 'started': how}
        if args.invite:
            result['code'], result['expires'] = store.invite()
        if args.json:
            print(json.dumps(result), flush=True)
        else:
            state = f'{"restarted" if restarted else "started"} ({how})' if how else 'running'
            print(f'agent-link daemon for host "{info["host"]}" is {state}.')
        return 0
    if args.command == 'daemon':
        config = Config.load(host_name=daemon_host_name(store, args.host_name))
        spoke = Spoke(config, store, stderr_log(state_root() / 'spoke' / 'spoke.log'), Box(default_box_root('spoke')))
        spoke.extra_ops = {'drop_link': lambda frame: drop_link(spoke), 'status': lambda frame: status(spoke)}
        try:
            asyncio.run(run_forever(lambda: spoke.start(args.socket or default_socket()), spoke.close))
        except KeyboardInterrupt:
            pass
        return 0
    if args.command == 'revoke':
        removed = store.revoke()
        try:
            asyncio.run(ask(default_socket(), 'drop_link'))
        except SystemExit:
            pass
        emit({'revoked_tokens': removed, 'note': 'Also run `agent-link hub remove-host` on the hub.'})
    return 0


async def drop_link(spoke):
    if spoke.link:
        spoke.link.close()
    return {'op': 'ok'}


async def status(spoke):
    hub = spoke.link.info if spoke.link else None
    return {'op': 'status', 'role': 'spoke', 'host': spoke.host, 'pid': os.getpid(), 'hub_connected': spoke.link is not None,
            'hub': readable(hub) if hub else None, 'enrolled_hubs': [readable(h) for h in spoke.store.enrolled_hubs()],
            'outbox': spoke.store.outbox_stats(), 'agents': spoke.public_agents(),
            'others': spoke.directory}


def readable(info):
    """Timestamps as local time for people reading `agent-link status`."""
    return {k: time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(v)) if k in ('enrolled_at', 'connected_since') else v
            for k, v in info.items()}


def build_parser():
    parser = argparse.ArgumentParser(prog='agent-link', description='agent-link: the hub on the local PC (agent-link hub ...) '
                                     'and the daemon on each server')
    opening = parser.add_mutually_exclusive_group()
    opening.add_argument('--register', metavar='NAME', help='Same as `agent-link claude register NAME`')
    opening.add_argument('--resume', nargs='?', const='', metavar='SESSION', help='Same as `agent-link claude --resume`')
    opening.add_argument('--continue', dest='continue_', action='store_true', help='Same as `agent-link claude --continue`')
    commands = parser.add_subparsers(dest='command')
    for tool, latest in (('claude', 'continue'), ('codex', 'last')):
        session = commands.add_parser(tool, help=f'Open {tool} registered with agent-link: register NAME | '
                                                 f'resume [SESSION] | {latest}. Arguments after -- go to {tool}.')
        session.add_argument('words', nargs='*', metavar=f'register NAME | resume [SESSION] | {latest}',
                             help='register NAME starts a new session with that name; SESSION is the name the session '
                                  'is registered under, its /rename name or the session ID; resume without one opens '
                                  'the picker. --register NAME and --resume [SESSION] do the same')
        session.add_argument('--register', metavar='NAME')
        session.add_argument('--resume', nargs='?', const='', metavar='SESSION')
        session.add_argument('--continue', '--last', dest='continue_', action='store_true',
                             help="This folder's most recent conversation")
    status = commands.add_parser('status', help='Connection status: the hub and its servers on the PC, the daemon on a server')
    status.add_argument('--socket', type=Path)
    status.add_argument('--json', action='store_true', help='Everything the hub or daemon reports, as JSON')

    # Server side: the spoke daemon.
    up = commands.add_parser('up', help='Server: start the daemon in the background; a running one is restarted')
    up.add_argument('--host-name', help='Host name in agent IDs at first pairing (config host_name and the '
                    'paired name win)')
    up.add_argument('--restart', action='store_true', help=argparse.SUPPRESS)  # `up` restarts since 0.15.0
    up.add_argument('--invite', action='store_true', help='Also issue a one-use invitation and leave a running daemon '
                    'as it is (for agent-link hub add-host)')
    up.add_argument('--json', action='store_true')
    up.add_argument('--force', action='store_true', help='Start even though this machine has the state of a hub '
                    '(a running hub is never stopped)')
    daemon = commands.add_parser('daemon', help='Server: run the daemon in the foreground (what `up` starts)')
    daemon.add_argument('--socket', type=Path)
    daemon.add_argument('--host-name', help='Host name in agent IDs when config.toml has none and the server is '
                        'not paired yet (default: short hostname)')
    daemon.add_argument('--force', action='store_true', help='Run even though this machine has the state of a hub')
    commands.add_parser('endpoint', help='Server: SSH forced command the hub runs').add_argument('--socket', type=Path)
    commands.add_parser('revoke', help='Server: delete the hub peer token and drop the hub connection')
    unregister = commands.add_parser('unregister', help='Unregister a session, on whatever host it lives')
    unregister.add_argument('session', nargs='?', help='Its name, tool:name or full host:tool:name ID (e.g. local:claude:main); refused with the candidates when several match')
    unregister.add_argument('--offline', action='store_true', help='Every closed session on a connected host, after a [y/N] '
                            'confirmation (sessions on servers that are not connected are skipped)')
    unregister.add_argument('--host', help='With --offline: only this host (e.g. local or gpu-server-1)')
    unregister.add_argument('--yes', '-y', action='store_true', help='With --offline: do not ask for confirmation')
    unregister.add_argument('--dry-run', action='store_true', help='With --offline: only list the sessions')
    update = commands.add_parser('update', help='git pull + setup.sh + restart here; on the hub PC also every server')
    update.add_argument('--hosts', help='On the hub PC: only these servers (comma-separated names or aliases)')
    update.add_argument('--local-only', action='store_true', help='Only this machine, not the servers')
    update.add_argument('--dry-run', action='store_true', help='Print the plan only')
    wait = commands.add_parser('wait-box', help='Wait until a mailbox folder has unread mail, print one line, exit')
    wait.add_argument('--box', type=Path, help='The received/ folder shown by whoami')
    wait.add_argument('--hook', action='store_true', help='Run as the Claude Code hook (SessionStart/Stop, asyncRewake) '
                      'that wakes a mailbox session on new mail; reads the hook input on stdin')
    wait.add_argument('--interval', type=float, default=2.0, help='Seconds between checks')
    wait.add_argument('--socket', type=Path, help='With --hook: the hub/daemon socket (default: this machine\'s)')

    # Local PC: the hub.
    hub = commands.add_parser('hub', help='Local PC: the hub and the servers it connects to').add_subparsers(
        dest='hub_command', required=True)
    hub_up = hub.add_parser('up', help='Start the hub in the background (systemd user service if possible); '
                            'a running one is restarted')
    hub_up.add_argument('--restart', action='store_true', help=argparse.SUPPRESS)  # `hub up` restarts since 0.15.0
    hub_up.add_argument('--force', action='store_true', help='Start even though this machine has the state of a '
                        'server (a running server daemon is never stopped)')
    serve = hub.add_parser('serve', help='Run the hub in the foreground (what `hub up` starts)')
    serve.add_argument('--socket', type=Path)
    serve.add_argument('--force', action='store_true', help='Run even though this machine has the state of a server')
    add = hub.add_parser('add-host', help='Connect a server by its SSH alias (from ~/.ssh/config)')
    add.add_argument('alias')
    add.add_argument('--name', help='Host name in agent IDs (default: the alias)')
    add.add_argument('--remote-path', help='agent-link on the server, if not found automatically')
    add.add_argument('--remote-socket', help='Daemon socket on the server, if not the default')
    add.add_argument('--admin-alias', help='SSH alias with shell access used only to issue the invitation')
    add.add_argument('--ssh-config')
    discover = hub.add_parser('discover', help='Pick servers from ~/.ssh/config to add or remove (Space, then Enter)')
    discover.add_argument('--ssh-config', help='SSH config to read (default ~/.ssh/config)')
    discover.add_argument('--hosts', help='Comma-separated aliases instead of the interactive picker')
    hub.add_parser('remove-host').add_argument('host')
    hub.add_parser('hosts').add_argument('--pid', action='store_true', help='Print only the hub process ID')
    agents = hub.add_parser('agents')
    agents.add_argument('filter', nargs='?', default='')
    log = hub.add_parser('log', help='Recent routed message metadata')
    log.add_argument('--limit', type=int, default=20)
    return parser


def format_status(info):
    """A few lines for people: what runs here, what it is connected to, and the sessions."""
    lines = []
    if info.get('role') == 'hub':
        hosts = info.get('hosts') or []
        lines.append(f'hub      running (pid {info["pid"]})')
        lines.append(f'servers  {sum(1 for h in hosts if h.get("connected"))}/{len(hosts)} connected')
        width = max((len(h['name']) for h in hosts), default=0)
        for host in hosts:
            if host.get('connected'):
                lines.append(f'  {host["name"]:<{width}}  connected')
            elif host.get('last_error_detail') or host.get('last_error'):
                why = host.get('last_error_detail') or host.get('last_error')
                lines.append(f'  {host["name"]:<{width}}  disconnected ({why})')
            else:
                lines.append(f'  {host["name"]:<{width}}  connecting')
    else:
        lines.append(f'daemon   {info["host"]} (pid {info["pid"]})')
        hub = info.get('hub')
        if info.get('hub_connected') and hub:
            who = ' '.join(filter(None, [hub.get('name'), f'({hub["user"]})' if hub.get('user') else None]))
            where = f' from {hub["from"]}' if hub.get('from') else ''
            since = f' since {hub["connected_since"]}' if hub.get('connected_since') else ''
            lines.append(f'hub      connected{": " + who if who else ""}{where}{since}')
        else:
            lines.append('hub      not connected' + (' (replies wait in the outbox)' if (info.get('outbox') or {}).get('items') else ''))
        waiting = (info.get('outbox') or {}).get('items', 0)
        if waiting:
            lines.append(f'outbox   {waiting} message(s) waiting for the hub')
    groups = [('sessions', info.get('agents') or [])]
    if info.get('role') != 'hub':
        groups.append(('others', info.get('others') or []))  # other hosts, as the hub reported them
    width = max((len(a['id']) for _, agents in groups for a in agents), default=0)
    for label, agents in groups:
        online = sum(1 for a in agents if a.get('status') == 'online')
        where = ' on other hosts' if label == 'others' else ''
        lines.append(f'{label:<8} {len(agents)}{where} ({online} online)')
        for agent in sorted(agents, key=lambda a: (a.get('status') != 'online', a['id'])):
            lines.append(f'  {agent["id"]:<{width}}  {agent.get("status", "?"):<7}  {agent.get("delivery", "")}')
    return '\n'.join(lines)


def online_ids(socket_path):
    """IDs of the sessions online right now (empty if nothing answers)."""
    try:
        info = asyncio.run(ask(socket_path, 'status'))
    except (SystemExit, ProtocolError):
        return set()
    return {a['id'] for a in info.get('agents') or [] if a.get('status') == 'online'}


def settle(socket_path, expect=(), timeout=40):
    """After a restart, wait until the servers have connected (or failed) and the sessions in `expect`
    (online before the restart) are back. Each SSH link and each open session reconnects on its own,
    which takes a few seconds; a status printed right away shows them all disconnected/offline."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            info = asyncio.run(ask(socket_path, 'status'))
        except (SystemExit, ProtocolError):
            info = {}
        if info.get('role') == 'hub':
            pending = any(not h.get('connected') and not h.get('last_error') for h in info.get('hosts') or [])
        else:
            pending = not info.get('hub_connected')
        online = {a['id'] for a in info.get('agents') or [] if a.get('status') == 'online'}
        if info and not pending and set(expect) <= online:
            return
        time.sleep(0.5)


def show_status(socket_path, as_json=False):
    if not service.alive(socket_path):
        raise SystemExit('agent-link is not running on this machine. '
                         'Local PC: `agent-link hub up` (or `agent-link hub add-host <alias>`); server: `agent-link up`.')
    try:
        info = asyncio.run(ask(socket_path, 'status'))
    except ProtocolError as error:
        raise SystemExit(f'The running hub/daemon does not answer status ({error.code}); it is an older version. '
                         'Restart it: `agent-link hub up` (PC) or `agent-link up` (server).') from None
    info.pop('rid', None)
    info.pop('op', None)
    if as_json:
        emit(info)
    else:
        print(format_status(info), flush=True)
    return 0


# ---- update ---------------------------------------------------------------------------------
def tail(text, lines=6):
    return '\n'.join((text or '').strip().splitlines()[-lines:])


def installed_version(output):
    for line in (output or '').splitlines():
        if 'installed agent-link ' in line:
            return line.rsplit(' ', 1)[-1]
    return None


def update_local(dry_run=False):
    """git pull + setup.sh in this clone. Returns the installed version."""
    repo = REPO_ROOT
    steps = [['git', '-C', str(repo), 'pull', '--ff-only'], [str(repo / 'setup.sh')]]
    if dry_run:
        for step in steps:
            say('  would run: ' + shlex.join(step))
        return None
    version = None
    for step in steps:
        result = subprocess.run(step, capture_output=True, text=True, timeout=900, cwd=repo)
        if result.returncode:
            raise SystemExit(f'{shlex.join(step)} failed:\n{tail(result.stderr or result.stdout)}')
        version = installed_version(result.stdout) or version
    return version


def remote_update_command(remote_path):
    """Shell for a server: its clone is two levels above the agent-link it was paired with (.venv/bin/)."""
    repo = str(PurePosixPath(remote_path).parents[2])
    return (f'cd {shlex.quote(repo)} && git pull --ff-only && ./setup.sh && .venv/bin/agent-link up >/dev/null '
            f'&& .venv/bin/python -c "import agent_link; print(\'version\', agent_link.__version__)"')


def update_server(record, dry_run=False):
    command = remote_update_command(record['remote_path'])
    if dry_run:
        say(f'  would run on {record["alias"]}: {command}')
        return None
    argv = SSHTransport(record['alias'], '/', ssh_config=record.get('ssh_config')).argv()
    argv[-1] = command
    try:
        result = subprocess.run(argv, capture_output=True, text=True, timeout=900)
    except subprocess.TimeoutExpired:
        return 'failed: timed out'
    if result.returncode:
        return 'failed: ' + (explain_ssh_failure(result.stderr) if result.returncode == 255 else
                             tail(result.stderr or result.stdout, 3).replace('\n', ' | '))
    versions = [line.split()[1] for line in result.stdout.splitlines() if line.startswith('version ')]
    notes = [line.strip() for line in result.stdout.splitlines() if line.strip().startswith('note:')]
    return '\n  '.join([f'updated to {versions[-1]}' if versions else 'updated', *notes])


def run_update(args):
    """Bring this machine (and, from the hub's PC, every paired server) to the latest commit."""
    role = machine_role()
    say(f'agent-link update ({role or "not set up yet"}){" -- dry run" if args.dry_run else ""}')
    if role == 'hub' and not args.local_only:
        store = HubStore(private_directory(state_root() / 'hub') / 'hub.sqlite3')
        records = store.hosts()
        if args.hosts:
            wanted = {h.strip() for h in args.hosts.split(',') if h.strip()}
            unknown = wanted - {r['name'] for r in records} - {r['alias'] for r in records}
            if unknown:
                raise SystemExit(f'not paired: {", ".join(sorted(unknown))} (agent-link hub hosts)')
            records = [r for r in records if r['name'] in wanted or r['alias'] in wanted]
        # Servers first: they then serve `agent-link endpoint` before the new hub looks for it.
        results = {}
        for record in records:
            say(f'[server] {record["name"]} ...')
            results[record['name']] = update_server(record, args.dry_run)
            if results[record['name']]:
                say(f'  {results[record["name"]]}')
    say('[this machine] git pull + setup.sh ...')
    version = update_local(args.dry_run)
    if version:
        say(f'  installed {version}')
    before = set()
    if role in ('hub', 'spoke'):
        say(f'[this machine] restart the {"hub" if role == "hub" else "daemon"} ...')
        if not args.dry_run:
            if service.alive():
                before = online_ids(default_socket())
                stop_running()
            store = spoke_store() if role == 'spoke' else None
            how = service.start(role, host_name=daemon_host_name(store) if store else None)
            say(f'  started ({how})')
    if not args.dry_run and role and service.alive():
        say('waiting for servers and sessions to reconnect ...')
        settle(default_socket(), before)
        say('')
        show_status(default_socket())
    failed = role == 'hub' and not args.local_only and any(str(v).startswith('failed') for v in results.values())
    return 1 if failed else 0


CHANNEL = ['--dangerously-load-development-channels', 'server:agent-link']


def say_err(text):
    print(f'agent-link: {text}', file=sys.stderr, flush=True)


def registered_here(tool):
    """Sessions of `tool` registered on this machine, as its hub or daemon lists them ([] when none runs)."""
    if not service.alive():
        return []
    try:
        info = asyncio.run(ask(default_socket(), 'status'))
    except (SystemExit, ProtocolError):
        return []
    return [a for a in info.get('agents') or [] if a.get('tool') == tool and a.get('host') == info.get('host')]


def find_session(tool, target, find, title_of):
    """Sessions that `resume TARGET` may open, newest first.

    The name a session is registered under comes first: Claude Code or Codex may show that session under
    another title by now (a background job keeps its own name when another conversation is resumed in it, and
    writes that name into the conversation), and then no session is titled TARGET any more. After that the
    sessions titled TARGET (or with that ID), without those registered under another name: they belong to it.
    """
    what = 'Claude' if tool == 'claude' else 'Codex'
    registered = [a for a in registered_here(tool) if a.get('session_id')]
    owner = next((a for a in registered if target in (a.get('name'), a.get('id'))), None)
    if owner:
        found = [s for s in find(owner['session_id']) if owner['session_id'] in (s['id'], s.get('continued_from'))]
        if found:
            title = title_of(found[0]['id'])
            if title and title != owner['name']:
                say_err(f'{owner["id"]} is session {found[0]["id"]}, which {what} now shows as "{title}" '
                        f'(/rename {owner["name"]} in the session gives it its name back)')
            return found[:1]
    found = find(target)
    other = {a['session_id']: a for a in registered if a is not owner}
    kept = [s for s in found if s['id'] not in other or target in (s['id'], s.get('continued_from'))]
    for session in found:
        if session not in kept:
            say_err(f'{what} shows session {session["id"]} as "{target}" too, but it is registered as '
                    f'{other[session["id"]]["id"]}: open it with `agent-link {tool} resume {other[session["id"]]["name"]}`')
    if found and not kept:
        raise SystemExit(f'No other {what} session is named "{target}".')
    return kept


def pick_session(found, what, target):
    if not found:
        raise SystemExit(f'No {what} session named "{target}" (the name it is registered under, the name given '
                         f'with /rename, or a session ID). Run `agent-link {what.lower()} resume` to pick one.')
    for other in found[1:]:
        say_err(f'also named "{target}": {other["id"]} in {other["cwd"] or "?"}; opening the most recent one')
    session = found[0]
    if session['cwd'] and os.path.isdir(session['cwd']):
        os.chdir(session['cwd'])  # resume finds (and runs) a session in the folder it belongs to
    return session


def launch(argv, shown=None, name='1'):
    # The session's agent-link MCP server registers it on start: under `name`, or '1' for its /rename name.
    os.environ['AGENT_LINK_REGISTER'] = name
    say_err(f'{shlex.join(shown or argv)}  (in {os.getcwd()})')
    os.execvp(argv[0], argv)


def open_claude(action=None, target=None, extra=()):
    """Run claude registered with agent-link and able to receive messages.

    Where the login may use Channels, add the agent-link channel flag (push). Where the organization keeps
    Channels off, the flag would only be ignored, so open without it: messages go to the mailbox and the
    agent-link hook (claude_hooks, installed by setup.sh) wakes the session when one arrives. `action` is 'resume' (by name or ID, or the picker without one), 'continue' (this folder's
    latest conversation) or None (a new session).
    """
    from .inject import claude_channel_policy
    from .sessions import claude_background_sessions, claude_session_name, find_claude_sessions
    if not shutil.which('claude'):
        raise SystemExit('claude (Claude Code) is not on PATH')
    picker = action == 'resume' and not target
    name = '1'
    if action == 'register':
        check_new_name('claude', target, find_claude_sessions(target))
        # A session ID chosen up front, so the hook and the registration know the session from its first second.
        name, mode = target, ['--session-id', str(uuid.uuid4()), '--name', target]
    elif action == 'continue':
        mode = ['--continue']
    elif action == 'resume' and target:
        renamed = {}
        found = find_session('claude', target, lambda name: find_claude_sessions(name, renamed=renamed), claude_session_name)
        if not found and renamed:
            raise SystemExit('; '.join(f'the Claude session once named "{target}" ({sid}) is now named "{now}": '
                                       f'run `agent-link claude resume {now}`' for sid, now in renamed.items()))
        session = pick_session(found, 'Claude', target)
        if session.get('continued_from'):
            say_err(f'{session["continued_from"]} was continued in {session["id"]} (Claude Code gives a session a new ID '
                    f'when it goes to the background); opening {session["id"]}')
        job = claude_background_sessions().get(session['id'])
        if job:
            # `--resume` would fork it into another copy under a new ID; attach opens the background session itself.
            # Its agent-link MCP server is already running there and keeps (or takes over) the registration.
            say_err(f'"{target}" ({session["id"]}) is background job {job}; attaching to it')
            return launch(['claude', 'attach', job])
        mode = ['--resume', session['id']]
    else:
        mode = ['--resume'] if picker else []
    blocked = claude_channel_policy()
    if not blocked:
        say_err('messages arrive live in this session (push).')
        return launch(['claude', *CHANNEL, *mode, *extra], name=name)
    from . import claude_hooks
    say_err(f'{blocked}.')
    if claude_hooks.installed():
        say_err('messages go to the mailbox; the agent-link hook wakes this session when one arrives.')
    else:
        say_err(f'messages go to the mailbox, but the hook that wakes the session is missing from '
                f'{claude_hooks.settings_path()}; run ./setup.sh in the agent-link clone. Until then check with /agent-link.')
    return launch(['claude', *mode, *extra], name=name)


def codex_daemon_ready():
    """Whether Codex's app-server daemon runs (started if need be), so `codex` opens as a terminal on it."""
    try:
        return subprocess.run(['codex', 'app-server', 'daemon', 'start'], stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=60).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def register_in_background(thread, name=''):
    """A detached child registers the session once Codex has it open; this process goes on to become codex."""
    executable = shutil.which('codex') or 'codex'  # the codex this command is about to become, whatever PATH is later
    if os.fork():
        return
    try:
        os.setsid()
        null = os.open(os.devnull, os.O_RDWR)
        for descriptor in (0, 1, 2):
            os.dup2(null, descriptor)
        from .codex_app import register_when_open
        register_when_open(thread, name, executable)
    finally:
        os._exit(0)


def open_codex(action=None, target=None, extra=()):
    """Run codex registered with agent-link, as a terminal on Codex's app-server daemon.

    On the daemon another client can reach the session's thread, which is what lets a request stop the turn that
    is running (codex_app.start_turn). The daemon starts a thread's MCP servers only when first used and gives
    them no hint from this command line, so a child of this command has the session registered once it is open.

    Without the daemon (an older Codex) the session runs its own engine as before: the hints go in as config
    overrides, because Codex passes only some environment to MCP servers, and messages wait in the queue.
    """
    from .sessions import codex_session_name, find_codex_sessions, latest_codex_session
    if not shutil.which('codex'):
        raise SystemExit('codex is not on PATH')
    session, name = None, '1'
    if action == 'register':
        from .codex_app import CodexAppError, create_named_thread
        check_new_name('codex', target, find_codex_sessions(target))
        try:
            session, name = {'id': create_named_thread(target, os.getcwd())}, target
        except CodexAppError as error:
            raise SystemExit(str(error)) from None
        say_err(f'created Codex session "{target}" ({session["id"]})')
    elif action == 'resume' and target:
        session = pick_session(find_session('codex', target, find_codex_sessions, codex_session_name), 'Codex', target)
    elif action == 'continue':
        session = latest_codex_session(os.getcwd())
        if not session:
            raise SystemExit(f'No Codex session ran in {os.getcwd()} yet. Use `agent-link codex resume <name>`.')
    daemon = codex_daemon_ready()
    env = [('AGENT_LINK_REGISTER', name)] + ([('AGENT_LINK_THREAD', session['id'])] if session else [])
    # A config override makes Codex run its own engine instead of using the daemon, so there are none with it.
    overrides = [] if daemon else \
        [part for key, value in env for part in ('-c', f'mcp_servers.agent-link.env.{key}={json.dumps(value)}')]
    if session:
        from .codex_app import CodexAppError, check_thread_available, thread_loaded
        try:
            check_thread_available(session['id'])
        except CodexAppError as error:
            # The daemon itself holding the thread is no obstacle: this terminal joins it there.
            if not (daemon and thread_loaded(session['id'])):
                raise SystemExit(str(error)) from None
        mode = ['resume', session['id']]
        if daemon:
            register_in_background(session['id'], target if action == 'register' else '')
            say_err('messages go straight into this session; a request stops the turn that is running.')
        else:
            say_err('messages are queued into this session (codex queue) and wait for the running turn to end: '
                    'the Codex app-server daemon is not available.')
    else:
        mode = ['resume'] if action == 'resume' else []
        say_err('the thread is not known yet, so messages go to the mailbox until you run $agent-link once in the '
                'session (after /rename).')
    return launch(['codex', *overrides, *mode, *extra], name=name)


SESSION_ACTIONS = {'resume': 'resume', 'continue': 'continue', 'last': 'continue', 'register': 'register'}


def session_action(parser, args):
    """`register NAME`, `resume [SESSION]`, `continue`/`last`, or the same words as options: (action, target)."""
    words = list(getattr(args, 'words', None) or [])
    register = getattr(args, 'register', None)
    if (register is not None) + (args.resume is not None) + bool(args.continue_) + bool(words) > 1:
        parser.error('use one of: register NAME | resume [SESSION] | continue (codex: last)')
    action = 'register' if register is not None else 'resume' if args.resume is not None else 'continue' if args.continue_ else None
    target = register or args.resume or None
    if action == 'register' and not target:
        parser.error('use: --register NAME (the name of the new session)')
    if words:
        if words[0] not in SESSION_ACTIONS or len(words) > 2 or (len(words) == 2 and words[0] not in ('resume', 'register')):
            parser.error('use: register NAME | resume [SESSION] | continue (codex: last)')
        action, target = SESSION_ACTIONS[words[0]], words[1] if len(words) == 2 else target
        if action == 'register' and not target:
            parser.error('use: register NAME (the name of the new session)')
    return action, target


def check_new_name(tool, name, sessions):
    """`register NAME` starts a new session: refuse a name that a session already has."""
    try:
        check_name(name)
    except ProtocolError:
        raise SystemExit(f'"{name}" cannot be a session name (letters, digits, _ . - only)') from None
    if sessions:
        raise SystemExit(f'a {tool} session named "{name}" already exists; open it with '
                         f'`agent-link {tool} resume {name}`')
    taken = [a['id'] for a in registered_here(tool) if a.get('name') == name]  # another host may use the same name
    if taken:
        raise SystemExit(f'"{name}" is already registered by {taken[0]}; open it with '
                         f'`agent-link {tool} resume {name}`, or pick another name')


def agent_link(argv=None):
    parser = build_parser()
    argv = list(sys.argv[1:] if argv is None else argv)
    passthrough = []
    if '--' in argv:  # everything after -- belongs to claude
        argv, passthrough = argv[:argv.index('--')], argv[argv.index('--') + 1:]
    args = parser.parse_args(argv)
    if args.command in ('claude', 'codex'):
        action, target = session_action(parser, args)
        return (open_claude if args.command == 'claude' else open_codex)(action, target, passthrough)
    if args.register is not None or args.resume is not None or args.continue_:  # shorthand for `agent-link claude ...`
        if args.command:
            parser.error('--register/--resume/--continue cannot be combined with a subcommand')
        return open_claude(*session_action(parser, args), passthrough)
    if passthrough:
        parser.error('arguments after -- are only for agent-link claude|codex')
    if not args.command:
        parser.error('choose a command (e.g. status, up, hub ...), --register NAME or --resume SESSION')
    if args.command == 'status':
        return show_status(args.socket or default_socket(), args.json)
    if args.command == 'update':
        return run_update(args)
    if args.command == 'unregister':
        if bool(args.session) == args.offline:
            parser.error('unregister takes either a SESSION or --offline')
        if not args.offline and (args.host or args.yes or args.dry_run):
            parser.error('--host, --yes and --dry-run go with --offline')
        if not service.alive():
            raise SystemExit('agent-link is not running on this machine (agent-link hub up / agent-link up)')
        if args.offline:
            return unregister_offline(args)
        try:
            reply = asyncio.run(ask(default_socket(), 'remove', target=args.session))
        except ProtocolError as error:
            raise SystemExit(f'{error.code}: {error.detail}') from None
        print(f'unregistered {reply["removed"]} ({reply.get("was", "")})')
        return 0
    if args.command == 'hub':
        args.command = args.hub_command
        return run_hub(args)
    return run_spoke(args)


def main():
    sys.exit(agent_link())
