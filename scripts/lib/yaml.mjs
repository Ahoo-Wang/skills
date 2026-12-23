// Reads the YAML of a frontmatter: mappings, lists, and texts in every style.
// What the parsers of Claude Code or Codex refuse, it refuses, and also what
// it does not know itself (anchors, tags, `? key`), so that it never reads
// something else than they do. Only the line breaks inside a text may differ:
// the tools and the catalog show them as spaces.

export class YamlError extends Error {}

const DOUBLE = /"(?:[^"\\]|\\[^])*"/;
const SINGLE = /'(?:[^']|'')*'(?!')/;
// Without quotes a text ends before ": " and " #".
const REST = /(?:[ \t]*(?:[^ \t:#]|:(?=[^ \t])|(?<=[^ \t])#))*/;
const PLAIN = new RegExp(`(?:[^ \\t?:,[\\]{}#&*!|>'"%@\`-]|[?:-](?=[^ \\t]))${REST.source}`);
const [BEGINS, CONTINUES] = [PLAIN, REST].map((pattern) => new RegExp(`^${pattern.source}`));
const KEY = new RegExp(`^(${DOUBLE.source}|${SINGLE.source}|${PLAIN.source})([ \\t]*):(?=[ \\t]|$)`);
const ITEM = /^-(?=[ \t]|$)/;

// The same between brackets, where a text may span lines and a comma ends it.
const FLOW_BLANK = /(?:[ \t\n]|(?<=[ \t\n])#[^\n]*)*/y;
const FLOW_TEXT = new RegExp(
  `${DOUBLE.source}|${SINGLE.source}|(?:[^ \\t\\n?:,[\\]{}#&*!|>'"%@\`-]|-(?=[^ \\t\\n,[\\]{}]))(?:[ \\t\\n]*(?:[^ \\t\\n:#,[\\]{}]|:(?=[^ \\t\\n?,[\\]{}])|(?<=[^ \\t\\n])#))*`,
  "y",
);

const UNPRINTABLE = /[^\t\x20-\x7e\xa0-\u2027\u202a-\ud7ff\ue000-\ufffd\u{10000}-\u{10ffff}]/u;
const ESCAPES = { 0: "\0", a: "\x07", b: "\b", t: "\t", "\t": "\t", n: "\n", v: "\v", f: "\f", r: "\r", e: "\x1b", " ": " ", '"': '"', "/": "/", "\\": "\\", N: "\x85", _: "\xa0", L: "\u2028", P: "\u2029" };

const isNull = (text) => /^(?:~|null|Null|NULL)$/.test(text);

/**
 * The mapping in `text`, whose first line is line `first` of its file, and as
 * `notes` what is no YAML but repaired by both tools. Throws a YamlError.
 */
export function parseYaml(text, first = 1) {
  const lines = text.split(/\r?\n/);
  const notes = [];
  let repaired;
  let at = 0;
  const refuse = (why, line = at) => {
    throw new YamlError(`line ${line + first}: ${why}`);
  };
  const noKey = () => refuse(`"${lines[at].trim().slice(0, 40)}" is no key with a value, no comment, and does not continue the line above`);

  /** Goes to the next line that says something: its indentation, or -1 at the end. */
  function next() {
    while (at < lines.length && /^ *(?:#|$)/.test(lines[at])) at++;
    if (at === lines.length) return -1;
    const column = lines[at].search(/[^ ]/);
    if (lines[at][column] === "\t") refuse("a tab cannot indent");
    return column;
  }

  function unquote(quoted) {
    if (quoted[0] === "'") return quoted.slice(1, -1).replace(/''|[ \t]*\n[ \t\n]*/g, (all) => (all === "''" ? "'" : " "));
    return quoted
      .slice(1, -1)
      .replace(/\\(?:\n[ \t]*|x([\da-fA-F]{2})|u([\da-fA-F]{4})|U([\da-fA-F]{8})|([^]))|[ \t]*\n[ \t\n]*/g, (all, x, u, U, letter) => {
        if (all[0] !== "\\") return " ";
        if (all[1] === "\n") return "";
        const code = parseInt(x ?? u ?? U, 16);
        if (code <= 0x10ffff && !(code >= 0xd800 && code < 0xe000)) return String.fromCodePoint(code);
        return ESCAPES[letter] ?? refuse(`${all} means nothing between double quotes; write \\\\ for a backslash`);
      });
  }

  /** What is quoted or between brackets at the start of `source`, and where it ends. */
  function enclosed(source) {
    let i = 0;
    const take = (pattern) => {
      pattern.lastIndex = i;
      const found = pattern.exec(source)?.[0] ?? "";
      i += found.length;
      return found;
    };
    const text = () => {
      const first = source[i];
      const found = take(FLOW_TEXT);
      if (!found && (!first || /["']/.test(first))) refuse(`the ${first ?? source[0]} is never closed`);
      if (!found) refuse(`a text between brackets cannot begin with ${first} unless it is quoted`);
      if (/["']/.test(first)) return unquote(found);
      return isNull(found) ? null : found.replace(/[ \t]*\n[ \t\n]*/g, " ");
    };
    const node = () => {
      const open = source[i];
      if (open !== "[" && open !== "{") return text();
      const close = open === "[" ? "]" : "}";
      const items = [];
      const fields = new Map();
      for (i++, take(FLOW_BLANK); source[i] !== close; take(FLOW_BLANK)) {
        const start = i;
        const key = node();
        const quoted = /["'\]}]/.test(source[i - 1]);
        take(FLOW_BLANK);
        const pair = source[i] === ":";
        let value = null;
        if (pair) {
          if (source.slice(start, i).includes("\n")) refuse(`": " does not stand on the line of its key`);
          i++;
          if (!quoted && /[,?[\]{}]/.test(source[i])) refuse(`there is no space after "${key}:"`);
          take(FLOW_BLANK);
          if (!/[,\]}]/.test(source[i])) value = node();
          take(FLOW_BLANK);
        }
        if (open === "[") items.push(pair ? { [key]: value } : key);
        else if (fields.has(key)) refuse(`${key} is there a second time`);
        else fields.set(key, value);
        if (source[i] === ",") i++;
        else if (source[i] !== close) refuse(`the ${open} is never closed`);
      }
      i++;
      return open === "[" ? items : Object.fromEntries(fields);
    };
    return [node(), i];
  }

  /** A text below `|` or `>`. */
  function block(header, parent) {
    const [, style, given] =
      /^([|>])(?=[+-]?([1-9])?)(?:[+-]?[1-9]?|[1-9][+-])(?:[ \t]+#.*)?$/.exec(header) ?? refuse(`a text cannot begin with ${header[0]} unless it is quoted`);
    at++;
    const start = lines.findIndex((line, i) => i >= at && /[^ ]/.test(line));
    const column = start === -1 ? 0 : lines[start].search(/[^ ]/);
    const indent = given ? parent + Number(given) : Math.max(column, parent + 1);
    if (!given && lines.slice(at, start).some((line) => line.length > indent)) refuse("an empty line is indented more than the text below it");
    if (!given && lines[start]?.[column] === "\t") refuse("a tab cannot indent", start);
    const body = [];
    for (; at < lines.length; at++) {
      const own = lines[at].search(/[^ ]/);
      if (own !== -1 && own < indent) {
        if (lines[at][own] === "\t") refuse("a tab cannot indent");
        break;
      }
      body.push(lines[at].slice(indent));
    }
    const joined = body.join("\n").trimEnd();
    return style === "|" ? joined : joined.replace(/([^\n])\n(?=[^\n\s])/g, "$1 ");
  }

  /** A text without quotes, and the lines that continue it. */
  function plain(text, parent) {
    const parts = [];
    let line = text;
    for (;;) {
      const [part] = (parts.length ? CONTINUES : BEGINS).exec(line) ?? refuse(`a text cannot begin with ${line[0]} unless it is quoted`);
      parts.push(part);
      const left = line.slice(part.length).trimStart();
      if (left[0] === ":") refuse('": " cannot stand in a text unless it is quoted');
      at++;
      if (left) break;
      while (at < lines.length && /^ *$/.test(lines[at])) at++;
      const column = lines[at]?.search(/[^ ]/) ?? -1;
      if (column <= parent) {
        if (lines[at]?.[column] === "\t") refuse("a tab cannot indent");
        break;
      }
      line = lines[at].trim();
      if (line[0] === "#") break;
    }
    const joined = parts.join(" ");
    return isNull(joined) ? null : joined;
  }

  /** What begins with `rest` on this line and belongs to a key or dash at `parent`. */
  function value(rest, parent) {
    const text = rest.replace(/^[ \t]+|[ \t]+$/g, "");
    if (!text || text[0] === "#") {
      at++;
      return node(parent, true);
    }
    if (/^[|>]/.test(text)) return block(text, parent);
    if (!/^["'[{]/.test(text)) return plain(text, parent);
    // A closing bracket may stand right below the key.
    const bracket = /^[[{]/.test(text);
    const belongs = bracket ? /^[ \t]*(?:[\]}]|$)/ : /^[ \t]*$/;
    const end = lines.findIndex((line, i) => i > at && !belongs.test(line) && line.search(/[^ \t]/) <= parent);
    const below = lines.slice(at + 1, end === -1 ? undefined : end);
    if (bracket && below.some((line) => /^ *\t/.test(line))) refuse("a tab cannot indent what is between brackets");
    const source = [text, ...below].join("\n");
    const [read, length] = enclosed(source);
    at += source.slice(0, length).split("\n").length - 1;
    if (!/^(?:[ \t]*|[ \t]+#.*)$/.test(source.slice(length).split("\n", 1)[0])) refuse(`there is text after the closing ${source[length - 1]}`);
    at++;
    return read;
  }

  function sequence(indent) {
    const items = [];
    for (let column = next(); column === indent && ITEM.test(lines[at].slice(indent)); column = next()) {
      // Without its dash the line reads like any other node.
      lines[at] = " ".repeat(indent + 1) + lines[at].slice(indent + 1);
      items.push(node(indent));
    }
    return items;
  }

  function mapping(indent, top = false) {
    const fields = new Map();
    for (let column = next(); column >= indent; column = next()) {
      const [all, written, space] = (column === indent && KEY.exec(lines[at].slice(indent))) || noKey();
      const key = /^["']/.test(written) ? unquote(written) : written;
      if (fields.has(key)) refuse(`${key} is there a second time`);
      const rest = lines[at].slice(indent + all.length);
      const start = at;
      try {
        fields.set(key, value(rest, indent));
      } catch (error) {
        // Both tools quote a text on one line at the left edge that is no YAML.
        const alone = !/^[ \t]/.test(lines.slice(start + 1).find((line) => line.trim()) ?? "");
        const simple = top && indent === 0 && space === "" && /^[A-Za-z_-]+$/.test(written);
        const said = rest.replace(/[ \t]#.*/, "").trim();
        if (!(error instanceof YamlError && alone && simple && /^(?:[[{@`]|[^|>'"].*: |: )/.test(said))) throw error;
        repaired ??= error;
        notes.push(`${error.message}; Claude Code and Codex repair this, a YAML parser does not`);
        fields.set(key, rest.trim());
        at = start + 1;
      }
      const source = [rest, ...lines.slice(start + 1, at)].join("\n");
      // Valid, but seldom meant: "for issue #5" ends before the number.
      if (top && key === "description" && !/^\s*["'|>]/.test(source) && /^[ \t]*[^ \t\n#].*[ \t]#/m.test(source)) {
        notes.push(`line ${start + first}: " #" begins a comment, so the description ends before it`);
      }
    }
    return Object.fromEntries(fields);
  }

  /** The node on the lines from here that are indented more than `parent`. */
  function node(parent, afterKey = false) {
    const column = next();
    const line = lines[at]?.slice(column) ?? "";
    // The dashes of a list may stand right below its key.
    if (column <= parent && !(afterKey && column === parent && ITEM.test(line))) return null;
    if (ITEM.test(line)) return sequence(column);
    return KEY.test(line) ? mapping(column) : value(line, parent);
  }

  lines.forEach((line, n) => {
    if (UNPRINTABLE.test(line)) refuse("holds a character that YAML does not allow", n);
    if (/^[ \t]*---[ \t]*$|^(?:---|\.\.\.)(?:[ \t]|$)/.test(line)) refuse("reads like the end of the frontmatter", n);
  });
  const indent = next();
  const fields = indent === -1 ? {} : mapping(indent, true);
  if (at < lines.length) noKey();
  // The repair spoils other fields: Claude Code quotes the first line of a text or
  // list that goes on below, and Codex, which needs a mapping there, `metadata: {..}`.
  const spoilt = (line, n) =>
    /^metadata:[ \t]+\{/.test(line) || (/^[A-Za-z_-]+:[ \t]+(?!["' \t]).*[[\]{}*&#!|>%@`]/.test(line) && /^[ \t\]}]/.test(lines[n + 1] ?? ""));
  if (repaired && lines.some(spoilt)) throw repaired;
  return { fields, notes };
}
