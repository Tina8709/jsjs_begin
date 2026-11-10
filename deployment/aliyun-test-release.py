#!/usr/bin/python3 -B
"""Root helper with fixed test-site paths. Validate, switch, verify, or restore.

No shell commands, DNS changes, video writes or release deletions are supported.
"""
import hashlib
import json
import os
import re
import sys
import tarfile
import tempfile
import uuid
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from urllib.parse import urlsplit, unquote
from urllib.request import Request, urlopen

MAX_ARCHIVE = 512 * 1024 * 1024
MAX_EXPANDED = 1024 ** 3
ASSET_TYPES = {'.png', '.jpg', '.jpeg', '.gif', '.webp', '.svg', '.ico', '.avif',
               '.json', '.woff', '.woff2', '.ttf', '.otf', '.pdf', '.css', '.js'}


@dataclass(frozen=True)
class Layout:
    releases: Path
    current: Path
    state: Path
    media: Path
    policy: Path


LIVE = Layout(Path('/var/www/djjxzn/releases'), Path('/var/www/djjxzn/current'),
              Path('/var/lib/jiaxiang-test-release'), Path('/var/www/djjxzn-media'),
              Path('/etc/jiaxiang-test-videos.json'))


def sha(data):
    return hashlib.sha256(data).hexdigest()


def allowed_name(name):
    if not isinstance(name, str) or '\\' in name or any(ord(c) < 32 for c in name):
        return False
    parts = name.split('/')
    if any(not p or p.startswith('.') for p in parts):
        return False
    if len(parts) == 1:
        return name in {'index.html', 'index_renew.html'} or PurePosixPath(name).suffix in {'.js', '.css'}
    return parts[0] == 'assets' and PurePosixPath(name).suffix.lower() in ASSET_TYPES


class Entry(HTMLParser):
    def __init__(self):
        super().__init__()
        self.videos = []
        self.runtime = set()

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if 'data-activity-video' in attrs:
            self.videos.append(attrs['data-activity-video'])
        value = attrs.get('src') if tag == 'script' else attrs.get('href') if tag == 'link' and attrs.get('rel') == 'stylesheet' else None
        if value:
            parsed = urlsplit(value)
            name = unquote(parsed.path)
            if parsed.scheme or parsed.netloc or '/' in name or not allowed_name(name):
                raise ValueError('Unexpected runtime reference')
            self.runtime.add(name)


def read_policy(path):
    policy = json.loads(path.read_text(encoding='utf-8'))
    rows = policy['videos']
    if policy['base_url'] != 'https://test.djjxzn.cn/media/videos/' or len(rows) != 6:
        raise ValueError('Invalid server media policy')
    if policy.get('playback_base_path', '/media/videos/') != '/media/videos/':
        raise ValueError('Invalid server playback path')
    if len({row['filename'] for row in rows}) != 6:
        raise ValueError('Duplicate media policy entry')
    if any(not re.fullmatch(r'[a-z0-9-]+\.mp4', row['filename']) or not isinstance(row['bytes'], int) or row['bytes'] <= 0 for row in rows):
        raise ValueError('Invalid media filename or size')
    return policy


def validate_media_urls(urls, policy):
    canonical = {'/media/videos/' + row['filename'] for row in policy['videos']}
    legacy = {policy['base_url'] + row['filename'] for row in policy['videos']}
    # Keep old reviewed packages valid during the receiver upgrade; never mix formats.
    if not isinstance(urls, list) or len(urls) != 6 or any(not isinstance(url, str) for url in urls):
        raise ValueError('Package media differs from the server policy')
    expected = set(urls)
    if expected != canonical and expected != legacy:
        raise ValueError('Package media differs from the server policy')
    return expected


def unpack(archive_path, destination, commit, policy):
    """Manual extraction avoids tar traversal, links, devices and mode surprises."""
    with tarfile.open(archive_path, 'r:gz') as archive:
        members, expanded = [], 0
        for member in archive:
            members.append(member)
            expanded += member.size
            if len(members) > 3001 or expanded > MAX_EXPANDED:
                raise ValueError('Archive exceeds expanded size/file limits')
        if not members:
            raise ValueError('Empty archive')
        names = [m.name for m in members]
        if len(set(names)) != len(names) or any(not m.isfile() or m.issym() or m.islnk() or m.size < 0 for m in members):
            raise ValueError('Duplicate or non-regular archive entry')
        if names[0] != '_deploy_manifest.json' or members[0].size > 1024 * 1024:
            raise ValueError('Missing or oversized manifest')
        manifest = json.loads(archive.extractfile(members[0]).read())
        files = manifest.get('files')
        expected_media = validate_media_urls(manifest.get('media_urls'), policy)
        if manifest.get('schema') != 1 or manifest.get('scope') != 'test.djjxzn.cn only' or manifest.get('commit') != commit:
            raise ValueError('Package commit/scope does not match approval')
        if not isinstance(files, dict) or not files or set(names[1:]) != set(files):
            raise ValueError('Manifest and archive file list differ')
        if any(not allowed_name(name) or not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest) for name, digest in files.items()):
            raise ValueError('Invalid website filename or hash')
        if not {'index.html', 'index_renew.html'} <= set(files):
            raise ValueError('Both HTML entry points are required')
        # Validate every member before writing anything under the release directory.
        for member in members[1:]:
            data = archive.extractfile(member).read()
            if sha(data) != files[member.name]:
                raise ValueError('File hash mismatch: ' + member.name)
            if member.name in {'index.html', 'index_renew.html'}:
                parser = Entry()
                parser.feed(data.decode('utf-8'))
                if len(parser.videos) != 6 or set(parser.videos) != expected_media or not parser.runtime <= set(files):
                    raise ValueError('HTML media/runtime validation failed')
        destination.mkdir(mode=0o755)
        for member in members:
            target = destination / member.name
            target.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
            with target.open('xb') as output:
                source = archive.extractfile(member)
                while chunk := source.read(1024 * 1024):
                    output.write(chunk)
            target.chmod(0o644)
        return manifest


