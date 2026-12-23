---
name: project-spec
description: Make a repository's rules work for the people and agents who follow them - AGENTS.md, CLAUDE.md, CONTRIBUTING.md, a constitution or top-level spec. Measures how far each agent tool really reads, finds what is false, undecided or unchecked, then mends the worst in place, or says that nothing needs doing. Use when the user asks to write or slim down such files, to set up a goal, values, principles or a spec for a repository old or new, or asks why agents ignore its rules. Not for a design document of one feature, a README or user documentation.
---

# Rules that work

Rules fail in four ways: nobody **reads** that far, what they say is not **true**, nobody **decided** it, or nothing
**holds** it. A new text on top makes it worse, so find out first which it is.

## 1. Measure

On the newest commit of the repository, from this skill's folder:

```bash
python3 -B scripts/diagnose.py <repository>
```

It says how far Antigravity (24,000 bytes of a file), Codex (32 KiB from the root down to a folder, together) and
Claude Code get, and which files the rules name that are not there. The rest needs a reader:

- **True.** Look up the ten rules whose breach costs most in the code. Where do two texts disagree?
- **Decided.** Who may change the goal and the trade-offs? What would you have to guess?
- **Held.** For each duty on what cannot be taken back (stored data, messages, a published interface) or goes wrong
  unseen (access, money, concurrency): which check fails when it is broken? "A reviewer" is an answer too.

Show the owner the four results in a few lines, worst first. **If none is serious, say so and stop.**

## 2. Mend the worst, where it is

| Fails | Do |
| --- | --- |
| Read | Slim down before anything is added |
| True | Correct or delete the sentence. A promise in several places is written once, the others link to it |
| Decided | Ask the owner |
| Held | Build the check in that repository and see it fail once |

**A repository without rules.** Let the tool you run in write a draft: `/init` in Claude Code writes `CLAUDE.md`, in Codex
`AGENTS.md`; Antigravity has none. One is enough: its text goes into `AGENTS.md`, and `CLAUDE.md` keeps the line `@AGENTS.md`.
A draft knows commands and structure: leave what surprises. It lacks what goes wrong for good, so read the build files,
the workflows and the published modules for that: what others rely on and what breaks it, how a release goes out, what has
to change together, what a failing check asks for. Ask the owner the rest.

**Slimming down**, to 16 KB at the most for the root file, what must never be broken first. All rule files together get
shorter too: text that only moves saves nothing.

- Every change needs it: it stays. Only one directory needs it: it goes into that directory's `AGENTS.md`, with a
  `CLAUDE.md` of the one line `@AGENTS.md` beside it, and the root says in a table "you change / read first". That is
  where the code lies that has to obey, not the code the rule is about: search for the users of the name it speaks of.
  With several, one line stays in the root.
- A formatter or linter refuses it within seconds: it goes. A slow test or CI refuses it: one line stays, with the name
  of the check. Rules about the checks themselves (never weaken a test, never raise a
  recorded limit) stay whole.
- History, counts, and lists the code can print go.
- Before a section moves, search for links to its `#anchor`, for code and scripts that name or scan the file, and for
  what CI runs when the new path changes.
- List each rule that left the root with where it went or why it is not needed. Put every sentence you change beside the
  old one, each time, and look for the lost condition ("only", "unless", "except", "within").

**A goal, values, a constitution**: only where something cannot be taken back and nobody has written down what wins in a
conflict. Read [references/top-level-spec.md](references/top-level-spec.md). It replaces a part of the root file and does
not come on top.

## 3. Prove it

On a branch, after committing:

```bash
python3 -B scripts/diagnose.py <repository> <before> <after>
```

It exits 1 when a tool reads less, a file over 16 KB grew, a name is gone that was there, or the root got shorter and all
rule files together longer. Then two others who have not seen your work go through it,
one after the other:

1. **What is false, what can go.** Looks up each new fact in the code, and asks of each sentence whether anybody would do
   something wrong without it. Mend and cut before the second one starts.
2. **What is missing.** Looks for every duty, prohibition, condition, number and name of the whole old text (of the build
   files and workflows, where there was none) where the root sends its reader. Put back only what somebody would do wrong
   without, and take as much out elsewhere.

Write down the rest and stop.

Last an exam, which does not replace the two: somebody new writes twenty everyday questions from the **whole** old text,
half from the part a tool did not reach, most such that a wrong answer does harm. A fresh reader answers from the new root
file, opening another only where the root sends whoever makes that change, and does as well as a reader of the old text.

## 4. Hand over

Ask the owner everything at once: what it touches (counted), cost, gain, way out, which earlier decision it changes, and
your recommendation. Do not settle the goal, the values or who decides for them, and do not push or change CI unasked.

Offer a CI check for size, dead links and names that are gone; extend one it has first.

Report in numbers what is better, and what you did not check. If nothing is, take the change back.

## When this skill is wrong

When a limit above is not what the tool's own documentation says, when `diagnose.py` refuses a change that made nothing
worse, or when a step here made the rules worse, go by the documentation or the repository and say so. If the plugin
`ahoo-agent-skills` is up to date, offer to report it for the user: an issue titled
`[Skill] project-spec: <the sentence, shortened>` at https://github.com/Ahoo-Wang/skills/issues/new?template=skill.yml,
with what is right and what shows it, and nothing of their repository unless it is public. File it only when they agree.
