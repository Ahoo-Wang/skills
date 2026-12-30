"""Production or test: the path classifier."""

from __future__ import annotations

import os
import re

from cb.core import CHANGE_EVIDENCE, SLICE_CHECK, StateUnavailable, _warn, load_script

# Configuration that decides what is built, shipped, allowed or guarded. It is changed as production code is, although
# its extension is that of data. Each rule looks at a path in small letters.
SENSITIVE_RULES = (
    (
        "ci",
        re.compile(
            r"\A\.github/(?:workflows|actions)/.+|\A\.(?:gitea|forgejo)/workflows/.+|\A\.circleci/.+"
            r"|\A\.gitlab-ci\.ya?ml\Z|\Aazure-pipelines\.ya?ml\Z|(?:\A|/)jenkinsfile\Z",
            re.DOTALL,
        ),
    ),
    (
        "build",
        re.compile(
            r"(?:\A|/)(?:package\.json|pnpm-workspace\.yaml|pom\.xml|cargo\.toml|pyproject\.toml|go\.mod"
            r"|libs\.versions\.toml|(?:gnu)?makefile|(?:build|settings)\.gradle(?:\.kts)?|dockerfile(?:\.[\w-]+)?"
            r"|[\w.-]+\.dockerfile|containerfile|(?:docker-)?compose[\w.-]*\.ya?ml)\Z"
        ),
    ),
    ("infra", re.compile(r"\.(?:tf|tfvars)\Z|(?:\A|/)(?:k8s|helm)/.+", re.DOTALL)),
    (
        "control",
        re.compile(
            r"(?:\A|/)(?:hooks\.json|\.mcp\.json|schemas/.+\.(?:json|jsonc|ya?ml|toml|xsd|avsc)"
            r"|\.[\w-]+-plugin/[^/]+\.json|\.claude/settings[\w.-]*\.json)\Z",
            re.DOTALL,
        ),
    ),
    ("security", re.compile(r"(?:\A|/)codeowners\Z|\.(?:rego|cedar)\Z")),
)
# security.yml, app-auth.json and rbac.prod.toml, but neither author.json nor retry-policy.yaml.
SECURITY_CONFIG_RE = re.compile(
    r"\A(?:[\w.-]*[._-])?(?:security|auth|authn|authz|oauth2?|oidc|saml|rbac|acl|iam|permissions?|cors|csp)"
    r"(?:[._-][\w.-]*)?\.(?:json|jsonc|json5|ya?ml|toml|xml|properties|conf|ini|cfg)\Z"
)
# Of these, what a forge or a tool reads at this very place of the repository, whatever the file is called. deploy.test.yml
# is a workflow like any other, and no test.
ALWAYS_LIVE_RE = re.compile(
    r"\A\.github/(?:workflows|actions)/.+|\A\.(?:gitea|forgejo)/workflows/.+|\A\.circleci/.+"
    r"|\A\.gitlab-ci\.ya?ml\Z|\Aazure-pipelines\.ya?ml\Z|\A(?:\.github/)?codeowners\Z|\A\.claude/settings[\w.-]*\.json\Z",
    re.DOTALL,
)
TRANSLATION_DIRS = frozenset("locales locale i18n l10n lang langs translations".split())
DOCUMENT_EXTENSIONS = frozenset("md mdx markdown rst adoc txt png jpg jpeg gif svg webp".split())


def _lower_extension(lower: str) -> str:
    """The extension of a file name in small letters; "" for .gitignore, which has none."""
    return lower.rpartition(".")[2] if "." in lower.lstrip(".") else ""


def _rule_path(rel: str) -> str:
    """A path of the worktree as the rules of sensitive configuration look at it: in small letters, without a leading ./"""
    path = rel.lower()
    while path.startswith("./"):
        path = path[2:]
    return path


def sensitive_kind(rel: str) -> str:
    """What kind of sensitive configuration a path of the worktree is: ci, build, infra, control, security, or ""."""
    path = _rule_path(rel)
    *directories, base = path.split("/")
    if _lower_extension(base) in DOCUMENT_EXTENSIONS:
        return ""
    for kind, rule in SENSITIVE_RULES:
        if rule.search(path):
            return kind
    if SECURITY_CONFIG_RE.match(base) and not TRANSLATION_DIRS & set(directories):
        return "security"
    return ""


