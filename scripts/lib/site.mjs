// The GitHub Pages site (docs/), rendered from the catalog model.
//
// One static page per language, each holding only its own language. Plugin
// and skill text comes from the plugin manifests and SKILL.md frontmatter, so
// the site can never list a plugin or skill that does not ship. The site is
// generated when docs/CNAME exists; its host is the site's URL.
import fs from "node:fs";
import path from "node:path";
import { readFrontmatter, summarize } from "./skillmd.mjs";

export const SITE_DIR = "docs";

const LANGS = {
  en: {
    dir: "",
    htmlLang: "en",
    ogLocale: "en_US",
    label: "EN",
    title: "Ahoo Skills — agent skills for Ahoo-Wang open source projects",
    description:
      "Agent skills for Wow, CoSec, CosId, Fetcher and other Ahoo-Wang open source projects, packaged as plugins for Claude Code and Codex.",
    skip: "Skip to content",
    nav: { label: "Primary", install: "Install", plugins: "Plugins", how: "How it works" },
    langLabel: "Language",
    eyebrow: "Plugins for Claude Code and Codex",
    heading: "Agent skills for Ahoo-Wang's open source projects",
    headingAccent: "Agent skills",
    terminal: { label: "Example session", add: "# add the marketplace once", install: "# install a plugin per project" },
    kickers: { install: "01 / install", plugins: "02 / plugins", how: "03 / how it works" },
    pipeline: {
      label: "How skills reach your agent",
      nodes: (r, p) => [
        [`${r} source repos`, "skills next to the code"],
        ["Sync every 6h", "source commits on record"],
        [`${p} plugins`, "versioned by content"],
        ["Your agent", "Claude Code · Codex"],
      ],
    },
    lead:
      "Each project's maintainers write skills that teach coding agents how to use their library correctly. Install the plugin for a project, and your agent can look up its APIs, conventions and migrations.",
    stats: (p, s, r) => [
      [p, p === 1 ? "plugin" : "plugins"],
      [s, s === 1 ? "skill" : "skills"],
      [r, r === 1 ? "source project" : "source projects"],
    ],
    statsLabel: "Catalog size",
    ctaInstall: "Get started",
    ctaBrowse: "Browse plugins",
    install: {
      title: "Install",
      lead: "Add the marketplace once, then install a plugin for each project you work with.",
      addMarketplace: "Add the marketplace",
      addPlugin: "Install a plugin",
      claudeHint: (m) =>
        `Run <code>/plugin marketplace update ${m}</code> to update every plugin you installed from here, and <code>/reload-plugins</code> if a running session still has the old version. Automatic updates are off by default; turn them on under <code>/plugin</code> → Marketplaces → ${m}.`,
      codexHint: (m) =>
        `Replace <code>ahoo-wow-skills</code> with any plugin below that lists a Codex command. Codex updates installed plugins when it starts; <code>codex plugin marketplace upgrade ${m}</code> does it at once. New sessions use the new version.`,
    },
    plugins: {
      title: "Plugins",
      lead: "One plugin per source project, and those maintained in this repository. Each skill links to its full instructions.",
      jump: "Jump to a plugin",
      filter: "Filter by project, skill or keyword",
      empty: "No plugin matches that filter.",
      local: "Maintained in this repository",
      from: "Source",
      skillCount: (n) => `${n} ${n === 1 ? "skill" : "skills"}`,
      installLabel: "Install",
    },
    copy: "Copy",
    copied: "Copied",
    copyLabel: (command) => `Copy command: ${command}`,
    how: {
      title: "How it works",
      facts: (repo) => [
        [
          "Maintained by each project",
          "A project's skills live in its own repository, next to the code they describe, and change in the same pull requests. Skills that belong to no single project are maintained in this repository.",
        ],
        [
          "Synced every 6 hours",
          `This marketplace mirrors the projects' skills on a schedule and records the upstream commit each of them comes from. To stay on one state in Claude Code (2.1.324 or later), add the marketplace at one of its commits, with all 40 digits: \`/plugin marketplace add ${repo}.git#<commit>\`.`,
        ],
        [
          "Updated only when content changes",
          "A plugin's version is a hash of its files and manifests. Your agent gets an update when those change, never for unrelated commits: Codex when it starts, Claude Code when you update the marketplace or have turned automatic updates on.",
        ],
      ],
    },
    footer: { label: "Footer", repo: "Repository", claude: "Claude Code marketplace", codex: "Codex marketplace", license: "License" },
  },
  "zh-CN": {
    dir: "zh-CN/",
    htmlLang: "zh-CN",
    ogLocale: "zh_CN",
    label: "中文",
    title: "Ahoo Skills — Ahoo-Wang 开源项目的 Agent Skills",
    description: "Wow、CoSec、CosId、Fetcher 等 Ahoo-Wang 开源项目的 Agent Skills，以插件形式提供给 Claude Code 与 Codex。",
    skip: "跳到正文",
    nav: { label: "主导航", install: "安装", plugins: "插件", how: "工作原理" },
    langLabel: "语言",
    eyebrow: "适用于 Claude Code 与 Codex 的插件",
    heading: "Ahoo-Wang 开源项目的 Agent Skills",
    headingAccent: "Agent Skills",
    terminal: { label: "示例会话", add: "# 添加一次插件市场", install: "# 为每个项目安装插件" },
    kickers: { install: "01 / 安装", plugins: "02 / 插件", how: "03 / 工作原理" },
    pipeline: {
      label: "Skills 如何到达你的 Agent",
      nodes: (r, p) => [
        [`${r} 个源仓库`, "skills 与代码放在一起"],
        ["每 6 小时同步", "记录上游 commit"],
        [`${p} 个插件`, "按内容生成版本号"],
        ["你的 Agent", "Claude Code · Codex"],
      ],
    },
    lead: "由各项目维护者编写的 skills，教会编码 Agent 正确使用对应的库。安装某个项目的插件后，你的 Agent 就能查阅它的 API、约定与迁移方法。",
    stats: (p, s, r) => [
      [p, "个插件"],
      [s, "个 skills"],
      [r, "个源项目"],
    ],
    statsLabel: "目录规模",
    ctaInstall: "开始安装",
    ctaBrowse: "浏览插件",
    install: {
      title: "安装",
      lead: "先添加一次插件市场，再为你使用的每个项目安装对应插件。",
      addMarketplace: "添加插件市场",
      addPlugin: "安装插件",
      claudeHint: (m) =>
        `运行 <code>/plugin marketplace update ${m}</code> 更新从这里安装的全部插件；正在运行的会话仍是旧版本时，再运行 <code>/reload-plugins</code>。自动更新默认关闭，可在 <code>/plugin</code> → Marketplaces → ${m} 中打开。`,
      codexHint: (m) =>
        `把 <code>ahoo-wow-skills</code> 换成下方带有 Codex 命令的任意插件名。Codex 启动时会更新已安装的插件；运行 <code>codex plugin marketplace upgrade ${m}</code> 可立即更新。新会话使用新版本。`,
    },
    plugins: {
      title: "插件",
      lead: "每个源项目对应一个插件，另有本仓库维护的插件。点击 skill 名称可查看完整说明。",
      jump: "跳转到插件",
      filter: "按项目、skill 或关键词筛选",
      empty: "没有匹配的插件。",
      local: "本仓库维护",
      from: "来源",
      skillCount: (n) => `${n} 个 skills`,
      installLabel: "安装",
    },
    copy: "复制",
    copied: "已复制",
    copyLabel: (command) => `复制命令：${command}`,
    how: {
      title: "工作原理",
      facts: (repo) => [
        [
          "由各项目维护",
          "项目的 skills 存放在它自己的仓库里，紧挨着所描述的代码，并随同一个 PR 一起修改。不属于单个项目的 skills 在本仓库维护。",
        ],
        [
          "每 6 小时同步",
          `本插件市场定时镜像各项目的 skills，并记录它们各自来自哪个上游 commit。想在 Claude Code（2.1.324 或更高版本）中停留在某个状态，可以按本仓库的某个 commit 添加插件市场，commit 要写全 40 位：\`/plugin marketplace add ${repo}.git#<commit>\`。`,
        ],
        [
          "内容变化才更新",
          "插件版本号是其文件与清单内容的哈希。只有这些内容变化时 Agent 才会收到更新，无关提交不会触发：Codex 在启动时更新，Claude Code 在你更新插件市场时更新，或在打开自动更新后自行更新。",
        ],
      ],
    },
    footer: { label: "页脚", repo: "仓库", claude: "Claude Code 插件市场", codex: "Codex 插件市场", license: "许可证" },
  },
};

