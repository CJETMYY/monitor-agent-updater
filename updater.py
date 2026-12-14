#!/usr/bin/python3 -I
"""Independent, signature-checked updates for an existing monitor-probe Agent."""
import argparse
import ast
from contextlib import closing
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

VERSION = '0.1.0'
REPO = 'CJETMYY/monitor-agent-updater'
AGENT_REPO = 'monitor-probe/agent'
AGENT_KEY = b'''-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEAmnxeKfh5WgpyEj7h8GqTQfKVNNvChbmrvuagBtxl7u8=
-----END PUBLIC KEY-----
'''
RELEASE_KEY = b'''-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEALhp5ScnAdrdHlUSIPjLOdauMludU1vD4iLBOtYUamRA=
-----END PUBLIC KEY-----
'''
AGENT = Path('/opt/monitor/monitor-agent')
PROGRAM = Path('/usr/local/lib/monitor-agent-updater/updater.py')
STATE = Path('/var/lib/monitor-agent-updater')
UNITS = Path('/etc/systemd/system')
NAME = 'monitor-agent-updater'


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def version(value):
    require(re.fullmatch(r'[0-9]{1,8}\.[0-9]{1,8}\.[0-9]{1,8}', value), 'invalid stable version')
    return tuple(map(int, value.split('.')))


def run(*args):
    return subprocess.run(args, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                          timeout=45, check=True, text=True).stdout.strip()


def atomic(path, data, mode=0o600):
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        staged = Path(tmp) / 'new'
        with staged.open('wb') as f:
            f.write(data)
            f.flush()
            os.fchmod(f.fileno(), mode)
            os.fsync(f.fileno())
        os.replace(staged, path)


def get(url, limit):
    req = urllib.request.Request(url, headers={'User-Agent': f'{NAME}/{VERSION}'})
    with urllib.request.urlopen(req, timeout=30) as resp:
        require(resp.geturl().startswith('https://'), 'non-HTTPS response')
        data = resp.read(limit + 1)
    require(0 < len(data) <= limit, 'invalid download size')
    return data


def latest(repo):
    release = json.loads(get(f'https://api.github.com/repos/{repo}/releases/latest', 1 << 20))
    require(not release['draft'] and not release['prerelease'], 'not a stable release')
    tag = release['tag_name']
    require(tag.startswith('v'), 'unexpected release tag')
    version(tag[1:])
    return tag[1:]


def asset(repo, target, name, limit):
    version(target)
    return get(f'https://github.com/{repo}/releases/download/v{target}/{name}', limit)


def verify(data, signature, key):
    require(len(signature) == 64, 'invalid signature size')
    with tempfile.TemporaryDirectory() as tmp:
        d = Path(tmp)
        (d / 'key').write_bytes(key)
        (d / 'sig').write_bytes(signature)
        (d / 'payload').write_bytes(data)
        run('openssl', 'pkeyutl', '-verify', '-pubin', '-inkey', d / 'key',
            '-rawin', '-in', d / 'payload', '-sigfile', d / 'sig')


def agent_version(path):
    # The official Agent prints its version on stderr and exits 2 for -h.
    for entry in (path.parent, path):
        info = entry.lstat()
        require(info.st_uid == os.geteuid() and not entry.is_symlink() and not info.st_mode & 0o022,
                'unsafe Agent path ownership or permissions')
    result = subprocess.run([path, '-h'], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            timeout=5, text=True)
    require(result.returncode in (0, 2) and result.stdout, 'Agent version probe failed')
    first = result.stdout.splitlines()[0]
    require(first.startswith('monitor-agent '), 'unexpected executable')
    value = first.split(' ', 1)[1]
    version(value)
    return value


def agent_asset(target):
    arch = platform.machine()
    machine = {'x86_64': 62, 'aarch64': 183}[arch]
    name = f'monitor-agent-{arch}-unknown-linux-musl'
    sums = asset(AGENT_REPO, target, 'sha256sums.txt', 65536).decode('ascii')
    hashes = re.findall(r'^([0-9a-f]{64}) +\*?' + re.escape(name) + '$', sums, re.M)
    data = asset(AGENT_REPO, target, name, 32 << 20)
    require(hashes == [hashlib.sha256(data).hexdigest()], 'SHA-256 mismatch')
    require(data[:6] == b'\x7fELF\x02\x01' and int.from_bytes(data[18:20], 'little') == machine,
            'unexpected ELF architecture')
    verify(data, asset(AGENT_REPO, target, name + '.sig', 64), AGENT_KEY)
    return data


