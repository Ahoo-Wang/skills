#!/usr/bin/env python3
"""How far each agent tool reads a repository's rule files, and which files they name that are not there.

    diagnose.py <repo> [<revision>]          the numbers (HEAD when no revision is given)
    diagnose.py <repo> <before> <after>      both, and exit 1 when the change made it worse

Exits 2 when it could not look. Reads through git alone: no checkout, no network, nothing written.

The limits, looked up on 2026-12-22. They change with the tools, so look them up when a number surprises you:
  Antigravity   the first 24,000 bytes of each AGENTS.md from the root down to the folder it is started in
                https://antigravity.google/docs/rules/
  Codex         the first 32 KiB of all these together, an AGENTS.override.md instead of the AGENTS.md beside it
                https://github.com/openai/codex/blob/cbb138b70e02/codex-rs/core/src/agents_md.rs
  Claude Code   CLAUDE.md, .claude/CLAUDE.md and CLAUDE.local.md with what they import, also of the folders below once it
                works there. An AGENTS.md by itself from version 2.1.277 on, and only where none of the three is beside
                it, in the folder it is started in or above that
                https://code.claude.com/docs/en/memory, and tried with 2.1.355
                Not counted: started below the root, it asks once before it follows an import out of that folder, and
                of a CLAUDE.md below that folder it gets 40,000 characters in a context window of 200K
"""
import functools
import re
import subprocess
import sys
from fnmatch import fnmatchcase
from posixpath import basename, dirname, join, normpath, relpath  # git writes / on every system
from urllib.parse import unquote

ONE_FILE, CHAIN = 24000, 32768
TRIM = 16384  # above this, a rule file only shrinks
CLAUDE = ('CLAUDE.md', '.claude/CLAUDE.md', 'CLAUDE.local.md')
RULES = ('AGENTS.md', 'AGENTS.override.md', 'CLAUDE.md', 'CLAUDE.local.md', 'CONTRIBUTING.md')
OTHER = {  # what a tool reads, or is set up with, and nothing here weighs
    'Antigravity': re.compile(r'(?:^|.*/)(?:GEMINI\.md$|\.agents?/rules(?:/|\.json$))'),
    'Codex': re.compile(r'(?:^|.*/)\.codex/config\.toml$'),
    'Claude Code': re.compile(r'(?:^|.*/)\.claude/rules/'),
}
LINKED, SUBMODULE = '120000', '160000'
EXT = r'\.(?:md|mdx|sh|mjs|cjs|js|jsx|ts|tsx|py|ya?ml|kts?|toml|json|java|rs|go|sql|properties|xml|gradle|cs|swift)'
NAME = re.compile(r'`(?!@)([\w@.-]+(?:/[\w@.-]+)*' + EXT + r')`')
LINK = re.compile(r'\]\(\s*(?:<([^<>]*)>|((?:[^\s()]|\([^\s()]*\))+))')
REFERENCE = re.compile(r'^ {0,3}\[(?!\^)[^\]]+\]:\s*(?:<([^<>]*)>|(\S*[./]\S*))\s*(?:$|["\'(])')
SPAN = re.compile(r'(?<!`)(`+)(?!`).*?(?<!`)\1(?!`)')
IMPORT = re.compile(r'(?:^|[\s*_\[|>])@((?:[^\s\\*\]|#]|\\ )+)', re.M)


def stop(message):
    print(message, file=sys.stderr)
    sys.exit(2)


def git(repo, *args):
    try:
        done = subprocess.run(['git', '-C', repo, *args], capture_output=True)
    except OSError as error:
        stop(f'git: {error}')
    if done.returncode:
        stop(done.stderr.decode('utf-8', 'replace').strip() or f'git {args[0]} failed')
    return done.stdout


def above(path):
    """The folders from the root down to this one, itself included."""
    parts = path.split('/') if path else []
    return ['/'.join(parts[:i]) for i in range(len(parts) + 1)]


