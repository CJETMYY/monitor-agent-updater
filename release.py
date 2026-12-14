"""Build and verify a release locally. Never upload, commit, or print the private key."""
import argparse
from pathlib import Path
import subprocess

import updater as app


def build(key):
    app.version(app.VERSION)
    root = Path(__file__).resolve().parent
    if key.resolve().is_relative_to(root):
        raise ValueError('keep the signing key outside the repository')
    source = root / 'updater.py'
    data = source.read_bytes()
    signature = subprocess.check_output(['openssl', 'pkeyutl', '-sign', '-rawin',
                                         '-inkey', key, '-in', source])
    app.verify(data, signature, app.RELEASE_KEY)
    output = root / 'dist'
    output.mkdir(exist_ok=True)
    (output / 'updater.py').write_bytes(data)
    (output / 'updater.py.sig').write_bytes(signature)
    digest = app.hashlib.sha256(data).hexdigest()
    url = f'https://github.com/{app.REPO}/releases/download/v{app.VERSION}/updater.py'
    print(f'v{app.VERSION}  SHA-256: {digest}')
    print(f'''sudo sh -ec 'd=$(mktemp -d); trap "rm -rf -- $d" EXIT; cd "$d"; curl --proto "=https" --proto-redir "=https" -fsSL "{url}" -o updater.py; echo "{digest}  updater.py" | sha256sum -c -; /usr/bin/python3 -I updater.py install' ''')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('key', type=Path)
    build(parser.parse_args().key)