const escapeHtml = (value) =>
  String(value).replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

/** Inline `code` spans become <code>; everything else is escaped. */
const richText = (value) =>
  escapeHtml(value).replace(/`([^`]+)`/g, (_, code) => `<code>${code}</code>`);

const githubBase = (url) => url.replace(/\.git$/, "").replace(/\/$/, "");

function command(text, t) {
  return `<div class="cmd"><code>${escapeHtml(text)}</code><button type="button" class="copy" data-copied="${escapeHtml(t.copied)}" aria-label="${escapeHtml(t.copyLabel(text))}" hidden>${escapeHtml(t.copy)}</button></div>`;
}

/** Everything the pages show, read once from the repository. */
function siteData(root, model) {
  const repo = githubBase(model.defaults.repository);
  const plugins = model.plugins.map((plugin) => {
    const skills = plugin.skills.map((name) => {
      const fields = readFrontmatter(path.join(root, "plugins", plugin.name, "skills", name, "SKILL.md")) ?? {};
      return { name, summary: summarize(fields.description ?? ""), url: `${repo}/blob/main/plugins/${plugin.name}/skills/${name}/SKILL.md` };
    });
    return {
      name: plugin.name,
      description: (plugin.claude ?? plugin.antigravity ?? plugin.codex)?.description ?? "",
      keywords: (plugin.claude ?? plugin.antigravity ?? plugin.codex)?.keywords ?? [],
      targets: {
        claude: plugin.claude !== null,
        codex: plugin.codex !== null,
        antigravity: plugin.antigravity !== null,
      },
      source: plugin.kind === "generated" ? { name: plugin.source.name, url: githubBase(plugin.source.url) } : null,
      skills,
    };
  });
  return {
    repo,
    license: model.defaults.license,
    marketplace: model.defaults.marketplaceName,
    plugins,
    skillCount: plugins.reduce((n, p) => n + p.skills.length, 0),
    sourceCount: model.lock.sources.length,
  };
}

function renderPlugin(plugin, data, t) {
  const search = [plugin.name, plugin.source?.name, plugin.description, ...plugin.keywords]
    .concat(plugin.skills.flatMap((s) => [s.name, s.summary]))
    .filter(Boolean)
    .join("\n")
    .toLowerCase();
  const source = plugin.source
    ? `<a class="source" href="${escapeHtml(plugin.source.url)}"><span class="visually-hidden">${escapeHtml(t.plugins.from)}: </span>${escapeHtml(plugin.source.name)}</a>`
    : `<span class="source local">${escapeHtml(t.plugins.local)}</span>`;
  const skills = plugin.skills
    .map(
      (s) =>
        `<li><a href="${escapeHtml(s.url)}"><code>${escapeHtml(s.name)}</code></a><p lang="en">${richText(s.summary)}</p></li>`,
    )
    .join("\n            ");
  const installRows = [];
  if (plugin.targets.claude) {
    installRows.push(`<span class="tool">Claude Code</span>${command(`/plugin install ${plugin.name}@${data.marketplace}`, t)}`);
  }
  if (plugin.targets.codex) {
    installRows.push(`<span class="tool">Codex</span>${command(`codex plugin add ${plugin.name}@${data.marketplace}`, t)}`);
  }
  if (!plugin.targets.claude && !plugin.targets.codex && plugin.targets.antigravity) {
    installRows.push(
      `<span class="tool">Antigravity</span>${command(`git clone --depth 1 ${data.repo}.git && agy plugin install ./skills/plugins/${plugin.name}`, t)}`,
    );
  }
  return `
        <article class="plugin reveal" id="${escapeHtml(plugin.name)}" data-search="${escapeHtml(search)}">
          <header class="plugin-head">
            <div>
              <h3><a href="#${escapeHtml(plugin.name)}">${escapeHtml(plugin.name)}</a></h3>
              <p class="plugin-meta">${source}<span>${escapeHtml(t.plugins.skillCount(plugin.skills.length))}</span></p>
            </div>
            <p class="plugin-desc" lang="en">${richText(plugin.description)}</p>
          </header>
          <ul class="skills">
            ${skills}
          </ul>
          <div class="plugin-install" role="group" aria-label="${escapeHtml(`${t.plugins.installLabel} ${plugin.name}`)}">
            ${installRows.join("\n            ")}
          </div>
        </article>`;
}

// Line icons for the pipeline: repository, sync, package, agent.
const ICONS = [
  '<svg viewBox="0 0 24 24"><path d="M6 3h11a1 1 0 0 1 1 1v13H7a2 2 0 0 0-2 2V5a2 2 0 0 1 1-2Z"/><path d="M5 19a2 2 0 0 0 2 2h11v-4"/><path d="M9 7h5"/></svg>',
  '<svg viewBox="0 0 24 24"><path d="M20 11a8 8 0 0 0-14.6-4.5L4 8"/><path d="M4 4v4h4"/><path d="M4 13a8 8 0 0 0 14.6 4.5L20 16"/><path d="M20 20v-4h-4"/></svg>',
  '<svg viewBox="0 0 24 24"><path d="m12 3 8 4.5v9L12 21l-8-4.5v-9L12 3Z"/><path d="m4 7.5 8 4.5 8-4.5"/><path d="M12 12v9"/></svg>',
  '<svg viewBox="0 0 24 24"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="m7 9 3 3-3 3"/><path d="M13 15h4"/></svg>',
];

/**
 * An illustrative session. The static markup is the full transcript; site.js
 * types it out and then cycles the install line through data-plugins.
 */
function renderTerminal(data, t) {
  const claudePlugins = data.plugins.filter((p) => p.targets.claude);
  const example = claudePlugins.find((p) => p.name === "ahoo-wow-skills") ?? claudePlugins[0] ?? data.plugins[0];
  const cycle = data.plugins
    .filter((p) => p.source && p.targets.claude)
    .map((p) => ({ name: p.name, skills: p.skills.length }));
  const line = (kind, mark, text) =>
    `<span class="line ${kind}">${mark ? `<span class="mark">${mark}</span> ` : ""}<span class="text">${escapeHtml(text)}</span></span>`;
  return `<figure class="terminal" aria-hidden="true">
            <div class="terminal-bar"><span></span><span></span><span></span><em>claude</em></div>
            <div class="terminal-body" data-marketplace="${escapeHtml(data.marketplace)}" data-plugins="${escapeHtml(JSON.stringify(cycle))}">
              ${line("t-comment", "", t.terminal.add)}
              ${line("t-cmd", "❯", `/plugin marketplace add ${data.repo}`)}
              ${line("t-out", "✓", `${data.marketplace} · ${claudePlugins.length} plugins`)}
              ${line("t-comment", "", t.terminal.install)}
              ${line("t-cmd t-install", "❯", `/plugin install ${example.name}@${data.marketplace}`)}
              ${line("t-out t-result", "✓", `${example.name} · ${example.skills.length} skills`)}
            </div>
          </figure>`;
}

function renderPage(lang, data, base) {
  const t = LANGS[lang];
  const up = lang === "en" ? "./" : "../"; // from this page to docs/
  const href = (target) => (lang === target ? "./" : `${up}${LANGS[target].dir}`);
  const url = `${base}${t.dir}`;
  const example = data.plugins.find((p) => p.name === "ahoo-wow-skills")?.name ?? data.plugins[0]?.name ?? "";
  const stats = t.stats(data.plugins.length, data.skillCount, data.sourceCount)
    .map(([n, label]) => `<li><strong data-count="${n}">${n}</strong> ${escapeHtml(label)}</li>`)
    .join("");
  // The link carries the choice, so it also holds in a new tab and without storage.
  const langLinks = Object.entries(LANGS)
    .map(
      ([code, l]) =>
        `<a href="${href(code)}?lang=${code}" hreflang="${code}" lang="${code}"${code === lang ? ' aria-current="page"' : ""}>${l.label}</a>`,
    )
    .join("");
  const jump = data.plugins
    .map((p) => `<li><a href="#${escapeHtml(p.name)}">${escapeHtml(p.source?.name ?? p.name.replace(/^ahoo-|-skills$/g, ""))}</a></li>`)
    .join("");
  const heading = escapeHtml(t.heading)
    .replace(escapeHtml(t.headingAccent), `<span class="accent">${escapeHtml(t.headingAccent)}</span>`)
    .replace("Ahoo-Wang", '<span class="nowrap">Ahoo-Wang</span>');
  const pipeline = t.pipeline
    .nodes(data.sourceCount, data.plugins.length)
    .map(([title, sub], i) => `<div class="node"><span class="node-icon">${ICONS[i]}</span><strong>${escapeHtml(title)}</strong><small>${escapeHtml(sub)}</small></div>`)
    .join('<span class="wire" aria-hidden="true"><span></span></span>');
  const facts = t.how
    .facts(data.repo)
    .map(([title, body], i) => `<li class="reveal"><span class="fact-index">0${i + 1}</span><h3>${escapeHtml(title)}</h3><p>${richText(body)}</p></li>`)
    .join("\n          ");
  const jsonLd = JSON.stringify(
    {
      "@context": "https://schema.org",
      "@type": "WebSite",
      name: "Ahoo Skills",
      url,
      description: t.description,
      inLanguage: lang,
      publisher: { "@type": "Organization", name: "Ahoo-Wang", url: "https://github.com/Ahoo-Wang" },
    },
    null,
    2,
  ).replace(/\n/g, "\n    ");

  return `<!doctype html>