def home(path):
    """The folder for which a rule file speaks: that of .claude/CLAUDE.md is the one around .claude."""
    return re.sub(r'(^|/)\.(claude|agents)$', '', dirname(path))


class State:
    """A revision: its tree, and what the paths of it lead to."""

    def __init__(self, repo, rev):
        rows = [r.split(b'\t', 1) for r in git(repo, 'ls-tree', '-r', '-z', rev).split(b'\0') if r]
        self.repo, self.blobs = repo, {}
        self.tree = {path.decode('utf-8', 'surrogateescape'): meta.decode().split() for meta, path in rows}
        self.rules = [f for f in self.tree if basename(f) in RULES]
        self.files = [f for f in self.rules if self.real(f)]
        self.homes = sorted({''} | {home(f) for f in self.files})

    def is_a(self, path, *modes):
        return path in self.tree and self.tree[path][0] in modes

    def blob(self, path):
        name = self.tree[path][2]
        if name not in self.blobs:
            self.blobs[name] = git(self.repo, 'cat-file', 'blob', name)
        return self.blobs[name]

    def real(self, path):
        """The file that a path ends at, each symbolic link on the way followed; None when that is no file in here."""
        for _ in range(40):  # links in a circle never end, and no system follows more
            link = next((at for at in above(path) if self.is_a(at, LINKED)), None)
            if link is None:
                return path if path in self.tree and not self.is_a(path, SUBMODULE) else None
            path = normpath(join(dirname(link), self.blob(link).decode('utf-8', 'surrogateescape'), path[len(link) + 1:]))
        return None

    def body(self, path):
        return self.blob(self.real(path))

    def called(self, *names):
        return sorted(f for f in self.files if basename(f) in names)

    def beside(self, folder, *names):
        return [f for f in (join(folder, name) for name in names) if self.real(f)]


def prose(body):
    """The lines, those inside a code fence left empty: an example there names nothing."""
    out, fence = [], None
    for line in body.decode('utf-8', 'ignore').split('\n'):
        if fence:
            end = re.match(r'[\s>]*(`+|~+)\s*$', line)
            fence, line = (None if end and end[1].startswith(fence) else fence), ''
        else:  # a list or a quotation may begin with it; ```this``` on one line is none
            mark = re.match(r'(?:[\s>]|[-*+]\s|\d+[.)]\s)*(`{3,}(?=[^`]*$)|~{3,})', line)
            if mark:
                fence, line = mark[1], ''
        out.append(line)
    return out


def imports(body):
    """What Claude Code imports with @path: not from code, a comment or front matter, and without the full stop after it."""
    text = re.sub(r'\A---\n.*?\n---\n|<!--.*?-->', '', SPAN.sub('', '\n'.join(prose(body))), flags=re.S)
    return [to.replace('\\ ', ' ').rstrip('.,;:!?)_') for to in IMPORT.findall(text)]


def whole(body, limit):
    """How many bytes are read: a line cut in two is a line not read."""
    return len(body) if len(body) <= limit else body.rfind(b'\n', 0, limit) + 1


# One function for each tool: started in this folder, which files does it load by itself, and how many bytes of each?
@functools.lru_cache(None)
def antigravity(state, start):
    return {f: whole(state.body(f), ONE_FILE)
            for folder in above(start) for f in state.beside(folder, 'AGENTS.md', '.agents/AGENTS.md')}


@functools.lru_cache(None)
def codex(state, start):
    reads, left = {}, CHAIN
    for folder in above(start):
        for f in state.beside(folder, 'AGENTS.override.md', 'AGENTS.md')[:1]:
            reads[f] = whole(state.body(f), left)
            left = max(0, left - len(state.body(f)))
    return reads


def blank(body):
    return not re.sub(rb'<!--.*?-->', b'', body, flags=re.S).strip()


def own(state, folder):
    """The files for Claude Code in a folder. A blank one does not count."""
    return [f for f in state.beside(folder, *CLAUDE) if not blank(state.body(f))]


