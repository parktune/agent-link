"""Spoke daemon: per-host agent registry, same-host routing (4.2), outbox to the hub and the hub link.

The hub embeds the same Spoke for host `local`; there the uplink is an in-process call instead of
the outbox, and hub links are not accepted.
"""
import asyncio
import base64
from dataclasses import dataclass, field
import grp
import hashlib
import hmac
import itertools
import json
import os
import secrets
import time

from .box import session_alive, waiter_alive
from .protocol import (HUB_TO_HOST, NAME, PROTOCOL_VERSION, TYPES, FRAME_LIMIT, ProtocolError, agent_id, check_name,
                       check_tool, make_message, parse_target, read_frame, validate_message, write_frame)
from .state import open_db

INVITE_SECONDS = 300
INVITE_ATTEMPTS = 5
PRESENCE_INTERVAL = 30


def hub_identity(value):
    """Who the hub says it is. Self-reported, so shown for information only, never used for auth."""
    value = value if isinstance(value, dict) else {}
    clean = {}
    for key in ('name', 'user'):
        text = value.get(key)
        if isinstance(text, str) and text and len(text) <= 64 and text.isprintable():
            clean[key] = text
    return clean


def digest(secret):
    return hashlib.sha256(secret.encode()).hexdigest()


class SpokeStore:
    """Daemon state: token hashes, invitation, known agents, received IDs and the outbox cursor."""

    def __init__(self, path):
        self.db = open_db(path)
        self.db.executescript('''
            CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS tokens(hash TEXT PRIMARY KEY, created REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS received(id TEXT PRIMARY KEY, recipient TEXT NOT NULL, sender TEXT NOT NULL,
                type TEXT NOT NULL, hops INTEGER NOT NULL, status TEXT NOT NULL, at REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS agents(id TEXT PRIMARY KEY, tool TEXT NOT NULL, name TEXT NOT NULL,
                cwd TEXT NOT NULL, session_id TEXT NOT NULL, delivery TEXT NOT NULL,
                started_at REAL NOT NULL, last_seen REAL NOT NULL, last_message REAL NOT NULL DEFAULT 0);
            CREATE TABLE IF NOT EXISTS outbox(seq INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL,
                body TEXT NOT NULL, size INTEGER NOT NULL, at REAL NOT NULL);
        ''')
        # Hub identity recorded at enrollment (self-reported name/user); absent before 0.5.5.
        if 'hub' not in {row[1] for row in self.db.execute('PRAGMA table_info(tokens)')}:
            self.db.execute("ALTER TABLE tokens ADD COLUMN hub TEXT NOT NULL DEFAULT '{}'")
        # The host name this server was paired under; absent before 0.5.7 (filled from the hub's next hello).
        if 'host' not in {row[1] for row in self.db.execute('PRAGMA table_info(tokens)')}:
            self.db.execute("ALTER TABLE tokens ADD COLUMN host TEXT NOT NULL DEFAULT ''")
        # 0.4.0 stored an account label per agent; it is no longer used.
        if 'account' in {row[1] for row in self.db.execute('PRAGMA table_info(agents)')}:
            self.db.execute('ALTER TABLE agents DROP COLUMN account')
        # When the session last sent or received a message; absent before 0.10 (counted from last_seen).
        if 'last_message' not in {row[1] for row in self.db.execute('PRAGMA table_info(agents)')}:
            self.db.execute('ALTER TABLE agents ADD COLUMN last_message REAL NOT NULL DEFAULT 0')
            self.db.execute('UPDATE agents SET last_message=last_seen')

    def _setting(self, key):
        row = self.db.execute('SELECT value FROM settings WHERE key=?', (key,)).fetchone()
        return json.loads(row[0]) if row else None

    def invite(self, now=None):
        raw = base64.b32encode(secrets.token_bytes(10)).decode()
        expires = (time.time() if now is None else now) + INVITE_SECONDS
        value = json.dumps({'hash': digest(raw), 'expires': expires, 'attempts': 0})
        self.db.execute('INSERT OR REPLACE INTO settings VALUES (?,?)', ('invitation', value))
        return '-'.join(raw[i:i + 4] for i in range(0, 16, 4)), expires

    def enroll(self, code, token, hub=None, host=''):
        if not isinstance(code, str) or not isinstance(token, str) or not 40 <= len(token) <= 128:
            raise ProtocolError('unauthorized', 'invalid enrollment')
        normalized = code.upper().replace('-', '').replace(' ', '')
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            invitation = self._setting('invitation')
            if not invitation or invitation['expires'] <= time.time() or invitation['attempts'] >= INVITE_ATTEMPTS:
                raise ProtocolError('unauthorized', 'invitation closed or expired')
            if not hmac.compare_digest(invitation['hash'], digest(normalized)):
                invitation['attempts'] += 1
                self.db.execute("UPDATE settings SET value=? WHERE key='invitation'", (json.dumps(invitation),))
                rejected = True
            else:
                self.db.execute('INSERT OR REPLACE INTO tokens(hash, created, hub, host) VALUES (?,?,?,?)',
                                (digest(token), time.time(), json.dumps(hub_identity(hub)), host or ''))
                self.db.execute("DELETE FROM settings WHERE key='invitation'")
                rejected = False
        if rejected:
            raise ProtocolError('unauthorized', 'invitation code rejected')

    def check_token(self, token):
        """The enrollment record for a valid token (created, hub identity, paired host name), else None."""
        if not isinstance(token, str) or len(token) > 128:
            return None
        hashed = digest(token)
        for row in self.db.execute('SELECT hash, created, hub, host FROM tokens'):
            if hmac.compare_digest(hashed, row[0]):
                return {'enrolled_at': row[1], **json.loads(row[2] or '{}'), 'paired_as': row[3]}
        return None

    def remember_host(self, token, host):
        """Record the paired host name of a token enrolled before 0.5.7 (never overwrites one)."""
        self.db.execute("UPDATE tokens SET host=? WHERE hash=? AND host=''", (host, digest(token)))

    def paired_host(self):
        """The host name of the latest pairing, so a restarted daemon keeps the name the hub knows."""
        row = self.db.execute("SELECT host FROM tokens WHERE host != '' ORDER BY created DESC").fetchone()
        return row[0] if row else None

    def enrolled_hubs(self):
        return [{'enrolled_at': row[0], **json.loads(row[1] or '{}')}
                for row in self.db.execute('SELECT created, hub FROM tokens ORDER BY created')]

    def revoke(self):
        with self.db:
            return self.db.execute('DELETE FROM tokens').rowcount

    def received(self, message_id):
        row = self.db.execute('SELECT * FROM received WHERE id=?', (message_id,)).fetchone()
        return dict(row) if row else None

    def remember(self, message, status):
        self.db.execute('INSERT OR IGNORE INTO received VALUES (?,?,?,?,?,?,?)',
                        (message['id'], message['to'], message['from'], message['type'], message['hops'], status, time.time()))
        self.db.execute('DELETE FROM received WHERE at < ?', (time.time() - 30 * 86400,))

    def save_agent(self, agent):
        self.db.execute('INSERT OR REPLACE INTO agents(id, tool, name, cwd, session_id, delivery, started_at, '
                        'last_seen, last_message) VALUES (?,?,?,?,?,?,?,?,?)',
                        (agent.id, agent.tool, agent.name, agent.cwd, agent.session_id,
                         agent.delivery, agent.started_at, agent.last_seen, agent.last_message))

    def known_agents(self):
        return [dict(row) for row in self.db.execute('SELECT * FROM agents')]

    def agent_for_session(self, session_id):
        row = self.db.execute('SELECT * FROM agents WHERE session_id=? ORDER BY last_seen DESC', (session_id,)).fetchone()
        return dict(row) if row else None

    def forget_agent(self, identifier):
        return self.db.execute('DELETE FROM agents WHERE id=?', (identifier,)).rowcount

    def outbox_put(self, kind, body, max_items, max_bytes):
        data = json.dumps(body, ensure_ascii=False)
        with self.db:
            self.db.execute('BEGIN IMMEDIATE')
            count, size = self.db.execute('SELECT COUNT(*), COALESCE(SUM(size),0) FROM outbox').fetchone()
            if count >= max_items or size + len(data) > max_bytes:
                raise ProtocolError('outbox_full', 'hub unreachable and the outbox is full; nothing was dropped')
            return self.db.execute('INSERT INTO outbox(kind, body, size, at) VALUES (?,?,?,?)',
                                   (kind, data, len(data), time.time())).lastrowid

    def outbox_after(self, seq, limit=None):
        query = 'SELECT seq, kind, body FROM outbox WHERE seq > ? ORDER BY seq'
        rows = self.db.execute(query + (' LIMIT ?' if limit else ''), (seq, limit) if limit else (seq,))
        return [{'op': 'outbox', 'seq': row[0], row[1]: json.loads(row[2])} for row in rows]

    def outbox_ack(self, seq):
        self.db.execute('DELETE FROM outbox WHERE seq <= ?', (seq,))

    def outbox_stats(self):
        count, size = self.db.execute('SELECT COUNT(*), COALESCE(SUM(size),0) FROM outbox').fetchone()
        return {'items': count, 'bytes': size}


