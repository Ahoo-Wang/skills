from __future__ import annotations
# How much a change can break, by its paths and its size alone. Pure: nobody can talk it down, only a waiver of the user.

import re
from typing import Iterable, NamedTuple

LEVELS = ("routine", "high")


class Change(NamedTuple):
    path: str
    status: str
    old_mode: str
    new_mode: str
    added: int
    deleted: int
    binary: bool


def _any(*patterns: str) -> re.Pattern:
    return re.compile("|".join(patterns), re.DOTALL)


# Each rule looks at a path in small letters. Whatever a reason names, it counts for deleted paths too.
RULES = (
    ("ci", _any(
        r"\A\.github/(?:workflows|actions)/.+", r"\A\.(?:gitea|forgejo)/workflows/.+", r"\A\.(?:circleci|buildkite)/.+",
        r"\A\.gitlab-ci\.ya?ml\Z", r"\Aazure-pipelines\.ya?ml\Z", r"\A\.travis\.ya?ml\Z", r"(?:\A|/)jenkinsfile\Z",
    )),
    ("build", _any(
        r"(?:\A|/)(?:package\.json|pnpm-workspace\.yaml|pom\.xml|cargo\.toml|pyproject\.toml|go\.mod|libs\.versions\.toml"
        r"|(?:gnu)?makefile|(?:build|settings)\.gradle(?:\.kts)?|dockerfile(?:\.[\w-]+)?|[\w.-]+\.dockerfile|containerfile"
        r"|(?:docker-)?compose[\w.-]*\.ya?ml|setup\.(?:py|cfg)|cmakelists\.txt|build\.(?:rs|sbt)|gemfile|composer\.json"
        r"|[^/]+\.csproj|gradlew(?:\.bat)?|mvnw(?:\.cmd)?|gradle(?:-wrapper)?\.properties|\.npmrc|\.yarnrc\.yml|requirements[^/]*\.txt"
        r"|\.?pytest\.ini|tox\.ini)\Z", r"(?:\A|/)(?:gradle/wrapper|\.mvn|buildsrc)/.+",  # options and build logic can switch the tests off
    )),
    ("deps_lock", _any(
        r"\.lock\Z", r"(?:\A|/)(?:package-lock\.json|npm-shrinkwrap\.json|pnpm-lock\.yaml|go\.sum|gradle\.lockfile)\Z",
    )),
    ("infra", _any(r"\.(?:tf|tfvars)\Z", r"(?:\A|/)(?:k8s|helm)/.+")),
    ("plugin", _any(
        r"(?:\A|/)\.[^/]+-plugin/.+", r"(?:\A|/)(?:hooks|\.husky|\.githooks|schemas)/.+", r"(?:\A|/)skills/(?:.+/)?prompts/.+",
        r"(?:\A|/)(?:hooks\.json|\.mcp\.json|mcp_config\.json|skill\.md|\.cofleet\.json)\Z",
        r"(?:\A|/)\.claude/settings[^/]*\.json\Z", r"(?:\A|/)(?:agents|rules)/[^/]+\.md\Z",
    )),
    ("security", _any(r"(?:\A|/)codeowners\Z", r"\.(?:rego|cedar)\Z")),
)
# security.yml, app-auth.json and rbac.prod.toml, but neither author.json nor retry-policy.yaml.
SECURITY_CONFIG = re.compile(
    r"\A(?:[\w.-]*[._-])?(?:security|auth|authn|authz|oauth2?|oidc|saml|rbac|acl|iam|permissions?|cors|csp)"
    r"(?:[._-][\w.-]*)?\.(?:json|jsonc|json5|ya?ml|toml|xml|properties|conf|ini|cfg)\Z"
)
TRANSLATION_DIRS = frozenset("locales locale i18n l10n lang langs translations".split())
SURFACE = frozenset(
    "auth authn authz oauth oauth2 oidc saml sso jwt rbac acl permission permissions security secret secrets credential "
    "credentials password passwords crypto cipher migration migrations lock locks mutex lease semaphore "
    "concurrency consensus replication protocol codec".split()
)
SURFACE_EXT = frozenset(("proto", "avsc"))
WORD = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+")
DOCUMENTS = frozenset("md mdx markdown rst adoc txt png jpg jpeg gif svg webp".split())
MEDIA = frozenset(
    "png jpg jpeg gif svg webp ico bmp tiff avif heic woff woff2 ttf otf eot mp3 mp4 m4a webm wav ogg flac mov avi".split()
)
# What an agent does as it is told there, although it is Markdown. Of these a reader has to see each line whole.
INSTRUCTIONS = _any(r"(?:\A|/)(?:agents|claude|gemini|skill)\.md\Z", r"(?:\A|/)(?:rules|agents|prompts)/(?:.+/)?[^/]+\.md\Z")
# How a file of a kind that nobody has to read begins, by its extension. An SVG is code.
MAGIC = {
    "png": re.compile(rb"\x89PNG\r\n\x1a\n"), "jpg": re.compile(rb"\xff\xd8\xff"), "jpeg": re.compile(rb"\xff\xd8\xff"),
    "gif": re.compile(rb"GIF8[79]a"), "webp": re.compile(rb"RIFF.{4}WEBP", re.DOTALL), "ico": re.compile(rb"\x00\x00\x01\x00"),
    "woff": re.compile(rb"wOFF"), "woff2": re.compile(rb"wOF2"),
}
SNAPSHOT_DIR = re.compile(r"(?:\A|/)(?:__fixtures__|goldens?|baselines?|referenceimages[^/]*|(?:[^/]*[-_])?(?:snapshots|screenshots)_*)/", re.IGNORECASE)
PICTURE_TEST_DIR = re.compile(r"(?:\A|/)[^/]*(?:[a-z]|[A-Z]{2})Tests?/")
JVM_LAYOUT = re.compile(r"(?:\A|/)src/([^/]+)/(?:java|kotlin|scala|groovy|resources)/")
TEST_DIRS = frozenset("test tests __tests__ __mocks__ e2e spec specs fixtures testdata test_data testing".split())
TEST_DIR_ENDS = (".tests", ".test", "-test", "-tests", "_test", "_tests")
TEST_NAME = re.compile(
    r"\.(?:test|spec|tests)\.[^/]+\Z|_test\.(?:go|py|rs|rb)\Z|_spec\.rb\Z|\Atest_[^/]*\.py\Z|\Aconftest\.py\Z"
    r"|(?:Test|Tests|Spec)\.(?:kt|java|scala|groovy|cs|swift|php|cpp|cc)\Z|[a-z0-9]IT\.(?:java|kt)\Z"
)
GROUPS = frozenset("packages apps services modules plugins libs crates cmd internal pkg".split())

