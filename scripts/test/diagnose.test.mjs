import assert from 'node:assert/strict';
import { execFileSync, spawnSync } from 'node:child_process';
import { mkdirSync, mkdtempSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { after, test } from 'node:test';
import { fileURLToPath } from 'node:url';

// What the script of the skill project-spec has to say about small
// repositories, each of which once misled it.
const SCRIPT = fileURLToPath(
  new URL(
    '../../plugins/ahoo-agent-skills/skills/project-spec/scripts/diagnose.py',
    import.meta.url,
  ),
);
const root = mkdtempSync(join(tmpdir(), 'diagnose-'));
after(() => rmSync(root, { recursive: true, force: true }));

const big = count =>
  Array.from({ length: count }, (_, n) => `- rule ${n} must hold, whatever comes\n`).join('');

/** A repository with a commit for each of `commits`: file to text, or to `{ target }`. */
function repository(name, ...commits) {
  const at = join(root, name);
  mkdirSync(at);
  const git = (...args) =>
    execFileSync(
      'git',
      ['-c', 'user.name=t', '-c', 'user.email=t@example.invalid', ...args],
      { cwd: at, stdio: 'pipe' },
    );
  git('init', '-q');
  for (const files of commits) {
    for (const [path, text] of Object.entries(files)) {
      mkdirSync(dirname(join(at, path)), { recursive: true });
      if (text.target) symlinkSync(text.target, join(at, path));
      else writeFileSync(join(at, path), text);
    }
    git('add', '-A');
    git('commit', '-qm', 'x');
  }
  return at;
}

const says = (at, ...revisions) => {
  const { stdout, stderr, status } = spawnSync(
    'python3',
    ['-B', SCRIPT, at, ...revisions],
    { encoding: 'utf8' },
  );
  return { text: stdout + stderr, status };
};

const IMPORT = '@AGENTS.md\n';
const CASES = [
  [
    'a chain over 32 KiB, and a nested file Claude Code does not load',
    [{ 'AGENTS.md': big(500), 'a/b/AGENTS.md': big(500), 'CLAUDE.md': IMPORT }],
    [],
    ['Codex misses', 'Claude Code does not load a/b/AGENTS.md'],
    ['Antigravity misses'],
  ],
  [
    'a mention is no import',
    [{ 'CLAUDE.md': 'Read `AGENTS.md` first; do not import AGENTS.md yet.\n', 'AGENTS.md': '- a rule\n' }],
    [],
    ['Claude Code does not load AGENTS.md'],
  ],
  [
    'an example in a fence names no file, a dead relative link does',
    [
      {
        'AGENTS.md': '```bash\ncat `gone/one.md`\n```\n[dead](index.md)\n`real.md`\n',
        'other/index.md': 'x',
        'real.md': 'x',
      },
    ],
    [],
    ['index.md'],
    ['gone/one.md', 'real.md'],
  ],
  [
    'names that are not ASCII',
    [
      {
        'AGENTS.md': '见 `文档/架构.md` 与 `文档/没有.md`\n',
        '文档/架构.md': 'x',
        '文档/AGENTS.md': '- 规则\n',
      },
    ],
    [],
    ['文档/AGENTS.md', '没有.md'],
    ['架构.md'],
  ],
  [
    'a link is read through',
    [{ 'CLAUDE.md': big(900), 'AGENTS.md': { target: 'CLAUDE.md' } }],
    [],
    ['Antigravity misses'],
  ],
  [
    'an import is no file name',
    [{ 'AGENTS.md': 'put `@AGENTS.md` beside it\n', 'CLAUDE.md': IMPORT }],
    [],
    ['named  0'],
  ],
  ['no rule file at all', [{ 'README.md': 'x\n' }], [], ['reads all']],
  [
    'one dead name for another',
    [{ 'AGENTS.md': '`old/gone.md`\n', 'CLAUDE.md': IMPORT }, { 'AGENTS.md': '`new/gone.md`\n' }],
    ['HEAD^', 'HEAD'],
    ['REFUSED: AGENTS.md -> new/gone.md'],
  ],
  [
    'still cut off, only less',
    [
      { 'AGENTS.md': big(900), 'CLAUDE.md': IMPORT },
      { 'AGENTS.md': 'Prose that says much and binds. '.repeat(1000) },
    ],
    ['HEAD'],
    ['Antigravity misses'],
  ],
  [
    'growth over the limit, and less that is read',
    [{ 'AGENTS.md': big(600), 'CLAUDE.md': IMPORT }, { 'AGENTS.md': big(700) }],
    ['HEAD^', 'HEAD'],
    ['REFUSED: AGENTS.md is over', 'REFUSED: Antigravity'],
  ],
  [
    'text that only moved',
    [
      { 'AGENTS.md': big(300), 'CLAUDE.md': IMPORT },
      { 'AGENTS.md': big(100), 'a/AGENTS.md': big(260), 'a/CLAUDE.md': IMPORT },
    ],
    ['HEAD^', 'HEAD'],
    ['REFUSED: the root lost', 'moved, not saved'],
  ],
  [
    'text that moved and got shorter, and a rule that is new',
    [
      { 'AGENTS.md': big(300), 'CLAUDE.md': IMPORT },
      { 'AGENTS.md': big(100), 'a/AGENTS.md': big(150), 'a/CLAUDE.md': IMPORT },
      { 'AGENTS.md': big(120) },
    ],
    ['HEAD^^', 'HEAD^'],
    ['ok: nothing got worse'],
    ['REFUSED'],
  ],
  [
    'a longer root is no move',
    [{ 'AGENTS.md': big(100), 'CLAUDE.md': IMPORT }, { 'AGENTS.md': big(120) }],
    ['HEAD^', 'HEAD'],
    ['ok: nothing got worse'],
    ['REFUSED'],
  ],
  ['a revision that is not there is named', [{ 'README.md': 'x\n' }], ['nowhere'], ['nowhere']],
];

for (const [name, commits, revisions, said, unsaid = []] of CASES)
  test(`diagnose.py: ${name}`, () => {
    const { text, status } = says(repository(name.replace(/\W+/g, '-'), ...commits), ...revisions);
    for (const words of said) assert.ok(text.includes(words), `no "${words}" in:\n${text}`);
    for (const words of unsaid) assert.ok(!text.includes(words), `"${words}" in:\n${text}`);
    if (said.some(words => words.startsWith('REFUSED'))) assert.equal(status, 1);
  });