def ambiguous(target, ids):
    return ProtocolError('ambiguous', f'{target} matches {len(ids)} sessions: {", ".join(sorted(ids))}. '
                                      f'Use the full ID (host:tool:name) of the one you mean')


@dataclass
class Agent:
    id: str
    host: str
    tool: str
    name: str
    cwd: str = ''
    session_id: str = ''
    delivery: str = 'push'  # push into the open session, or 'box' (mailbox files only)
    started_at: float = field(default_factory=time.time)
    last_seen: float = field(default_factory=time.time)
    last_message: float = field(default_factory=time.time)  # last message sent or received
    conn: object = None  # its MCP server's connection; an open session may have none (see Spoke.is_open)

    def public(self, is_open=None):
        return {'id': self.id, 'host': self.host, 'tool': self.tool, 'name': self.name,
                'cwd': self.cwd, 'session_id': self.session_id, 'started_at': self.started_at,
                'last_seen': self.last_seen, 'last_message': self.last_message,
                'status': 'online' if (self.conn if is_open is None else is_open) else 'offline',
                'delivery': self.delivery}


class Conn:
    """One adapter (or `agent-link` CLI) connection. Requests in both directions are correlated by `rid`."""

    _ids = itertools.count(1)

    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer
        self.lock = asyncio.Lock()
        self.pending = {}
        self.agent = None

    async def send(self, frame):
        async with self.lock:
            await write_frame(self.writer, frame)

    async def request(self, frame, timeout):
        rid = f's{next(self._ids)}'
        future = asyncio.get_running_loop().create_future()
        self.pending[rid] = future
        try:
            await self.send({**frame, 'rid': rid})
            return await asyncio.wait_for(future, timeout)
        except TimeoutError:
            raise ProtocolError('timeout', 'session adapter did not confirm delivery') from None
        finally:
            self.pending.pop(rid, None)

    def resolve(self, frame):
        future = self.pending.get(frame.get('rid'))
        if future and not future.done():
            future.set_result(frame)

    def close(self):
        for future in self.pending.values():
            if not future.done():
                future.set_exception(ProtocolError('offline', 'session disconnected'))
        self.writer.close()


