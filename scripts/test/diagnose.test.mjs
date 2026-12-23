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

const big = (count, what = 'rule') =>
  Array.from({ length: count }, (_, n) => `- ${what} ${n} must hold, whatever comes\n`).join('');

const git = (at, ...args) =>
  execFileSync(
    'git',
    ['-c', 'user.name=t', '-c', 'user.email=t@example.invalid', ...args],
    { cwd: at, stdio: 'pipe' },
  );

/**
 * A repository with a commit for each of `commits`: file to text, to
 * `{ target }`, or to `null` where it goes.
 */
function repository(name, ...commits) {
  const at = mkdtempSync(join(root, `${name.replace(/\W+/g, '-')}-`));
  git(at, 'init', '-q');
  for (const files of commits) {
    for (const [path, text] of Object.entries(files)) {
      mkdirSync(dirname(join(at, path)), { recursive: true });
      if (text === null) rmSync(join(at, path));
      else if (text.target) symlinkSync(text.target, join(at, path));
      else writeFileSync(join(at, path), text);
    }
    git(at, 'add', '-A');
    git(at, 'commit', '-qm', 'x');
  }
  return at;
}

const python = (args, env = {}) => {
  const { stdout, stderr, status } = spawnSync('python3', ['-B', ...args], {
    encoding: 'utf8',
    env: { ...process.env, ...env },
    timeout: 20_000,
  });
  return { text: stdout + stderr, status };
};
const says = (at, ...revisions) => python([SCRIPT, at, ...revisions]);

const IMPORT = '@AGENTS.md\n';
const PAIR = { 'AGENTS.md': big(3), 'CLAUDE.md': IMPORT };
const CHANGE = ['HEAD^', 'HEAD'];
const OK = 'ok: nothing got worse';
const ORDERS = '- never drop the table orders, whatever a migration says\n';

