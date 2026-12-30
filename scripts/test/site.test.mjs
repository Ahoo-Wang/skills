import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { describe, test } from "node:test";
import { fileURLToPath } from "node:url";
import vm from "node:vm";
import { loadPlugins } from "../lib/catalog.mjs";
import { parseFrontmatter, summarize } from "../lib/skillmd.mjs";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const DOCS = path.join(ROOT, "docs");
const PAGES = { en: "index.html", "zh-CN": "zh-CN/index.html" };
const read = (rel) => fs.readFileSync(path.join(DOCS, rel), "utf8");
const host = fs.readFileSync(path.join(DOCS, "CNAME"), "utf8").trim();
const base = `https://${host}/`;
const { plugins } = loadPlugins(ROOT);

/** Where a page points to, without what it says. */
const links = (html) => [...html.matchAll(/\s(?:href|src|srcset)="([^"]+)"/g)].map(([, ref]) => ref);
/** One top-level @media block. */
function mediaBlock(css, query) {
  const start = css.indexOf(`@media ${query} {`);
  assert.notEqual(start, -1, query);
  return css.slice(start, css.indexOf("\n}\n", start));
}

describe("published pages", () => {
  for (const [lang, rel] of Object.entries(PAGES)) {
    const html = read(rel);
    const url = lang === "en" ? base : `${base}zh-CN/`;

    test(`${lang}: language, canonical URL and alternates`, () => {
      assert.match(html, new RegExp(`<html lang="${lang}">`));
      assert.ok(html.includes(`<link rel="canonical" href="${url}">`));
      assert.ok(html.includes(`hreflang="en" href="${base}"`));
      assert.ok(html.includes(`hreflang="zh-CN" href="${base}zh-CN/"`));
      assert.ok(html.includes(`hreflang="x-default" href="${base}"`));
      assert.ok(html.includes(`"url": "${url}"`), "structured data URL");
    });

    test(`${lang}: lists every plugin, skill and install command`, () => {
      for (const plugin of plugins) {
        assert.ok(html.includes(`id="${plugin.name}"`), plugin.name);
        if (plugin.claude) assert.ok(html.includes(`/plugin install ${plugin.name}@ahoo-skills`), `${plugin.name} Claude command`);
        else assert.ok(!html.includes(`/plugin install ${plugin.name}@ahoo-skills`), `${plugin.name} unexpected Claude command`);
        if (plugin.codex) assert.ok(html.includes(`codex plugin add ${plugin.name}@ahoo-skills`), `${plugin.name} Codex command`);
        else assert.ok(!html.includes(`codex plugin add ${plugin.name}@ahoo-skills`), `${plugin.name} unexpected Codex command`);
        if (!plugin.claude && !plugin.codex && plugin.antigravity) {
          assert.ok(html.includes(`agy plugin install ./skills/plugins/${plugin.name}`), `${plugin.name} Antigravity command`);
        }
        for (const skill of plugin.skills) {
          assert.ok(html.includes(`/plugins/${plugin.name}/skills/${skill}/SKILL.md"`), `${plugin.name}/${skill}`);
        }
      }
    });

    test(`${lang}: local links and anchors resolve, ids are unique`, () => {
      const ids = [...html.matchAll(/\sid="([^"]+)"/g)].map(([, id]) => id);
      assert.equal(new Set(ids).size, ids.length, "duplicate id");
      for (const link of links(html)) {
        if (/^(https?:|mailto:)/.test(link)) continue;
        const ref = link.replace(/\?[^#]*/, "");
        if (ref.startsWith("#")) {
          assert.ok(ids.includes(ref.slice(1)), `anchor ${ref}`);
          continue;
        }
        const target = path.resolve(path.dirname(path.join(DOCS, rel)), ref);
        assert.ok(target.startsWith(DOCS), `${ref} leaves docs/`);
        assert.ok(fs.existsSync(ref.endsWith("/") ? path.join(target, "index.html") : target), `${rel} links to missing ${ref}`);
      }
    });

    // Links only: an upstream description may well say "data sources/sinks".
    test(`${lang}: links to nothing that was retired`, () => {
      for (const ref of links(html)) {
        assert.doesNotMatch(ref, /^(\.\.?\/)*sources\/|\/(blob|tree)\/main\/sources(\/|$)|skills-brand-guidelines/);
      }
    });

    test(`${lang}: says how to get a new version, with commands that exist`, () => {
      assert.ok(html.includes("<code>/plugin marketplace update ahoo-skills</code>"));
      assert.ok(html.includes("<code>codex plugin marketplace upgrade ahoo-skills</code>"));
      // Only our own words: a description from upstream may say what it likes.
      const hints = [...html.matchAll(/<p class="hint">.*<\/p>/g)].map(([hint]) => hint);
      assert.equal(hints.length, 2);
      assert.ok(!hints.join().includes("/plugin update"), "/plugin update only opens a panel");
    });

    test(`${lang}: every copy button names the command it copies`, () => {
      const buttons = [...html.matchAll(/<div class="cmd"><code>([^<]+)<\/code><button [^>]*aria-label="([^"]+)"/g)];
      assert.equal(buttons.length, html.match(/class="copy"/g).length);
      for (const [, command, label] of buttons) assert.ok(label.endsWith(command), label);
    });

    test(`${lang}: no generated line exceeds 1800 characters`, () => {
      const long = html.split("\n").map((l, i) => [i + 1, l.length]).filter(([, n]) => n > 1800);
      assert.deepEqual(long, [], `${rel} has overlong lines [line, length]`);
    });
  }

  test("every label for a screen reader is in the language of the page", () => {
    for (const [, label] of read(PAGES["zh-CN"]).matchAll(/aria-label="([^"]+)"/g)) assert.match(label, /\p{Script=Han}/u);
  });

  test("the hero terminal cycles through every generated plugin with its skill count", () => {
    const html = read(PAGES.en);
    const json = /data-plugins="([^"]+)"/.exec(html)[1].replace(/&quot;/g, '"').replace(/&amp;/g, "&");
    const expected = plugins.filter((p) => p.kind === "generated").map((p) => ({ name: p.name, skills: p.skills.length }));
    assert.deepEqual(JSON.parse(json), expected);
  });

  test("reduced motion turns every animation and transition off", () => {
    const block = mediaBlock(read("assets/site.css"), "(prefers-reduced-motion: reduce)");
    assert.match(block, /animation: none !important;/);
    assert.match(block, /transition: none !important;/);
    assert.match(block, /\.reveal\.pending \{\s*opacity: 1;/);
    assert.match(block, /\.plugin::after \{\s*display: none;/, "the glow");
    assert.match(read("assets/site.js"), /prefers-reduced-motion: reduce/);
  });

  test("a printed page shows what was not scrolled to, and the letters filled with a gradient", () => {
    const block = mediaBlock(read("assets/site.css"), "print");
    assert.match(block, /animation: none !important;/);
    assert.match(block, /transition: none !important;/);
    assert.match(block, /\.reveal\.pending \{\s*opacity: 1;/);
    assert.match(block, /\.accent,\s*\.stats strong,\s*\.fact-index \{\s*background: none;\s*color: var\(--accent\);/);
  });

  // The design files are the originals, and nothing copies them.
  test("the brand assets of the site are those in design/", () => {
    for (const [copy, original] of [
      ["logo/skills-icon.svg", "logo/svg/skills-icon.svg"],
      ["logo/skills-icon-180.png", "logo/png/skills-icon@180.png"],
      ["logo/skills-logo.svg", "logo/svg/skills-logo.svg"],
      ["logo/skills-logo-dark.svg", "logo/svg/skills-logo-dark.svg"],
      ["logo/skills-mark.svg", "logo/svg/skills-mark.svg"],
      ["logo/skills-mark-dark.svg", "logo/svg/skills-mark-dark.svg"],
      ["og.png", "social/skills-og.png"],
      ["tokens/skills-brand.css", "tokens/skills-brand.css"],
    ]) {
      const [a, b] = [path.join(DOCS, "assets", copy), path.join(ROOT, "design", "assets", original)];
      assert.ok(fs.readFileSync(a).equals(fs.readFileSync(b)), `docs/assets/${copy} differs from design/assets/${original}`);
    }
  });

  test("every brand token the stylesheet uses is defined", () => {
    const defined = new Set([...read("assets/tokens/skills-brand.css").matchAll(/(--skills-[\w-]+)\s*:/g)].map(([, t]) => t));
    for (const [, token] of read("assets/site.css").matchAll(/var\((--skills-[\w-]+)\)/g)) {
      assert.ok(defined.has(token), token);
    }
  });
});

describe("installation", () => {
  // Without the marketplace, Claude Code does not refresh its catalog first and
  // can install an old version.
  test("every install command names the marketplace, and no update command is made up", () => {
    for (const file of ["README.md", "README.zh-CN.md", "AGENTS.md", "CLAUDE.md"]) {
      const text = fs.readFileSync(path.join(ROOT, file), "utf8");
      for (const [command] of text.matchAll(/(\/plugin install|codex plugin add) [\w@-]+/g)) assert.match(command, /@ahoo-skills$/, file);
      assert.ok(!text.includes("/plugin update"), file);
    }
  });

  test("CLAUDE.md loads AGENTS.md, which a Markdown link does not", () => {
    assert.match(fs.readFileSync(path.join(ROOT, "CLAUDE.md"), "utf8"), /^@AGENTS\.md$/m);
  });
});

describe("language preference", () => {
  const source = read("assets/lang.js");

  function visit({ page = "en", browser = ["en-US"], saved = null, search = "", hash = "", blocked = false }) {
    const storage = new Map(saved ? [["skills.preferredLanguage", saved]] : []);
    const result = { redirect: null };
    const denied = () => {
      throw new Error("storage is blocked");
    };
    const context = {
      document: {
        documentElement: { lang: page },
        currentScript: { getAttribute: (name) => ({ "data-en": page === "en" ? "./" : "../", "data-zh": page === "en" ? "./zh-CN/" : "./" })[name] },
      },
      navigator: { languages: browser, language: browser[0] },
      localStorage: blocked
        ? { getItem: denied, setItem: denied }
        : { getItem: (k) => storage.get(k) ?? null, setItem: (k, v) => storage.set(k, v) },
      location: { search, hash, replace: (url) => (result.redirect = url) },
    };
    vm.runInNewContext(source, context);
    result.storage = storage;
    return result;
  }

  test("sends a Chinese browser from the English page to the Chinese page, keeping the query and the anchor", () => {
    assert.equal(visit({ browser: ["zh-CN", "en"], hash: "#plugins" }).redirect, "./zh-CN/#plugins");
    assert.equal(visit({ browser: ["zh-CN"], search: "?utm=x", hash: "#plugins" }).redirect, "./zh-CN/?utm=x#plugins");
  });

  test("keeps an English browser, and a Chinese page opened directly", () => {
    assert.equal(visit({ browser: ["en-GB", "zh-CN"] }).redirect, null);
    assert.equal(visit({ page: "zh-CN", browser: ["en-US"] }).redirect, null);
  });

  test("a remembered choice wins on either page", () => {
    assert.equal(visit({ browser: ["zh-CN"], saved: "en" }).redirect, null);
    assert.equal(visit({ page: "zh-CN", browser: ["zh-CN"], saved: "en" }).redirect, "../");
    assert.equal(visit({ browser: ["en-US"], saved: "zh-CN" }).redirect, "./zh-CN/");
  });

  test("a language link opens its language and is remembered, whatever was remembered or the browser prefers", () => {
    for (const rel of Object.values(PAGES)) {
      const switcher = /<div class="lang-switch"[^>]*>(.*?)<\/div>/.exec(read(rel))[1];
      const targets = [...switcher.matchAll(/href="([^"?]*)(\?[^"]*)" hreflang="([^"]+)"/g)];
      assert.deepEqual(targets.map(([, , , lang]) => lang), Object.keys(PAGES));
      for (const [, href, search, lang] of targets) {
        assert.equal(path.join(path.dirname(rel), href, "index.html"), PAGES[lang]);
        for (const other of Object.keys(PAGES)) {
          const opened = visit({ page: lang, search, saved: other, browser: [other] });
          assert.equal(opened.redirect, null, `${lang} from ${rel}`);
          assert.equal(opened.storage.get("skills.preferredLanguage"), lang);
        }
      }
    }
  });

  test("a language link also holds where storage is blocked", () => {
    assert.equal(visit({ browser: ["zh-CN"], search: "?lang=en", blocked: true }).redirect, null);
  });

  test("a language that is not published is not taken from the address", () => {
    const visited = visit({ search: "?lang=fr" });
    assert.equal(visited.redirect, null);
    assert.equal(visited.storage.size, 0);
  });

  test("a redirect ends on the page it goes to", () => {
    for (const page of ["en", "zh-CN"]) {
      for (const search of ["", "?utm=x", "?lang=en", "?lang=zh-CN", "?lang=en&lang=zh-CN", "?lang=fr"]) {
        for (const saved of [null, "en", "zh-CN"]) {
          for (const browser of [["en-US"], ["zh-CN"]]) {
            for (const blocked of [false, true]) {
              const state = { page, search, saved, browser, blocked };
              const first = visit(state);
              if (!first.redirect) continue;
              const next = {
                page: page === "en" ? "zh-CN" : "en",
                search: /\?[^#]*|$/.exec(first.redirect)[0],
                saved: first.storage.get("skills.preferredLanguage"),
              };
              assert.equal(visit({ ...state, ...next }).redirect, null, JSON.stringify(state));
            }
          }
        }
      }
    }
  });
});

describe("page script", () => {
  const source = read("assets/site.js");

  /** Runs site.js on one element of each kind it looks for. Timers and frames wait. */
  function load({ reduce = false } = {}) {
    const element = (props) => {
      const classes = new Set(props?.classes);
      const listeners = {};
      return {
        style: { setProperty() {} },
        dataset: {},
        textContent: "",
        hidden: false,
        listeners,
        classList: { add: (c) => classes.add(c), remove: (c) => classes.delete(c), contains: (c) => classes.has(c) },
        addEventListener: (type, fn) => (listeners[type] = fn),
        ...props,
      };
    };
    const text = element({ textContent: "/plugin install a@b" });
    const line = element({ classes: ["t-cmd"], querySelector: () => text });
    const page = {
      text,
      line,
      above: element({ getBoundingClientRect: () => ({ top: 100 }) }),
      below: element({ getBoundingClientRect: () => ({ top: 2000 }) }),
      count: element({ dataset: { count: "34" }, textContent: "34" }),
      card: element(),
      status: element(),
      button: element({ hidden: true, textContent: "Copy", dataset: { copied: "Copied" }, previousElementSibling: element({ textContent: "/plugin list" }) }),
      copied: [],
      timers: [],
      listeners: {},
      observer: null,
    };
    const found = {
      ".cmd .copy": [page.button],
      "#copy-status": [page.status],
      ".terminal-body": [element({ offsetHeight: 200, querySelectorAll: () => [line] })],
      "[data-count]": [page.count],
      ".reveal": [page.above, page.below],
      ".panel, .plugin": [page.card],
    };
    class IntersectionObserver {
      constructor(callback) {
        page.observer = { callback, seen: new Set() };
      }
      observe(target) {
        page.observer.seen.add(target);
      }
      unobserve(target) {
        page.observer.seen.delete(target);
      }
    }
    vm.runInNewContext(source, {
      document: { querySelectorAll: (q) => found[q] ?? [], querySelector: (q) => found[q]?.[0] ?? null, createElement: () => element() },
      window: { IntersectionObserver },
      IntersectionObserver,
      matchMedia: (query) => ({ matches: query.includes("prefers-reduced-motion") ? reduce : true }),
      navigator: { clipboard: { writeText: async (value) => page.copied.push(value) } },
      addEventListener: (type, fn) => (page.listeners[type] = fn),
      setTimeout: (fn) => page.timers.push(fn),
      requestAnimationFrame: () => {},
      performance: { now: () => 0 },
      innerHeight: 800,
    });
    return page;
  }

  test("what starts below the fold is hidden until it comes into view", () => {
    const { above, below, observer } = load();
    assert.equal(above.classList.contains("pending"), false);
    assert.equal(below.classList.contains("pending"), true);
    assert.ok(observer.seen.has(below));
    observer.callback([{ target: below, isIntersecting: false }]);
    assert.equal(below.classList.contains("pending"), true);
    observer.callback([{ target: below, isIntersecting: true }]);
    assert.equal(below.classList.contains("pending"), false);
  });

  test("under reduced motion nothing is hidden, typed or counted, and no card follows the pointer", () => {
    const state = (page) => ({
      pending: page.below.classList.contains("pending"),
      lineHidden: page.line.hidden,
      count: page.count.textContent,
      glow: "pointermove" in page.card.listeners,
      timers: page.timers.length,
    });
    assert.deepEqual(state(load({ reduce: true })), { pending: false, lineHidden: false, count: "34", glow: false, timers: 0 });
    // The same page moves otherwise, so the line above says something.
    assert.deepEqual(state(load()), { pending: true, lineHidden: true, count: "0", glow: true, timers: 1 });
  });

  test("a page printed while it counts has the final numbers", () => {
    const { count, listeners } = load();
    assert.equal(count.textContent, "0");
    listeners.beforeprint();
    assert.equal(count.textContent, "34");
  });

  test("a copied command is announced, and the next one can be", async () => {
    const { button, status, copied, timers } = load({ reduce: true });
    assert.equal(button.hidden, false);
    await button.listeners.click();
    assert.deepEqual(copied, ["/plugin list"]);
    assert.deepEqual([button.textContent, status.textContent], ["Copied", "Copied"]);
    timers.pop()();
    assert.deepEqual([button.textContent, status.textContent], ["Copy", ""]);
  });
});

describe("SKILL.md frontmatter", () => {
  test("reads plain, quoted and block scalars", () => {
    const fields = parseFrontmatter(
      [
        "---",
        'name: "quoted-name"',
        "description: >",
        "  Folded line one",
        "  continues here.",
        "",
        "  New paragraph.",
        "license: |",
        "  Kept",
        "  lines",
        "other: plain value",
        "---",
        "Body",
      ].join("\n"),
    );
    assert.equal(fields.name, "quoted-name");
    assert.equal(fields.description, "Folded line one continues here.\n\nNew paragraph.");
    assert.equal(fields.license, "Kept\nlines");
    assert.equal(fields.other, "plain value");
    assert.equal(parseFrontmatter("No frontmatter"), null);
  });

  test("summaries keep the first sentence and skip abbreviations", () => {
    assert.equal(summarize("Do one thing. Then another."), "Do one thing.");
    assert.equal(summarize("Types (incl. JSON Schema) and more. Next."), "Types (incl. JSON Schema) and more.");
    assert.equal(summarize("Use e.g. Spring here. Next."), "Use e.g. Spring here.");
    assert.ok(summarize("word ".repeat(100), 60).endsWith("…"));
    assert.equal(summarize("Use `alpha`, `beta` and `gamma-delta-epsilon` today", 40), "Use `alpha`, `beta` and…");
  });
});