class Spoke:
    def __init__(self, config, store, log, box, uplink=None, accept_links=True):
        self.config, self.store, self.log, self.box = config, store, log, box
        self.host = check_name(config.host_name, 'host')
        self.uplink = uplink or (OutboxUplink(self) if accept_links else None)
        self.accept_links = accept_links
        # Registered agents survive restarts as offline entries so their mailbox keeps receiving.
        fields = ('id', 'tool', 'name', 'cwd', 'session_id', 'delivery', 'started_at', 'last_seen', 'last_message')
        self.agents = {}
        for row in store.known_agents():
            if row['id'].split(':', 1)[0] != self.host:
                # Registered while the daemon ran under another host name; the session re-registers.
                store.forget_agent(row['id'])
                continue
            self.agents[row['id']] = Agent(host=self.host, **{k: row[k] for k in fields})
        self.link = None
        self.extra_ops = {}
        # Agents on other hosts, as the hub last reported them (`directory`), so local sessions can find them.
        self.directory = []
        self.on_presence = None
        self.list_agents = lambda filter_text='': [a for a in self.public_agents() + self.directory
                                                   if matches(a, filter_text)]
        self.server = None
        self._tasks = set()
        self._tidied = 0.0

    # ---- open or closed ---------------------------------------------------------------------
    def is_open(self, agent):
        """Whether the session is open, which its MCP server's connection alone does not tell.

        A Claude session stays open when that server dies, or when another connection took its registration and
        left; its mailbox hook still hands it every message. So a live hook waiter counts, and so does the Claude
        process the hook last ran in (no waiter runs while the session works on the message it was woken for).
        """
        if agent.conn:
            return True
        if agent.tool != 'claude':
            return False
        folder = self.box.folder(agent.id)
        return bool(waiter_alive(folder) or session_alive(folder))

    def public_agents(self):
        return [agent.public(self.is_open(agent)) for agent in self.agents.values()]

    # ---- IPC server -------------------------------------------------------------------------
    async def start(self, socket_path):
        socket_path = os.fspath(socket_path)
        if os.path.exists(socket_path):
            os.unlink(socket_path)
        self.server = await asyncio.start_unix_server(self._client, socket_path, limit=FRAME_LIMIT)
        os.chmod(socket_path, self.config.socket_mode)
        if self.config.socket_group:
            os.chown(socket_path, -1, grp.getgrnam(self.config.socket_group).gr_gid)
        self.spawn(self._presence_loop())
        self.log('spoke_started', host=self.host, socket=socket_path)
        return self.server

    async def close(self):
        if self.server:
            self.server.close()
        for task in list(self._tasks):
            task.cancel()
        for agent in self.agents.values():
            if agent.conn:
                agent.conn.close()
        if self.link:
            self.link.close()
        self.store.db.close()

    def spawn(self, coroutine):
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _client(self, reader, writer):
        try:
            first = await read_frame(reader)
        except ProtocolError:
            writer.close()
            return
        if first is None:
            writer.close()
            return
        if first['op'] in ('hello', 'enroll'):
            if not self.accept_links:
                writer.close()
                return
            await LinkSession(self, reader, writer).run(first)
            return
        conn = Conn(reader, writer)
        try:
            frame = first
            while frame is not None:
                if frame['op'] in ('delivered', 'error') and str(frame.get('rid') or '').startswith('s'):
                    conn.resolve(frame)
                else:
                    self.spawn(self._request(conn, frame))
                frame = await read_frame(reader)
        except (ProtocolError, ConnectionError):
            pass
        finally:
            if conn.agent and conn.agent.conn is conn:
                conn.agent.conn = None
                conn.agent.last_seen = time.time()
                self.store.save_agent(conn.agent)
                self.log('agent_offline', agent=conn.agent.id)
                self.presence_changed()
            conn.close()

    async def _request(self, conn, frame):
        rid = frame.get('rid')
        try:
            result = await self._dispatch(conn, frame)
            await conn.send({**result, 'rid': rid})
        except ProtocolError as error:
            await conn.send(error.frame(rid=rid))
        except (ConnectionError, RuntimeError):
            pass

    async def _dispatch(self, conn, frame):
        op = frame['op']
        if op == 'register':
            return {'op': 'registered', **self.register(conn, frame)}
        if op == 'remove':  # agent-link unregister: only processes that can open this socket get here
            return {'op': 'removed', **await self.remove(str(frame.get('target') or ''))}
        if op == 'lookup':
            return {'op': 'lookup', 'agent': self.lookup(frame.get('session_id'))}
        if op == 'list':
            return {'op': 'agents', 'agents': self.list_agents(frame.get('filter') or '')}
        if op in self.extra_ops:
            return await self.extra_ops[op](frame)
        agent = conn.agent
        if agent is None:
            raise ProtocolError('unauthorized', 'register first')
        agent.last_seen = time.time()
        if op == 'heartbeat':
            return {'op': 'ok'}
        if op == 'send':
            return {'op': 'sent', **await self.send_from(agent, frame.get('to'), frame.get('content'),
                                                         frame.get('type') or 'request', frame.get('in_reply_to') or None)}
        if op == 'receive':
            return {'op': 'messages', 'messages': self.box.unread(agent.id, int(frame.get('limit') or 20)),
                    'box': str(self.box.folder(agent.id))}
        if op == 'unregister':
            self.agents.pop(agent.id, None)
            self.store.forget_agent(agent.id)
            conn.agent = None
            self.presence_changed()
            return {'op': 'ok'}
        raise ProtocolError('unauthorized', f'unknown operation {op}')

    def check_name_free(self, tool, name, identifier, session_id, conn, continues=frozenset()):
        """One registration per host, tool and name: `host:tool:name` is the agent ID.

        Another host, or the other tool, may use the same name; a bare name then needs the full ID to tell
        them apart (see `ambiguous`).
        The same session coming back (same ID, or this connection) keeps its name. A registration with this
        session's own session ID is this session even if another connection holds it (a stale or second MCP
        server of the same session): it is taken over, not refused.
        """
        for agent in self.agents.values():
            if agent.name != name or agent.tool != tool or agent.conn is conn and conn is not None:
                continue
            if agent.id == identifier and session_id and agent.session_id == session_id:
                continue
            same_session = agent.id == identifier and (not session_id or not agent.session_id
                                                        or agent.session_id == session_id)
            if same_session and not (agent.conn and agent.conn is not conn):
                continue
            if agent.conn is None and agent.session_id in continues:
                continue  # a closed session this one continues (Claude Code gave it a new ID): it takes the name over
            state = 'open' if self.is_open(agent) else 'closed'
            raise ProtocolError('name_taken', f'"{name}" is already used by {agent.id} ({state}). Rename this session '
                                f'(/rename), or free the name with `agent-link unregister {agent.id}`.')

    def others(self):
        """Agents on other hosts (servers learn them from the hub's directory)."""
        return self.directory

    def remove_agent(self, identifier, reason='removed'):
        """Forget a registration; tell its session if it is open, and stop its mailbox watch."""
        from .box import stop_waiter
        agent = self.agents.pop(identifier, None)
        if agent is None:
            raise ProtocolError('not_found', f'no session {identifier} on {self.host}')
        self.store.forget_agent(identifier)
        was = 'open' if self.is_open(agent) else 'closed'
        stop_waiter(self.box.folder(identifier))
        if agent.conn:
            agent.conn.agent = None
            self.spawn(self._notify_withdrawn(agent.conn, reason))
        self.log('agent_removed', agent=identifier, reason=reason)
        self.presence_changed()
        return {'removed': identifier, 'was': was}

    def hand_over(self, agent, conn):
        """Another connection takes over this registration: tell the one holding it, which stops registering."""
        if agent.conn is not None and agent.conn is not conn:
            old, agent.conn = agent.conn, None
            old.agent = None
            self.spawn(self._notify_withdrawn(old, 'taken over by another connection of the same session'))
            self.log('agent_taken_over', agent=agent.id)

    def rename_agent(self, old, identifier, conn=None):
        from .box import move_box, stop_waiter
        self.hand_over(old, conn)
        self.agents.pop(old.id, None)
        self.store.forget_agent(old.id)
        stop_waiter(self.box.folder(old.id))  # the Claude hook looks the session up again and waits on the new box
        move_box(self.box.folder(old.id), self.box.folder(identifier))
        self.log('agent_renamed', agent=old.id, to=identifier)

    async def _notify_withdrawn(self, conn, reason):
        try:
            await conn.send({'op': 'withdrawn', 'reason': reason})
        except (ConnectionError, RuntimeError):
            pass

    def resolve(self, target):
        """A registered agent ID on this host for `name`, `tool:name` or a full ID."""
        host, tool, name = parse_target(target)
        if host not in (None, self.host):
            raise ProtocolError('not_found', f'{target} is not on this host ({self.host})')
        found = self.match(tool, name)
        if len(found) > 1:
            raise ambiguous(target, [a.id for a in found])
        if not found:
            raise ProtocolError('not_found', f'no session {target} on {self.host}')
        return found[0].id

    async def remove(self, target):
        """Unregister a session wherever it is. A name or tool:name is looked up on every host (through the hub,
        which sees them all) and refused as ambiguous when it matches more than one."""
        host, tool, name = parse_target(target)
        if host == self.host or not isinstance(self.uplink, OutboxUplink):
            return self.remove_agent(self.resolve(target))
        if self.link is None and host is None:
            # The hub is not reachable: decide with this host and the directory the hub last sent.
            elsewhere = [a['id'] for a in self.others() if a.get('name') == name and (tool is None or a.get('tool') == tool)]
            here = [a.id for a in self.match(tool, name)]
            if len(here) + len(elsewhere) > 1:
                raise ambiguous(target, here + elsewhere)
            if here:
                return self.remove_agent(here[0])
        return await self.uplink.remove(target)

    def expire(self, now=None):
        """Unregister closed sessions not opened for offline_expiry_days, or without a message sent or received
        for idle_expiry_days. Nothing is kept: the user registers such a session again to use it.
        """
        now = now or time.time()
        opened, active = now - self.config.offline_expiry_days * 86400, now - self.config.idle_expiry_days * 86400
        for agent in [a for a in self.agents.values()
                      if (a.last_seen < opened or a.last_message < active) and not self.is_open(a)]:
            self.remove_agent(agent.id, reason='expired')

    def tidy_boxes(self, now=None):
        """Mailbox clean-up (read messages, folders of unregistered sessions), at most once an hour."""
        now = now or time.time()
        if now - self._tidied < 3600:
            return
        self._tidied = now
        try:
            removed = self.box.tidy({self.box.folder(a) for a in self.agents}, self.config.read_retention_days,
                                    self.config.unregistered_box_days, now)
        except OSError as error:
            self.log('box_tidy_failed', error=str(error))
            return
        for name in removed:
            self.log('box_removed', folder=name)

    def lookup(self, session_id):
        """A restarted MCP process of the same session gets its earlier registration back."""
        if not isinstance(session_id, str) or not session_id:
            return None
        row = self.store.agent_for_session(session_id)
        if not row:
            return None
        agent = self.agents.get(row['id'])
        return {**{k: row[k] for k in ('name', 'tool', 'delivery')}, 'box': str(self.box.folder(row['id'])),
                'connected': bool(agent and agent.conn)}  # whether an MCP server holds this registration now

    def register(self, conn, frame):
        tool, name = check_tool(frame.get('tool')), check_name(frame.get('name'))
        identifier = agent_id(self.host, tool, name)
        delivery = frame.get('delivery') or 'push'
        if delivery not in ('push', 'box'):
            raise ProtocolError('invalid', 'delivery must be push or box')
        text = {k: str(frame.get(k) or '')[:256] for k in ('cwd', 'session_id')}
        continues = frame.get('continues') or []
        continues = {c for c in continues[:20] if isinstance(c, str) and c} if isinstance(continues, list) else set()
        self.check_name_free(tool, name, identifier, text['session_id'], conn, continues)
        if conn.agent and conn.agent.id != identifier and conn.agent.conn is conn:
            conn.agent.conn = None  # renaming this session
        existing = self.agents.get(identifier)
        if existing:
            self.hand_over(existing, conn)
        earlier = [existing.last_message] if existing else []
        if text['session_id']:
            # The session ID, not the name, says which session this is: after a /rename the old
            # registration and its mailbox move to the new name instead of staying behind as a closed session.
            for old in [a for a in self.agents.values() if a.tool == tool and a.id != identifier
                        and (a.session_id == text['session_id'] or a.conn is None and a.session_id in continues)]:
                earlier.append(old.last_message)
                self.rename_agent(old, identifier, conn)
        agent = Agent(identifier, self.host, tool, name, delivery=delivery, conn=conn, **text)
        if earlier:
            agent.last_message = max(earlier)  # reopening a session is not message traffic
        self.agents[identifier] = agent
        self.store.save_agent(agent)
        conn.agent = agent
        self.log('agent_online', agent=identifier, delivery=delivery)
        self.presence_changed()
        return {'id': identifier, 'host': self.host, 'box': str(self.box.folder(identifier))}

    # ---- routing ----------------------------------------------------------------------------
    def match(self, tool, name):
        return [a for a in self.agents.values() if a.name == name and (tool is None or a.tool == tool)]

    def authorize(self, is_reply, scope):
        policy = self.config.allow_origination
        if is_reply or policy == 'all' or (policy == 'host' and scope == 'host'):
            return
        raise ProtocolError('origination_denied',
                            f'allow_origination={policy}: this session may only reply to requests it received')

    def mark_message(self, agent):
        agent.last_message = time.time()
        if self.agents.get(agent.id) is agent:
            self.store.save_agent(agent)

    async def send_from(self, agent, to, content, type, in_reply_to):
        result = await self._send_from(agent, to, content, type, in_reply_to)
        self.mark_message(agent)
        return result

    async def _send_from(self, agent, to, content, type, in_reply_to):
        if type not in TYPES:
            raise ProtocolError('invalid', 'type must be request or reply')
        parent = self.store.received(in_reply_to) if in_reply_to else None
        if parent and parent['recipient'] != agent.id:
            parent = None
        if type == 'reply' and parent is None:
            raise ProtocolError('unauthorized', 'in_reply_to must be a message delivered to this session')
        if parent and parent['type'] == 'reply':
            raise ProtocolError('reply_to_reply', 'do not answer a reply')
        hops = parent['hops'] + 1 if parent else 0
        if hops > self.config.max_hops:
            raise ProtocolError('hops_exceeded', f'more than {self.config.max_hops} hops')
        message = make_message(agent.id, to, content, type, in_reply_to, hops)
        validate_message(message, self.config.max_content_bytes)
        is_reply = type == 'reply' and parent is not None
        host, tool, name = parse_target(to)
        if host in (None, self.host):
            # A session on this host wins over one of the same name elsewhere.
            found = self.match(tool, name)
            if len(found) > 1:
                raise ambiguous(to, [a.id for a in found])
            if found:
                self.authorize(is_reply, 'host')
                message['to'] = found[0].id
                result = await self.deliver_local(message)
                self.log('routed_local', id=message['id'], to=message['to'], size=len(content.encode()))
                return {**result, 'route': 'local'}
            if host == self.host or self.uplink is None:
                raise ProtocolError('not_found', f'no session {to} on {self.host}')
        self.authorize(is_reply, 'all')
        return {**await self.uplink.route(message), 'route': 'hub'}

    async def deliver_local(self, message):
        prior = self.store.received(message['id'])
        if prior:
            return {'id': message['id'], 'status': prior['status']}
        validate_message(message, self.config.max_content_bytes)
        if message['hops'] > self.config.max_hops:
            raise ProtocolError('hops_exceeded', f'more than {self.config.max_hops} hops')
        host, tool, name = parse_target(message['to'])
        agent = self.agents.get(message['to']) if host == self.host else None
        if agent is None:
            raise ProtocolError('not_found', f'no session {message["to"]}')
        status, turn = None, None
        if agent.conn and agent.delivery == 'push':
            try:
                reply = await agent.conn.request({'op': 'deliver', 'msg': message}, self.config.deliver_timeout)
                if reply['op'] == 'error':
                    raise ProtocolError(reply.get('code') or 'inject_failed', reply.get('detail', ''))
                status, turn = 'delivered', reply.get('turn')
            except ProtocolError as error:
                self.log('push_failed', id=message['id'], to=agent.id, code=error.code)
        if status is None:
            # Mailbox: a box-only session or a failed push (stored: the session is open), or a closed session.
            self.box.put(message)
            status = 'stored' if self.is_open(agent) else 'stored_offline'
        self.store.remember(message, status)
        self.mark_message(agent)
        self.log('delivered', id=message['id'], to=agent.id, status=status, **({'turn': turn} if turn else {}))
        return {'id': message['id'], 'status': status, **({'turn': turn} if turn else {})}

    # ---- presence ---------------------------------------------------------------------------
    def presence(self):
        return {'op': 'presence', 'agents': self.public_agents()}

    def presence_changed(self):
        if self.link:
            self.spawn(self.link.send(self.presence()))
        if self.on_presence:
            self.on_presence()

    async def _presence_loop(self):
        self.expire()
        self.tidy_boxes()
        while True:
            await asyncio.sleep(PRESENCE_INTERVAL)
            self.expire()
            self.tidy_boxes()
            self.presence_changed()