def service_property(prop):
    return run('systemctl', 'show', 'monitor-agent.service', '--value', '-p', prop)


def restart_and_validate():
    run('systemctl', 'restart', 'monitor-agent.service')
    invocation = service_property('InvocationID')
    require(re.fullmatch('[a-f0-9]{32}', invocation), 'missing service invocation')
    for _ in range(30):
        time.sleep(1)
        require(service_property('InvocationID') == invocation and service_property('ActiveState') == 'active',
                'Agent stopped or restarted')
        lines = run('journalctl', '-q', '-b', f'_SYSTEMD_INVOCATION_ID={invocation}',
                    '--no-pager', '-o', 'cat', '-n', '50')
        if 'connected to ' in lines:
            return
    raise RuntimeError('Agent did not reconnect to Hub')


def restore(backup):
    os.replace(backup, AGENT)
    run('systemctl', 'restart', 'monitor-agent.service')
    print('Previous Agent restored')


def upgrade_agent():
    backup = AGENT.with_name('.monitor-agent.updater-previous')
    if backup.exists():
        agent_version(backup)
        restore(backup)
        raise RuntimeError('recovered interrupted upgrade')
    current = agent_version(AGENT)
    target = latest(AGENT_REPO)
    print(f'Agent {current}, upstream {target}')
    if version(target) <= version(current):
        return
    require(service_property('ActiveState') == 'active', 'not starting a stopped Agent')
    data = agent_asset(target)
    with tempfile.TemporaryDirectory(dir=AGENT.parent) as tmp:
        staged = Path(tmp) / 'agent'
        atomic(staged, data, 0o755)
        require(agent_version(staged) == target, 'signed binary version mismatch')
        atomic(backup, AGENT.read_bytes(), 0o755)
        try:
            os.replace(staged, AGENT)
            restart_and_validate()
            require(AGENT.read_bytes() == data, 'installed Agent changed')
        except BaseException:
            restore(backup)
            raise
        backup.unlink()
    print(f'Agent upgraded to {target}')


def upgrade_self():
    target = latest(REPO)
    if version(target) <= version(VERSION):
        return
    data = asset(REPO, target, 'updater.py', 256 << 10)
    verify(data, asset(REPO, target, 'updater.py.sig', 64), RELEASE_KEY)
    compile(data, 'updater.py', 'exec')
    versions = [ast.literal_eval(n.value) for n in ast.parse(data).body if isinstance(n, ast.Assign)
                and any(isinstance(t, ast.Name) and t.id == 'VERSION' for t in n.targets)]
    require(versions == [target], 'signed updater version mismatch')
    with tempfile.TemporaryDirectory(dir=PROGRAM.parent) as tmp:
        staged = Path(tmp) / 'updater.py'
        atomic(staged, data, 0o755)
        require(run(sys.executable, '-I', staged, '--version') == target, 'updater smoke test failed')
        os.replace(staged, PROGRAM)
    print(f'Updater {target} installed for next run')


def telegram(token, chat, text):
    require(re.fullmatch(r'[0-9]+:[a-zA-Z0-9_-]+', token) and chat, 'missing Telegram settings')
    request = urllib.request.Request('https://api.telegram.org/bot' + token + '/sendMessage',
                                     data=json.dumps({'chat_id': chat, 'text': text}).encode(),
                                     headers={'Content-Type': 'application/json'})
    # Do not follow redirects or log exceptions containing the Bot URL.
    try:
        opener = urllib.request.build_opener(NoRedirect)
        with opener.open(request, timeout=15) as response:
            require(json.load(response).get('ok') is True, 'not accepted')
    except Exception:
        raise RuntimeError('Telegram delivery failed') from None


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def snapshot(rows, target, now):
    problems, lines = [], []
    for node_id, name, reported, seen in rows:
        reported = (reported or '').removeprefix('v')
        if not seen or not 0 <= now - seen <= 600:
            status = '近期未上报'
        elif reported != target:
            status = '上报 v' + reported if re.fullmatch(r'[0-9.]{1,26}', reported) else '版本未知'
        else:
            continue
        problems.append([node_id, status])
        lines.append(' · '.join([' '.join(name.split())[:60], status]))
    ok = len(rows) - len(problems)
    title = '极简探针 Agent 版本汇总' if not problems else '极简探针 Agent 版本待确认'
    text = f'{title}\n目标 v{target} · 近期上报匹配 {ok}/{len(rows)}'
    if lines:
        text += '\n' + '\n'.join(lines[:15])
        if len(lines) > 15:
            text += f'\n另有 {len(lines)-15} 台，请查看 Hub。'
    return {'target': target, 'problems': problems}, text