MAX_LINES = 400
MAX_UNITS, MAX_UNIT_LINES = 3, 100
MAX_ALLOWED = 20  # path rules of a contract, before it hardly says any more where a run will work


def glob_regex(pattern: str) -> re.Pattern:
    """`**` crosses a slash, `*` and `?` do not. Capitals make no difference, letter for letter: `ß` is not `SS`."""
    out, index = "", 0
    while index < len(pattern):
        if pattern.startswith("**/", index):
            out, index = out + "(?:.*/)?", index + 3
        elif pattern.startswith("**", index):
            out, index = out + ".*", index + 2
        else:
            char = pattern[index]
            out, index = out + {"*": "[^/]*", "?": "[^/]"}.get(char, re.escape(char)), index + 1
    return re.compile(r"\A" + out + r"\Z", re.DOTALL | re.IGNORECASE)


def _extension(path: str) -> str:
    base = path.rsplit("/", 1)[-1].lower().lstrip(".")
    return base.rpartition(".")[2] if "." in base else ""


REQUIREMENTS = re.compile(r"(?:\A|/)requirements[^/]*\.txt\Z")


def is_document(path: str) -> bool:
    return _extension(path) in DOCUMENTS and not REQUIREMENTS.search(path.lower())


def is_test(path: str) -> bool:
    # The source set of a JVM project is final: src/main/kotlin/app/spec/Spec.kt is production.
    layout = JVM_LAYOUT.search(path)
    if layout:
        name = layout.group(1).lower()
        return name.startswith("test") or name.endswith("test") or name == "it"
    *folders, base = path.split("/")
    return any(f.lower() in TEST_DIRS or f.lower().endswith(TEST_DIR_ENDS) for f in folders) or bool(TEST_NAME.search(base))


def is_production(path: str) -> bool:
    return not is_document(path) and not is_test(path)