@functools.lru_cache(None)
def claude(state, start):
    alone = not any(own(state, folder) for folder in above(start))
    layer = []
    for folder in above(start) + [h for h in state.homes if h != start and start in above(h)]:
        layer += own(state, folder) or (state.beside(folder, 'AGENTS.md', '.claude/AGENTS.md') if alone else [])
    reads = {}
    for _ in range(5):  # the files themselves, and four imports from one to the next
        layer = [f for f in map(state.real, layer) if f and f not in reads]
        reads.update((f, len(state.body(f))) for f in layer)
        layer = [normpath(join(dirname(f), to)) for f in layer for to in imports(state.body(f))]
    return reads


TOOLS = {'Antigravity': antigravity, 'Codex': codex, 'Claude Code': claude}


def everywhere(state, tool):
    """What a tool loads, wherever it is started."""
    return {f: n for start in state.homes for f, n in TOOLS[tool](state, start).items()}


def loads(state, tool, start):
    return {state.real(f) for f in TOOLS[tool](state, start)}


def unloaded(state, path):
    """Of the folders above and below an AGENTS.md, those in which Claude Code is started and does not load it."""
    around = [s for s in state.homes if s in above(home(path)) or home(path) in above(s)]
    return around, [s for s in around if state.real(path) not in loads(state, 'Claude Code', s)]


def names(state, by, path):
    """Whether one file sends its reader to another: by its path, by a pattern such as packages/<package>/AGENTS.md, or
    by its folder in a line that speaks of its name."""
    text = unquote(state.body(by).decode('utf-8', 'ignore'))
    for way in {path, relpath(path, dirname(by) or '.')}:
        start, end = r'(?<![A-Za-z0-9_./-])(?:\.?/)?', r'(?![A-Za-z0-9_-])'
        if re.search(start + re.escape(way) + end, text):
            return True
        if dirname(way) and re.search(f'(?m)^(?=.*{re.escape(basename(way))}).*{start}{re.escape(dirname(way))}/{end}', text):
            return True
        for pattern in re.findall(r'[^\s`"\'()\[\]|,;]+', re.sub(r'<[^<>/\s]+>|\{[^{}\n]*\}', '*', text)):
            if '*' in pattern and '/' in pattern and fnmatchcase(way, pattern.strip('.:')):
                return True
    return False


def nested(state):
    """The AGENTS.md files that Antigravity and Codex do not load when they are started in the root."""
    root = loads(state, 'Antigravity', '') | loads(state, 'Codex', '')
    return [f for f in state.called('AGENTS.md') if state.real(f) not in root]


def unnamed(state, path):
    """Whether no file that they load above it leads there."""
    return not any(names(state, f, path) for f in {**antigravity(state, home(path)), **codex(state, home(path))}
                   if home(f) != home(path))


def absent(state):
    """The files that a rule file names and that are not there: (rule file, name) to the line it stands in."""
    tree, gone = state.tree, {}
    folders = {folder for f in tree for folder in above(dirname(f))}
    bases = {basename(f) for f in tree}

    def there(path):  # also when nobody can tell: outside, in a submodule, behind a link
        return (path in tree or path in folders or path.startswith('..')
                or any(state.is_a(at, LINKED, SUBMODULE) for at in above(dirname(path))))

    for path in state.files:
        here = dirname(path)
        for number, line in enumerate(prose(state.body(path)), 1):
            for angle, plain in LINK.findall(SPAN.sub('', line)) + REFERENCE.findall(line):
                link = unquote(re.split('[?#]', angle or plain)[0])
                if link and not re.match(r'\w+:|/', link) and not there(normpath(join(here, link))):
                    gone[path, link] = number
            for name in NAME.findall(line):
                if re.search(r'(^|/)(dist|build|out|target|node_modules)/|\.\.\.', name):
                    continue  # what a build writes, or a name cut short
                if '/' not in name:
                    known = name in bases
                else:  # from the root, from here, or with the way to it left out
                    known = not name.startswith('..') and there(name) or any(t.endswith('/' + name) for t in tree)
                if not known and not there(normpath(join(here, name))):
                    gone[path, name] = number
    return gone