def matches(agent, filter_text):
    needle = (filter_text or '').lower()
    return not needle or any(needle in str(agent.get(k, '')).lower() for k in ('id', 'status', 'cwd'))


class OutboxUplink:
    """Server spoke -> hub. Persisted first, pushed when the hub link is up (8.4)."""

    def __init__(self, spoke, wait=10.0):
        self.spoke, self.wait = spoke, wait
        self.waiters = {}

    def _put(self, kind, body):
        config = self.spoke.config
        return self.spoke.store.outbox_put(kind, body, config.outbox_max_items, config.outbox_max_bytes)

    async def _submit(self, kind, body):
        """Queue an outbox entry, push it if the hub is connected and wait briefly for its result (None: queued)."""
        seq = self._put(kind, body)
        link = self.spoke.link
        if link is None:
            return None
        future = asyncio.get_running_loop().create_future()
        self.waiters[seq] = future
        try:
            await link.send({'op': 'outbox', 'seq': seq, kind: body})
            result = await asyncio.wait_for(future, self.wait)
        except (TimeoutError, ConnectionError):
            return None
        finally:
            self.waiters.pop(seq, None)
        if 'error' in result:
            raise ProtocolError(result['error'], result.get('detail', ''))
        return result

    async def route(self, message):
        result = await self._submit('msg', message)
        if not result:
            return {'id': message['id'], 'status': 'queued'}
        return {'id': message['id'], 'status': result.get('status', 'delivered'),
                **({'turn': result['turn']} if result.get('turn') else {})}

    async def remove(self, target):
        """Ask the hub to remove a session that lives on another host."""
        result = await self._submit('remove', {'target': target})
        return result or {'removed': target, 'was': 'queued until the hub is reachable'}

    def acked(self, seq, result):
        future = self.waiters.get(seq)
        if future and not future.done():
            future.set_result(result or {})


