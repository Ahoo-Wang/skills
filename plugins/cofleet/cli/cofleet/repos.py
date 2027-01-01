from __future__ import annotations
# What holds for a repository: what its target branch declares in .cofleet.json. When that names no gate, the usual way to test the
# repository is looked for in the files of the target. Nothing that is set on this computer has a say in it.

import re

from cofleet import config, gitio
from cofleet.base import canonical, parse_json, sha256

EXECUTABLE = "100755"
PLAIN = ("100644", EXECUTABLE)
MAKEFILES = ("GNUmakefile", "makefile", "Makefile")  # in the order in which GNU make looks for them
# What a lock file says about who runs the scripts of a package.json. Without one it is npm.
RUNNERS = (("pnpm-lock.yaml", "pnpm"), ("yarn.lock", "yarn"), ("bun.lock", "bun"), ("bun.lockb", "bun"))
NODE = {"npm": ["npm", "test"], "pnpm": ["pnpm", "test"], "yarn": ["yarn", "test"], "bun": ["bun", "run", "test"]}
# On --merged a temporary clone has no node_modules; install first only when the selected runner's own lock file stands at the target root.
NODE_MERGED = {
    "npm": (("package-lock.json",), ["sh", "-c", "npm ci && npm test"]),
    "pnpm": (("pnpm-lock.yaml",), ["sh", "-c", "pnpm install --frozen-lockfile && pnpm test"]),
    "yarn": (("yarn.lock",), ["sh", "-c", "yarn install && yarn test"]),
    "bun": (("bun.lock", "bun.lockb"), ["sh", "-c", "bun install --frozen-lockfile && bun run test"]),
}
PYTEST = ["python3", "-B", "-m", "pytest", "-p", "no:cacheprovider"]  # it must leave nothing in the tree that it tests
PYTEST_INI = ("pytest.ini", ".pytest.ini")
# A table or a section by which a file that has other uses too says that pytest is run here.
PYTEST_TABLES = (("pyproject.toml", rb"(?m)^\[tool\.pytest\b"), ("tox.ini", rb"(?m)^\[pytest\]"), ("setup.cfg", rb"(?m)^\[tool:pytest\]"))
# The gate, the files of which any one speaks for it, the wrapper that a repository may bring along, and the program without that.
JVM = (
    ("gradle-test", ("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts"), "gradlew", "gradle"),
    ("maven-test", ("pom.xml",), "mvnw", "mvn"),
)


def _makes_test(text: bytes) -> bool:
    """Whether a Makefile has a target `test`. A recipe begins with a tab, `#` begins a comment, and `:=` sets a variable."""
    for row in text.decode("utf-8", "replace").splitlines():
        clean = row.partition("#")[0]
        head, colon, rest = clean.partition(":")
        if colon and not row.startswith("\t") and not rest.lstrip(":").startswith("=") and "=" not in head and "test" in head.split():
            return True
    return False


def _node(names: set, text: bytes) -> list | None:
    """The call of the script `test` of a package.json, unless there is none, or only the one that `npm init` puts there."""
    try:
        value = parse_json(text)
    except ValueError:
        return None
    scripts = value.get("scripts") if isinstance(value, dict) else None
    script = scripts.get("test") if isinstance(scripts, dict) else None
    if not isinstance(script, str) or not script.strip() or "no test specified" in script:
        return None
    named = re.match(r"(npm|pnpm|yarn|bun)@", str(value.get("packageManager") or ""))
    return NODE[named.group(1) if named else next((runner for lock, runner in RUNNERS if lock in names), "npm")]


def _jvm(names: set, executable: set | None) -> dict:
    """{id: argv} for Gradle and Maven: `test` alone, for `check` and `verify` may want more than a computer has. A wrapper that git does
    not let anybody start is none."""
    found = {}
    for gate_id, markers, wrapper, program in JVM:
        if not names.isdisjoint(markers):
            can_start = wrapper in names and (executable is None or wrapper in executable)
            found[gate_id] = ["./" + wrapper if can_start else program, "test"]
    return found