<html lang="${t.htmlLang}">
  <head>
    <meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>${escapeHtml(t.title)}</title>
    <meta name="description" content="${escapeHtml(t.description)}">
    <link rel="canonical" href="${url}">
    <link rel="alternate" hreflang="en" href="${base}">
    <link rel="alternate" hreflang="zh-CN" href="${base}${LANGS["zh-CN"].dir}">
    <link rel="alternate" hreflang="x-default" href="${base}">
    <meta property="og:type" content="website">
    <meta property="og:site_name" content="Ahoo Skills">
    <meta property="og:title" content="${escapeHtml(t.title)}">
    <meta property="og:description" content="${escapeHtml(t.description)}">
    <meta property="og:url" content="${url}">
    <meta property="og:image" content="${base}assets/og.png">
    <meta property="og:image:width" content="1200">
    <meta property="og:image:height" content="630">
    <meta property="og:image:alt" content="Ahoo Skills">
    <meta property="og:locale" content="${t.ogLocale}">
    <meta name="twitter:card" content="summary_large_image">
    <meta name="twitter:image" content="${base}assets/og.png">
    <meta name="theme-color" content="#0B1020">
    <link rel="icon" href="${up}assets/logo/skills-icon.svg" type="image/svg+xml">
    <link rel="apple-touch-icon" href="${up}assets/logo/skills-icon-180.png">
    <link rel="stylesheet" href="${up}assets/tokens/skills-brand.css">
    <link rel="stylesheet" href="${up}assets/site.css">
    <script src="${up}assets/lang.js" data-en="${href("en")}" data-zh="${href("zh-CN")}"></script>
    <script src="${up}assets/site.js" defer></script>
    <script type="application/ld+json">
    ${jsonLd}
    </script>
  </head>
  <body>
    <div class="progress" aria-hidden="true"></div>
    <a class="skip" href="#main">${escapeHtml(t.skip)}</a>
    <header class="topbar">
      <div class="wrap topbar-inner">
        <a class="brand" href="./"><img src="${up}assets/logo/skills-mark-dark.svg" alt="" width="28" height="28"><span>Ahoo Skills</span></a>
        <nav class="nav" aria-label="${escapeHtml(t.nav.label)}">
          <a href="#install">${escapeHtml(t.nav.install)}</a>
          <a href="#plugins">${escapeHtml(t.nav.plugins)}</a>
          <a href="#how">${escapeHtml(t.nav.how)}</a>
          <a href="${data.repo}">GitHub</a>
        </nav>
        <div class="lang-switch" role="group" aria-label="${escapeHtml(t.langLabel)}">${langLinks}</div>
      </div>
    </header>
    <main id="main">
      <section class="hero">
        <div class="hero-bg" aria-hidden="true"><div class="hero-grid"></div><span class="orb orb-a"></span><span class="orb orb-b"></span><span class="orb orb-c"></span></div>
        <div class="wrap hero-inner">
          <div class="hero-copy">
            <p class="eyebrow"><span class="live-dot"></span>${escapeHtml(t.eyebrow)}</p>
            <h1>${heading}</h1>
            <p class="lead">${escapeHtml(t.lead)}</p>
            <ul class="stats" aria-label="${escapeHtml(t.statsLabel)}">${stats}</ul>
            <div class="actions">
              <a class="button primary" href="#install">${escapeHtml(t.ctaInstall)}</a>
              <a class="button ghost" href="#plugins">${escapeHtml(t.ctaBrowse)}</a>
            </div>
          </div>
          ${renderTerminal(data, t)}
        </div>
      </section>

      <section class="section" id="install" aria-labelledby="install-title">
        <div class="wrap">
          <div class="section-head reveal">
            <p class="kicker">${escapeHtml(t.kickers.install)}</p>
            <h2 id="install-title">${escapeHtml(t.install.title)}</h2>
            <p>${escapeHtml(t.install.lead)}</p>
          </div>
          <div class="install-grid">
            <article class="panel reveal">
              <h3>Claude Code</h3>
              <ol class="steps">
                <li><span>${escapeHtml(t.install.addMarketplace)}</span>${command(`/plugin marketplace add ${data.repo}`, t)}</li>
                <li><span>${escapeHtml(t.install.addPlugin)}</span>${command(`/plugin install ${example}@${data.marketplace}`, t)}</li>
              </ol>
              <p class="hint">${t.install.claudeHint(escapeHtml(data.marketplace))}</p>
            </article>
            <article class="panel reveal">
              <h3>Codex</h3>
              <ol class="steps">
                <li><span>${escapeHtml(t.install.addMarketplace)}</span>${command(`codex plugin marketplace add ${data.repo.replace("https://github.com/", "")} --ref main`, t)}</li>
                <li><span>${escapeHtml(t.install.addPlugin)}</span>${command(`codex plugin add ${example}@${data.marketplace}`, t)}</li>
              </ol>
              <p class="hint">${t.install.codexHint(escapeHtml(data.marketplace))}</p>
            </article>
          </div>
        </div>
      </section>

      <section class="section" id="plugins" aria-labelledby="plugins-title">
        <div class="wrap">
          <div class="section-head reveal">
            <p class="kicker">${escapeHtml(t.kickers.plugins)}</p>
            <h2 id="plugins-title">${escapeHtml(t.plugins.title)}</h2>
            <p>${escapeHtml(t.plugins.lead)}</p>
          </div>
          <div class="toolbar">
            <nav aria-label="${escapeHtml(t.plugins.jump)}"><ul class="jump">${jump}</ul></nav>
            <label class="filter" hidden><span class="visually-hidden">${escapeHtml(t.plugins.filter)}</span><input type="search" placeholder="${escapeHtml(t.plugins.filter)}" autocomplete="off"></label>
          </div>
          <p class="empty" role="status" hidden>${escapeHtml(t.plugins.empty)}</p>
          <div class="plugin-list">${data.plugins.map((p) => renderPlugin(p, data, t)).join("\n")}
          </div>
        </div>
      </section>

      <section class="section how" id="how" aria-labelledby="how-title">
        <div class="wrap">
          <div class="section-head reveal">
            <p class="kicker">${escapeHtml(t.kickers.how)}</p>
            <h2 id="how-title">${escapeHtml(t.how.title)}</h2>
          </div>
          <div class="pipeline reveal" role="img" aria-label="${escapeHtml(t.pipeline.label)}">${pipeline}</div>
          <ol class="facts">
          ${facts}
          </ol>
        </div>
      </section>
    </main>
    <footer class="footer">
      <div class="wrap footer-inner">
        <span class="brand"><picture><source media="(prefers-color-scheme: dark)" srcset="${up}assets/logo/skills-mark-dark.svg"><img src="${up}assets/logo/skills-mark.svg" alt="" width="22" height="22"></picture><span>Ahoo Skills</span></span>
        <nav class="footer-links" aria-label="${escapeHtml(t.footer.label)}">
          <a href="${data.repo}">${escapeHtml(t.footer.repo)}</a>
          <a href="${data.repo}/blob/main/.claude-plugin/marketplace.json">${escapeHtml(t.footer.claude)}</a>
          <a href="${data.repo}/blob/main/.agents/plugins/marketplace.json">${escapeHtml(t.footer.codex)}</a>
          <a href="${data.repo}/blob/main/LICENSE">${escapeHtml(t.footer.license)}: ${escapeHtml(data.license)}</a>
        </nav>
      </div>
    </footer>
    <p class="visually-hidden" id="copy-status" role="status"></p>
  </body>
</html>
`;
}

/** { "docs/index.html": html, "docs/zh-CN/index.html": html }, or {} without docs/CNAME. */
export function renderSite(root, model) {
  const cname = path.join(root, SITE_DIR, "CNAME");
  if (!fs.existsSync(cname)) return {};
  const base = `https://${fs.readFileSync(cname, "utf8").trim()}/`;
  const data = siteData(root, model);
  return Object.fromEntries(
    Object.entries(LANGS).map(([lang, t]) => [path.join(SITE_DIR, t.dir, "index.html"), renderPage(lang, data, base)]),
  );
}