// name, commits, revisions, what is said, what is not, and the exit code where
// it is not 1 for a refusal and 0 for anything else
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
  [
    'no rule file at all',
    [{ 'README.md': 'x\n' }],
    [],
    ['there is no rule file'],
    ['reads all'],
  ],
  [
    'one dead name for another',
    [{ 'AGENTS.md': '`old/gone.md`\n', 'CLAUDE.md': IMPORT }, { 'AGENTS.md': '`new/gone.md`\n' }],
    CHANGE,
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
    CHANGE,
    ['REFUSED: AGENTS.md is over', 'REFUSED: Antigravity'],
  ],

  // Could not look: not the 1 of a change that made something worse.
  ['a revision that is not there is named', [{ 'README.md': 'x\n' }], ['nowhere'], ['nowhere'], [], 2],
  ['too many arguments', [{ 'README.md': 'x\n' }], ['HEAD', 'HEAD', 'HEAD'], ['diagnose.py <repo>'], [], 2],

  // Without a CLAUDE.md, Claude Code reads AGENTS.md by itself.
  [
    'AGENTS.md without any CLAUDE.md',
    [{ 'AGENTS.md': 'db/ has rules of its own: db/AGENTS.md\n', 'db/AGENTS.md': ORDERS }],
    [],
    ['Claude Code reads all, AGENTS.md by itself from version 2.1.277'],
    ['Claude Code does not load'],
  ],
  [
    'a nested AGENTS.md is no loss where there is no CLAUDE.md',
    [{ 'AGENTS.md': big(3) }, { 'AGENTS.md': `${big(3)}db/: db/AGENTS.md\n`, 'db/AGENTS.md': ORDERS }],
    CHANGE,
    [OK],
  ],
  [
    'a nested CLAUDE.md takes the place of the root AGENTS.md',
    [
      { 'AGENTS.md': `${big(3)}db/: db/AGENTS.md\n`, 'db/AGENTS.md': ORDERS },
      { 'db/CLAUDE.md': IMPORT },
    ],
    CHANGE,
    [
      'REFUSED: Claude Code, started in db, does not load AGENTS.md any more',
      'Claude Code, started in db, does not load AGENTS.md by itself: it reads db/CLAUDE.md instead',
    ],
    ['load db/AGENTS.md by itself'],
  ],
  [
    'a CLAUDE.md beside each AGENTS.md takes nothing away',
    [
      { 'AGENTS.md': `${big(3)}db/: db/AGENTS.md\n`, 'db/AGENTS.md': ORDERS },
      { 'CLAUDE.md': IMPORT, 'db/CLAUDE.md': IMPORT },
    ],
    CHANGE,
    [OK],
  ],
  [
    'a section moves as the skill says',
    [
      { 'AGENTS.md': big(500) + ORDERS, 'CLAUDE.md': IMPORT },
      {
        'AGENTS.md': `${big(200)}| you change | read first |\n| --- | --- |\n| \`db/\` | \`db/AGENTS.md\` |\n`,
        'db/AGENTS.md': ORDERS,
        'db/CLAUDE.md': IMPORT,
      },
    ],
    CHANGE,
    [OK, 'Claude Code reads all'],
    ['by itself from version'],
  ],
  ['an importing CLAUDE.md can go', [PAIR, { 'CLAUDE.md': null }], CHANGE, [OK]],
  [
    'a blank CLAUDE.md takes no place',
    [{ 'AGENTS.md': big(3), 'CLAUDE.md': '<!-- later -->\n' }],
    [],
    ['Claude Code reads all'],
  ],
  [
    'CLAUDE.local.md takes the place too',
    [{ 'AGENTS.md': big(3) }, { 'CLAUDE.local.md': 'mine\n' }],
    CHANGE,
    ['REFUSED: Claude Code, started in the root, does not load AGENTS.md any more'],
  ],

  // Antigravity and Codex know no CLAUDE.md.
  [
    'only a CLAUDE.md',
    [{ 'CLAUDE.md': big(3) }],
    [],
    ['Antigravity reads nothing of CLAUDE.md', 'Codex reads nothing of CLAUDE.md', 'Claude Code reads all'],
    ['Antigravity reads all', 'Codex reads all'],
  ],
  [
    'AGENTS.override.md instead of AGENTS.md',
    [PAIR, { 'AGENTS.override.md': '- one other rule\n' }],
    CHANGE,
    ['Codex reads AGENTS.override.md and no AGENTS.md', 'REFUSED: Codex, started in the root, does not load AGENTS.md any more'],
    ['REFUSED: Antigravity', 'REFUSED: Claude Code'],
  ],

  // What was read before has to be read after, or to be gone.
  [
    'an import that became a link',
    [PAIR, { 'CLAUDE.md': 'Read [AGENTS.md](AGENTS.md).\n' }],
    CHANGE,
    ['REFUSED: Claude Code, started in the root, does not load AGENTS.md any more'],
  ],
  [
    'an AGENTS.md with another name, and CLAUDE.md with it',
    [PAIR, { 'AGENTS.md': null, 'RULES.md': big(3), 'CLAUDE.md': '@RULES.md\n' }],
    CHANGE,
    ['REFUSED: Antigravity', 'REFUSED: Codex', 'RULES.md holds what Codex read before'],
    ['REFUSED: Claude Code', 'what Claude Code read'],
  ],
  [
    'an AGENTS.md with another name, and an import of the old one',
    [PAIR, { 'AGENTS.md': null, 'RULES.md': big(3) }],
    CHANGE,
    ['REFUSED: RULES.md holds what Claude Code read before', 'REFUSED: RULES.md holds what Codex read before'],
  ],
  [
    'a nested AGENTS.md goes and its CLAUDE.md keeps the text',
    [
      { ...PAIR, 'AGENTS.md': 'db/AGENTS.md\n', 'db/AGENTS.md': ORDERS, 'db/CLAUDE.md': ORDERS },
      { 'db/AGENTS.md': null },
    ],
    CHANGE,
    ['REFUSED: db/CLAUDE.md holds what Codex read before'],
    ['what Claude Code read'],
  ],
  [
    'a rule file whose text another one took over can go',
    [
      { ...PAIR, 'AGENTS.md': `${big(3)}db/AGENTS.md\n`, 'db/AGENTS.md': ORDERS, 'db/CLAUDE.md': IMPORT },
      { 'AGENTS.md': big(3) + ORDERS, 'db/AGENTS.md': null, 'db/CLAUDE.md': null },
    ],
    CHANGE,
    [OK],
  ],
  [
    'CLAUDE.md hands its text to AGENTS.md',
    [{ 'CLAUDE.md': big(3) }, { 'CLAUDE.md': IMPORT, 'AGENTS.md': big(3) }],
    CHANGE,
    [OK],
  ],
  [
    'a rule moved to a page that nothing names',
    [{ ...PAIR, 'AGENTS.md': big(3) + ORDERS }, { 'AGENTS.md': big(3), 'docs/db.md': ORDERS }],
    CHANGE,
    ['REFUSED: docs/db.md holds what Codex read before', 'never drop the table orders'],
  ],
  [
    'a rule moved to a page that the root names',
    [
      { ...PAIR, 'AGENTS.md': big(3) + ORDERS },
      { 'AGENTS.md': `${big(3)}[orders](docs/db.md)\n`, 'docs/db.md': ORDERS },
    ],
    CHANGE,
    [OK],
  ],
  [
    'a rule reworded in one of two copies',
    [
      { 'AGENTS.md': big(3) + ORDERS, 'CLAUDE.md': big(3) + ORDERS },
      { 'AGENTS.md': `${big(3)}- the table orders stays, whatever a migration says\n` },
    ],
    CHANGE,
    [OK],
  ],

  // Started in the root, Antigravity and Codex never load a nested file.
  [
    'a nested AGENTS.md that nothing names',
    [{ 'AGENTS.md': big(3) + ORDERS }, { 'AGENTS.md': big(3), 'db/AGENTS.md': ORDERS }],
    CHANGE,
    [
      'Antigravity and Codex, started in the root, do not load db/AGENTS.md',
      'no file above names db/AGENTS.md',
      'REFUSED: no AGENTS.md above db/AGENTS.md names it',
    ],
  ],
  [
    'a nested AGENTS.md grows and nothing names it',
    [{ 'AGENTS.md': big(3), 'db/AGENTS.md': big(3) }, { 'db/AGENTS.md': big(4) }],
    CHANGE,
    ['REFUSED: no AGENTS.md above db/AGENTS.md names it'],
  ],
  [
    'a nested AGENTS.md shrinks and nothing names it',
    [{ 'AGENTS.md': big(3), 'db/AGENTS.md': big(3) }, { 'db/AGENTS.md': big(2) }],
    CHANGE,
    [OK],
  ],
  ...[
    ['a pattern', 'Read `packages/<package>/AGENTS.md` first.\n'],
    ['a table', '| you change | read first |\n| --- | --- |\n| `packages/a/` | its `AGENTS.md` |\n'],
    ['a link in bold', 'See **[a](./packages/a/AGENTS.md)**.\n'],
  ].map(([how, text]) => [
    `a nested AGENTS.md that the root names by ${how}`,
    [{ 'AGENTS.md': big(3) }, { 'AGENTS.md': big(3) + text, 'packages/a/AGENTS.md': ORDERS }],
    CHANGE,
    [OK],
    ['no file above names'],
  ]),

  // A name that was not there before is no new one because it moved.
  [
    'a section moves with a name that is not there',
    [
      { ...PAIR, 'AGENTS.md': `ts/AGENTS.md\n- a report ends in \`.api.json\`, always\n`, 'ts/CLAUDE.md': IMPORT, 'ts/AGENTS.md': 'x\n' },
      { 'AGENTS.md': 'ts/AGENTS.md\n', 'ts/AGENTS.md': 'x\n- a report ends in `.api.json`, always\n' },
    ],
    CHANGE,
    ['ts/AGENTS.md -> .api.json', OK],
  ],
  [
    'a section moves and its relative link leads nowhere',
    [
      { 'AGENTS.md': 'ts/AGENTS.md\n[a](docs/a.md)\n', 'ts/AGENTS.md': 'x\n', 'docs/a.md': 'x' },
      { 'AGENTS.md': 'ts/AGENTS.md\n', 'ts/AGENTS.md': 'x\n[a](docs/a.md)\n' },
    ],
    CHANGE,
    ['REFUSED: ts/AGENTS.md -> docs/a.md is not there'],
  ],

  // Read by a tool and not weighed: at least the report says so.
  [
    'what is not weighed is named',
    [
      {
        ...PAIR,
        'AGENTS.md': '@[more](docs/more.md)\n',
        'docs/more.md': big(900),
        'GEMINI.md': 'x',
        '.agents/rules/a.md': 'x',
        '.codex/config.toml': 'project_doc_max_bytes = 65536\n',
        '.claude/rules/a.md': 'x',
      },
    ],
    [],
    [
      '.agents/rules/, GEMINI.md, an include in AGENTS.md: there and not weighed, so the numbers of Antigravity',
      '.codex/config.toml: there and not weighed, so the numbers of Codex',
      '.claude/rules/: there and not weighed, so the numbers of Claude Code',
    ],
  ],

  // Links in a circle, and links out of the repository.
  [
    'a link into a circle comes to an end',
    [{ 'AGENTS.md': { target: 'x.md' }, 'x.md': { target: 'y.md' }, 'y.md': { target: 'x.md' } }],
    [],
    ['AGENTS.md: a link to no file of this repository'],
    ['reads all'],
  ],

  [
    'the ways to write a link',
    [
      {
        'AGENTS.md': [
          '[a](<docs/a b.md>) [b](docs/a%20b.md) [c](docs/f(1).md) [d](docs/ok.md?plain=1#top) [e](docs/ok.md "title")',
          '`.claude/skills/k/SKILL.md` [f](.claude/skills/k/SKILL.md) [g][here]',
          '',
          '[here]: docs/gone-by-reference.md',
          '[there]: <docs/a b.md> "title"',
          '[^1]: a.footnote',
          '[Note]: this is no link, see docs/nothing.md',
          '[h](<docs/gone angle.md>) [i](docs/gone%20percent.md) [j](docs/gone(1).md) [k](docs/gone-query.md?plain=1)',
        ].join('\n'),
        'docs/a b.md': 'x',
        'docs/f(1).md': 'x',
        'docs/ok.md': 'x',
        '.agents/skills/k/SKILL.md': 'x',
        '.claude/skills': { target: '../.agents/skills' },
      },
    ],
    [],
    [
      'named  5 ',
      'line 4 of AGENTS.md -> docs/gone-by-reference.md',
      '-> docs/gone angle.md',
      '-> docs/gone percent.md',
      '-> docs/gone(1).md',
      '-> docs/gone-query.md',
    ],
  ],
  [
    'where a fence begins and ends',
    [
      {
        'AGENTS.md': [
          '```npm test``` is no fence',
          '`gone/after-a-span.md`',
          '````md',
          '```js',
          '`gone/inside.md`',
          '```',
          '`gone/still-inside.md`',
          '````',
          '`gone/after-the-fence.md`',
          '- ```bash',
          '  `gone/in-a-list.md`',
          '  ```',
          '`gone/after-the-list.md`',
          '~~~',
          '~~~js',
          '`gone/tilde.md`',
          '~~~',
        ].join('\n'),
      },
    ],
    [],
    ['named  3 ', 'gone/after-a-span.md', 'gone/after-the-fence.md', 'gone/after-the-list.md'],
  ],
];

