"""Alias-only add-host: finding agent-link on the server and starting daemons on demand."""
import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest

from agent_link.cli import remote_up_command


class DiscoveryTests(unittest.TestCase):
    def run_remote(self, home, command):
        env = {'HOME': str(home), 'PATH': '/usr/bin:/bin'}
        return subprocess.run(['sh', '-c', command], env=env, capture_output=True, text=True, timeout=10)

    def clone(self, folder):
        target = Path(folder, '.venv/bin/agent-link')
        target.parent.mkdir(parents=True)
        target.write_text('#!/bin/sh\necho "$0" "$@"\n')
        target.chmod(0o755)
        return target

    def test_finds_a_clone_anywhere_through_the_setup_link(self):
        with tempfile.TemporaryDirectory() as home:
            target = self.clone(Path(home, 'some/place/agent-link'))
            link = Path(home, '.local/bin/agent-link')
            link.parent.mkdir(parents=True)
            link.symlink_to(target)
            result = self.run_remote(home, remote_up_command(None, 'gpu-server-1'))
            # The link is resolved, so the daemon and forced command use the clone's real path.
            self.assertEqual(result.stdout.split(), [str(target), 'up', '--json', '--invite', '--host-name', 'gpu-server-1'])

    def test_no_fixed_clone_locations_are_assumed(self):
        with tempfile.TemporaryDirectory() as home:
            self.clone(Path(home, 'work/agent-link'))  # cloned but setup.sh never ran
            result = self.run_remote(home, remote_up_command(None, None))
            self.assertEqual(result.returncode, 3)

    def test_reports_when_agent_link_is_missing(self):
        with tempfile.TemporaryDirectory() as home:
            result = self.run_remote(home, remote_up_command(None, None))
            self.assertEqual(result.returncode, 3)
            self.assertIn('agent-link-not-found', result.stderr)

    def test_explicit_path_is_quoted(self):
        self.assertEqual(remote_up_command('/opt/a b/agent-link', 'x'),
                         "'/opt/a b/agent-link' up --json --invite --host-name x")


class UpTests(unittest.TestCase):
    def test_up_starts_a_background_daemon_once_and_issues_an_invitation(self):
        with tempfile.TemporaryDirectory(prefix='al-') as state:
            env = {**os.environ, 'AGENT_HUB_STATE': state, 'AGENT_HUB_BOX': state + '/box'}
            command = [sys.executable, '-m', 'agent_link', 'up', '--json', '--invite', '--host-name', 'gpu-server-1']
            first = json.loads(subprocess.run(command, env=env, capture_output=True, text=True, timeout=30, check=True).stdout)
            try:
                self.assertEqual((first['host'], first['started']), ('gpu-server-1', 'background'))
                self.assertRegex(first['code'], r'^[A-Z2-7]{4}(-[A-Z2-7]{4}){3}$')
                second = json.loads(subprocess.run(command, env=env, capture_output=True, text=True, timeout=30,
                                                   check=True).stdout)
                self.assertIsNone(second['started'])
                self.assertEqual(second['host'], 'gpu-server-1')
                status = json.loads(subprocess.run([sys.executable, '-m', 'agent_link', 'status', '--json'], env=env,
                                                   capture_output=True, text=True, timeout=30, check=True).stdout)
                self.assertEqual((status['role'], status['host'], status['hub_connected']), ('spoke', 'gpu-server-1', False))
                refused = subprocess.run([sys.executable, '-m', 'agent_link', 'hub', 'up'], env=env,
                                         capture_output=True, text=True, timeout=30)
                self.assertEqual(refused.returncode, 1)
                self.assertIn('is an agent-link server', refused.stderr)
            finally:
                status = subprocess.run([sys.executable, '-m', 'agent_link', 'status', '--json'], env=env,
                                        capture_output=True, text=True, timeout=30)
                os.kill(json.loads(status.stdout)['pid'], signal.SIGTERM)
                time.sleep(0.2)


class StatusCommandTests(unittest.TestCase):
    def test_agent_link_status_explains_when_nothing_runs(self):
        with tempfile.TemporaryDirectory(prefix='al-') as state:
            env = {**os.environ, 'AGENT_HUB_STATE': state}
            result = subprocess.run([sys.executable, '-m', 'agent_link', 'status'], env=env,
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 1)
            self.assertIn('not running on this machine', result.stderr)


class RenameMigrationTests(unittest.TestCase):
    def test_hosts_paired_with_agent_hub_now_run_agent_link(self):
        from agent_link.hub import HubStore
        with tempfile.TemporaryDirectory() as root:
            store = HubStore(Path(root, 'hub.sqlite3'))
            store.add_host('gpu-server-1', 'gpu-server-1', '/srv/x/agent-link/.venv/bin/agent-hub', 't' * 43)
            store.add_host('gpu-server-2', 'gpu-server-2', '/opt/custom/agent-link', 't' * 43)
            store.db.close()
            store = HubStore(Path(root, 'hub.sqlite3'))
            self.assertEqual({h['name']: h['remote_path'] for h in store.hosts()},
                             {'gpu-server-1': '/srv/x/agent-link/.venv/bin/agent-link',
                              'gpu-server-2': '/opt/custom/agent-link'})
            store.db.close()


class StatusFormatTests(unittest.TestCase):
    def test_summary_hides_counters_and_shows_why_a_server_is_down(self):
        from agent_link.cli import format_status
        text = format_status({'role': 'hub', 'pid': 7, 'hosts': [
            {'name': 'gpu-server-1', 'connected': True, 'reconnects': 2, 'last_error': None, 'last_error_detail': None},
            {'name': 'gpu-server-2', 'connected': False, 'last_error': 'host_mismatch', 'last_error_detail': None}],
            'agents': [{'id': 'local:claude:main', 'status': 'online', 'delivery': 'push'}]})
        self.assertIn('servers  1/2 connected', text)
        self.assertIn('gpu-server-2  disconnected (host_mismatch)', text)
        self.assertNotIn('reconnects', text)
        self.assertNotIn('last_error', text)
        self.assertIn('sessions 1 (1 online)', text)