def is_prod_rule(rule: str) -> bool:
    """Whether a path rule of a contract, a file or a `dir/`, is for production code by its name."""
    if rule.endswith("/"):
        return rule.split("/")[0].lower() not in ("doc", "docs", "documentation") and not is_test(rule + "x.py")
    return is_production(rule)


def broad_contract(allowed_paths: Iterable[str]) -> list:
    """Why the allowed_paths of a contract hardly bound a run, as texts for whoever wrote it. That is advice, and refuses nothing."""
    rules = list(allowed_paths)
    whole = [rule for rule in rules if rule.endswith("/") and rule.count("/") == 1 and is_prod_rule(rule)]
    found = ["the contract has %d allowed_paths, more than %d; consider smaller slices" % (len(rules), MAX_ALLOWED)] if len(rules) > MAX_ALLOWED else []
    return found + (["the contract opens all of %s; name what the task needs below it" % ", ".join(whole[:5])] if whole else [])


def is_ruled(path: str, extra_globs: Iterable[str] = ()) -> bool:
    """Whether a rule names this path, or one of the globs of the repository, also of a document or a test: a skill is Markdown, and an agent
    does what it says."""
    lower = path.lower()
    return any(rule.search(lower) for _, rule in RULES) or any(glob_regex(glob).search(path) for glob in extra_globs)


def is_prose(path: str) -> bool:
    """Whether people read this and nothing else does what it says, so that a long line of it holds nobody up."""
    is_text = _extension(path) in DOCUMENTS - MEDIA - {"mdx"} and is_document(path)
    return is_text and not is_ruled(path) and not INSTRUCTIONS.search(path.lower())


def is_picture_path(path: str) -> bool:
    """Whether a path has a known media extension and is neither ruled nor under a test/snapshot path."""
    return _extension(path) in MAGIC and not (is_ruled(path) or is_test(path) or SNAPSHOT_DIR.search(path.lower()) or PICTURE_TEST_DIR.search(path))


def is_picture(path: str, data: bytes) -> bool:
    """Whether this is the image or the font that its name says, and nothing depends on it: neither a rule names it, nor does a test
    compare with it."""
    magic = MAGIC.get(_extension(path))
    return bool(magic and magic.match(data)) and is_picture_path(path)


def unit_of(path: str) -> str:
    parts = path.split("/")
    return "/".join(parts[:2] if parts[0].lower() in GROUPS and len(parts) > 2 else parts[:1])


_unit = unit_of


def _path_reasons(path: str) -> Iterable[str]:
    lower = path.lower()
    *folders, base = lower.split("/")
    for reason, rule in RULES:
        if rule.search(lower):
            yield reason
    if SECURITY_CONFIG.match(base) and not TRANSLATION_DIRS.intersection(folders):
        yield "security"
    words = {word.lower() for word in WORD.findall(path)} | set(re.findall(r"[a-z0-9]+", lower))
    if is_production(path) and (words & SURFACE or _extension(path) in SURFACE_EXT):
        yield "surface"


def _size_reasons(changes: list) -> Iterable[str]:
    production = [change for change in changes if is_production(change.path)]
    lines = sum(change.added + change.deleted for change in production)
    if lines > MAX_LINES:
        yield "size: %d production lines in %d files" % (lines, len(production))
    units = {_unit(change.path) for change in production}
    if len(units) >= MAX_UNITS and lines > MAX_UNIT_LINES:
        yield "cross_module: %d units" % len(units)


def diff_risk_floor(changes: Iterable[Change], extra_globs: Iterable[str] = ()) -> tuple:
    """(level, reasons): the least risk that a change has, whatever its author says."""
    changes = list(changes)
    globs = [glob_regex(glob) for glob in extra_globs]
    reasons = []
    for change in changes:
        found = list(dict.fromkeys(_path_reasons(change.path)))
        if {change.old_mode, change.new_mode} & {"120000", "160000"}:
            found.append("special_mode")
        if change.binary and _extension(change.path) not in MEDIA:
            found.append("binary_code")
        if any(glob.search(change.path) for glob in globs):
            found.append("repo_rule")
        reasons.extend("%s: %s" % (reason, change.path) for reason in found)
    reasons.extend(_size_reasons(changes))
    return ("high" if reasons else "routine"), reasons


def highest(levels: Iterable) -> str:
    return "high" if "high" in set(levels) else "routine"
