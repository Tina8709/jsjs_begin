"""Build a static test-site artifact without modifying repository source or media.

No upload, server command, DNS change, or activation is performed by this script.
"""
import argparse
import gzip
import hashlib
import io
import json
import re
import subprocess
import tarfile
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from urllib.parse import unquote, urlsplit
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
POLICY = ROOT / 'deployment/aliyun-test-videos.json'
ENTRIES = ('index.html', 'index_renew.html')
ALLOWED_ASSETS = {'.png', '.jpg', '.jpeg', '.gif', '.webp', '.svg', '.ico', '.avif', '.json', '.woff', '.woff2', '.ttf', '.otf', '.pdf', '.css', '.js'}
ATTRIBUTE = re.compile(r'(\bdata-activity-video=")([^"]+)(")')


class References(HTMLParser):
    def __init__(self):
        super().__init__()
        self.files = set()
        self.videos = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if 'data-activity-video' in attrs:
            self.videos.append(attrs['data-activity-video'])
        value = attrs.get('src') if tag == 'script' else attrs.get('href') if tag == 'link' and attrs.get('rel') == 'stylesheet' else None
        if value:
            parsed = urlsplit(value)
            if parsed.scheme or parsed.netloc:
                raise ValueError('Unexpected external script/stylesheet: ' + value)
            name = unquote(parsed.path)
            if '/' in name or '\\' in name or Path(name).suffix not in {'.css', '.js'}:
                raise ValueError('Review deployment rules before adding a non-root runtime file: ' + value)
            self.files.add(name)


def load_policy():
    policy = json.loads(POLICY.read_text(encoding='utf-8'))
    rows = policy['videos']
    if len(rows) != 6 or len({row['filename'] for row in rows}) != 6 or len({row['source_name'] for row in rows}) != 6:
        raise ValueError('Exactly six unique reviewed videos are required')
    if policy['base_url'] != 'https://test.djjxzn.cn/media/videos/':
        raise ValueError('Unexpected test media origin')
    if policy['playback_base_path'] != '/media/videos/':
        raise ValueError('Unexpected playback path')
    return policy


def rewrite_videos(html, policy):
    by_old = {row['source_name']: policy['playback_base_path'] + row['filename'] for row in policy['videos']}
    legacy = {policy['base_url'] + row['filename']: by_old[row['source_name']] for row in policy['videos']}
    canonical = set(by_old.values())
    changed = []

    def replace(match):
        original = match[2]
        if original in canonical:
            target = original
        elif original in legacy:
            target = legacy[original]
        else:
            url = urlsplit(original)
            origin = urlsplit(policy['source_origin'])
            if (url.scheme, url.netloc) != (origin.scheme, origin.netloc) or not url.path.startswith('/video/') or url.query or url.fragment:
                raise ValueError('Unreviewed video origin or URL: ' + original)
            name = unquote(url.path.removeprefix('/video/'))
            if name not in by_old:
                raise ValueError('Unmapped video: ' + name)
            target = by_old[name]
        changed.append((original, target))
        return match[1] + target + match[3]

    rewritten = ATTRIBUTE.sub(replace, html)
    parser = References()
    parser.feed(rewritten)
    if len(parser.videos) != 6 or set(parser.videos) != canonical:
        raise ValueError('Missing, duplicate, or unexpected video entry; refusing deployment')
    # Reverse the six attribute changes and prove no other page content changed.
    originals = iter(original for original, _ in changed)
    reversed_html = ATTRIBUTE.sub(lambda match: match[1] + next(originals) + match[3], rewritten)
    if reversed_html != html:
        raise ValueError('Unexpected page change outside video attributes')
    return rewritten


def safe_asset(name):
    parts = PurePosixPath(name).parts
    return name.startswith('assets/') and '\\' not in name and all(p not in {'.', '..'} and not p.startswith('.') for p in parts) and PurePosixPath(name).suffix.lower() in ALLOWED_ASSETS


def build(output):
    policy = load_policy()
    tracked = set(subprocess.check_output(['git', 'ls-files', '-z'], cwd=ROOT).decode('utf-8').split('\0'))
    commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=ROOT, text=True).strip()
    files = {}
    required = set(ENTRIES)
    for entry in ENTRIES:
        source = (ROOT / entry).read_bytes()
        rewritten = rewrite_videos(source.decode('utf-8'), policy)
        files[entry] = rewritten.encode('utf-8')
        refs = References()
        refs.feed(rewritten)
        required.update(refs.files)
    required.update(name for name in tracked if safe_asset(name))
    # Only tracked static runtime files; never ship tmp, review-drafts, automation or Git metadata.
    for name in sorted(required):
        file = ROOT / name
        if name not in tracked or file.is_symlink() or not file.is_file():
            raise ValueError('Missing, untracked, or symlinked runtime file: ' + name)
        if name not in files:
            files[name] = file.read_bytes()
    if sum(map(len, files.values())) > 1024 ** 3 or len(files) > 3000:
        raise ValueError('Artifact exceeds reviewed size limits')
    if subprocess.run(['git', 'diff', '--quiet', 'HEAD', '--', *sorted(required)], cwd=ROOT).returncode:
        raise ValueError('Website working files differ from HEAD; review and commit them first')
    manifest = {'schema': 1, 'commit': commit, 'scope': 'test.djjxzn.cn only', 'media_urls': [policy['playback_base_path'] + row['filename'] for row in policy['videos']], 'files': {name: hashlib.sha256(data).hexdigest() for name, data in sorted(files.items())}}
    manifest_bytes = json.dumps(manifest, ensure_ascii=False, sort_keys=True).encode('utf-8')
    output = Path(output).resolve()
    if output.exists():
        raise ValueError('Output already exists; choose a new path instead of overwriting')
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open('xb') as raw, gzip.GzipFile(fileobj=raw, filename='', mode='wb', mtime=0) as zipped, tarfile.open(fileobj=zipped, mode='w') as archive:
        for name, data in [('_deploy_manifest.json', manifest_bytes), *sorted(files.items())]:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o644
            archive.addfile(info, io.BytesIO(data))
    return {'commit': commit, 'file_count': len(files), 'archive': str(output), 'sha256': hashlib.sha256(output.read_bytes()).hexdigest(), 'bytes': output.stat().st_size, 'video_count': 6}


def verify_live_media():
    policy = load_policy()
    for row in policy['videos']:
        url = policy['base_url'] + row['filename']
        with urlopen(Request(url, method='HEAD'), timeout=25) as response:
            if response.status != 200 or response.url != url or int(response.headers['Content-Length']) != row['bytes'] or response.headers.get('Accept-Ranges') != 'bytes':
                raise ValueError('Media response does not match the reviewed original: ' + row['filename'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', required=True)
    parser.add_argument('--check-live-media', action='store_true')
    args = parser.parse_args()
    if args.check_live_media:
        verify_live_media()
    print(json.dumps(build(args.output), ensure_ascii=False, indent=2))