class ChannelPolicyTests(unittest.TestCase):
    def write(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value))

    def test_team_and_enterprise_logins_need_channels_enabled(self):
        from agent_link.inject import claude_channel_policy
        with tempfile.TemporaryDirectory() as root:
            home = Path(root)
            account = home / '.claude.json'
            self.write(account, {'oauthAccount': {'organizationType': 'claude_max'}})
            self.assertIsNone(claude_channel_policy(home, managed=()))
            self.write(account, {'oauthAccount': {'organizationType': 'claude_team'}})
            self.assertIn('team organization has not enabled Channels', claude_channel_policy(home, managed=()))
            self.write(home / 'remote-settings.json', {'channelsEnabled': True})
            self.assertIsNone(claude_channel_policy(home, managed=()))
            (home / 'remote-settings.json').unlink()
            self.write(account, {'oauthAccount': {'organizationType': 'claude_enterprise'}})
            managed = home / 'managed-settings.json'
            self.write(managed, {'channelsEnabled': True})
            self.assertIsNone(claude_channel_policy(home, managed=(managed,)))
            self.assertIsNotNone(claude_channel_policy(home, managed=()))


class RestartTests(unittest.TestCase):
    """`up` and `hub up` restart what runs; only add-host's `up --invite` leaves a running daemon alone."""

    def run_cli(self, state, *argv):
        env = {**os.environ, 'AGENT_HUB_STATE': state, 'AGENT_HUB_BOX': state + '/box'}
        return subprocess.run([sys.executable, '-m', 'agent_link', *argv], env=env, capture_output=True, text=True,
                              timeout=30)

    def status(self, state):
        return json.loads(self.run_cli(state, 'status', '--json').stdout)

    def stop(self, state):
        result = self.run_cli(state, 'status', '--json')
        if result.returncode == 0:
            os.kill(json.loads(result.stdout)['pid'], signal.SIGTERM)
            time.sleep(0.2)

    def test_up_restarts_a_running_daemon_under_the_same_name(self):
        with tempfile.TemporaryDirectory(prefix='al-') as state:
            try:
                first = json.loads(self.run_cli(state, 'up', '--json', '--host-name', 'gpu-server-1').stdout)
                self.assertEqual(first['started'], 'background')
                pid = self.status(state)['pid']
                for argv in (('up',), ('up', '--restart')):  # --restart is accepted and changes nothing
                    result = self.run_cli(state, *argv, '--host-name', 'gpu-server-1')
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn('is restarted (background)', result.stdout)
                    now = self.status(state)
                    self.assertNotEqual(now['pid'], pid)
                    self.assertEqual((now['role'], now['host']), ('spoke', 'gpu-server-1'))
                    pid = now['pid']
                invited = json.loads(self.run_cli(state, 'up', '--json', '--invite').stdout)
                self.assertIsNone(invited['started'])
                self.assertEqual(self.status(state)['pid'], pid)
            finally:
                self.stop(state)

    def test_hub_up_restarts_a_running_hub(self):
        with tempfile.TemporaryDirectory(prefix='al-') as state:
            try:
                first = json.loads(self.run_cli(state, 'hub', 'up').stdout)
                self.assertEqual(first, {'hub': 'background', 'restarted': False})
                pid = self.status(state)['pid']
                second = json.loads(self.run_cli(state, 'hub', 'up').stdout)
                self.assertEqual(second, {'hub': 'background', 'restarted': True})
                now = self.status(state)
                self.assertEqual(now['role'], 'hub')
                self.assertNotEqual(now['pid'], pid)
            finally:
                self.stop(state)


class RoleGuardTests(unittest.TestCase):
    def run_cli(self, state, *argv):
        env = {**os.environ, 'AGENT_HUB_STATE': state, 'AGENT_HUB_BOX': state + '/box'}
        return subprocess.run([sys.executable, '-m', 'agent_link', *argv], env=env, capture_output=True, text=True,
                              timeout=30)

    def status(self, state):
        return json.loads(self.run_cli(state, 'status', '--json').stdout)

    def stop(self, state):
        result = self.run_cli(state, 'status', '--json')
        if result.returncode == 0:
            os.kill(json.loads(result.stdout)['pid'], signal.SIGTERM)
            time.sleep(0.2)

    def test_force_never_stops_a_running_hub(self):
        with tempfile.TemporaryDirectory(prefix='al-') as state:
            try:
                self.assertEqual(self.run_cli(state, 'hub', 'up').returncode, 0)
                pid = self.status(state)['pid']
                for argv in (('up',), ('up', '--force'), ('up', '--restart', '--force'), ('daemon', '--force')):
                    result = self.run_cli(state, *argv)
                    self.assertEqual(result.returncode, 1, argv)
                    self.assertIn('is the agent-link hub', result.stderr)
                    self.assertIn('--force does not stop it', result.stderr)
                    now = self.status(state)
                    self.assertEqual((now['role'], now['pid']), ('hub', pid), argv)
            finally:
                self.stop(state)

    def test_force_never_stops_a_running_server_daemon(self):
        with tempfile.TemporaryDirectory(prefix='al-') as state:
            try:
                self.assertEqual(self.run_cli(state, 'up').returncode, 0)
                pid = self.status(state)['pid']
                for argv in (('hub', 'up'), ('hub', 'up', '--force'), ('hub', 'up', '--restart', '--force')):
                    result = self.run_cli(state, *argv)
                    self.assertEqual(result.returncode, 1, argv)
                    self.assertIn('is an agent-link server', result.stderr)
                    now = self.status(state)
                    self.assertEqual((now['role'], now['pid']), ('spoke', pid), argv)
            finally:
                self.stop(state)

    def test_force_starts_a_daemon_on_a_machine_that_only_has_the_state_of_a_hub(self):
        from agent_link.hub import HubStore
        with tempfile.TemporaryDirectory(prefix='al-') as state:
            store = HubStore(Path(state, 'hub', 'hub.sqlite3'))
            store.add_host('gpu-server-1', 'gpu-server-1', '/srv/agent-link', 't' * 43)
            store.db.close()
            try:
                result = self.run_cli(state, 'up', '--force')
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(self.status(state)['role'], 'spoke')
            finally:
                self.stop(state)

    def test_server_commands_refuse_on_the_hub_pc(self):
        from agent_link.hub import HubStore
        with tempfile.TemporaryDirectory(prefix='al-') as state:
            store = HubStore(Path(state, 'hub', 'hub.sqlite3'))
            store.add_host('gpu-server-1', 'gpu-server-1', '/srv/agent-link', 't' * 43)
            store.db.close()
            for argv in (('up',), ('up', '--restart'), ('daemon',)):
                result = self.run_cli(state, *argv)
                self.assertEqual(result.returncode, 1, argv)
                self.assertIn('is the agent-link hub', result.stderr)

    def test_hub_commands_refuse_on_a_paired_server(self):
        from agent_link.spoke import SpokeStore
        with tempfile.TemporaryDirectory(prefix='al-') as state:
            store = SpokeStore(Path(state, 'spoke', 'spoke.sqlite3'))
            code, _ = store.invite()
            store.enroll(code, 't' * 43)
            store.db.close()
            for argv in (('hub', 'up'), ('hub', 'serve'), ('hub', 'add-host', 'gpu-server-2')):
                result = self.run_cli(state, *argv)
                self.assertEqual(result.returncode, 1, argv)
                self.assertIn('is an agent-link server', result.stderr)


