// How a test calls what circuit-breaker.py is made of: the modules of cb/ beside it, as breaker-hook.py does.

/** The first lines of a Python script that has all modules of `cb`, as cb.core and so on, and prints with `out(...)`. */
export const loadCb = (scripts) => [
  "import json, os, sys",
  "sys.dont_write_bytecode = True",
  `sys.path.insert(0, ${JSON.stringify(scripts)})`,
  "import cb.admin, cb.approval, cb.commits, cb.core, cb.evidence, cb.gitctx, cb.hook_api, cb.messages, cb.paths",
  "import cb.preflight, cb.record, cb.rounds, cb.slices, cb.state, cb.view",
  "def patch(name, value):",
  "    # A module keeps what it has imported by name, so each of them gets the other value.",
  "    modules = [m for n, m in sorted(sys.modules.items()) if n.startswith('cb.') and hasattr(m, name)]",
  "    assert modules, name",
  "    for module in modules:",
  "        setattr(module, name, value)",
  "out = lambda value: print(json.dumps(value))",
];
