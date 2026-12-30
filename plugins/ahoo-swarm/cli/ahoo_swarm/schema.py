from __future__ import annotations
# A validator for the part of JSON Schema that cli/schemas uses. A keyword that it does not know is an error, never ignored.

import math
import os
import re

from ahoo_swarm.base import CLI_DIR, SwarmError, canonical, parse_json

TYPES = {
    "object": lambda v: isinstance(v, dict),
    "array": lambda v: isinstance(v, list),
    "string": lambda v: isinstance(v, str),
    "boolean": lambda v: isinstance(v, bool),
    "null": lambda v: v is None,
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: not isinstance(v, bool) and (isinstance(v, int) or (isinstance(v, float) and math.isfinite(v))),
}
NOTES = frozenset(("$schema", "title", "description", "$defs"))
_loaded: dict = {}


def load(name: str) -> dict:
    """A schema of cli/schemas, by its file name."""
    if name not in _loaded:
        with open(os.path.join(CLI_DIR, "schemas", name), "rb") as handle:
            _loaded[name] = parse_json(handle.read())
    return _loaded[name]


def _same(a, b) -> bool:
    return canonical(a) == canonical(b)


def _type(value, wanted, schema, where, root):
    names = wanted if isinstance(wanted, list) else [wanted]
    if not any(TYPES[name](value) for name in names):
        yield "%s: is not %s" % (where, " or ".join(names))


def _enum(value, wanted, schema, where, root):
    if not any(_same(value, one) for one in wanted):
        yield "%s: is none of %s" % (where, ", ".join(str(one) for one in wanted))


def _const(value, wanted, schema, where, root):
    if not _same(value, wanted):
        yield "%s: is not %s" % (where, wanted)


def _required(value, wanted, schema, where, root):
    for key in wanted if isinstance(value, dict) else ():
        if key not in value:
            yield "%s: lacks %s" % (where, key)


def _properties(value, wanted, schema, where, root):
    for key in wanted if isinstance(value, dict) else ():
        if key in value:
            yield from errors(value[key], wanted[key], "%s.%s" % (where, key), root)


def _additional(value, wanted, schema, where, root):
    for key in value if isinstance(value, dict) else ():
        if key in schema.get("properties", {}):
            continue
        if wanted is False:
            yield "%s: has the unknown key %s" % (where, key)
        elif wanted is not True:
            yield from errors(value[key], wanted, "%s.%s" % (where, key), root)


def _names(value, wanted, schema, where, root):
    for key in value if isinstance(value, dict) else ():
        yield from errors(key, wanted, "%s: the name %s" % (where, key), root)


def _items(value, wanted, schema, where, root):
    for index, item in enumerate(value if isinstance(value, list) else ()):
        yield from errors(item, wanted, "%s[%d]" % (where, index), root)


def _bound(kind, measure, holds, text):
    def check(value, wanted, schema, where, root):
        if TYPES[kind](value) and not holds(measure(value), wanted):
            yield "%s: %s %s" % (where, text, wanted)

    return check


def _pattern(value, wanted, schema, where, root):
    # In Python `$` also stands before a line end, which would let one into a name. No pattern here has a literal one.
    if isinstance(value, str) and not re.search(wanted.replace("$", r"\Z"), value):
        yield "%s: does not look like %s" % (where, wanted)


def _ref(value, wanted, schema, where, root):
    if wanted.startswith("#/$defs/"):
        return errors(value, root["$defs"][wanted[len("#/$defs/"):]], where, root)
    other = load(wanted)
    return errors(value, other, where, other)


def _kind_of(branch):
    return branch.get("properties", {}).get("kind", {}).get("const")


def _one_of(value, wanted, schema, where, root):
    # By its kind there is one branch that is meant, and only what is wrong there helps.
    if all(_kind_of(branch) for branch in wanted):
        kind = value.get("kind") if isinstance(value, dict) else None
        branch = next((branch for branch in wanted if _kind_of(branch) == kind), None)
        return errors(value, branch, where, root) if branch else ["%s: has no known kind" % where]
    found = [list(errors(value, branch, where, root)) for branch in wanted]
    if sum(1 for one in found if not one) == 1:
        return []
    return max(found, key=len)[:5] or ["%s: fits more than one form" % where]


CHECKS = {
    "type": _type, "enum": _enum, "const": _const, "required": _required, "properties": _properties,
    "additionalProperties": _additional, "propertyNames": _names, "items": _items, "pattern": _pattern,
    "minItems": _bound("array", len, lambda a, b: a >= b, "has fewer items than"),
    "maxItems": _bound("array", len, lambda a, b: a <= b, "has more items than"),
    "minLength": _bound("string", len, lambda a, b: a >= b, "is shorter than"),
    "maxLength": _bound("string", len, lambda a, b: a <= b, "is longer than"),
    "minimum": _bound("number", lambda v: v, lambda a, b: a >= b, "is less than"),
    "maximum": _bound("number", lambda v: v, lambda a, b: a <= b, "is more than"),
    "exclusiveMinimum": _bound("number", lambda v: v, lambda a, b: a > b, "is not more than"),
    "oneOf": _one_of, "$ref": _ref,
}


def errors(value, schema: dict, where: str = "$", root: dict | None = None):
    """What is wrong with a value, one text for each thing. Raises SwarmError for a schema that this cannot check."""
    root = schema if root is None else root
    unknown = set(schema) - set(CHECKS) - NOTES
    if unknown:
        raise SwarmError("internal", "the schema uses %s, which nothing here checks" % ", ".join(sorted(unknown)))
    if isinstance(value, float) and not math.isfinite(value):
        return ["%s: is no number of JSON" % where]
    return [text for key, wanted in schema.items() if key in CHECKS for text in CHECKS[key](value, wanted, schema, where, root)]


def check(value, name: str) -> list:
    """What is wrong with a value by a schema of cli/schemas; empty when nothing is."""
    return errors(value, load(name))