def discover(names: set, read, executable: set | None = None) -> dict:
    """{id: argv}: how a repository is tested by the usual signs, from the names of the files at its root and what `read` gives for one.
    `executable` are those of them that can be started; None when nobody knows, and then each of them can. A Makefile with a target `test`
    is what its own people have put together from the rest, so it stands alone."""
    makefile = next((name for name in MAKEFILES if name in names), None)
    if makefile and _makes_test(read(makefile)):
        return {"make-test": ["make", "test"]}
    found = {"node-test": _node(names, read("package.json")) if "package.json" in names else None}
    has_pytest = not names.isdisjoint(PYTEST_INI) or any(name in names and re.search(table, read(name)) for name, table in PYTEST_TABLES)
    found["pytest"] = PYTEST if has_pytest else None
    found["go-test"] = ["go", "test", "./..."] if "go.mod" in names else None
    found["cargo-test"] = ["cargo", "test", *(["--locked"] if "Cargo.lock" in names else [])] if "Cargo.toml" in names else None
    found.update(_jvm(names, executable))
    return {name: argv for name, argv in found.items() if argv}


# Coarse language and build/lockfile paths for auto-discovered gates (make-test stays unscoped).
AUTO_PATHS = {
    "node-test": ["**/*.js", "**/*.jsx", "**/*.ts", "**/*.tsx", "**/*.mjs", "**/*.cjs", "**/*.mts", "**/*.cts",
                  "**/*.vue", "**/*.svelte", "**/package.json", "**/pnpm-lock.yaml", "**/pnpm-workspace.yaml",
                  "**/yarn.lock", "**/package-lock.json", "**/npm-shrinkwrap.json", "**/.npmrc",
                  "**/bun.lock", "**/bun.lockb", "**/tsconfig*.json"],
    "pytest": ["**/*.py", "**/pyproject.toml", "**/pytest.ini", "**/.pytest.ini", "**/tox.ini",
               "**/setup.cfg", "**/requirements*.txt", "**/uv.lock", "**/poetry.lock", "**/Pipfile.lock"],
    "go-test": ["**/*.go", "**/go.mod", "**/go.sum", "**/go.work", "**/go.work.sum"],
    "cargo-test": ["**/*.rs", "**/Cargo.toml", "**/Cargo.lock", "**/.cargo/config.toml"],
    "gradle-test": ["**/*.kt", "**/*.kts", "**/*.java", "**/*.groovy", "**/*.scala", "**/build.gradle*",
                    "**/settings.gradle*", "**/gradle.properties", "**/gradle.lockfile", "**/gradle/**",
                    "**/gradlew", "**/gradlew.bat"],
    "maven-test": ["**/*.java", "**/*.kt", "**/*.scala", "**/pom.xml", "**/mvnw", "**/mvnw.cmd", "**/.mvn/**"],
}


def _gate(name: str, argv: list, names: set) -> dict:
    """A discovered gate with coarse language paths and `merged_argv` for a Node runner whose own lock file is at the target root."""
    gate = dict(config.GATE, argv=argv)
    if name in AUTO_PATHS:
        gate["paths"] = list(AUTO_PATHS[name])
    if name == "node-test":
        locks, merged = NODE_MERGED[argv[0]]
        if not names.isdisjoint(locks):
            gate["merged_argv"] = merged
    return gate


def _discovered(root: str, target_tip: str, declared: config.RepoConfig) -> config.RepoConfig:
    """The same with the gates that the files of the target speak for. Never those of HEAD: a change must not say how it is tested."""
    rows = [row.split(b"\t", 1) for row in gitio.git(root, "ls-tree", "-z", "--full-tree", target_tip).split(b"\0")[:-1]]
    modes = {gitio.text(path): about.decode("ascii").split()[0] for about, path in rows}
    names = {name for name, mode in modes.items() if mode in PLAIN}
    executable = {name for name in names if modes[name] == EXECUTABLE}
    found = discover(names, lambda name: gitio.base_file(root, target_tip, name)[1], executable)
    gates = {name: _gate(name, argv, names) for name, argv in found.items()}
    return declared._replace(oid="auto:" + sha256(canonical(gates)), gates=gates) if gates else declared


def load(root: str, target_tip: str) -> config.RepoConfig:
    """What holds for a change onto this commit of the target. Its `oid` is the blob of .cofleet.json, or "auto:<sha256>" when the gates were
    found: whatever changes them ends what was proved under the old ones."""
    declared = config.load_repo_config(gitio.base_file(root, target_tip, config.REPO_CONFIG))
    return declared if declared.gates else _discovered(root, target_tip, declared)