def report(state):
    sizes = {f: len(state.body(f)) for f in state.files}
    print('sizes  ' + ', '.join(f'{f} {n}' for f, n in sorted(sizes.items(), key=lambda x: -x[1])))
    agents, overrides = state.called('AGENTS.md'), state.called('AGENTS.override.md')
    others = state.called('CLAUDE.md', 'CLAUDE.local.md')
    if not agents + overrides + others:
        print('read   there is no rule file, neither AGENTS.md nor CLAUDE.md')
    for tool in ('Antigravity', 'Codex'):
        reads = everywhere(state, tool)
        cut = {f: state.body(f)[n:] for f, n in sorted(reads.items()) if n < len(state.body(f))}
        for f, rest in cut.items():
            heads = re.findall(r'(?m)^#{1,4} (.+)$', rest.decode('utf-8', 'ignore'))
            print(f'read   {tool} misses {len(rest)} bytes of {f}' + (f': {"; ".join(heads[:6])}' if heads else ''))
        if reads and not cut:
            print(f'read   {tool} reads all of each rule file that it loads')
        unknown = [f for f in others if home(f) not in map(home, reads)]
        if unknown:
            print(f'read   {tool} reads nothing of {", ".join(unknown)}: no AGENTS.md is beside it')
    for f in overrides:
        print(f'read   Codex reads {f} and no AGENTS.md beside it, and no other tool reads {f}')
    below = nested(state)
    if below:
        print(f'read   Antigravity and Codex, started in the root, do not load {", ".join(below)}: only a file above that names it leads there')
        lost = [f for f in below if unnamed(state, f)]
        if lost:
            print(f'read   no file above names {", ".join(lost)}')
    fine = bool(agents + others)
    for f in agents:
        around, where = unloaded(state, f)
        if where:
            fine = False
            who = 'Claude Code' if where == around else f'Claude Code, started in {", ".join(s or "the root" for s in where)},'
            deepest = max(where[0], home(f), key=len)
            instead = [other for folder in above(deepest) for other in own(state, folder)]
            print(f'read   {who} does not load {f} by itself'
                  + (f': it reads {instead[-1]} instead, and no import (@AGENTS.md) there leads to it' if instead else ''))
    if fine:
        alone = agents and not own(state, '')
        print('read   Claude Code reads all' + (', AGENTS.md by itself from version 2.1.277 on' if alone else ''))
    for tool, other in OTHER.items():
        found = {m[0] for m in map(other.match, state.tree) if m}
        if tool == 'Antigravity':
            found |= {f'an include in {f}' for f in agents if re.search(r'@\[[^\]]*\]\(', SPAN.sub('', '\n'.join(prose(state.body(f)))))}
        if found:
            print(f'other  {", ".join(sorted(found))}: there and not weighed, so the numbers of {tool} are not complete')
    for f in sorted(set(state.rules) - set(state.files)):
        print(f'other  {f}: a link to no file of this repository, not weighed')
    gone = absent(state)
    print(f'named  {len(gone)} that are not there (look before you believe it: one may be an example)')
    for (f, name), number in sorted(gone.items()):
        print(f'         line {number} of {f} -> {name}')


def telling(body):
    """The lines that say something. A command, a brace or a short heading may stand anywhere."""
    lines = (line.strip(' \t\r#>*+|-') for line in prose(body))
    return {line for line in lines if len(''.join(re.findall(r'\w', line)).encode()) >= 20}


