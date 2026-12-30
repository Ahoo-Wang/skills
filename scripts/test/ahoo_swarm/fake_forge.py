#!/usr/bin/env python3
import sys; sys.dont_write_bytecode = True
# Deterministic fake `gh` / `gt` binary for M3 forge, ship, and outcome tests.
# Reads scenario.json in its own directory and appends every call to calls.jsonl, with the text of its --body-file as "body".

import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
TOOL = os.path.basename(sys.argv[0])
ARGV = sys.argv[1:]


def load_scenario():
    with open(os.path.join(HERE, "scenario.json"), encoding="utf-8") as handle:
        return json.load(handle)


def record_call():
    call = {"tool": TOOL, "argv": ARGV}
    if "--body-file" in ARGV[:-1]:  # the CLI deletes that file as soon as this has ended
        try:
            with open(ARGV[ARGV.index("--body-file") + 1], encoding="utf-8", errors="replace") as handle:
                call["body"] = handle.read()
        except OSError:
            pass
    with open(os.path.join(HERE, "calls.jsonl"), "a", encoding="utf-8") as handle:
        handle.write(json.dumps(call) + "\n")


def match_rule(rule, tool, argv):
    if rule.get("tool") and rule["tool"] != tool:
        return False
    prefix = rule.get("prefix")
    if prefix is not None and argv[:len(prefix)] != prefix:
        return False
    contains = rule.get("contains")
    if contains is not None and not all(token in argv for token in contains):
        return False
    return True


def main():
    record_call()
    scenario = load_scenario()
    state_path = os.path.join(HERE, "state.json")
    state = {}
    if os.path.isfile(state_path):
        with open(state_path, encoding="utf-8") as handle:
            state = json.load(handle)
    counts = state.setdefault("counts", {})
    for idx, rule in enumerate(scenario.get("rules", [])):
        if not match_rule(rule, TOOL, ARGV):
            continue
        key = str(idx)
        seen = counts.get(key, 0)
        if rule.get("once") and seen > 0:
            continue
        counts[key] = seen + 1
        with open(state_path, "w", encoding="utf-8") as handle:
            json.dump(state, handle)
        if "stdout" in rule:
            out = rule["stdout"]
            if not isinstance(out, str):
                out = json.dumps(out)
            sys.stdout.write(out + ("\n" if out and not out.endswith("\n") else ""))
        if "stderr" in rule:
            sys.stderr.write(rule["stderr"] + "\n")
        return int(rule.get("exit", 0))
    sys.stderr.write("fake_forge: no matching rule for %s %s\n" % (TOOL, " ".join(ARGV)))
    return 1


if __name__ == "__main__":
    sys.exit(main())
