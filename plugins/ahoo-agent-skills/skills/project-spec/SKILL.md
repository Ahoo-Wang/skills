---
name: project-spec
description: Make a repository's rules work for the people and agents who follow them - AGENTS.md, CLAUDE.md, CONTRIBUTING.md, a constitution or top-level spec. Measures how far each agent tool really reads, finds what is false, undecided or unchecked, then mends the worst in place, or says that nothing needs doing. Use when the user asks to write or slim down such files, to set up a goal, values, principles or a spec for a repository old or new, or asks why agents ignore its rules. Not for a design document of one feature, a README or user documentation.
---

# Rules that work

Rules fail in four ways: nobody **reads** that far, what they say is not **true**, nobody **decided** it, or nothing
**holds** it. A new text on top of a failing one makes it worse, so find out first which it is.

## 1. Measure

On the newest commit of the repository, from this skill's folder:

```bash
python3 -B scripts/diagnose.py <repository>
```

It says how far Antigravity (24,000 bytes of a file), Codex (32 KiB from the root down to a folder, together) and
Claude Code (`CLAUDE.md` with its imports; since 2.1.277 `AGENTS.md` by itself, but only where there is no `CLAUDE.md`)
get, and which files the rules name that are not there. The rest needs a reader:

- **True.** Take the ten rules whose breach costs most and look each up in the code. Where do two texts disagree?
- **Decided.** Who may change the goal and the trade-offs? What would you have to guess?
- **Held.** For each duty on what cannot be taken back (stored data, messages, a published interface) or goes wrong
  unseen (access, money, concurrency): which test or check fails when it is broken? "A reviewer" is an answer too.

Show the owner the four results in a few lines, the worst first. **If none is serious, say so and stop.**

## 2. Mend the worst, where it is

| Fails | Do |
| --- | --- |
| Read | Slim down, as below, before anything is added |
| True | Correct or delete the sentence. One copy stays, the others link to it |
| Decided | Ask the owner, as below |
| Held | Build the check in that repository and see it fail once |

**A rule that the code broke again after two merged fixes** gets one home, now at the latest, before its places are
mended: a check that refuses it, a type whose use the compiler enforces, one function, or one table of cases that every
place runs. Ask the owner first, with the number of places, because it changes code. What loses data or lets somebody
see or do what they may not cannot wait for that: tell the owner at once, and offer the small fix first and the home
after it. Once the home stands, somebody who did not build it looks for what escapes it.

**Slimming down**, to 16 KB at the most for the root file. What must never be broken comes first in it.

- Every change needs it: it stays. Only one directory needs it: it goes into that directory's `AGENTS.md`, with a
  `CLAUDE.md` of the one line `@AGENTS.md` beside it where the root has a `CLAUDE.md` too (where it has none, that line
  would keep Claude Code, started in the directory, from the root's rules), and the root says in a table "you change /
  read first". That is the directory of the code that has to obey the rule, not of the code that the rule is about:
  search for the users of the name it speaks of. When they lie in several directories, one line stays in the root. A rule
  that must hold everywhere never moves down.
- A formatter or linter refuses it within seconds: it goes. A slow test or CI refuses it: one line stays, with the name
  of the check, or people learn of it an hour late. Rules about the checks themselves (never weaken a test, never raise a
  recorded limit) stay whole.
- History, counts, and lists the code can print go.
- Before a section moves, search for links to its `#anchor`, for code and scripts that name or scan the file, and for
  what CI runs when the new path changes.
- List each rule that left the root with where it went or why it is not needed. Put every sentence you shortened or
  mended beside the old one and look for the lost condition ("only", "unless", "except", "within"): those go first, also
  in the second correction of the same sentence.
- One promise in several places is written once, and the others name that place. Mending one copy makes the others false.

**A goal, values, a constitution**: only where something cannot be taken back and nobody has written down what wins in a
conflict. Read [references/top-level-spec.md](references/top-level-spec.md). It replaces a part of the root file and does
not come on top.

## 3. Prove it

On a branch, after committing:

```bash
python3 -B scripts/diagnose.py <repository> <before> <after>
```

It exits 1 when a tool misses more bytes of a rule file than before or reads none any more, when what it read now stands
only in a rule file to which nothing leads, when an `AGENTS.md` over 16 KB is new or grew, when Claude Code does not load
a new one, when none above names a nested one that is new, grew or was named before, and when a rule file names a file
that is not there and was not missing before. It cannot tell whether you cut too deep, and you cannot either: you know
what you meant. Two readers who have not seen your work, each alone:

1. **Old to new.** Every duty, prohibition, condition, number and name of the old text: is it still there, in a file that
   the root sends its reader to for that change?
2. **New to code.** Every fact that is new or reworded: a path, a command, what a check really catches, whether a list is
   complete. Look it up.

Mend what is medium or worse (somebody who follows the new text does something wrong), and have each mended sentence read
once more. Write down the rest and stop: another round always finds something.

Then an exam, for the whole: somebody who has not seen your work writes twenty everyday questions from the **whole** old
text, half of them from the part a tool did not reach, most of them such that a wrong answer does harm. A fresh reader
answers them from the new root file, opening another file only where the root sends whoever makes that change. It has to
answer as many as a reader of the whole old text does. Passing it does not replace the two readers: twenty questions miss
most lost rules.

## 4. Hand over

Ask the owner everything at once: what it touches (counted), cost, gain, way out, which earlier decision it changes, and
your recommendation. Do not settle the goal, the values or who decides for them, and do not push or change CI unasked.

Offer a check for the repository's CI: size, dead links, names that are gone. Extend one it has before adding another.

Report in numbers what is better, and what you did not check. If nothing is, take the change back. How many issues are
open is no such number: it says how hard somebody looked, not how much is wrong, and leaving a review out keeps it low
and mends nothing. When the owner wants to say of a release that it has no known breach, read
[references/release.md](references/release.md).

## When this skill is wrong

When a limit above is not what the tool's own documentation says, when `diagnose.py` refuses a change that made nothing
worse, or when a step here made the rules worse, go by the documentation or the repository and say so. A name listed as
"not there" that is an example or belongs to another repository is no such case. If the plugin `ahoo-agent-skills` is up
to date, offer to report it for the user: an issue titled `[Skill] project-spec: <the sentence, shortened>` at
https://github.com/Ahoo-Wang/skills/issues/new?template=skill.yml, with what is right and what shows it, and nothing of
their repository unless it is public. File it only when they agree.