DIRECTORY_FIELDS = ('id', 'host', 'tool', 'name', 'status', 'delivery')


def directory_entries(agents, exclude_host=None):
    """Agents other hosts may see: ID, status and delivery only (no folders or session IDs)."""
    entries = []
    for agent in agents if isinstance(agents, list) else []:
        if not isinstance(agent, dict) or agent.get('host') == exclude_host:
            continue
        try:
            host, tool, name = parse_target(agent.get('id'))
        except ProtocolError:
            continue
        if host and host == agent.get('host') and tool == agent.get('tool') and name == agent.get('name'):
            entry = {k: agent.get(k) for k in DIRECTORY_FIELDS}
            if agent.get('reachable') is False:
                entry['reachable'] = False  # its host is not connected to the hub (agent-link unregister --offline skips it)
            entries.append(entry)
    return entries[:2000]


def peer(frame):
    """SSH client address the endpoint attached (from SSH_CONNECTION), if any."""
    value = frame.get('peer')
    return value if isinstance(value, str) and len(value) <= 128 and value.isprintable() else None


class LinkSession:
    """The authenticated hub connection, relayed by the SSH endpoint (8.2, 8.3)."""

    def __init__(self, spoke, reader, writer):
        self.spoke, self.reader, self.writer = spoke, reader, writer
        self.lock = asyncio.Lock()
        self.info = {}

    async def send(self, frame):
        async with self.lock:
            await write_frame(self.writer, frame)

    def close(self):
        self.writer.close()

    async def run(self, first):
        spoke = self.spoke
        try:
            if first['op'] == 'enroll':
                spoke.store.enroll(first.get('code'), first.get('token'), first.get('hub'), spoke.host)
                spoke.log('hub_enrolled', host=spoke.host, hub=hub_identity(first.get('hub')), peer=peer(first))
                await self.send({'op': 'enroll_ok', 'host': spoke.host})
                return
            if first.get('v') != PROTOCOL_VERSION:
                raise ProtocolError('unsupported_version', f'expected protocol {PROTOCOL_VERSION}')
            record = spoke.store.check_token(first.get('token'))
            if record is None:
                raise ProtocolError('unauthorized', 'peer token rejected')
            paired = record['paired_as']
            expected = first.get('host')  # the name the hub stored at pairing (0.5.7+ hubs send it)
            if not paired and isinstance(expected, str) and NAME.fullmatch(expected):
                spoke.store.remember_host(first['token'], expected)
                paired = record['paired_as'] = expected
            if paired and paired != spoke.host:
                raise ProtocolError('host_mismatch', f'this daemon runs as "{spoke.host}" but was paired with the hub '
                                    f'as "{paired}". On this server run `agent-link up` (it restarts the daemon '
                                    'under the paired name unless config.toml sets host_name), or pair again: '
                                    'agent-link hub remove-host, '
                                    'then agent-link hub add-host')
            # The name/user the hub reports now wins over the one recorded at enrollment.
            self.info = {**record, **hub_identity(first.get('hub')), 'from': peer(first),
                         'connected_since': time.time()}
            if spoke.link:
                spoke.link.close()  # one hub connection per host; the newest wins
            spoke.link = self
            await self.send({'op': 'hello_ok', 'v': PROTOCOL_VERSION, 'host': spoke.host,
                             'caps': ['stream', 'directory', 'forget']})
            spoke.log('hub_connected', host=spoke.host, hub=self.info, outbox=spoke.store.outbox_stats())
            for frame in spoke.store.outbox_after(0):
                await self.send(frame)
            await self.send(spoke.presence())
            while (frame := await read_frame(self.reader)) is not None:
                await self.handle(frame)
        except ProtocolError as error:
            spoke.log('hub_rejected', code=error.code, **({'detail': error.detail} if error.code == 'host_mismatch' else {}))
            try:
                await self.send(error.frame())
            except ConnectionError:
                pass
        except ConnectionError:
            pass
        finally:
            if spoke.link is self:
                spoke.link = None
                spoke.log('hub_disconnected', host=spoke.host)
            self.close()

    async def handle(self, frame):
        op, spoke = frame['op'], self.spoke
        if op not in HUB_TO_HOST or op in ('hello', 'enroll'):
            raise ProtocolError('unauthorized', f'frame {op} not allowed')
        if op == 'ping':
            await self.send({'op': 'pong'})
        elif op == 'ack':
            seq = int(frame.get('seq', 0))
            spoke.store.outbox_ack(seq)
            if isinstance(spoke.uplink, OutboxUplink):
                spoke.uplink.acked(seq, frame.get('result'))
        elif op == 'deliver':
            spoke.spawn(self._deliver(frame.get('msg')))
        elif op == 'directory':
            spoke.directory = directory_entries(frame.get('agents'), exclude_host=spoke.host)
        elif op == 'forget':  # agent-link unregister on the hub PC
            try:
                spoke.remove_agent(spoke.resolve(str(frame.get('id', ''))))
            except ProtocolError:
                pass


    async def _result(self, message):
        try:
            return {'op': 'delivered', **await self.spoke.deliver_local(message)}
        except ProtocolError as error:
            return error.frame(id=message.get('id') if isinstance(message, dict) else None)

    async def _deliver(self, message):
        try:
            await self.send(await self._result(message))
        except ConnectionError:
            pass
