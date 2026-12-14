import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import unittest
from unittest.mock import Mock, patch

import updater as u


class UpdaterTest(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        self.agent = self.root / 'monitor-agent'
        self.program = self.root / 'updater.py'
        patched = patch.multiple(u, AGENT=self.agent, STATE=self.root, PROGRAM=self.program, UNITS=self.root)
        patched.start()
        self.addCleanup(patched.stop)
        self.old = self.binary('1.0.0')
        u.atomic(self.agent, self.old, 0o755)

    @staticmethod
    def binary(v):
        return f'#!/bin/sh\necho "monitor-agent {v}" >&2\nexit 2\n'.encode()

    def test_noop_and_downgrade(self):
        with patch.object(u, 'agent_asset') as fetch:
            for v in ['1.0.0', '0.99.0']:
                with patch.object(u, 'latest', return_value=v):
                    u.upgrade_agent()
            fetch.assert_not_called()
        self.assertEqual(self.agent.read_bytes(), self.old)

    def test_bad_tag_or_prerelease(self):
        for tag in ['v1.2.3-rc', '../bad', '1.2.3', 'v1.3.2/../../x']:
            with patch.object(u, 'get', return_value=json.dumps(dict(tag_name=tag, draft=False, prerelease=False))):
                with self.assertRaises(RuntimeError):
                    u.latest(u.AGENT_REPO)
        with patch.object(u, 'get', return_value='{"draft":false,"prerelease":true}'):
            with self.assertRaises(RuntimeError):
                u.latest(u.REPO)

    def test_target_version_required(self):
        with patch.object(u, 'latest', return_value='1.2.3'), patch.object(u, 'service_property', return_value='active'), \
             patch.object(u, 'agent_asset', return_value=self.binary('0.9.0')), patch.object(u, 'run') as run:
            with self.assertRaisesRegex(RuntimeError, 'version mismatch'):
                u.upgrade_agent()
            run.assert_not_called()
        self.assertEqual(self.agent.read_bytes(), self.old)

    def test_upgrade_and_rollback(self):
        new = self.binary('2.0.0')
        with patch.object(u, 'latest', return_value='2.0.0'), patch.object(u, 'service_property', return_value='active'), \
             patch.object(u, 'agent_asset', return_value=new), patch.object(u, 'run') as run, \
             patch.object(u, 'restart_and_validate', side_effect=[RuntimeError('not connected'), None]):
            with self.assertRaisesRegex(RuntimeError, 'not connected'):
                u.upgrade_agent()
            run.assert_called_once_with('systemctl', 'restart', 'monitor-agent.service')
            self.assertEqual(self.agent.read_bytes(), self.old)
            u.upgrade_agent()
            self.assertEqual(self.agent.read_bytes(), new)
            self.assertFalse(list(self.root.glob('.*previous')))

    def test_crash_recovery(self):
        backup = self.root / '.monitor-agent.updater-previous'
        u.atomic(backup, self.old, 0o755)
        u.atomic(self.agent, self.binary('1.2.3'), 0o755)
        with patch.object(u, 'run') as run, self.assertRaisesRegex(RuntimeError, 'interrupted'):
            u.upgrade_agent()
        run.assert_called_once()
        self.assertEqual(self.agent.read_bytes(), self.old)

    def test_invalid_hash_or_arch(self):
        name = 'monitor-agent-x86_64-unknown-linux-musl'
        data = b'not an ELF binary'
        for digest in ('0' * 64, u.hashlib.sha256(data).hexdigest()):
            with patch.object(u.platform, 'machine', return_value='x86_64'), \
                 patch.object(u, 'asset', side_effect=[f'{digest}  {name}\n'.encode(), data]), \
                 self.assertRaises(RuntimeError):
                u.agent_asset('1.2.3')

    def test_self_update_signature_and_tag(self):
        key = self.root / 'test.pem'
        subprocess.run(['openssl', 'genpkey', '-algorithm', 'ED25519', '-out', key], check=True)
        pub = subprocess.check_output(['openssl', 'pkey', '-pubout', '-in', key])
        data = Path(u.__file__).read_bytes().replace(f"VERSION = '{u.VERSION}'".encode(), b"VERSION = '9.0.0'")
        staged = self.root / 'candidate'
        staged.write_bytes(data)
        sig = subprocess.check_output(['openssl', 'pkeyutl', '-sign', '-inkey', key, '-rawin', '-in', staged])
        with self.assertRaises(subprocess.CalledProcessError):
            u.verify(data, sig, u.AGENT_KEY)
        with patch.object(u, 'RELEASE_KEY', pub):
            for v, body, err in [('9.0.0', data + b' ', subprocess.CalledProcessError),
                                 ('9.0.1', data, RuntimeError)]:
                with patch.object(u, 'latest', return_value=v), patch.object(u, 'asset', side_effect=[body, sig]), \
                     self.assertRaises(err):
                    u.upgrade_self()
                self.assertFalse(self.program.exists())
            with patch.object(u, 'latest', return_value='9.0.0'), patch.object(u, 'asset', side_effect=[data, sig]):
                u.upgrade_self()
            self.assertEqual(self.program.read_bytes(), data)

    def test_report(self):
        db = self.root / 'hub.db'
        con = sqlite3.connect(db)
        self.addCleanup(con.close)
        con.executescript('''CREATE TABLE node(id, name, agent_version, last_seen);
            INSERT INTO node VALUES (1,'one','1.2.0',1000);
            CREATE TABLE setting(key,value);
            INSERT INTO setting VALUES ('notify_telegram_token','secret'),('notify_telegram_chat','destination');''')
        state = self.root / 'report.json'
        with patch.object(u, 'latest', return_value='1.2.0'), patch.object(u.time, 'time', return_value=1100), \
             patch.object(u, 'telegram') as send:
            u.report(db)
            send.assert_not_called()
            baseline = state.read_bytes()
            con.executescript("INSERT INTO node VALUES (2,'two','1.1.0',1000),(3,'three','1.2.0',1);")
            send.side_effect = RuntimeError('unavailable')
            with self.assertRaises(RuntimeError):
                u.report(db)
            self.assertEqual(state.read_bytes(), baseline)
            send.reset_mock(side_effect=True)
            u.report(db)
            u.report(db)
            send.assert_called_once()
            token, chat, text = send.call_args.args
            self.assertEqual((token, chat), ('secret', 'destination'))
            self.assertIn('1/3', text)
            self.assertIn('近期未上报', text)
            self.assertIn('v1.1.0', text)
            self.assertNotIn('secret', state.read_text())
            con.executescript("UPDATE node SET agent_version='1.2.0',last_seen=1000; UPDATE setting SET value='new' WHERE key='notify_telegram_chat';")
            u.report(db)
            self.assertEqual(send.call_args.args[1], 'new')
            self.assertIn('3/3', send.call_args.args[2])
            self.assertEqual(send.call_count, 2)
            u.report(db, test=True)
            self.assertEqual(send.call_count, 3)

    def test_telegram_redaction(self):
        opener = Mock()
        opener.open.side_effect = OSError('https://example.invalid/123:fake')
        with patch.object(u.urllib.request, 'build_opener', return_value=opener), \
             self.assertRaisesRegex(RuntimeError, '^Telegram delivery failed$'):
            u.telegram('123:fake', '123', 'test')

    def test_install(self):
        db = self.root / 'hub.db'
        db.touch()
        with patch.object(u, 'service_property', return_value='active'), patch.object(u, 'run') as run:
            original = os.umask(0o077)
            self.addCleanup(os.umask, original)
            u.install(db)
            self.assertEqual((self.root / 'hub-path').read_text(), str(db))
            self.assertEqual(self.program.read_bytes(), Path(u.__file__).read_bytes())
            run.assert_called_with('systemctl', 'enable', '--now', u.NAME+'.timer', u.NAME+'-report.timer')


if __name__ == '__main__':
    unittest.main()
