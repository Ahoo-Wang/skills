#!/usr/bin/env python3
"""How far each agent tool reads a repository's rule files, and which files they name that are not there.

    diagnose.py <repo> [<revision>]          the numbers (HEAD when no revision is given)
    diagnose.py <repo> <before> <after>      both, and exit 1 when the change made it worse

Reads through git alone: no checkout, no network, nothing written.

The limits, as noted on 2026-12-22. They change with the tools, so look them up when a number surprises you:
  Antigravity   the first 24,000 bytes of a rule file
  Codex         32 KiB of the AGENTS.md files from the root down to the folder it works in, together
  Claude Code   CLAUDE.md, and AGENTS.md only where the CLAUDE.md beside it has a line with `@AGENTS.md`
"""
import os
import re
import subprocess
import sys

ONE_FILE, CHAIN = 24000, 32768
TRIM = 16384  # above this, a rule file only shrinks
EXT = r'\.(?:md|mdx|sh|mjs|cjs|js|jsx|ts|tsx|py|ya?ml|kts?|toml|json|java|rs|go|sql|properties|xml|gradle|cs|swift)'
NAME = re.compile(r'`(?!@)([\w@.-]+(?:/[\w@.-]+)*' + EXT + r')`')
LINK = re.compile(r'\]\((?!\w+:|#|/)([^)#\s]+)')


def git(repo, *args):
    done = subprocess.run(['git', '-C', repo, *args], capture_output=True)
    if done.returncode:
        sys.exit(done.stderr.decode().strip() or f'git {args[0]} failed')
    return done.stdout


def load(repo, rev):
    """The tree, and the text of every rule file, a link followed to what it names."""
    rows = [r.split(b'\t', 1) for r in git(repo, 'ls-tree', '-r', '-z', rev).split(b'\0') if r]
    tree = {path.decode(): meta.split() for meta, path in rows}
    text = {}
    for path in tree:
        if os.path.basename(path) in ('AGENTS.md', 'CLAUDE.md', 'CONTRIBUTING.md'):
            at = path
            while tree[at][0] == b'120000':
                to = os.path.normpath(os.path.join(os.path.dirname(at), git(repo, 'cat-file', 'blob', tree[at][2]).decode()))
                if to not in tree or to == path:
                    break
                at = to
            text[path] = git(repo, 'cat-file', 'blob', tree[at][2])
    return tree, text


def prose(body):
    """The lines, those inside a code fence left empty: an example there names nothing."""
    out, fence = [], None
    for line in body.decode('utf-8', 'ignore').split('\n'):
        mark = re.match(r'\s*(```+|~~~+)', line)
        if mark and (fence is None or mark[1].startswith(fence)):
            fence = None if fence else mark[1]
            line = ''
        out.append('' if fence else line)
    return out


def measure(repo, rev):
    tree, text = load(repo, rev)
    unread = {'Antigravity': {}, 'Codex': {}, 'Claude Code': {}}
    agents = [f for f in text if os.path.basename(f) == 'AGENTS.md']

    def beyond(tool, path, cut):
        cut = max(0, cut)
        if len(text[path]) > cut:
            cut = text[path].rfind(b'\n', 0, cut) + 1  # a line cut in two is a line not read
            unread[tool][path] = text[path][cut:]

    for path in agents:
        folder = os.path.dirname(path)
        beyond('Antigravity', path, ONE_FILE)
        above = [a for a in agents if a != path and (folder + '/').startswith(os.path.dirname(a).rstrip('/') + '/' if os.path.dirname(a) else '')]
        beyond('Codex', path, CHAIN - sum(len(text[a]) for a in above))
        beside = text.get(os.path.join(folder, 'CLAUDE.md'), b'')
        if not any('@AGENTS.md' in re.sub(r'`[^`]*`', '', line) for line in prose(beside)):
            beyond('Claude Code', path, 0)

    folders = {'/'.join(f.split('/')[:i]) for f in tree for i in range(1, f.count('/') + 1)}
    bases = {os.path.basename(f) for f in tree}
    gone = {}
    for path, body in text.items():
        here = os.path.dirname(path)
        for number, line in enumerate(prose(body), 1):
            for link in LINK.findall(re.sub(r'`[^`]*`', '', line)):
                to = os.path.normpath(os.path.join(here, link))
                if to not in tree and to not in folders and to != '.' and not to.startswith('..'):
                    gone[f'{path} -> {link}'] = number
            for name in NAME.findall(line):
                whole = os.path.normpath(os.path.join(here, name))
                known = name in tree or whole in tree or any(t.endswith('/' + name) for t in tree)
                if re.search(r'(^|/)(dist|build|out|target|node_modules)/|\.\.\.', name):
                    continue  # what a build writes, or a name cut short
                if not known and (('/' in name) or name not in bases):
                    gone[f'{path} -> {name}'] = number
    return {f: len(b) for f, b in text.items()}, unread, gone


def report(sizes, unread, gone):
    print('sizes  ' + ', '.join(f'{f} {n}' for f, n in sorted(sizes.items(), key=lambda x: -x[1])))
    for tool, files in unread.items():
        for path, rest in sorted(files.items()):
            if tool == 'Claude Code':
                print(f'read   Claude Code does not load {path} by itself: no CLAUDE.md beside it has the line @AGENTS.md')
                continue
            heads = re.findall(r'(?m)^#{1,4} (.+)$', rest.decode('utf-8', 'ignore'))
            print(f'read   {tool} misses {len(rest)} bytes of {path}' + (f': {"; ".join(heads[:6])}' if heads else ''))
        if not files:
            print(f'read   {tool} reads all')
    print(f'named  {len(gone)} that are not there (look before you believe it: one may be an example)')
    for what, number in sorted(gone.items()):
        print(f'         line {number} of {what}')


def main(argv):
    if not 1 <= len(argv) <= 3:
        sys.exit(__doc__)
    repo, revs = argv[0], argv[1:] or ['HEAD']
    states = [measure(repo, rev) for rev in revs]
    for rev, state in zip(revs, states):
        print(f'== {rev}')
        report(*state)
    if len(states) < 2:
        return 0
    (sizes0, unread0, gone0), (sizes1, unread1, gone1) = states
    bad = [f'{f} is over {TRIM} bytes and grew by {n - sizes0.get(f, 0)}: take that much out in the same change'
           for f, n in sizes1.items() if f.endswith('AGENTS.md') and n > max(TRIM, sizes0.get(f, 0))]
    for tool in ('Antigravity', 'Codex'):
        was, now = (sum(len(r) for r in u[tool].values()) for u in (unread0, unread1))
        if now > was:
            bad.append(f'{tool} misses {now} bytes, {was} before')
    root0, root1, all0, all1 = sizes0.get('AGENTS.md', 0), sizes1.get('AGENTS.md', 0), sum(sizes0.values()), sum(sizes1.values())
    print(f'total  {all0} bytes of rules before, {all1} after')
    if root1 < root0 and all1 > all0:
        bad.append(f'the root lost {root0 - root1} bytes and all rule files together grew by {all1 - all0}: moved, not saved')
    fresh = [f for f in unread1['Claude Code'] if f not in sizes0]
    bad += [f'Claude Code does not load the new {f}: put a CLAUDE.md with @AGENTS.md beside it' for f in fresh]
    bad += [f'{what} is not there' for what in gone1 if what not in gone0]
    print('\n'.join('REFUSED: ' + b for b in bad) or 'ok: nothing got worse')
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
