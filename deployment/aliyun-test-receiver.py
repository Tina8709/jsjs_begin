#!/usr/bin/python3 -B
"""Forced SSH command: status or a bounded test-site package, never a shell."""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

HELPER = '/usr/local/sbin/jiaxiang-test-release'
CURRENT = Path('/var/www/djjxzn/current')
MAX_ARCHIVE = 512 * 1024 * 1024


def main():
    command = os.environ.get('SSH_ORIGINAL_COMMAND', '')
    enabled = Path(HELPER).is_file() and CURRENT.is_symlink()
    if command == 'status':
        print(json.dumps({'connection': 'ok', 'account': 'jiaxiang-deploy',
                          'deployment_enabled': enabled, 'protocol': 1}))
        return 0
    match = re.fullmatch(r'publish ([0-9a-f]{40}) ([0-9a-f]{64})', command)
    if not match or not enabled:
        raise ValueError('Only status or publish <commit> <archive-sha256> is allowed')
    child = subprocess.Popen(['/usr/bin/sudo', '-n', HELPER], stdin=subprocess.PIPE)
    try:
        child.stdin.write((json.dumps({'commit': match[1], 'sha256': match[2]}) + '\n').encode())
        total = 0
        while chunk := sys.stdin.buffer.read(1024 * 1024):
            total += len(chunk)
            if total > MAX_ARCHIVE:
                raise ValueError('Package exceeds the 512 MiB upload limit')
            child.stdin.write(chunk)
        child.stdin.close()
        return child.wait(timeout=600)
    except BaseException:
        child.kill()
        child.wait()
        raise


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
