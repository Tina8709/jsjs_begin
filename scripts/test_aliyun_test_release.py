"""Offline release/rollback integration tests. Never connects to a server."""
import hashlib
import importlib.util
import io
import json
import os
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location('aliyun_release', ROOT / 'deployment/aliyun-test-release.py')
release = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = release
spec.loader.exec_module(release)
client_spec = importlib.util.spec_from_file_location('aliyun_publish_client', ROOT / 'scripts/publish-aliyun-test.py')
client = importlib.util.module_from_spec(client_spec)
client_spec.loader.exec_module(client)


class SimulatedLink:
    """Windows fallback for root-controlled symlinks; Linux uses actual symlinks."""
    def __init__(self, destination):
        self.destination = destination

    def is_symlink(self):
        return True

    def resolve(self, strict=True):
        return self.destination.resolve(strict=strict)

    def __truediv__(self, other):
        return self.destination / other


class TestRelease(unittest.TestCase):
    def setUp(self):
        temp_parent = ROOT / 'tmp'
        temp_parent.mkdir(exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix='jiaxiang-release-test-', dir=temp_parent)
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.releases = self.base / 'releases'
        self.old = self.releases / 'old'
        self.old.mkdir(parents=True)
        (self.old / 'index.html').write_bytes(b'previous reviewed page')
        self.state = self.base / 'state'
        self.state.mkdir()
        self.media = self.base / 'media'
        self.media.mkdir()
        self.policy = json.loads((ROOT / 'deployment/aliyun-test-videos.json').read_text(encoding='utf-8'))
        for row in self.policy['videos']:
            row['bytes'] = 4
            (self.media / row['filename']).write_bytes(b'film')
        self.media_before = {p.name: p.read_bytes() for p in self.media.iterdir()}
        self.policy_path = self.base / 'policy.json'
        self.policy_path.write_text(json.dumps(self.policy), encoding='utf-8')
        self.current = self.base / 'current'
        try:
            self.current.symlink_to(self.old, target_is_directory=True)
            self.real_symlink = True
        except OSError:
            if os.name != 'nt':
                raise
            self.real_symlink = False
            self.current = SimulatedLink(self.old)
            def fake_switch(current, target):
                current.destination = target
            self.addCleanup(patch.stopall)
            patch.object(release, 'switch', fake_switch).start()
        self.layout = release.Layout(self.releases, self.current, self.state, self.media, self.policy_path)
        self.commit = 'a' * 40
        videos = ''.join('<button data-activity-video="' + self.policy['playback_base_path'] + row['filename'] + '"></button>' for row in self.policy['videos'])
        html = ('<!doctype html><link rel="stylesheet" href="app.css"><script src="app.js"></script>' + videos).encode()
        self.files = {'index.html': html, 'index_renew.html': html, 'app.js': b'console.log("ok")',
                      'app.css': b'body{color:black}', 'assets/photo.png': b'picture'}

    def archive(self, change_manifest=None, extra=None, change_file=None):
        files = dict(self.files)
        manifest = {'schema': 1, 'scope': 'test.djjxzn.cn only', 'commit': self.commit,
                    'media_urls': [self.policy['playback_base_path'] + row['filename'] for row in self.policy['videos']],
                    'files': {name: hashlib.sha256(data).hexdigest() for name, data in files.items()}}
        if change_manifest:
            change_manifest(manifest)
        if change_file:
            change_file(files)
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode='w:gz') as archive:
            for name, data in [('_deploy_manifest.json', json.dumps(manifest).encode()), *files.items()]:
                member = tarfile.TarInfo(name)
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))
            if extra:
                archive.addfile(extra)
        data = buffer.getvalue()
        header = json.dumps({'commit': self.commit, 'sha256': hashlib.sha256(data).hexdigest()}).encode() + b'\n'
        return io.BytesIO(header + data)

    def assert_intact(self):
        self.assertEqual(self.current.resolve(), self.old.resolve())
        self.assertEqual({p.name: p.read_bytes() for p in self.media.iterdir()}, self.media_before)
        self.assertFalse(list(self.state.glob('*.tar.gz')))

    def test_success_switches_only_test_pages_and_records_previous(self):
        checked = []
        def verify(path, manifest, policy):
            self.assertEqual(self.current.resolve(), path)
            self.assertEqual((path / 'index.html').read_bytes(), self.files['index.html'])
            checked.append(manifest['commit'])
        result = release.publish(self.archive(), self.layout, verify)
        self.assertEqual(checked, [self.commit])
        self.assertEqual(result['status'], 'published')
        self.assertEqual(result['previous_release'], str(self.old.resolve()))
        self.assertEqual({p.name: p.read_bytes() for p in self.media.iterdir()}, self.media_before)
        self.assertEqual((self.old / 'index.html').read_bytes(), b'previous reviewed page')
        self.assertEqual(len(list(self.state.glob('release-*.json'))), 1)
        self.assertFalse(list(self.state.glob('*.tar.gz')))

    def test_old_absolute_packages_remain_compatible_during_upgrade(self):
        for name in ['index.html', 'index_renew.html']:
            self.files[name] = self.files[name].replace(b'data-activity-video="/media/videos/',
                ('data-activity-video="' + self.policy['base_url']).encode())
        legacy = [self.policy['base_url'] + row['filename'] for row in self.policy['videos']]
        result = release.publish(self.archive(change_manifest=lambda m: m.update(media_urls=legacy)), self.layout, lambda *args: None)
        self.assertEqual(result['status'], 'published')
        self.assertEqual({p.name: p.read_bytes() for p in self.media.iterdir()}, self.media_before)

    def test_mixed_absolute_and_relative_links_are_rejected(self):
        def mixed(manifest):
            manifest['media_urls'][0] = self.policy['base_url'] + self.policy['videos'][0]['filename']
        with self.assertRaisesRegex(ValueError, 'media differs'):
            release.publish(self.archive(change_manifest=mixed), self.layout)
        self.assert_intact()

    def test_online_failure_restores_previous_release_and_preserves_media(self):
        def fail(*args):
            raise ValueError('Simulated HTTPS page hash mismatch')
        with self.assertRaisesRegex(RuntimeError, 'previous test release restored'):
            release.publish(self.archive(), self.layout, fail)
        self.assert_intact()
        self.assertTrue(any(p.name.startswith('gha-') for p in self.releases.iterdir()))

    def test_bad_upload_checksum_never_switches(self):
        source = self.archive()
        header = json.loads(source.readline())
        header['sha256'] = '0' * 64
        stream = io.BytesIO(json.dumps(header).encode() + b'\n' + source.read())
        with self.assertRaisesRegex(ValueError, 'Upload checksum'):
            release.publish(stream, self.layout)
        self.assert_intact()

    def test_wrong_commit_never_switches(self):
        with self.assertRaisesRegex(ValueError, 'commit/scope'):
            release.publish(self.archive(change_manifest=lambda m: m.update(commit='b' * 40)), self.layout)
        self.assert_intact()

    def test_wrong_scope_never_switches(self):
        with self.assertRaisesRegex(ValueError, 'commit/scope'):
            release.publish(self.archive(change_manifest=lambda m: m.update(scope='www.djjxzn.cn')), self.layout)
        self.assert_intact()

    def test_changed_member_hash_never_switches(self):
        with self.assertRaisesRegex(ValueError, 'hash mismatch'):
            release.publish(self.archive(change_file=lambda f: f.update({'app.js': b'tampered'})), self.layout)
        self.assert_intact()

    def test_missing_media_blocks_release(self):
        (self.media / self.policy['videos'][0]['filename']).unlink()
        with self.assertRaisesRegex(ValueError, 'video file'):
            release.publish(self.archive(), self.layout)
        self.assertEqual(self.current.resolve(), self.old.resolve())

    def test_path_traversal_and_secret_paths_rejected(self):
        for name in ['../outside', '/etc/passwd', 'assets/../a.png', 'assets//a.png', 'assets/.env', 'assets/a\\b.png', '.github/workflows/a.yml', 'review-drafts/a.png', 'tmp/a.js']:
            self.assertFalse(release.allowed_name(name), name)

    def test_symlink_and_device_entries_rejected(self):
        for kind in [tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.CHRTYPE, tarfile.DIRTYPE]:
            member = tarfile.TarInfo('assets/escape.png')
            member.type = kind
            member.linkname = '/etc/passwd'
            with self.assertRaisesRegex(ValueError, 'non-regular'):
                release.publish(self.archive(extra=member), self.layout)
            self.assert_intact()

    def test_duplicate_member_rejected(self):
        with self.assertRaisesRegex(ValueError, 'Duplicate'):
            release.publish(self.archive(extra=tarfile.TarInfo('app.js')), self.layout)
        self.assert_intact()

    def test_unexpected_media_in_html_rejected(self):
        changed = self.files['index.html'].replace(b'/media/videos/', b'/other/videos/', 1)
        self.files['index.html'] = changed
        with self.assertRaisesRegex(ValueError, 'HTML media'):
            release.publish(self.archive(), self.layout)
        self.assert_intact()

    def test_policy_cannot_escape_media_directory(self):
        self.policy['videos'][0]['filename'] = '../outside.mp4'
        self.policy_path.write_text(json.dumps(self.policy), encoding='utf-8')
        with self.assertRaisesRegex(ValueError, 'media filename'):
            release.publish(self.archive(), self.layout)
        self.assert_intact()

    def test_manifest_and_archive_must_agree(self):
        with self.assertRaisesRegex(ValueError, 'file list'):
            release.publish(self.archive(change_manifest=lambda m: m['files'].pop('app.js')), self.layout)
        self.assert_intact()

    def test_invalid_header_never_switches(self):
        for header in [b'x' * 4097, b'{"commit":"main", "sha256":"wrong"}\n']:
            with self.assertRaises(ValueError):
                release.publish(io.BytesIO(header), self.layout)
        self.assert_intact()

    def test_main_push_publishes_without_manual_inputs(self):
        workflow = (ROOT / '.github/workflows/publish-aliyun-test.yml').read_text(encoding='utf-8')
        self.assertIn('workflow_dispatch:', workflow)
        self.assertRegex(workflow, r'push:\s+branches:\s+- main\b')
        self.assertNotRegex(workflow, r'(?m)^\s*(pull_request|schedule|inputs):')
        self.assertIn("github.ref == 'refs/heads/main'", workflow)
        self.assertIn('APPROVED_COMMIT: ${{ github.sha }}', workflow)
        self.assertIn('test "$APPROVED_COMMIT" = "$GITHUB_SHA"', workflow)
        self.assertIn('test "$GITHUB_REF" = \'refs/heads/main\'', workflow)
        self.assertIn('--require-current-main', workflow)
        self.assertIn('cancel-in-progress: false', workflow)
        self.assertIn('persist-credentials: false', workflow)

    def test_receiver_never_executes_original_command_as_shell(self):
        receiver = (ROOT / 'deployment/aliyun-test-receiver.py').read_text(encoding='utf-8')
        self.assertIn("re.fullmatch(r'publish ([0-9a-f]{40}) ([0-9a-f]{64})'", receiver)
        self.assertNotIn('shell=True', receiver)
        self.assertIn("['/usr/bin/sudo', '-n', HELPER]", receiver)


class TestLatestMain(unittest.TestCase):
    def test_current_main_is_accepted(self):
        with patch.object(client, 'urlopen') as open_url:
            open_url.return_value.__enter__.return_value = io.BytesIO(json.dumps({'object': {'sha': 'a' * 40}}).encode())
            client.ensure_current_main('a' * 40, 'fixture-only-token')

    def test_outdated_main_is_rejected_before_upload(self):
        with patch.object(client, 'urlopen') as open_url:
            open_url.return_value.__enter__.return_value = io.BytesIO(json.dumps({'object': {'sha': 'b' * 40}}).encode())
            with self.assertRaisesRegex(ValueError, 'newer version'):
                client.ensure_current_main('a' * 40, 'fixture-only-token')

    def test_missing_token_fails_before_network(self):
        with patch.object(client, 'urlopen') as open_url:
            with self.assertRaisesRegex(ValueError, 'workflow token'):
                client.ensure_current_main('a' * 40, '')
            open_url.assert_not_called()


if __name__ == '__main__':
    unittest.main()