def stranded(before, after, tool):
    """Text that the tool read before and that now stands where it does not get: the file, and the lines.

    Names alone do not show it: AGENTS.md may go when a file that is loaded takes over its text, and must not when the
    text only has another name. So the lines are followed. One that is gone was taken out on purpose; whether that was
    right is for a reader to say. One that moved, or whose file is not loaded any more, has to stand in a file that the
    tool loads or that such a file names."""
    read, reads = ({state.real(f): telling(state.body(f)[:n]) for f, n in everywhere(state, tool).items()}
                   for state in (before, after))
    missing = set().union(*read.values()) - set().union(*reads.values())
    dropped = set().union(*(lines for f, lines in read.items() if after.real(f) not in reads))
    found = {}
    for path, entry in after.tree.items() if missing else ():
        if path in reads or OTHER[tool].match(path) or after.is_a(path, LINKED, SUBMODULE):
            continue
        rule = path in after.files or path in read
        if rule or re.search(r'\.(md|mdx|mdc|txt)$', path) and entry != before.tree.get(path):
            stood = telling(before.body(path)) if before.real(path) else set()
            lines = missing & telling(after.body(path)) - (stood - dropped if rule else stood)
            if lines and not any(names(after, f, path) for f in reads):
                found[path] = lines
    return found


def worse(before, after):
    """What the change made worse, a sentence each."""
    bad = []
    size = {f: len(before.body(f)) for f in before.files}
    agents = after.called('AGENTS.md')
    for f in agents:
        if len(after.body(f)) > max(TRIM, size.get(f, 0)):
            bad.append(f'{f} is over {TRIM} bytes and grew by {len(after.body(f)) - size.get(f, 0)}: take that much out in the same change')
    for tool, reads in TOOLS.items():
        was, now = (sum(len(state.body(f)) - n for f, n in everywhere(state, tool).items()) for state in (before, after))
        if now > was:
            bad.append(f'{tool} misses {now} bytes, {was} before')
        # Being named is not enough for a rule file that was loaded and is still there: an import that became a link.
        lost = {}
        for start in sorted({*before.homes, *after.homes}):
            for f, n in reads(before, start).items():
                if n and f in after.files and not blank(after.body(f)) and after.real(f) not in loads(after, tool, start):
                    lost.setdefault(f, []).append(start or 'the root')
        bad += [f'{tool}, started in {", ".join(where)}, does not load {f} any more' for f, where in lost.items()]
        if any(reads(before, '').values()) and not any(reads(after, '').values()):
            bad.append(f'{tool}, started in the root, does not read any rule file any more')
        bad += [f'{path} holds what {tool} read before, and it neither loads that file nor is sent there: "{min(lines)[:60]}"'
                + (f' and {len(lines) - 1} more lines' if len(lines) > 1 else '')
                for path, lines in stranded(before, after, tool).items()]
    bad += [f'Claude Code does not load the new {f}: put a CLAUDE.md with @AGENTS.md beside it'
            for f in agents if f not in size and unloaded(after, f)[1]]
    bad += [f'no AGENTS.md above {f} names it: Antigravity and Codex, started in the root, never get there'
            for f in nested(after) if len(after.body(f)) > size.get(f, -1) and unnamed(after, f)]
    # By the name alone, so that a section can move to another file with a name that was not there before either.
    known = {name for _, name in absent(before)}
    bad += [f'{f} -> {name} is not there' for f, name in absent(after) if name not in known]
    return bad


def main(argv):
    for stream in (sys.stdout, sys.stderr):  # a name may hold what the system's own encoding does not
        stream.reconfigure(encoding='utf-8', errors='backslashreplace')
    if not 1 <= len(argv) <= 3:
        stop(__doc__)
    repo, revs = argv[0], argv[1:] or ['HEAD']
    states = [State(repo, rev) for rev in revs]
    for rev, state in zip(revs, states):
        print(f'== {rev}')
        report(state)
    if len(states) < 2:
        return 0
    bad = worse(*states)
    print('\n'.join('REFUSED: ' + b for b in bad) or 'ok: nothing got worse')
    return 1 if bad else 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