class StaleAgentTests(unittest.TestCase):
    def test_agents_registered_under_another_host_name_are_dropped(self):
        from agent_link.box import Box
        from agent_link.spoke import Agent, Spoke, SpokeStore
        from agent_link.state import Config, Log
        with tempfile.TemporaryDirectory() as root:
            store = SpokeStore(Path(root, 'spoke.sqlite3'))
            store.save_agent(Agent('old-hostname:claude:project-head', 'old-hostname', 'claude', 'project-head'))
            store.save_agent(Agent('gpu-server-1:claude:head', 'gpu-server-1', 'claude', 'head'))
            spoke = Spoke(Config(host_name='gpu-server-1'), store, Log(), Box(Path(root, 'box')))
            self.assertEqual(list(spoke.agents), ['gpu-server-1:claude:head'])
            self.assertEqual([a['id'] for a in store.known_agents()], ['gpu-server-1:claude:head'])
            store.db.close()


class ResumeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.bin = self.root / 'bin'
        self.bin.mkdir()
        for tool in ('claude', 'codex'):
            fake = self.bin / tool
            fake.write_text(f'#!{sys.executable}\nimport json, os, sys\n'
                            f'agents = json.load(open({str(self.root / "agents.json")!r})) if os.path.exists({str(self.root / "agents.json")!r}) else []\n'
                            f'if sys.argv[1:3] == ["agents", "--json"]:\n'
                            f'    print(json.dumps(agents))\n'
                            f'    sys.exit()\n'
                            # The Codex app-server daemon is there only when a test makes the `daemon` file.
                            f'if sys.argv[1:2] == ["app-server"]:\n'
                            f'    sys.exit(0 if sys.argv[2:4] == ["daemon", "start"] '
                            f'and os.path.exists({str(self.root / "daemon")!r}) else 1)\n'
                            # Like Claude Code 2.1.318: attach matches the start of a background job ID (8 hex digits).
                            f'if sys.argv[1:2] == ["attach"] and not [a for a in agents if a.get("kind") == "background" '
                            f'and (a.get("id") or a.get("sessionId", "")[:8]).startswith(sys.argv[2])]:\n'
                            f'    sys.exit("No job matching " + repr(sys.argv[2]))\n'
                            f'json.dump({{"tool": "{tool}", "argv": sys.argv[1:], "cwd": os.getcwd(), '
                            f'"register": os.environ.get("AGENT_LINK_REGISTER")}}, open({str(self.root / "ran.json")!r}, "w"))\n')
            fake.chmod(0o755)
        self.work = self.root / 'project'
        self.work.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def transcript(self, session_id, title, cwd, continued_in=()):
        path = self.root / 'claude/projects/-p' / f'{session_id}.jsonl'
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [{'type': 'user', 'cwd': str(cwd), 'message': 'hi'}]
        if title:
            lines.append({'type': 'custom-title', 'customTitle': title, 'sessionId': session_id})
        lines += [{'type': 'continued-in', 'sessionId': session_id, 'continuedInSessionId': later} for later in continued_in]
        path.write_text(''.join(json.dumps(line) + '\n' for line in lines))
        return path

    def test_resume_follows_the_session_to_its_newest_continuation(self):
        # Sent to the background twice: the original names three IDs, the last one never got a transcript.
        original, copy, newer = ('11111111-0000-0000-0000-00000000000' + c for c in 'abc')
        self.transcript(original, 'worker', self.work, continued_in=[copy, '99999999-0000-0000-0000-000000000000'])
        self.transcript(copy, 'worker', self.work, continued_in=[newer])
        self.transcript(newer, 'worker (2)', self.work)
        for target in ('worker', original, copy):
            result, ran = self.run_cli('--resume', target)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(ran['argv'][-2:], ['--resume', newer])
            self.assertIn(f'was continued in {newer}', result.stderr)
            self.assertNotIn('also named', result.stderr)  # the copies are one conversation, not two sessions

    def test_resume_finds_a_session_only_by_its_current_name(self):
        original, later = '11111111-0000-0000-0000-00000000000a', '11111111-0000-0000-0000-00000000000b'
        self.transcript(original, 'old-name', self.work, continued_in=[later])
        self.transcript(later, 'new-name', self.work)  # continued under a new ID, then /rename new-name
        result, ran = self.run_cli('--resume', 'old-name')
        self.assertEqual((result.returncode, ran), (1, None))
        self.assertIn('is now named "new-name"', result.stderr)
        self.assertIn('agent-link claude resume new-name', result.stderr)
        result, ran = self.run_cli('--resume', 'new-name')
        self.assertEqual(ran['argv'][-2:], ['--resume', later])
        result, ran = self.run_cli('--resume', original)  # an ID still finds it
        self.assertEqual(ran['argv'][-2:], ['--resume', later])

    def test_resume_attaches_to_a_background_session_instead_of_forking_it(self):
        sid = '11111111-2222-3333-4444-555555555555'
        self.transcript(sid, 'project-head', self.work)
        (self.root / 'agents.json').write_text(json.dumps([{'id': '11111111', 'sessionId': sid, 'name': 'project-head',
                                                             'kind': 'background', 'status': 'stopped'}]))
        result, ran = self.run_cli('--resume', 'project-head')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(ran['argv'], ['attach', '11111111'])  # the job ID: a session UUID matches no job
        (self.root / 'agents.json').write_text(json.dumps([{'sessionId': sid, 'kind': 'background'}]))
        result, ran = self.run_cli('--resume', 'project-head')  # no job ID listed: its start, the first 8 digits
        self.assertEqual(ran['argv'], ['attach', '11111111'])
        self.assertIn('attaching', result.stderr)
        (self.root / 'agents.json').write_text(json.dumps([{'sessionId': sid, 'kind': 'interactive'}]))
        result, ran = self.run_cli('--resume', 'project-head')
        self.assertEqual(ran['argv'][-2:], ['--resume', sid])

    def run_cli(self, *argv):
        env = {**os.environ, 'PATH': f'{self.bin}:{os.environ["PATH"]}', 'CLAUDE_CONFIG_DIR': str(self.root / 'claude'),
               'CODEX_HOME': str(self.root / 'codex'), 'AGENT_HUB_STATE': str(self.root / 'state')}
        (self.root / 'ran.json').unlink(missing_ok=True)
        result = subprocess.run([sys.executable, '-m', 'agent_link', *argv], env=env, capture_output=True, text=True,
                                timeout=30, cwd=self.root)
        ran = json.loads((self.root / 'ran.json').read_text()) if (self.root / 'ran.json').exists() else None
        return result, ran

    def test_resume_by_name_opens_the_session_in_its_folder_with_the_channel(self):
        sid = '11111111-2222-3333-4444-555555555555'
        self.transcript(sid, 'project-head', self.work)
        result, ran = self.run_cli('--resume', 'project-head', '--', '--model', 'opus')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(ran['argv'], ['--dangerously-load-development-channels', 'server:agent-link',
                                       '--resume', sid, '--model', 'opus'])
        self.assertEqual(ran['cwd'], str(self.work))

    def test_resume_by_id_without_a_name_and_the_picker(self):
        sid = '66666666-7777-8888-9999-000000000000'
        self.transcript(sid, None, self.work)
        _, ran = self.run_cli('--resume', sid)
        self.assertEqual(ran['argv'][-2:], ['--resume', sid])
        _, ran = self.run_cli('--resume')
        self.assertEqual(ran['argv'], ['--dangerously-load-development-channels', 'server:agent-link', '--resume'])
        _, ran = self.run_cli('--continue')
        self.assertEqual(ran['argv'][-1], '--continue')

    def test_team_login_without_channels_opens_without_the_flag_or_a_prompt(self):
        from agent_link import claude_hooks
        sid = '11111111-2222-3333-4444-555555555555'
        self.transcript(sid, 'project-head', self.work)
        (self.root / 'claude' / '.claude.json').write_text(json.dumps({'oauthAccount': {'organizationType': 'claude_team'}}))
        result, ran = self.run_cli('--resume', 'project-head')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(ran['argv'], ['--resume', sid])  # no first prompt: the hook does the waking
        self.assertIn('hook that wakes the session is missing', result.stderr)
        claude_hooks.install(self.root / 'claude' / 'settings.json')
        result, ran = self.run_cli('--continue')
        self.assertEqual(ran['argv'], ['--continue'])
        self.assertIn('the agent-link hook wakes this session', result.stderr)
        (self.root / 'claude' / 'remote-settings.json').write_text(json.dumps({'channelsEnabled': True}))
        result, ran = self.run_cli('--resume', 'project-head')
        self.assertEqual(ran['argv'][:2], ['--dangerously-load-development-channels', 'server:agent-link'])
        self.assertIn('push', result.stderr)

    def test_claude_subcommand_forms_register_on_launch(self):
        sid = '11111111-2222-3333-4444-555555555555'
        self.transcript(sid, 'project-head', self.work)
        for argv in (('claude', 'resume', 'project-head'), ('claude', '--resume', 'project-head')):
            result, ran = self.run_cli(*argv)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((ran['tool'], ran['argv'][-2:], ran['cwd'], ran['register']),
                             ('claude', ['--resume', sid], str(self.work), '1'))
        _, ran = self.run_cli('claude', 'continue')
        self.assertEqual(ran['argv'][-1], '--continue')

    def test_claude_register_starts_a_new_named_session(self):
        result, ran = self.run_cli('claude', 'register', 'new-head', '--', '--model', 'opus')
        self.assertEqual(result.returncode, 0, result.stderr)
        argv = ran['argv']
        self.assertEqual(argv[argv.index('--name') + 1], 'new-head')
        self.assertRegex(argv[argv.index('--session-id') + 1], r'^[0-9a-f]{8}-[0-9a-f]{4}-4')
        self.assertEqual((argv[-2:], ran['register']), (['--model', 'opus'], 'new-head'))
        self.transcript('11111111-2222-3333-4444-555555555555', 'new-head', self.work)
        result, ran = self.run_cli('claude', 'register', 'new-head')
        self.assertEqual((result.returncode, ran), (1, None))
        self.assertIn('agent-link claude resume new-head', result.stderr)
        result, ran = self.run_cli('claude', 'register', 'bad name')
        self.assertEqual((result.returncode, ran), (1, None))
        result, _ = self.run_cli('claude', 'register')
        self.assertIn('register NAME', result.stderr)

    def test_register_as_an_option_like_resume(self):
        for number, argv in enumerate((('--register',), ('claude', '--register'))):
            result, ran = self.run_cli(*argv, f'head-{number}', '--', '--model', 'opus')
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((ran['tool'], ran['argv'][ran['argv'].index('--name') + 1], ran['register']),
                             ('claude', f'head-{number}', f'head-{number}'))
        for argv in (('claude', '--register'), ('claude', '--register', 'a', '--resume', 'b'),
                     ('claude', 'resume', 'a', '--register', 'b'), ('--register', 'a', '--resume', 'b'),
                     ('--register', 'a', 'status')):
            result, ran = self.run_cli(*argv)
            self.assertEqual((result.returncode, ran), (2, None), argv)

    def registered(self, name, session_id, tool='claude'):
        """A daemon in this test's state folder with one closed session registered under `name`."""
        import asyncio
        from agent_link.client import SpokeClient
        env = {**os.environ, 'AGENT_HUB_STATE': str(self.root / 'state'), 'AGENT_HUB_BOX': str(self.root / 'box')}
        cli = [sys.executable, '-m', 'agent_link']
        if not (self.root / 'state' / 'agent-link.sock').exists():
            subprocess.run([*cli, 'up', '--host-name', 'gpu-server-1'], env=env, capture_output=True, timeout=30, check=True)
            pid = json.loads(subprocess.run([*cli, 'status', '--json'], env=env, capture_output=True, text=True,
                                            timeout=30, check=True).stdout)['pid']
            self.addCleanup(lambda: (os.kill(pid, signal.SIGTERM), time.sleep(0.2)))

        async def register():
            client = SpokeClient(self.root / 'state' / 'agent-link.sock')
            await client.connect()
            try:
                await client.request('register', tool=tool, name=name, cwd=str(self.work), session_id=session_id,
                                     delivery='box')
            finally:
                await client.close()
        asyncio.run(register())

    def test_resume_opens_the_session_registered_under_the_name_whatever_its_title_is_now(self):
        # A background job named boss was given the worker conversation: Claude Code wrote "boss" into it.
        worker, boss = '11111111-0000-0000-0000-00000000000a', '22222222-0000-0000-0000-00000000000b'
        self.transcript(worker, 'boss', self.work).touch()
        self.registered('worker', worker)
        result, ran = self.run_cli('claude', 'register', 'worker')
        self.assertEqual((result.returncode, ran), (1, None))
        self.assertIn('already registered by gpu-server-1:claude:worker', result.stderr)
        for target in ('worker', 'gpu-server-1:claude:worker', worker):
            result, ran = self.run_cli('claude', 'resume', target)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(ran['argv'][-2:], ['--resume', worker], target)
        result, ran = self.run_cli('claude', 'resume', 'worker')
        self.assertIn('now shows as "boss"', result.stderr)
        # "boss" is not that session's name for agent-link, even though Claude Code shows it so.
        result, ran = self.run_cli('claude', 'resume', 'boss')
        self.assertEqual((result.returncode, ran), (1, None))
        self.assertIn('agent-link claude resume worker', result.stderr)
        past = time.time() - 3600
        os.utime(self.transcript(boss, 'boss', self.work), (past, past))  # the real boss, older than the other
        result, ran = self.run_cli('claude', 'resume', 'boss')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(ran['argv'][-2:], ['--resume', boss])
        self.assertIn('registered as gpu-server-1:claude:worker', result.stderr)

    def codex_thread(self, thread, title, cwd):
        rollout = self.root / 'codex/sessions/2026/11/02' / f'rollout-2026-11-02T10-00-00-{thread}.jsonl'
        rollout.parent.mkdir(parents=True, exist_ok=True)
        rollout.write_text(json.dumps({'type': 'session_meta', 'payload': {'id': thread, 'cwd': str(cwd)}}) + '\n')
        with open(self.root / 'codex/session_index.jsonl', 'a') as index:
            index.write(json.dumps({'id': thread, 'thread_name': title}) + '\n')

    def test_codex_opens_on_the_app_server_daemon_without_config_overrides(self):
        # An override makes Codex run its own engine, where nothing outside can stop a turn.
        thread = '01a19a66-0c39-7fc2-a63e-6d7604dcebb9'
        self.codex_thread(thread, 'trainer', self.work)
        (self.root / 'daemon').touch()
        result, ran = self.run_cli('codex', 'resume', 'trainer', '--', '--model', 'gpt-5')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(ran['argv'], ['resume', thread, '--model', 'gpt-5'])
        self.assertIn('stops the turn', result.stderr)
        _, ran = self.run_cli('codex', 'resume')
        self.assertEqual(ran['argv'], ['resume'])

    def test_codex_on_the_daemon_is_registered_by_a_helper_and_may_join_a_thread_the_daemon_holds(self):
        from unittest import mock
        from agent_link import cli, codex_app
        thread = '33333333-0000-0000-0000-000000000000'
        held = codex_app.CodexAppError('open in another app')
        os.environ['CODEX_HOME'] = str(self.root / 'codex')
        try:
            with mock.patch.object(codex_app, 'create_named_thread', return_value=thread), \
                    mock.patch.object(cli, 'launch') as launch, mock.patch.object(cli.shutil, 'which', return_value='codex'), \
                    mock.patch.object(cli.service, 'alive', return_value=False), \
                    mock.patch.object(cli, 'codex_daemon_ready', return_value=True), \
                    mock.patch.object(cli, 'register_in_background') as helper, \
                    mock.patch.object(cli.os, 'chdir'), \
                    mock.patch.object(codex_app, 'check_thread_available', side_effect=held), \
                    mock.patch.object(codex_app, 'thread_loaded', return_value=True) as loaded:
                cli.agent_link(['codex', 'register', 'trainer'])
                self.assertEqual(launch.call_args.args[0], ['codex', 'resume', thread])
                helper.assert_called_once_with(thread, 'trainer')
                self.codex_thread(thread, 'trainer', self.work)
                cli.agent_link(['codex', 'resume', 'trainer'])
                self.assertEqual(helper.call_args.args, (thread, ''))  # its /rename name, or the one it had
                loaded.return_value = False  # another app holds it, not the daemon
                with self.assertRaisesRegex(SystemExit, 'open in another app'):
                    cli.agent_link(['codex', 'resume', 'trainer'])
        finally:
            del os.environ['CODEX_HOME']

    def test_codex_resume_by_name_passes_the_thread_to_the_mcp_server(self):
        # Without the daemon (an older Codex): the session runs its own engine and gets the hints as overrides.
        thread = '01a19a66-0c39-7fc2-a63e-6d7604dcebb9'
        self.codex_thread(thread, 'trainer', self.work)
        result, ran = self.run_cli('codex', 'resume', 'trainer', '--', '--model', 'gpt-5')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('wait for the running turn to end', result.stderr)
        self.assertEqual(ran['argv'], ['-c', 'mcp_servers.agent-link.env.AGENT_LINK_REGISTER="1"',
                                       '-c', f'mcp_servers.agent-link.env.AGENT_LINK_THREAD="{thread}"',
                                       'resume', thread, '--model', 'gpt-5'])
        self.assertEqual(ran['cwd'], str(self.work))
        _, ran = self.run_cli('codex', '--resume', thread)
        self.assertEqual(ran['argv'][-2:], ['resume', thread])

    def test_codex_register_creates_a_named_thread_and_opens_it(self):
        from unittest import mock
        from agent_link import cli, codex_app
        thread = '33333333-0000-0000-0000-000000000000'
        os.environ['CODEX_HOME'] = str(self.root / 'codex')
        try:
            with mock.patch.object(codex_app, 'create_named_thread', return_value=thread) as create, \
                    mock.patch.object(cli, 'launch') as launch, mock.patch.object(cli.shutil, 'which', return_value='codex'), \
                    mock.patch.object(cli, 'codex_daemon_ready', return_value=False), \
                    mock.patch.object(cli.service, 'alive', return_value=False):
                cli.agent_link(['codex', 'register', 'trainer'])
            self.assertEqual(create.call_args.args[0], 'trainer')
            argv = launch.call_args.args[0]
            self.assertEqual(argv[-2:], ['resume', thread])
            self.assertIn('mcp_servers.agent-link.env.AGENT_LINK_REGISTER="trainer"', argv)
            self.assertIn(f'mcp_servers.agent-link.env.AGENT_LINK_THREAD="{thread}"', argv)
            self.assertEqual(launch.call_args.kwargs['name'], 'trainer')
            self.codex_thread(thread, 'trainer', self.work)
            with self.assertRaisesRegex(SystemExit, 'already exists'), mock.patch.object(cli.shutil, 'which', return_value='codex'):
                cli.agent_link(['codex', 'register', 'trainer'])
        finally:
            del os.environ['CODEX_HOME']

    def test_codex_last_picks_this_folders_newest_thread_and_picker_has_none(self):
        self.codex_thread('22222222-0000-0000-0000-000000000000', 'elsewhere', self.root)
        result, ran = self.run_cli('codex', 'last')
        self.assertEqual(ran['argv'][-2:], ['resume', '22222222-0000-0000-0000-000000000000'])
        _, ran = self.run_cli('codex', 'resume')
        self.assertEqual(ran['argv'], ['-c', 'mcp_servers.agent-link.env.AGENT_LINK_REGISTER="1"', 'resume'])
        result, ran = self.run_cli('codex', 'resume', 'nobody')
        self.assertEqual((result.returncode, ran), (1, None))

    def test_unknown_name_and_mixing_with_subcommands_are_errors(self):
        result, ran = self.run_cli('--resume', 'nobody')
        self.assertEqual((result.returncode, ran), (1, None))
        self.assertIn('No Claude session named "nobody"', result.stderr)
        result, _ = self.run_cli('--resume', 'x', 'status')
        self.assertNotEqual(result.returncode, 0)


