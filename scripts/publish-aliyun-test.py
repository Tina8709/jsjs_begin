"""Upload a reviewed package through the restricted test-only SSH protocol."""
import argparse
import hashlib
import json
import os
import re
import subprocess
import tarfile
from pathlib import Path
from urllib.request import Request, urlopen

FINGERPRINT = 'SHA256:/aNT52ACXwxcdxUXJU96yDgeGxHkiZsH9PmWmnaXrpc'


def ensure_current_main(commit, token):
    if not token:
        raise ValueError('Missing the read-only workflow token for the current main check')
    request = Request('https://api.github.com/repos/Trickyres/jsjs_begin/git/ref/heads/main',
                      headers={'Authorization': 'Bearer ' + token, 'Accept': 'application/vnd.github+json',
                               'X-GitHub-Api-Version': '2022-11-28'})
    with urlopen(request, timeout=25) as response:
        current = json.load(response)['object']['sha']
    if current != commit:
        raise ValueError('main has a newer version; this older run will not upload a release')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive', required=True, type=Path)
    parser.add_argument('--approved-commit', required=True)
    parser.add_argument('--key', required=True, type=Path)
    parser.add_argument('--known-hosts', required=True, type=Path)
    parser.add_argument('--require-current-main', action='store_true')
    args = parser.parse_args()
    if not re.fullmatch('[0-9a-f]{40}', args.approved_commit):
        raise ValueError('Supply the complete reviewed commit SHA')
    if args.archive.stat().st_size > 512 * 1024 * 1024:
        raise ValueError('Package exceeds 512 MiB')
    with tarfile.open(args.archive, 'r:gz') as package:
        manifest = json.load(package.extractfile('_deploy_manifest.json'))
    if manifest['commit'] != args.approved_commit or manifest['scope'] != 'test.djjxzn.cn only':
        raise ValueError('Package does not match the approved test-site commit')
    host_info = subprocess.check_output(['ssh-keygen', '-lf', str(args.known_hosts)], text=True).splitlines()
    if len(host_info) != 1 or host_info[0].split()[1] != FINGERPRINT:
        raise ValueError('Server key fingerprint differs from the pinned host')
    with args.archive.open('rb') as archive_file:
        digest = hashlib.file_digest(archive_file, 'sha256').hexdigest()
    if args.require_current_main:
        ensure_current_main(args.approved_commit, os.environ.get('GH_READ_TOKEN', ''))
    command = ['ssh', '-T', '-i', str(args.key), '-o', 'BatchMode=yes', '-o', 'IdentitiesOnly=yes',
               '-o', 'ConnectTimeout=20', '-o', 'ServerAliveInterval=15', '-o', 'ServerAliveCountMax=8',
               '-o', 'KexAlgorithms=curve25519-sha256', '-o', 'HostKeyAlgorithms=ssh-ed25519',
               '-o', 'StrictHostKeyChecking=yes', '-o', 'UserKnownHostsFile=' + str(args.known_hosts),
               'jiaxiang-deploy@8.218.186.113', 'publish ' + args.approved_commit + ' ' + digest]
    with args.archive.open('rb') as source:
        result = subprocess.run(command, stdin=source, stdout=subprocess.PIPE, text=True,
                                check=True, timeout=1800)
    record = json.loads(result.stdout)
    if record.get('status') != 'published' or record.get('domain') != 'test.djjxzn.cn' or record.get('commit') != args.approved_commit or record.get('sha256') != digest or record.get('video_count') != 6:
        raise ValueError('Server did not confirm the expected release; inspect server status before retrying')
    print(json.dumps(record, ensure_ascii=False, indent=2))


if __name__ == '__main__':
    main()