for (const [name, commits, revisions, said, unsaid = [], code] of CASES)
  test(`diagnose.py: ${name}`, () => {
    const { text, status } = says(repository(name, ...commits), ...revisions);
    for (const words of said) assert.ok(text.includes(words), `no "${words}" in:\n${text}`);
    for (const words of unsaid) assert.ok(!text.includes(words), `"${words}" in:\n${text}`);
    assert.equal(status, code ?? (said.some(words => words.includes('REFUSED')) ? 1 : 0), text);
  });

// Whether Claude Code 2.1.355, started in the root with each of these beside
// AGENTS.md, sent the text of AGENTS.md to a server that stood in for the API.
const LOADED = {
  'a line of its own': [{ 'CLAUDE.md': '- @AGENTS.md\n' }, true],
  './': [{ 'CLAUDE.md': 'x\n@./AGENTS.md\n' }, true],
  'a full stop after it': [{ 'CLAUDE.md': 'Read @AGENTS.md.\n' }, true],
  'an anchor': [{ 'CLAUDE.md': 'Read @AGENTS.md#rules first\n' }, true],
  'bold': [{ 'CLAUDE.md': 'Read **@AGENTS.md** first\n' }, true],
  'a table': [{ 'CLAUDE.md': '| a |\n| --- |\n| @AGENTS.md |\n' }, true],
  'a CLAUDE.md that is a link': [{ 'CLAUDE.md': { target: 'AGENTS.md' } }, true],
  '.claude/CLAUDE.md': [{ '.claude/CLAUDE.md': 'x\n@../AGENTS.md\n' }, true],
  '.claude/CLAUDE.md from the wrong folder': [{ '.claude/CLAUDE.md': 'x\n@AGENTS.md\n' }, false],
  'by another file': [{ 'CLAUDE.md': 'x\n@docs/r.md\n', 'docs/r.md': '@../AGENTS.md\n' }, true],
  'a linked file, from where it lies': [
    { 'CLAUDE.md': { target: 'docs/r.md' }, 'docs/r.md': '@../AGENTS.md\n' },
    true,
  ],
  'by a linked folder': [
    { 'CLAUDE.md': '@l/r.md\n', l: { target: 'docs' }, 'docs/r.md': '@../AGENTS.md\n' },
    true,
  ],
  'four imports deep': [
    { 'CLAUDE.md': '@1.md\n', '1.md': '@2.md\n', '2.md': '@3.md\n', '3.md': '@AGENTS.md\n' },
    true,
  ],
  'five imports deep': [
    { 'CLAUDE.md': '@1.md\n', '1.md': '@2.md\n', '2.md': '@3.md\n', '3.md': '@4.md\n', '4.md': '@AGENTS.md\n' },
    false,
  ],
  'another file': [{ 'CLAUDE.md': 'x\n@AGENTS.md.bak\n' }, false],
  'parentheses': [{ 'CLAUDE.md': 'Read (@AGENTS.md) first\n' }, false],
  'quotation marks': [{ 'CLAUDE.md': 'Read "@AGENTS.md" first\n' }, false],
  'a code span': [{ 'CLAUDE.md': 'x `` a ` @AGENTS.md ``\n' }, false],
  'a fence': [{ 'CLAUDE.md': 'x\n```\n@AGENTS.md\n```\n' }, false],
  'a comment': [{ 'CLAUDE.md': 'x\n<!--\n@AGENTS.md\n-->\n' }, false],
  'front matter': [{ 'CLAUDE.md': '---\nx: @AGENTS.md\n---\nx\n' }, false],
};
for (const [how, [files, loaded]] of Object.entries(LOADED))
  test(`diagnose.py: an import: ${how}`, () => {
    const { text } = says(repository('import', { 'AGENTS.md': big(3), ...files }));
    assert.equal(!text.includes('Claude Code does not load AGENTS.md'), loaded, text);
    assert.equal(text.includes('Claude Code reads all'), loaded, text);
  });