class UpdateTests(unittest.TestCase):
    def test_server_command_runs_in_the_clone_of_its_paired_path(self):
        from agent_link.cli import installed_version, remote_update_command
        command = remote_update_command('/srv/a b/agent-link/.venv/bin/agent-link')
        self.assertTrue(command.startswith("cd '/srv/a b/agent-link' && git pull --ff-only && ./setup.sh && "
                                           ".venv/bin/agent-link up >/dev/null"))
        self.assertEqual(installed_version('[1/4] x\n[2/4] installed agent-link 0.7.0\n[3/4] y'), '0.7.0')
        self.assertIsNone(installed_version('nothing here'))

    def test_dry_run_only_prints_the_plan(self):
        with tempfile.TemporaryDirectory(prefix='al-') as state:
            env = {**os.environ, 'AGENT_HUB_STATE': state}
            result = subprocess.run([sys.executable, '-m', 'agent_link', 'update', '--dry-run'], env=env,
                                    capture_output=True, text=True, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('would run: git -C', result.stdout)
            self.assertIn('setup.sh', result.stdout)
            self.assertNotIn('installed', result.stdout)

    def test_retired_config_keys_still_load(self):
        from agent_link.state import Config
        with tempfile.TemporaryDirectory() as root:
            Path(root, 'config.toml').write_text('mirror_local_metadata = false\nmax_hops = 2\n')
            self.assertEqual(Config.load(root).max_hops, 2)


FAKE_APP_SERVER = r'''
import json, struct, sys
read, write = sys.stdin.buffer.read, sys.stdout.buffer.write
head = b''
while not head.endswith(b'\r\n\r\n'):
    head += read(1)
write(b'HTTP/1.1 101 Switching Protocols\r\nupgrade: websocket\r\nconnection: Upgrade\r\n\r\n')
sys.stdout.flush()

def send(obj):
    data = json.dumps(obj).encode()
    write(bytes([0x81, len(data)]) if len(data) < 126 else bytes([0x81, 126]) + struct.pack('>H', len(data)))
    write(data)
    sys.stdout.flush()

calls = []
reads = 0
while True:
    first = read(2)
    if len(first) < 2:
        break
    size = first[1] & 0x7f
    if size == 126:
        size = struct.unpack('>H', read(2))[0]
    mask = read(4)
    message = json.loads(bytes(b ^ mask[i % 4] for i, b in enumerate(read(size))))
    calls.append(message)
    open(sys.argv[1], 'w').write(json.dumps(calls))
    if 'id' not in message:
        continue
    send({'method': 'thread/started', 'params': {}})  # a notification first: it must be skipped
    if message['method'] == 'thread/name/set' and message['params']['name'] == 'refused':
        send({'id': message['id'], 'error': {'message': 'name rejected'}})
    elif message['method'] == 'thread/start':
        send({'id': message['id'], 'result': {'thread': {'id': 'thread-1'}}})
    elif message['method'] == 'thread/read':
        reads += 1
        send({'id': message['id'], 'result': {'thread': {
            'status': {'type': 'idle' if reads == 1 else 'notLoaded'}}}})
    else:
        send({'id': message['id'], 'result': {}})
'''


class CodexAppTests(unittest.TestCase):
    def test_creates_and_names_a_thread_over_the_app_server_websocket(self):
        from agent_link.codex_app import CodexAppError, create_named_thread
        with tempfile.TemporaryDirectory() as root:
            fake, log, server = Path(root, 'codex'), Path(root, 'calls.json'), Path(root, 'server.py')
            server.write_text(FAKE_APP_SERVER)
            fake.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(server))} {shlex.quote(str(log))}\n')
            fake.chmod(0o755)
            self.assertEqual(create_named_thread('trainer', '/work', executable=str(fake)), 'thread-1')
            calls = json.loads(log.read_text())
            self.assertEqual([c['method'] for c in calls], ['initialize', 'initialized', 'thread/start',
                             'thread/name/set', 'thread/unsubscribe', 'thread/read', 'thread/read'])
            self.assertEqual(calls[2]['params'], {'cwd': '/work', 'config': {'thread_unload_delay_secs': 0}})
            self.assertEqual(calls[3]['params'], {'threadId': 'thread-1', 'name': 'trainer'})
            self.assertEqual(calls[4]['params'], {'threadId': 'thread-1'})
            with self.assertRaisesRegex(CodexAppError, 'name rejected'):
                create_named_thread('refused', '/work', executable=str(fake))
            self.assertEqual([c['method'] for c in json.loads(log.read_text())][-3:],
                             ['thread/unsubscribe', 'thread/read', 'thread/read'])
            with self.assertRaisesRegex(CodexAppError, 'codex app-server daemon start'):
                create_named_thread('x', '/work', executable='false')

    def daemon(self, status='idle', turn=None, known=True):
        """An app-server daemon with one thread: its calls, and a class to use in place of AppServer."""
        from agent_link.codex_app import AppServer, CodexAppError
        state = {'status': status, 'turn': turn, 'calls': [], 'opened': 0}

        class Daemon(AppServer):
            def __init__(self, *args):
                state['opened'] += 1
                if state.get('down'):
                    raise CodexAppError('cannot reach the Codex app-server daemon')

            def close(self):
                pass

            def call(self, method, params):
                state['calls'].append((method, params))
                if method == 'thread/read':
                    if not known:
                        raise CodexAppError('thread/read: thread not loaded')
                    return {'thread': {'status': {'type': state['status']}}}
                if method == 'thread/turns/list':
                    return {'data': [{'id': state['turn'], 'status': 'inProgress'}] if state['turn'] else
                            [{'id': 'old', 'status': 'completed'}]}
                if method == 'turn/interrupt':
                    if state.get('ended'):
                        raise CodexAppError('turn/interrupt: no active turn')
                    state.update(status='idle', turn=None)
                return state.get('answer', {})
        return state, Daemon

    def test_a_request_stops_the_running_turn_and_starts_its_own(self):
        from unittest import mock
        from agent_link import codex_app
        thread = '01a19a66-0c39-7fc2-a63e-6d7604dcebb9'
        start = {'threadId': thread, 'input': [{'type': 'text', 'text': 'stop that'}]}
        state, daemon = self.daemon('active', 'turn-7')
        with mock.patch.object(codex_app, 'AppServer', daemon):
            self.assertEqual(codex_app.start_turn(thread, 'stop that', True), 'interrupted')
        self.assertEqual([c for c in state['calls'] if c[0].startswith('turn/')],
                         [('turn/interrupt', {'threadId': thread, 'turnId': 'turn-7'}), ('turn/start', start)])
        # The turn ended by itself between the look and the interrupt: the message still starts.
        state, daemon = self.daemon('active', 'turn-7')
        state['ended'] = True
        with mock.patch.object(codex_app, 'AppServer', daemon), mock.patch.object(daemon, 'wait_idle'):
            self.assertEqual(codex_app.start_turn(thread, 'stop that', True), 'interrupted')
        self.assertEqual(state['calls'][-1], ('turn/start', start))

    def test_an_idle_thread_starts_at_once_and_a_reply_never_interrupts(self):
        from unittest import mock
        from agent_link import codex_app
        thread = '01a19a66-0c39-7fc2-a63e-6d7604dcebb9'
        for urgent in (True, False):
            state, daemon = self.daemon('idle')
            with mock.patch.object(codex_app, 'AppServer', daemon):
                self.assertEqual(codex_app.start_turn(thread, 'hello', urgent), 'started')
            self.assertEqual([c[0] for c in state['calls']], ['thread/read', 'turn/start'])
        state, daemon = self.daemon('active', 'turn-7')
        with mock.patch.object(codex_app, 'AppServer', daemon):
            self.assertIsNone(codex_app.start_turn(thread, 'an answer', False))  # `codex queue`: after the turn
        self.assertNotIn('turn/interrupt', [c[0] for c in state['calls']])
        self.assertNotIn('turn/start', [c[0] for c in state['calls']])

    def test_a_thread_the_daemon_does_not_run_is_left_to_the_queue(self):
        from unittest import mock
        from agent_link import codex_app
        thread = '01a19a66-0c39-7fc2-a63e-6d7604dcebb9'
        for options in ({'status': 'notLoaded'}, {'known': False}, {'status': 'systemError'}):
            state, daemon = self.daemon(**options)
            with mock.patch.object(codex_app, 'AppServer', daemon):
                self.assertIsNone(codex_app.start_turn(thread, 'hello', True))
                self.assertFalse(codex_app.thread_loaded(thread) if options != {'status': 'systemError'} else False)
            self.assertEqual({c[0] for c in state['calls']}, {'thread/read'})
        state, daemon = self.daemon()
        with mock.patch.object(codex_app, 'AppServer', daemon):
            self.assertIsNone(codex_app.start_turn('trainer', 'hello', True))  # a /rename name, not a thread ID
            self.assertTrue(codex_app.thread_loaded(thread))
        self.assertEqual(len(state['calls']), 1)

    def test_the_helper_registers_the_session_once_its_thread_is_open(self):
        from unittest import mock
        from agent_link import codex_app
        thread = '01a19a66-0c39-7fc2-a63e-6d7604dcebb9'
        state, daemon = self.daemon('notLoaded')

        def opened(seconds):  # the terminal opens the thread while the helper waits
            state['status'] = 'idle'
        with mock.patch.object(codex_app, 'AppServer', daemon), mock.patch.object(codex_app.time, 'sleep', opened):
            self.assertTrue(codex_app.register_when_open(thread, 'trainer'))
        self.assertEqual(state['calls'][-1], ('mcpServer/tool/call', {
            'threadId': thread, 'server': 'agent-link', 'tool': 'register',
            'arguments': {'thread_id': thread, 'name': 'trainer'}}))
        state, daemon = self.daemon('idle')
        state['answer'] = {'isError': True, 'content': []}  # no /rename name and none registered before
        with mock.patch.object(codex_app, 'AppServer', daemon):
            self.assertFalse(codex_app.register_when_open(thread))
        self.assertEqual(state['calls'][-1][1]['arguments'], {'thread_id': thread})
        state, daemon = self.daemon()
        state['down'] = True
        with mock.patch.object(codex_app, 'AppServer', daemon), mock.patch.object(codex_app.time, 'sleep'):
            self.assertFalse(codex_app.register_when_open(thread))
        self.assertEqual(state['opened'], 10)  # gives up instead of trying for minutes

    def test_release_times_out_if_thread_stays_loaded(self):
        from unittest import mock
        from agent_link.codex_app import AppServer, CodexAppError
        server = object.__new__(AppServer)
        server.timeout = 0
        server.call = mock.Mock(return_value={'thread': {'status': {'type': 'idle'}}})
        with self.assertRaisesRegex(CodexAppError, 'still loaded'):
            server.release_thread('thread-1')

    def test_read_times_out_if_server_stops_responding(self):
        from agent_link.codex_app import AppServer, CodexAppError
        server = object.__new__(AppServer)
        server.timeout = 0.05
        server.process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(10)'],
                                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            with self.assertRaisesRegex(CodexAppError, 'timed out'):
                server._read(1)
        finally:
            server.close()