NON_SOURCE_EXTENSIONS = frozenset(
    # Documents, then data and configuration, lock files, and images, fonts and other assets.
    "md mdx markdown rst adoc asciidoc txt pdf log "
    "json jsonc json5 jsonl ndjson yaml yml toml xml ini cfg conf properties plist csv tsv "
    "lock lockfile sum mod "
    "png jpg jpeg gif svg webp ico bmp tiff avif woff woff2 ttf otf eot mp3 mp4 webm wav".split()
)
NON_SOURCE_NAMES = frozenset(
    "license licence notice readme changelog authors contributing copying codeowners .git .env .ds_store "
    ".gitattributes .gitmodules .gitkeep .editorconfig .mailmap .tool-versions .python-version .node-version "
    "gradlew gradlew.bat mvnw mvnw.cmd gemfile gemfile.lock".split()
)
# LICENSE-APACHE, LICENSE.MIT, license-mit and .env.local. But license.ts and license-check.py are code.
NON_SOURCE_NAME_RE = re.compile(r"\A(?:LICEN[CS]E[-.][\w.-]+|licen[cs]e-[\w-]+|\.env\.[\w.-]+)\Z")
BUILD_CONFIG_RE = re.compile(
    r"(?:\.gradle\.kts|\.gradle|\.sbt|\.cmake|\.mk|\.dockerfile"
    r"|\A\.[\w.-]+rc(?:\.[cm]?[jt]s)?|\A\.[\w.-]*ignore"
    r"|\A(?:gnu)?makefile|\Adockerfile(?:\.[\w-]+)?|\Ajenkinsfile)\Z"
)
# `*.config.ts` configures a tool at the root of the repository, or below it when it is named after one.
JS_CONFIG_RE = re.compile(r"\.config\.[cm]?[jt]s\Z")
JS_TOOLS = frozenset(
    "astro babel commitlint craco cypress docusaurus drizzle esbuild eslint gatsby jest karma knip lint-staged metro "
    "next nuxt playwright postcss prettier quasar release remix rolldown rollup rsbuild rspack storybook stylelint "
    "svelte tailwind tsdown tsup turbo typedoc uno unocss vite vitest vue wdio webpack".split()
)
JVM_LAYOUT_RE = re.compile(r"(?:^|/)src/([^/]+)/(?:java|kotlin|scala|groovy|resources)/")
TEST_DIRS = frozenset("test tests __tests__ __mocks__ e2e spec specs fixtures testdata test_data testing".split())
TEST_DIR_SUFFIXES = (".tests", ".test", "-test", "-tests", "_test", "_tests")
TEST_NAME_GLOBS = (
    "*.test.* *.spec.* *.tests.* *_test.go *_test.py *_test.rs *_test.rb *_spec.rb test_*.py conftest.py "
    "*Test.kt *Tests.kt *Spec.kt *Test.java *Tests.java *Spec.java *Test.scala *Spec.scala "
    "*Test.groovy *Spec.groovy *Tests.cs *Test.cs *Test.swift *Tests.swift *Test.php *Test.cpp *Test.cc"
).split()
_TEST_NAME_RE = re.compile(
    "|".join("\\A" + ".*".join(re.escape(part) for part in glob.split("*")) + "\\Z" for glob in TEST_NAME_GLOBS)
    + r"|[a-z0-9]IT\.(?:java|kt)\Z",  # UserServiceIT.java, but neither AUDIT.java nor SPLIT.java
    re.DOTALL,
)

_slice_check_module = None


def _slice_check():
    """slice-check.py, loaded only when test_paths or gates have to be read; None when that fails."""
    global _slice_check_module
    if _slice_check_module is None:
        try:
            _slice_check_module = load_script("_slice_check", SLICE_CHECK)
        except Exception as exc:  # the caller then treats every path as if test_paths were absent
            _warn("WARNING: slice-check.py cannot be loaded, test_paths are ignored: %s" % exc)
            return None
    return _slice_check_module


_change_evidence_module = None


def _change_evidence():
    """change-evidence.py, loaded only when a slice is at stake.

    Raises StateUnavailable when that fails: without it nobody can tell what a change needs.
    """
    global _change_evidence_module
    if _change_evidence_module is None:
        try:
            _change_evidence_module = load_script("_change_evidence", CHANGE_EVIDENCE)
        except Exception as exc:
            raise StateUnavailable("change-evidence.py cannot be loaded: %s" % exc)
    return _change_evidence_module


def _matches_test_paths(rel: str, test_paths) -> bool:
    patterns = [p for p in (test_paths or []) if isinstance(p, str)]
    module = _slice_check() if patterns else None
    if module is None:
        return False
    for raw in patterns:
        try:
            compiled = module.CompiledPattern(raw, is_forbidden=False)
        except ValueError:
            continue
        # `**`, `*`, `**/*.kt` or `.` would declare the whole repository a test.
        if any(seg and not any(ch in seg for ch in "*?[") for seg in compiled.pat.split("/")) and compiled.matches(rel):
            return True
    return False