def report(db_path, test=False):
    with closing(sqlite3.connect(db_path.resolve().as_uri() + '?mode=ro', uri=True)) as db:
        db.execute('PRAGMA trusted_schema=OFF')
        db.execute('BEGIN')
        rows = db.execute('SELECT id,name,agent_version,last_seen FROM node ORDER BY id').fetchall()
        config = dict(db.execute("SELECT key,value FROM setting WHERE key IN "
                                 "('notify_telegram_token','notify_telegram_chat')"))
    require(rows, 'no nodes in Hub')
    token = config['notify_telegram_token'].strip()
    chat = config['notify_telegram_chat'].strip()
    state_file = STATE / 'report.json'
    previous = json.loads(state_file.read_bytes()) if state_file.exists() else None
    current, text = snapshot(rows, latest(AGENT_REPO), int(time.time()))
    if test:
        telegram(token, chat, '测试 · ' + text)
        return
    if previous == current:
        return
    if previous or current['problems']:
        telegram(token, chat, text)
        print('Telegram summary accepted')
    atomic(state_file, json.dumps(current).encode())


def units(action):
    name = NAME + ('-report' if action == 'report' else '')
    hour = 17 if action == 'report' else 16
    service = f'''[Unit]
Description=Monitor Agent {action}
After=network-online.target
Wants=network-online.target
StartLimitIntervalSec=2h
StartLimitBurst=3

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 -I {PROGRAM} {action}
EnvironmentFile=-/etc/default/{NAME}
UMask=0077
PrivateTmp=true
NoNewPrivileges=true
TimeoutStartSec=10min
Restart=on-failure
RestartSec=15min
'''
    timer = f'''[Unit]
Description=Daily Monitor Agent {action}

[Timer]
OnCalendar=*-*-* {hour}:00:00 UTC
RandomizedDelaySec=10min
Persistent=true

[Install]
WantedBy=timers.target
'''
    return {name + '.service': service, name + '.timer': timer}


def install(hub_db):
    agent_version(AGENT)
    require(service_property('ActiveState') == 'active', 'install and start monitor-agent first')
    if hub_db:
        require(hub_db.is_absolute() and hub_db.is_file(), 'expected absolute Hub database path')
    os.umask(0o022)
    PROGRAM.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    if PROGRAM.exists():
        installed = run(sys.executable, '-I', PROGRAM, '--version')
        require(version(installed) <= version(VERSION), 'refusing updater downgrade')
    atomic(PROGRAM, Path(__file__).read_bytes(), 0o755)
    actions = ['update']
    if hub_db:
        atomic(STATE / 'hub-path', str(hub_db.resolve()).encode())
        actions.append('report')
    timers = []
    for action in actions:
        for name, content in units(action).items():
            atomic(UNITS / name, content.encode(), 0o644)
            if name.endswith('.timer'):
                timers.append(name)
    run('systemctl', 'daemon-reload')
    run('systemctl', 'enable', '--now', *timers)
    print('Enabled:', ', '.join(timers))


def update():
    failed = []
    for job in (upgrade_agent, upgrade_self):
        try:
            job()
        except Exception as exc:
            print(job.__name__, 'failed:', safe_error(exc), file=sys.stderr)
            failed.append(job.__name__)
    require(not failed, 'update incomplete')


def safe_error(exc):
    if isinstance(exc, RuntimeError):
        return str(exc)
    if isinstance(exc, urllib.error.HTTPError):
        return f'HTTP {exc.code}'
    return type(exc).__name__


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--version', action='version', version=VERSION)
    cmd = parser.add_subparsers(dest='action', required=True)
    cmd.add_parser('install').add_argument('--hub-db', type=Path)
    cmd.add_parser('update')
    cmd.add_parser('report').add_argument('--test', action='store_true')
    args = parser.parse_args()
    require(os.geteuid() == 0, 'requires root')
    os.environ['PATH'] = '/usr/sbin:/usr/bin:/sbin:/bin'
    os.umask(0o077)
    STATE.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (STATE / 'lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if args.action == 'install':
            install(args.hub_db)
        elif args.action == 'report':
            report(Path((STATE / 'hub-path').read_text()), args.test)
        else:
            update()


if __name__ == '__main__':
    try:
        main()
    except Exception as error:
        sys.exit(safe_error(error))
