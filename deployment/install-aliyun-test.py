#!/usr/bin/python3 -B
"""One-time reviewed setup. Must be installed by admin; never run by Actions.

Requires --apply-reviewed-setup. The currently served website bytes stay identical.
"""
import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from urllib.request import Request, urlopen

BASE = Path('/var/www/djjxzn')
OLD = BASE / 'releases/458e024-riverside-video-20261022'
CURRENT = BASE / 'current'
CONF = Path('/etc/nginx/conf.d/djjxzn-test-domain.conf')
IP_CONF = Path('/etc/nginx/conf.d/djjxzn-test.conf')
RECEIVER = Path('/usr/local/bin/jiaxiang-test-upload')
HELPER = Path('/usr/local/sbin/jiaxiang-test-release')
POLICY = Path('/etc/jiaxiang-test-videos.json')
SUDOERS = Path('/etc/sudoers.d/jiaxiang-test-release')
STATE = Path('/var/lib/jiaxiang-test-release')


def write_file(path, data, mode):
    temporary = path.with_name('.' + path.name + '-' + uuid.uuid4().hex)
    try:
        with temporary.open('xb') as output:
            output.write(data)
        temporary.chmod(mode)
        os.chown(temporary, 0, 0)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply-reviewed-setup', action='store_true', required=True)
    parser.parse_args()
    if os.geteuid() != 0:
        raise ValueError('Run the reviewed installer as admin with sudo')
    os.umask(0o022)
    for path in (CURRENT, HELPER, POLICY, SUDOERS, STATE):
        if path.exists() or path.is_symlink():
            raise ValueError('Refusing to overwrite an existing setup path: ' + str(path))
    source = Path(__file__).resolve().parent
    source_names = ('aliyun-test-receiver.py', 'aliyun-test-release.py', 'aliyun-test-videos.json')
    content = {name: (source / name).read_bytes().replace(b'\r\n', b'\n') for name in source_names}
    for name in source_names[:2]:
        compile(content[name], name, 'exec')
    policy = json.loads(content['aliyun-test-videos.json'])
    if policy['base_url'] != 'https://test.djjxzn.cn/media/videos/' or len(policy['videos']) != 6:
        raise ValueError('Unexpected video policy')
    for row in policy['videos']:
        if not re.fullmatch('[a-z0-9-]+\\.mp4', row['filename']):
            raise ValueError('Invalid media filename')
        media = Path('/var/www/djjxzn-media') / row['filename']
        if not media.is_file() or media.is_symlink() or media.stat().st_size != row['bytes']:
            raise ValueError('Existing media verification failed')
    old_conf, old_receiver = CONF.read_bytes(), RECEIVER.read_bytes()
    needle = ('root ' + str(OLD) + ';').encode()
    if old_conf.count(needle) != 1 or not OLD.is_dir():
        raise ValueError('Test configuration differs from the reviewed baseline')
    ip_hash = hashlib.sha256(IP_CONF.read_bytes()).hexdigest()
    page_hash = hashlib.sha256((OLD / 'index.html').read_bytes()).hexdigest()
    sudoers = b'jiaxiang-deploy ALL=(root) NOPASSWD: /usr/local/sbin/jiaxiang-test-release ""\n'
    backup = Path('/var/backups') / ('jiaxiang-test-setup-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:8])
    backup.mkdir(mode=0o700)
    (backup / 'nginx.conf').write_bytes(old_conf)
    (backup / 'receiver.py').write_bytes(old_receiver)
    (backup / 'sudoers').write_bytes(sudoers)
    subprocess.run(['/usr/sbin/visudo', '-cf', str(backup / 'sudoers')], check=True)
    subprocess.run(['/usr/sbin/nginx', '-t'], check=True)
    created = []
    try:
        STATE.mkdir(mode=0o700)
        write_file(HELPER, content['aliyun-test-release.py'], 0o755)
        created.append(HELPER)
        write_file(POLICY, content['aliyun-test-videos.json'], 0o644)
        created.append(POLICY)
        write_file(SUDOERS, sudoers, 0o440)
        created.append(SUDOERS)
        CURRENT.symlink_to(OLD, target_is_directory=True)
        created.append(CURRENT)
        write_file(CONF, old_conf.replace(needle, ('root ' + str(CURRENT) + ';').encode()), 0o644)
        subprocess.run(['/usr/sbin/nginx', '-t'], check=True)
        subprocess.run(['/usr/bin/systemctl', 'reload', 'nginx'], check=True)
        url = 'https://test.djjxzn.cn/index.html?setup-check=' + uuid.uuid4().hex
        with urlopen(Request(url, headers={'Cache-Control': 'no-cache'}), timeout=25) as response:
            if response.status != 200 or response.url != url or hashlib.sha256(response.read()).hexdigest() != page_hash:
                raise ValueError('Existing test page changed during setup')
        if hashlib.sha256(IP_CONF.read_bytes()).hexdigest() != ip_hash:
            raise ValueError('IP-site configuration unexpectedly changed')
        # Expose the publish command only after the unchanged website is verified.
        write_file(RECEIVER, content['aliyun-test-receiver.py'], 0o755)
        subprocess.run(['/usr/sbin/sshd', '-t'], check=True)
        print(json.dumps({'setup': 'ready', 'website_version_changed': False,
                          'scope': 'test.djjxzn.cn only', 'backup': str(backup)}))
    except BaseException:
        write_file(RECEIVER, old_receiver, 0o755)
        write_file(CONF, old_conf, 0o644)
        subprocess.run(['/usr/sbin/nginx', '-t'], check=True)
        subprocess.run(['/usr/bin/systemctl', 'reload', 'nginx'], check=True)
        # Only exact files/link created by this setup are removed, never recursively.
        for path in reversed(created):
            path.unlink(missing_ok=True)
        if STATE.is_dir() and not any(STATE.iterdir()):
            STATE.rmdir()
        raise


if __name__ == '__main__':
    main()