def _relative_to(path: str, root: str | None) -> str | None:
    """`path` below `root` ("" for the root itself), or None when it is elsewhere."""
    if not root:
        return None
    for p, r in ((path, os.path.normpath(root)), (os.path.realpath(path), os.path.realpath(root))):
        if p == r:
            return ""
        if p.startswith(r.rstrip("/") + "/"):
            return p[len(r.rstrip("/")) + 1 :]
    return None


def _by_layout(rel: str) -> str:
    """What the place and the name of a file say: jvm_source_set for production, the reason why it is a test, or ""."""
    # JVM source sets are final: src/main/kotlin/app/spec/Spec.kt is production, whatever comes behind them says.
    m = JVM_LAYOUT_RE.search(rel)
    if m:
        source_set = m.group(1).lower()
        is_test = source_set.startswith("test") or source_set.endswith("test") or source_set == "it"
        return "jvm_test_source_set" if is_test else "jvm_source_set"
    for seg in rel.lower().split("/")[:-1]:
        if seg in TEST_DIRS or seg.endswith(TEST_DIR_SUFFIXES):
            return "test_directory"
    return "test_name" if _TEST_NAME_RE.search(os.path.basename(rel)) else ""


def classify_path(
    path: str, worktree_root: str | None = None, gitdir: str | None = None, artifact_dir: str | None = None,
    test_paths: list[str] | None = None,
) -> tuple[bool, str]:
    """(is production source, which step decided). A relative path is relative to `worktree_root`.

    Pass `worktree_root` with an absolute path: without it, directories above the repository count too.
    """
    # 1. Runtime state, artifacts and everything outside of the guarded worktree.
    absolute = os.path.isabs(path)
    full = os.path.normpath(path if absolute else os.path.join(worktree_root or "", path))
    if absolute or worktree_root:
        # A worktree may lie below the git directory (.git/collab/wt/x). What is in it is no runtime state.
        if _relative_to(full, gitdir) is not None and (
            not worktree_root or _relative_to(os.path.normpath(worktree_root), gitdir) is None
            or _relative_to(full, worktree_root) is None
        ):
            return False, "gitdir"
        # An artifact directory that contains the worktree would exempt all of it.
        if _relative_to(full, artifact_dir) is not None and (
            not worktree_root or _relative_to(os.path.normpath(worktree_root), artifact_dir) is None
        ):
            return False, "artifact_dir"
    if worktree_root:
        inside = _relative_to(full, worktree_root)
        if inside is None:
            return False, "outside_worktree"
        rel = inside
    else:
        rel = full.lstrip("/")
        if rel == ".." or rel.startswith("../"):
            return False, "outside_worktree"
    base = os.path.basename(rel)
    lower = base.lower()

    # 2. Sensitive configuration, unless it lies among tests or is named like one, and is not live where it is all the same.
    # What a slice declares to be tests does not count here: a contract could take its own workflow out of sight with it.
    layout = _by_layout(rel)
    if sensitive_kind(rel):
        is_live = layout in ("", "jvm_source_set") or bool(ALWAYS_LIVE_RE.search(_rule_path(rel)))
        return (True, "sensitive_config") if is_live else (False, layout)

    # 3. Documents, data, configuration, and build scripts.
    if _lower_extension(lower) in NON_SOURCE_EXTENSIONS or lower in NON_SOURCE_NAMES or NON_SOURCE_NAME_RE.search(base):
        return False, "non_source"
    if BUILD_CONFIG_RE.search(lower):
        return False, "build_config"
    if JS_CONFIG_RE.search(lower) and ("/" not in rel or lower.split(".")[0] in JS_TOOLS):
        return False, "build_config"

    # 4. What the slice declares to be tests.
    if _matches_test_paths(rel, test_paths):
        return False, "test_paths"

    # 5. JVM source sets, then test directories, then the names of test files. Anything else is production.
    return layout in ("", "jvm_source_set"), layout or "production"


def is_production_source(
    path: str, worktree_root: str | None = None, gitdir: str | None = None, artifact_dir: str | None = None,
    test_paths: list[str] | None = None,
) -> bool:
    """Whether a change of `path` is what T2 to T4 slices leave to an `implement` run."""
    return classify_path(path, worktree_root, gitdir, artifact_dir, test_paths)[0]