class InstallTests(unittest.TestCase):
    """scripts/install.py from a shell without the CLIs on PATH, as `agent-link update` runs it over SSH."""

    def install(self, home):
        empty = Path(home, 'empty')
        empty.mkdir(exist_ok=True)
        env = {'HOME': str(home), 'PATH': str(empty)}
        script = Path(__file__).resolve().parents[1] / 'scripts' / 'install.py'
        return subprocess.run([sys.executable, str(script), '--replace'], env=env, capture_output=True, text=True, timeout=60)

    def hook_timeouts(self, home):
        settings = json.loads(Path(home, '.claude', 'settings.json').read_text())
        return [hook['timeout'] for event in ('SessionStart', 'Stop') for entry in settings['hooks'][event]
                for hook in entry['hooks']]

    def test_finds_claude_in_its_usual_folder_when_path_lacks_it(self):
        from agent_link import claude_hooks
        with tempfile.TemporaryDirectory() as home:
            fake = Path(home, '.local', 'bin', 'claude')
            fake.parent.mkdir(parents=True)
            fake.write_text(f'#!{sys.executable}\nimport sys\n'
                            f'open({str(Path(home, "calls"))!r}, "a").write(" ".join(sys.argv[1:]) + "\\n")\n'
                            'if sys.argv[1:3] == ["mcp", "get"]:\n    sys.exit(1)\n'
                            'if "--json" in sys.argv:\n    print("[]")\n')
            fake.chmod(0o755)
            result = self.install(home)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertNotIn('skip claude', result.stdout)
            self.assertIn('mcp add --scope user agent-link', Path(home, 'calls').read_text())
            self.assertTrue(Path(home, '.claude', 'skills', 'agent-link', 'SKILL.md').exists())
            self.assertEqual(self.hook_timeouts(home), [claude_hooks.TIMEOUT] * 2)
            self.assertIn('skip codex', result.stdout)  # neither the command nor ~/.codex: not used here

    def test_refreshes_the_hook_and_the_skill_even_without_the_cli(self):
        from agent_link import claude_hooks
        with tempfile.TemporaryDirectory() as home:
            settings = Path(home, '.claude', 'settings.json')
            claude_hooks.install(settings)
            stale = json.loads(settings.read_text())
            for event in ('SessionStart', 'Stop'):
                stale['hooks'][event][0]['hooks'][0]['timeout'] = 7 * 24 * 3600  # installed by an older version
            settings.write_text(json.dumps(stale))
            result = self.install(home)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn('note: `claude` is not on PATH', result.stdout)
            self.assertEqual(self.hook_timeouts(home), [claude_hooks.TIMEOUT] * 2)
            self.assertTrue(Path(home, '.claude', 'skills', 'agent-link', 'SKILL.md').exists())
