#!/usr/bin/python3 -B
"""Reviewed admin-only receiver upgrade; does not publish pages or move media."""
import argparse
import hashlib
import importlib.machinery
import importlib.util
import json
import os
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

HELPER = Path('/usr/local/sbin/jiaxiang-test-release')
POLICY = Path('/etc/jiaxiang-test-videos.json')
STATE = Path('/var/lib/jiaxiang-test-release')
CURRENT = Path('/var/www/djjxzn/current')
OLD_HASH = '3a448fb0bbb5a0d01ccf0dbc892da1c54fa236c900910407026fa5f6120d453e'


def digest(data):
    return hashlib.sha256(data).hexdigest()


def write_atomic(data):
    temporary = HELPER.with_name('.jiaxiang-release-upgrade-' + uuid.uuid4().hex)
    try:
        with temporary.open('xb') as output:
            output.write(data)
        temporary.chmod(0o755)
        os.chown(temporary, 0, 0)
        os.replace(temporary, HELPER)
    finally:
        temporary.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--apply-reviewed-upgrade', action='store_true', required=True)
    parser.parse_args()
    if os.geteuid() != 0:
        raise ValueError('This reviewed one-time upgrade requires admin sudo')
    import fcntl
    os.umask(0o022)
    source = Path(__file__).resolve().parent
    candidate = (source / 'aliyun-test-release.py').read_bytes().replace(b'\r\n', b'\n')
    compile(candidate, 'aliyun-test-release.py', 'exec')
    old = HELPER.read_bytes()
    if digest(old) == digest(candidate):
        print(json.dumps({'upgrade': 'already-ready', 'website_published': False}))
        return
    if digest(old) != OLD_HASH:
        raise ValueError('Installed helper differs from the reviewed baseline; inspect it first')
    with (STATE / 'publish.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if HELPER.read_bytes() != old:
            raise ValueError('The helper changed while acquiring the deployment lock')
        loader = importlib.machinery.SourceFileLoader('reviewed_video_path_helper', str(source / 'aliyun-test-release.py'))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        loader.exec_module(module)
        policy = module.read_policy(POLICY)
        candidate_policy = json.loads((source / 'aliyun-test-videos.json').read_text(encoding='utf-8'))
        if policy['videos'] != candidate_policy['videos'] or policy['base_url'] != candidate_policy['base_url']:
            raise ValueError('Video files or verification target differ from the installed policy')
        active = CURRENT.resolve(strict=True)
        manifest = json.loads((active / '_deploy_manifest.json').read_text(encoding='utf-8'))
        expected = module.validate_media_urls(manifest['media_urls'], policy)
        for entry in ['index.html', 'index_renew.html']:
            parsed = module.Entry()
            parsed.feed((active / entry).read_text(encoding='utf-8'))
            if len(parsed.videos) != 6 or set(parsed.videos) != expected:
                raise ValueError('Current page is incompatible with the upgraded checker')
        watched = [active / 'index.html', active / 'index_renew.html', POLICY,
                   Path('/etc/nginx/conf.d/djjxzn-test-domain.conf'), Path('/etc/nginx/conf.d/djjxzn-test.conf')]
        before = {str(path): digest(path.read_bytes()) for path in watched}
        media = {}
        for row in policy['videos']:
            path = Path('/var/www/djjxzn-media') / row['filename']
            stat = path.stat()
            if path.is_symlink() or stat.st_size != row['bytes']:
                raise ValueError('Existing media verification failed')
            media[str(path)] = (stat.st_ino, stat.st_size, stat.st_mtime_ns)
        backup = Path('/var/backups') / ('jiaxiang-video-paths-' + datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ') + '-' + uuid.uuid4().hex[:8])
        backup.mkdir(mode=0o700)
        (backup / 'previous-helper.py').write_bytes(old)
        try:
            write_atomic(candidate)
            if CURRENT.resolve(strict=True) != active or before != {str(path): digest(path.read_bytes()) for path in watched}:
                raise ValueError('Website or policy changed during the checker upgrade')
            for name, expected_stat in media.items():
                stat = Path(name).stat()
                if (stat.st_ino, stat.st_size, stat.st_mtime_ns) != expected_stat:
                    raise ValueError('Existing video changed during the checker upgrade')
        except BaseException:
            write_atomic(old)
            raise
        print(json.dumps({'upgrade': 'ready', 'helper_sha256': digest(candidate), 'backup': str(backup),
                          'website_published': False, 'media_moved': False, 'permissions_expanded': False}))


if __name__ == '__main__':
    main()