test('diagnose.py: a path in a submodule is unknown, not missing', () => {
  const at = repository('submodule', { 'AGENTS.md': '[a](lib/a.md) `lib/b.md` [c](lib) [d](gone.md)\n' });
  git(at, 'update-index', '--add', '--cacheinfo', `160000,${git(at, 'rev-parse', 'HEAD')}`.trim() + ',lib');
  git(at, 'commit', '-qm', 'x');
  const { text } = says(at);
  assert.match(text, /named {2}1 .*\n.*-> gone\.md/);
});

test('diagnose.py: a file name that is no UTF-8', () => {
  const at = repository('latin-1', { 'AGENTS.md': big(3), 'CLAUDE.md': IMPORT });
  const blob = git(at, 'rev-parse', 'HEAD:AGENTS.md').toString().trim();
  execFileSync('git', ['update-index', '--index-info'], {
    cwd: at,
    input: Buffer.from(`100644 ${blob}\tt\xe9st/AGENTS.md\n`, 'latin1'),
  });
  git(at, 'commit', '-qm', 'x');
  const { text, status } = says(at);
  assert.equal(status, 0, text);
  assert.match(text, /t\S+st\/AGENTS\.md/);
});

test('diagnose.py: an encoding that lacks a name does not stop it', () => {
  const at = repository('encoding', { 'AGENTS.md': '`文档/没有.md`\n' });
  const { text, status } = python([SCRIPT, at], { PYTHONIOENCODING: 'cp1252' });
  assert.equal(status, 0, text);
  assert.match(text, /文档\/没有\.md/);
});

test('diagnose.py: on Windows, where a path of the system is no path of git', () => {
  const at = repository('windows', {
    'AGENTS.md': '[a](docs/a.md) db/AGENTS.md\n',
    'CLAUDE.md': IMPORT,
    'docs/a.md': 'x',
    'db/AGENTS.md': big(3),
    'db/CLAUDE.md': IMPORT,
  });
  // Only the script sees the other os.path: subprocess still has to find git.
  const windows = [
    'import ntpath, os, subprocess, sys, types',
    'other = types.ModuleType("os")',
    'other.__dict__.update(os.__dict__, path=ntpath)',
    'code = open(sys.argv.pop(1)).read()',
    'sys.modules["os"], sys.modules["os.path"] = other, ntpath',
    'exec(code, {"__name__": "__main__"})',
  ].join('\n');
  const { text, status } = python(['-c', windows, SCRIPT, at]);
  assert.equal(status, 0, text);
  assert.match(text, /named {2}0 /);
  assert.match(text, /Claude Code reads all/);
});

test('diagnose.py: a folder that is no repository', () => {
  assert.equal(says(mkdtempSync(join(root, 'none-'))).status, 2);
  assert.equal(python([SCRIPT]).status, 2);
});
