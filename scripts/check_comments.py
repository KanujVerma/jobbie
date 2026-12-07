#!/usr/bin/env python3
import argparse
import io
from pathlib import Path
import re
import subprocess
import sys
import tokenize

ROOT = Path(__file__).resolve().parent.parent


def git(*args):
    return subprocess.check_output(['git', *args], cwd=ROOT, text=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--base', required=True)
    parser.add_argument('--head')
    args = parser.parse_args()
    revisions = [args.base] + ([args.head] if args.head else [])
    names = git('diff', '--name-only', '--diff-filter=ACM', *revisions, '--', '*.py', 'jobbie', 'scripts/verify').splitlines()
    failures = []
    for name in names:
        diff = git('diff', '--unified=0', *revisions, '--', name)
        added = set()
        line = 0
        in_hunk = False
        for part in diff.splitlines():
            if part.startswith('@@'):
                in_hunk = True
                line = int(re.search(r'\+(\d+)', part).group(1))
            elif in_hunk and part.startswith('+'):
                added.add(line)
                line += 1
            elif part.startswith(' '):
                line += 1
        source = git('show', f'{args.head}:{name}') if args.head else (ROOT / name).read_text()
        for token in tokenize.generate_tokens(io.StringIO(source).readline):
            if token.type != tokenize.COMMENT or token.start[0] not in added:
                continue
            comment = token.string
            if token.start[0] == 1 and comment.startswith('#!'):
                continue
            reference = re.search(r'(tests/[\w./-]+\.py|https://\S+)', comment)
            if (comment.startswith('# INVARIANT:') and len(comment) <= 200 and reference
                    and (reference.group().startswith('https://') or (ROOT / reference.group()).is_file())):
                continue
            failures.append(f'{name}:{token.start[0]}: delete the comment or use a short INVARIANT with a test path or protocol URL')
    print('\n'.join(failures))
    return bool(failures)


if __name__ == '__main__':
    sys.exit(main())