def switch(current, release):
    temporary = current.with_name('.current-' + uuid.uuid4().hex)
    try:
        temporary.symlink_to(release, target_is_directory=True)
        os.replace(temporary, current)
    finally:
        if temporary.is_symlink():
            temporary.unlink()


def fetch(path, token, method='GET'):
    url = 'https://test.djjxzn.cn/' + path + '?release-check=' + token
    response = urlopen(Request(url, method=method, headers={'Cache-Control': 'no-cache'}), timeout=25)
    if response.status != 200 or response.url != url:
        response.close()
        raise ValueError('Unexpected test-site response')
    return response


def verify_online(release, manifest, policy):
    token = uuid.uuid4().hex
    for name in manifest['files']:
        if '/' not in name and PurePosixPath(name).suffix in {'.html', '.js', '.css'}:
            with fetch(name, token) as response:
                body = response.read(8 * 1024 * 1024 + 1)
                if sha(body) != manifest['files'][name]:
                    raise ValueError('Published page/runtime hash mismatch: ' + name)
    with fetch('_deploy_manifest.json', token) as response:
        if json.load(response) != manifest:
            raise ValueError('Published manifest mismatch')
    # One image plus all six existing videos; no media is ever replaced/uploaded.
    image = next((name for name in manifest['files'] if PurePosixPath(name).suffix in {'.png', '.jpg', '.webp'}), None)
    if image:
        from urllib.parse import quote
        with fetch(quote(image), token, 'HEAD') as response:
            if int(response.headers.get('Content-Length', -1)) != (release / image).stat().st_size:
                raise ValueError('Published image check failed')
    for row in policy['videos']:
        with fetch('media/videos/' + row['filename'], token, 'HEAD') as response:
            if int(response.headers.get('Content-Length', -1)) != row['bytes'] or response.headers.get('Accept-Ranges') != 'bytes':
                raise ValueError('Published media check failed')


def publish(stream, layout=LIVE, verify=verify_online):
    header = stream.readline(4097)
    if len(header) > 4096 or not header.endswith(b'\n'):
        raise ValueError('Invalid upload header')
    request = json.loads(header)
    commit, digest = request.get('commit', ''), request.get('sha256', '')
    if not isinstance(commit, str) or not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{40}', commit) or not re.fullmatch('[0-9a-f]{64}', digest):
        raise ValueError('Invalid approved commit or package hash')
    if not layout.current.is_symlink():
        raise ValueError('Test-site current link is not initialized')
    previous = layout.current.resolve(strict=True)
    releases = layout.releases.resolve(strict=True)
    if previous.parent != releases:
        raise ValueError('Current release is outside the test release directory')
    policy = read_policy(layout.policy)
    for row in policy['videos']:
        media = layout.media / row['filename']
        if media.is_symlink() or not media.is_file() or media.stat().st_size != row['bytes']:
            raise ValueError('Existing video file is missing or changed')
    previous_hash = sha((previous / 'index.html').read_bytes())
    archive_name = None
    try:
        with tempfile.NamedTemporaryFile(dir=layout.state, suffix='.tar.gz', delete=False) as output:
            archive_name = Path(output.name)
            h, total = hashlib.sha256(), 0
            while chunk := stream.read(1024 * 1024):
                total += len(chunk)
                if total > MAX_ARCHIVE:
                    raise ValueError('Compressed package exceeds 512 MiB')
                h.update(chunk)
                output.write(chunk)
        if h.hexdigest() != digest:
            raise ValueError('Upload checksum mismatch')
        release = releases / ('gha-' + commit[:12] + '-' + uuid.uuid4().hex[:12])
        manifest = unpack(archive_name, release, commit, policy)
        switch(layout.current, release)
        try:
            verify(release, manifest, policy)
        except BaseException:
            switch(layout.current, previous)
            # Ensure the restored local page matches the page present before publication.
            if sha((layout.current / 'index.html').read_bytes()) != previous_hash:
                raise RuntimeError('Release verification failed and restoration check failed')
            raise RuntimeError('Release verification failed; previous test release restored')
        result = {'status': 'published', 'domain': 'test.djjxzn.cn', 'commit': commit,
                  'sha256': digest, 'release': str(release), 'previous_release': str(previous),
                  'video_count': 6}
        # A failed audit-file write must not label an otherwise healthy release as failed.
        try:
            (layout.state / ('release-' + release.name + '.json')).write_text(json.dumps(result, indent=2) + '\n')
        except OSError as error:
            print('Audit record write failed: ' + str(error), file=sys.stderr)
        return result
    finally:
        if archive_name is not None:
            archive_name.unlink(missing_ok=True)


if __name__ == '__main__':
    try:
        import fcntl
        if os.geteuid() != 0 or len(sys.argv) != 1:
            raise ValueError('This fixed-path helper requires root and accepts no arguments')
        os.umask(0o022)
        with (LIVE.state / 'publish.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            print(json.dumps(publish(sys.stdin.buffer)))
    except Exception as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
