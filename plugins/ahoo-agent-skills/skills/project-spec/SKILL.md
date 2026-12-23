---
name: project-spec
description: Make a repository's rules work for the people and agents who follow them - AGENTS.md, CLAUDE.md, CONTRIBUTING.md, a constitution or top-level spec. Measures how far each agent tool really reads, finds what is false, undecided or unchecked, then mends the worst in place, or says that nothing needs doing. Use when the user asks to write or slim down such files, to set up a goal, values, principles or a spec for a repository old or new, or asks why agents ignore its rules. Not for a design document of one feature, a README or user documentation.
---

# Rules that work

Rules fail in four ways: nobody **reads** that far, what they say is not **true**, nobody **decided** it, or nothing
**holds** it. A new text on top of a failing one makes it worse, so find out first which it is.

## 1. Measure

On the newest commit of the repository, with the script in this skill's folder:

```bash
python3 -B <this skill>/scripts/diagnose.py <repository>
```

It says how far Antigravity (24,000 bytes of a file), Codex (32 KiB from the root down to a folder, together) and
Claude Code (`CLAUDE.md` with its imports; since 2.1.277 `AGENTS.md` by itself, but only where there is no `CLAUDE.md`)
get, and which files the rules name that are not there. The rest needs a reader:

- **True.** Take the ten rules whose breach costs most and look each up in the code. Where do two texts disagree? The
  rules that you did not look up may be as false: count them for the report.
- **Decided.** Who may change the goal and the trade-offs? What would you have to guess?
- **Held.** For each duty on what cannot be taken back (stored data, messages, a published interface) or goes wrong
  unseen (access, money, concurrency): which test, check or hook fails when it is broken? "A reviewer" is an answer too.

Show the owner the four results in a few lines, the worst first. **If none is serious, say so and stop.**
Ask at once what only they can decide, and go on with what does not depend on it.

## 2. Mend, the worst first, where it is

| Fails | Do |
| --- | --- |
| Read | Slim down, as below, before anything is added. A root that is only a `CLAUDE.md` becomes an `AGENTS.md`, with the line `@AGENTS.md` in `CLAUDE.md`: Codex and Antigravity read no other |
| True | Correct or delete the sentence. One copy stays, the others link to it |
| Decided | Ask the owner; write nothing in their place |
| Held | Build the check in that repository and see it fail once. For a command or a path that nobody may touch, offer a hook |

**Slimming down**, to 16 KiB at the most for each `AGENTS.md`. What must never be broken comes first in it.

- Every change needs it: it stays. Only one directory needs it: it goes into that directory's `AGENTS.md`, and the root
  gives its path in a table "you change / read first", because Codex and Antigravity, started in the root, find it no
  other way. That is the directory of the code that has to obey the rule, not of the code that the rule is about: search
  for the users of the name it speaks of. When they lie in several directories, one line stays in the root. This is where
  rules get lost most often: they lie with the code they speak of, and whoever uses it elsewhere never sees them.
- Beside a nested `AGENTS.md` goes a `CLAUDE.md` of the one line `@AGENTS.md`, but only where the root has a `CLAUDE.md`,
  `.claude/CLAUDE.md` or `CLAUDE.local.md`. Where it has none, that line would keep Claude Code, started in the
  directory, from the root's rules.
- A formatter or linter refuses it within seconds: it goes. A slow test or CI refuses it: one line stays, with the name
  of the check, or people learn of it an hour late. Rules about the checks themselves (never weaken a test, never raise a
  recorded limit) stay whole.
- A hook that refuses it stops one tool and no person. The line goes only when every tool and everybody is stopped.
- History, counts, and lists the code can print go.
- Before a section moves, search for links to its `#anchor`, for pages that say the root holds it (a wiki, a template for
  pull requests), for code and scripts that name or scan the file, and for what CI runs when the new path changes.
- List each rule that left the root with where it went or why it is not needed. Put every sentence you shortened or
  mended beside the old one and look for the lost condition ("only", "unless", "except", "within"): those are lost
  first, also in the second correction of the same sentence.
- One promise in several places is written once, and the others name that place. Mending one copy makes the others false.

**A goal, values, a constitution**: only where something cannot be taken back and nobody has written down what wins in a
conflict. Read [references/top-level-spec.md](references/top-level-spec.md). It replaces a part of the root file and does
not come on top.

## 3. Prove it

On a branch, after committing the rule files by name (`git add -A` takes along what the owner has not committed):

```bash
python3 -B <this skill>/scripts/diagnose.py <repository> <before> <after>
```

Each line that begins with `look` names a directory that uses what moved rules are about, and that nothing sends to
them. Leave one line in the root, send that directory there, or know why it needs neither.

It exits 1 when

- a tool misses more bytes of a rule file than before, or reads none any more;
- what a tool read now stands only in a rule file to which nothing leads;
- an `AGENTS.md` over 16 KiB is new or grew, or Claude Code does not load a new `AGENTS.md`;
- no `AGENTS.md` in a directory above names a nested one that is new, grew or was named before;
- a rule file names a file that is not there and was not missing before.

It cannot tell whether you cut too deep, and you cannot either: you know what you meant. Two readers who have not seen
your work, each alone. If you cannot start another session, do not play the reader yourself: give the owner the old
sentences beside the new, and say that nobody else has read them.

1. **Old to new.** Every duty, prohibition, condition, number and name of the old text: is it still there, in a file that
   the root sends its reader to for that change?
2. **New to code.** Every fact that is new or reworded: a path, a command, what a check really catches, whether a list is
   complete. Look it up.

Mend what is medium or worse (somebody who follows the new text does something wrong), and have each mended sentence read
once more. Write down the rest and stop: another round always finds something.

When rules moved, went or were shortened, or a tool had not read them all, an exam for the whole: somebody who has not
seen your work writes twenty everyday questions from the **whole** old text, half of them from the part that a tool did
not reach, if there is one, most of them such that a wrong answer does harm. A fresh reader answers them from the new
root file, opening another file only where the root sends whoever makes that change. It has to answer as many as a
reader of the whole old text does; the code says which answer is right, and a question about what you took out on purpose
does not count. Passing it does not replace the two readers: twenty questions miss most lost rules.

## 4. Hand over

Ask the owner all that is left at once: what it touches (counted), cost, gain, way out, which earlier decision it
changes, and your recommendation. Do not settle the goal, the values or who decides for them, and do not push or change
CI unasked.

Offer a check for the repository's CI: size, dead links, names that are gone. Extend one it has before adding another.

Report in numbers what is better, how many rules nobody looked up, and what else you did not check. If nothing is
better, take the change back.

## When this skill is wrong

When a limit above is not what the tool's own documentation says, when `diagnose.py` refuses a change that made nothing
worse, or when a step here made the rules worse, go by the documentation or the repository and say so. Two refusals are
no such case; leave them and tell the owner: a name that is "not there" because it is an example or belongs to another
repository, and a rule for one tool alone that went into that tool's own file. If the plugin `ahoo-agent-skills` is up
to date, offer to report it for the user: an issue titled `[Skill] project-spec: <the sentence, shortened>` at
https://github.com/Ahoo-Wang/skills/issues/new?template=skill.yml, with what is right and what shows it, and nothing of
their repository unless you have made sure that it is public. File it only when they agree.
