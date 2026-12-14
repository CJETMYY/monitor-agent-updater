"""Prepare an updater for manual installation; never publish automatically."""
import hashlib
from pathlib import Path

import updater as app

REPO = 'CJETMYY/monitor-agent-updater'


def build():
    app.version(app.VERSION)
    root = Path(__file__).resolve().parent
    data = (root / 'updater.py').read_bytes()
    output = root / 'dist' / ('v' + app.VERSION)
    output.mkdir(parents=True, exist_ok=True)
    (output / 'updater.py').write_bytes(data)
    digest = hashlib.sha256(data).hexdigest()
    url = f'https://github.com/{REPO}/releases/download/v{app.VERSION}/updater.py'
    print(f'v{app.VERSION}  SHA-256: {digest}')
    print(f'''sudo sh -ec 'd=$(mktemp -d); trap "rm -rf -- $d" EXIT; cd "$d"; curl --proto "=https" --proto-redir "=https" -fsSL "{url}" -o updater.py; echo "{digest}  updater.py" | sha256sum -c -; /usr/bin/python3 -I updater.py install' ''')


if __name__ == '__main__':
    build()
