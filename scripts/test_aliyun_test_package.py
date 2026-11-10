"""Offline safety checks for the test-site package; never contacts a server."""
import importlib.util
import json
import re
import unittest
from pathlib import Path
from urllib.parse import urljoin

spec = importlib.util.spec_from_file_location('aliyun_test_builder', Path(__file__).with_name('build-aliyun-test.py'))
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)


class TestVideoPreservation(unittest.TestCase):
    def setUp(self):
        self.policy = builder.load_policy()
        self.html = (builder.ROOT / 'index.html').read_text(encoding='utf-8')

    def test_both_entry_points_keep_all_six(self):
        for entry in builder.ENTRIES:
            original = (builder.ROOT / entry).read_text(encoding='utf-8')
            result = builder.rewrite_videos(original, self.policy)
            parser = builder.References()
            parser.feed(result)
            self.assertEqual(len(parser.videos), 6)
            self.assertTrue(all(url.startswith('/media/videos/') for url in parser.videos))
            self.assertFalse(any('test.djjxzn.cn' in url for url in parser.videos))
            # Non-video content is identical, not a copied old snapshot of the site.
            self.assertEqual(builder.ATTRIBUTE.sub('[VIDEO]', original), builder.ATTRIBUTE.sub('[VIDEO]', result))

    def test_repeat_conversion_is_idempotent(self):
        converted = builder.rewrite_videos(self.html, self.policy)
        self.assertEqual(builder.rewrite_videos(converted, self.policy), converted)

    def test_old_aliyun_absolute_links_become_same_site_paths(self):
        converted = builder.rewrite_videos(self.html, self.policy)
        legacy = converted.replace('data-activity-video="/media/videos/', 'data-activity-video="' + self.policy['base_url'])
        self.assertEqual(builder.rewrite_videos(legacy, self.policy), converted)

    def test_video_paths_follow_test_and_both_formal_hostnames(self):
        converted = builder.rewrite_videos(self.html, self.policy)
        parser = builder.References()
        parser.feed(converted)
        for host in ['test.djjxzn.cn', 'djjxzn.cn', 'www.djjxzn.cn']:
            for path in parser.videos:
                self.assertEqual(urljoin('https://' + host + '/any/page', path), 'https://' + host + path)

    def test_bad_same_site_paths_are_rejected(self):
        original = builder.ATTRIBUTE.search(self.html)[2]
        for path in ['/media/videos/../secret.mp4', '//attacker.example/video.mp4', '/media/videos/unknown.mp4']:
            with self.assertRaises(ValueError):
                builder.rewrite_videos(self.html.replace(original, path), self.policy)

    def test_missing_video_fails_closed(self):
        missing = builder.ATTRIBUTE.sub('', self.html, count=1)
        with self.assertRaises(ValueError):
            builder.rewrite_videos(missing, self.policy)

    def test_duplicate_video_fails_closed(self):
        matches = list(builder.ATTRIBUTE.finditer(self.html))
        duplicate = self.html[:matches[1].start(2)] + matches[0][2] + self.html[matches[1].end(2):]
        with self.assertRaises(ValueError):
            builder.rewrite_videos(duplicate, self.policy)

    def test_seventh_video_fails_closed(self):
        with self.assertRaises(ValueError):
            builder.rewrite_videos(self.html + '<button data-activity-video="https://example.com/new.mp4"></button>', self.policy)

    def test_unreviewed_origins_fail_closed(self):
        for suffix in ['.attacker.example', ':444']:
            with self.assertRaises(ValueError):
                builder.rewrite_videos(self.html.replace(self.policy['source_origin'], self.policy['source_origin'] + suffix), self.policy)

    def test_unknown_filename_fails_closed(self):
        original = builder.ATTRIBUTE.search(self.html)[2]
        with self.assertRaises(ValueError):
            builder.rewrite_videos(self.html.replace(original, self.policy['source_origin'] + '/video/unknown.mp4'), self.policy)

    def test_no_script_or_stylesheet_path_traversal(self):
        for url in ['../secret.js', 'scripts/private.js', 'https://example.com/evil.js']:
            parser = builder.References()
            with self.assertRaises(ValueError):
                parser.feed('<script src="' + url + '"></script>')

    def test_static_assets_do_not_include_automation_or_secrets(self):
        for name in ['tmp/a.png', 'review-drafts/a.png', '.git/config', '.github/workflows/a.yml', 'scripts/deploy.py', 'assets/.env', 'assets/../secret.png', 'assets/x/.hidden/a.png', 'assets/secret.key', 'assets/back\\slash.png']:
            self.assertFalse(builder.safe_asset(name), name)
        self.assertTrue(builder.safe_asset('assets/guide/正面.webp'))

    def test_workflow_is_manual_check_only(self):
        workflow = (builder.ROOT / '.github/workflows/check-aliyun-test.yml').read_text(encoding='utf-8')
        self.assertIn('workflow_dispatch:', workflow)
        self.assertNotRegex(workflow, r'(?m)^\s*(push|pull_request|schedule):')
        self.assertRegex(workflow, r'uses: actions/checkout@[0-9a-f]{40}\b')
        self.assertIn('persist-credentials: false', workflow)
        self.assertIn('StrictHostKeyChecking=yes', workflow)
        self.assertNotRegex(workflow, r'(?m)^\s*(scp|rsync|systemctl|nginx)\s')
        self.assertIn('jiaxiang-deploy@8.218.186.113 status', workflow)
        self.assertIn("isinstance(result['deployment_enabled'], bool)", workflow)


if __name__ == '__main__':
    unittest.main()
