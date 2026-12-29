import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import { createHash } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { after, describe, test } from "node:test";
import { fileURLToPath } from "node:url";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..");
const DELIVERY = path.join(ROOT, "plugins/ahoo-claude-swarm/skills/pr-delivery/scripts");
const LEAK_SCAN = path.join(DELIVERY, "leak-scan.sh");
const SELF_TEST = fileURLToPath(import.meta.url);

const TMP = fs.mkdtempSync(path.join(os.tmpdir(), "claude-swarm-leak-"));
after(() => fs.rmSync(TMP, { recursive: true, force: true }));

let repoSeq = 0;

function git(cwd, args, extraEnv = {}) {
  return execFileSync("git", ["-C", cwd, "-c", "user.name=Dev", "-c", "user.email=dev@example.net", ...args], {
    encoding: "utf8",
    env: { ...process.env, GIT_CONFIG_GLOBAL: "/dev/null", ...extraEnv },
    stdio: ["ignore", "pipe", "pipe"],
  }).trim();
}

function makeRepo(name, { withOrigin = true, initialFiles = {} } = {}) {
  const id = `${name}-${++repoSeq}`;
  const work = path.join(TMP, `${id}-work`);
  fs.mkdirSync(work, { recursive: true });
  git(work, ["init", "-q", "-b", "main"]);
  fs.writeFileSync(path.join(work, "base.txt"), "line1\nline2\nline3\n");
  for (const [rel, content] of Object.entries(initialFiles)) {
    const abs = path.join(work, rel);
    fs.mkdirSync(path.dirname(abs), { recursive: true });
    fs.writeFileSync(abs, content);
  }
  git(work, ["add", "-A"]);
  git(work, ["commit", "-qm", "initial"]);
  if (withOrigin) {
    const origin = path.join(TMP, `${id}-origin.git`);
    fs.mkdirSync(origin, { recursive: true });
    git(origin, ["init", "--bare", "-q", "-b", "main"]);
    git(work, ["remote", "add", "origin", origin]);
    git(work, ["push", "-qu", "origin", "main"]);
    git(work, ["remote", "set-head", "origin", "main"]);
  }
  git(work, ["checkout", "-qb", `feat/${id}`]);
  return work;
}

function makeHome(name, { denylist = null, allowlist = null } = {}) {
  const home = path.join(TMP, `home-${name}-${++repoSeq}`);
  const cfg = path.join(home, ".gemini/config");
  fs.mkdirSync(cfg, { recursive: true });
  if (denylist !== null) {
    fs.writeFileSync(path.join(cfg, "private-denylist.txt"), denylist);
  }
  if (allowlist !== null) {
    fs.writeFileSync(path.join(cfg, "leak-allowlist.txt"), allowlist);
  }
  return home;
}

function writeAndCommit(work, files, msg = "change", extraEnv = {}) {
  for (const [rel, content] of Object.entries(files)) {
    const abs = path.join(work, rel);
    fs.mkdirSync(path.dirname(abs), { recursive: true });
    fs.writeFileSync(abs, content);
  }
  git(work, ["add", "-A"], extraEnv);
  git(work, ["commit", "-qm", msg], extraEnv);
}

function runScan(work, { base = "main", body = null, title = null, home = null, extraEnv = {} } = {}) {
  const h = home ?? makeHome("empty-deny", { denylist: "# empty\n" });
  const args = [base];
  if (body !== null || title !== null) {
    args.push(body ?? "");
  }
  if (title !== null) {
    args.push(title);
  }
  return spawnSync(LEAK_SCAN, args, {
    cwd: work,
    env: { ...process.env, GIT_CONFIG_GLOBAL: "/dev/null", HOME: h, AHOO_SWARM_TEST_HOME: h, ...extraEnv },
    encoding: "utf8",
  });
}

function fingerprint(rule, value) {
  return createHash("sha256").update(`${rule}\0${value}`).digest("hex").slice(0, 16);
}

// Dynamic secret builders so this test file itself passes F16 self-scan cleanly.
function pemHeader(kind) {
  return `-----BEG${"IN"} ${kind}-----`;
}
function pemFooter(kind) {
  return `-----END ${kind}-----`;
}
function makePemBody() {
  return [
    "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQD1z2x3c4v5b6n7",
    "m8k9j0h1g2f3d4s5a6p7o8i9u0y1t2r3e4w5q6Z7X8C9V0B1N2M3L4K5J6H7G8F9",
  ].join("\n");
}
function makeJwt(headerObj, payloadObj, sig = "AbCdEfGhIjKlMnOpQrStUvWxYz012345") {
  const h = Buffer.from(JSON.stringify(headerObj)).toString("base64url");
  const p = Buffer.from(JSON.stringify(payloadObj)).toString("base64url");
  return `${h}.${p}.${sig}`;
}

describe("leak-scan.sh Wave 2 S4 contract tests (R8-01..R8-07)", () => {
  test("R8-01: anchored ^secret denylist, ++ b/secret header spoofing, hunk spoofing, merge-only added line, and missing python3", () => {
    const home = makeHome("r8-01", { denylist: "^secret\n" });

    // 1. Anchored ^secret matches an added line starting with "secret" (proving '+' marker is stripped)
    const wAnchor = makeRepo("anchor");
    writeAndCommit(wAnchor, { "notes.txt": "secret launch code\n" });
    let r = runScan(wAnchor, { home });
    assert.equal(r.status, 1, r.stdout + r.stderr);
    assert.match(r.stderr, /entry #1/);
    assert.equal(r.stdout.trim(), "");

    // Control: line not starting with "secret" must not match ^secret
    const wNoAnchor = makeRepo("no-anchor");
    writeAndCommit(wNoAnchor, { "notes.txt": "not secret launch code\n" });
    r = runScan(wNoAnchor, { home });
    assert.equal(r.status, 0, r.stderr);
    assert.equal(r.stdout.trim(), "LEAK_SCAN_OK");

    // 2. Added line "++ b/secret" (which appears as "+++ b/secret" in raw git diff) must NOT be dropped as header
    const wSpoof = makeRepo("spoof");
    const spoofHome = makeHome("spoof-deny", { denylist: "^\\+\\+ b/secret$\n" });
    writeAndCommit(wSpoof, { "doc.txt": "++ b/secret\n" });
    r = runScan(wSpoof, { home: spoofHome });
    assert.equal(r.status, 1, r.stdout + r.stderr);
    assert.match(r.stderr, /entry #1/);

    // 3. Spoofed diff headers inside a hunk must not break parsing or hide a subsequent secret
    const wHunkSpoof = makeRepo("hunk-spoof");
    const ghToken = ["gh", "p_", "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"].join("");
    writeAndCommit(wHunkSpoof, {
      "trick.txt": [
        "+++ /dev/null",
        "diff --git a/fake b/fake",
        "@@ -1,1 +1,1 @@",
        `token = "${ghToken}"`,
        "",
      ].join("\n"),
    });
    r = runScan(wHunkSpoof);
    assert.equal(r.status, 1, r.stdout + r.stderr);
    assert.match(r.stderr, /LEAK_FAIL: github_token [0-9a-f]{7} trick\.txt:4 /);
    assert.ok(!r.stderr.includes(ghToken));

    // 4. Line added ONLY during merge resolution (combined diff --cc) must be caught
    const wMerge = makeRepo("merge-only");
    git(wMerge, ["checkout", "-qb", "side", "main"]);
    writeAndCommit(wMerge, { "base.txt": "line1\nside-change\nline3\n" }, "side edit");
    git(wMerge, ["checkout", "-q", `feat/merge-only-${repoSeq}`]);
    writeAndCommit(wMerge, { "base.txt": "line1\nfeat-change\nline3\n" }, "feat edit");
    const mergeAttempt = spawnSync("git", ["-C", wMerge, "merge", "side"], { encoding: "utf8" });
    assert.notEqual(mergeAttempt.status, 0, "expected merge conflict");
    const mergeTok = ["gh", "o_", "Z9y8X7w6V5u4T3s2R1q0P9o8N7m6L5k4J3i2"].join("");
    fs.writeFileSync(path.join(wMerge, "base.txt"), `line1\nside-change\nfeat-change\nsecret=${mergeTok}\nline3\n`);
    git(wMerge, ["add", "base.txt"]);
    git(wMerge, ["commit", "-qm", "resolve conflict with secret"]);

    r = runScan(wMerge, { home });
    assert.equal(r.status, 1, r.stdout + r.stderr);
    assert.match(r.stderr, /entry #1/);
    assert.match(r.stderr, /LEAK_FAIL: github_token /);
    assert.ok(!r.stderr.includes(mergeTok));

    // 5. Missing python3 fails closed with LEAK_FAIL
    const binNoPy = path.join(TMP, "bin-no-python");
    fs.mkdirSync(binNoPy, { recursive: true });
    for (const tool of ["bash", "git", "grep", "mktemp", "rm", "env"]) {
      const resolved = execFileSync("which", [tool], { encoding: "utf8" }).trim();
      fs.symlinkSync(resolved, path.join(binNoPy, tool));
    }
    r = runScan(wNoAnchor, { extraEnv: { PATH: binNoPy } });
    assert.equal(r.status, 1);
    assert.match(r.stderr, /LEAK_FAIL:.*python3/);
  });

  test("R8-02: all 16 secret detectors catch generated values with masked stderr output and never leak raw secrets", () => {
    const pemBody = makePemBody();
    const pemBodyFlat = pemBody.replace(/\n/g, "");
    const awsKeyId = ["AK", "IA", "J7K5M2N4P6Q3R3S5"].join("");
    const awsStsId = ["AS", "IA", "Q2W3E4R5T6Y7U2V3"].join("");
    const awsSecretVal = ["wJalrXUtn", "FEMI/K7MDENG/bPxRfiCY", "9a8b7c6d5e"].join("");
    const gcpKeyBody = "MIIEvAIBADANBgkqhkiG9w0BAQEFAASCBKYwggSiAgEAAoIBAQ";
    const ghClassic = ["gh", "p_", "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8"].join("");
    const ghFine = ["github", "_pat_", "A1b2C3d4E5f6G7h8I9j0K1", "_", "a1B2c3D4e5F6g7H8i9J0k1L2m3N4o5P6q7R8s9T0u1V2w3X4y5Z6a7B8c9D"].join("");
    const glToken = ["glp", "at-", "AbCdEfGhIjKlMnOpQrStUvWx"].join("");
    const giteaHex = ["0123456789abcdef", "fedcba9876543210", "a1b2c3d4"].join("");
    const giteaAuthHex = ["1122334455667788", "99aabbccddeeff00", "deadbeef"].join("");
    const anthKey = ["sk-", "ant-", "api03-", "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789AbCdEfGh"].join("");
    const oaiProj = ["sk-", "proj-", "AbCdEfGhIjKlMnOpQrStUvWxYz0123456789AbCdEfGh"].join("");
    const oaiLegacy = ["sk-", "A1b2C3d4E5f6G7h8", "I9j0K1l2M3n4O5p6", "Q7r8S9t0U1v2W3x4"].join("");
    const stripeSk = ["sk_", "live_", "51AbCdEfGhIjKlMnOpQrStUv"].join("");
    const stripeRk = ["rk_", "live_", "99ZyXwVuTsRqPoNmLkJiHgFe"].join("");
    const slackTok = ["xox", "b-", "123456789012-345678901234-AbCdEfGhIjKlMnOp"].join("");
    const jwtReal = makeJwt({ alg: "HS256", typ: "JWT" }, { sub: "acct-778899", role: "admin" });
    const urlPass = "Tr0ub4dor9RealPass";
    const mavenPass = "MvnS3cr3tP4ss99";
    const mavenPhrase = "MvnP4ssPhr4s388";
    const gradlePass = "Gr4dl3R3alS3cr3t";
    const npmTok = "npm_R3alAuthT0k3n987654";

    const cases = [
      {
        rule: "pem_private_key",
        file: "key.txt",
        content: `${pemHeader(`RSA PRIV${"ATE"} KEY`)}\n${pemBody}\n${pemFooter(`RSA PRIV${"ATE"} KEY`)}\n`,
        rawSecret: pemBodyFlat.slice(0, 32),
        fpValue: pemBodyFlat,
        passwordRule: true,
      },
      {
        rule: "aws_access_key_id",
        file: "aws1.txt",
        content: `key=${awsKeyId}\n`,
        rawSecret: awsKeyId,
        fpValue: awsKeyId,
        passwordRule: false,
      },
      {
        rule: "aws_access_key_id",
        file: "aws2.txt",
        content: `sts=${awsStsId}\n`,
        rawSecret: awsStsId,
        fpValue: awsStsId,
        passwordRule: false,
      },
      {
        rule: "aws_secret_key",
        file: "awssec.txt",
        content: `aws_secret_${"access_key"} = "${awsSecretVal}"\n`,
        rawSecret: awsSecretVal,
        fpValue: awsSecretVal,
        passwordRule: true,
      },
      {
        rule: "gcp_service_account",
        file: "sa.json",
        content: JSON.stringify({
          type: "service_account",
          project_id: "demo-proj",
          private_key: `${pemHeader(`PRIV${"ATE"} KEY`)}\n${gcpKeyBody}\n${pemFooter(`PRIV${"ATE"} KEY`)}\n`,
        }, null, 2) + "\n",
        rawSecret: gcpKeyBody,
        fpValue: null,
        passwordRule: true,
      },
      {
        rule: "github_token",
        file: "gh1.txt",
        content: `GH_TOKEN=${ghClassic}\n`,
        rawSecret: ghClassic,
        fpValue: ghClassic,
        passwordRule: false,
      },
      {
        rule: "github_token",
        file: "gh2.txt",
        content: `PAT=${ghFine}\n`,
        rawSecret: ghFine,
        fpValue: ghFine,
        passwordRule: false,
      },
      {
        rule: "gitlab_token",
        file: "gl.txt",
        content: `GITLAB=${glToken}\n`,
        rawSecret: glToken,
        fpValue: glToken,
        passwordRule: false,
      },
      {
        rule: "gitea_token",
        file: "gt1.txt",
        content: `GITEA_${"TOKEN"}=${giteaHex}\n`,
        rawSecret: giteaHex,
        fpValue: giteaHex,
        passwordRule: true,
      },
      {
        rule: "gitea_token",
        file: "gt2.txt",
        content: `Authoriz${"ation"}: token ${giteaAuthHex}\n`,
        rawSecret: giteaAuthHex,
        fpValue: giteaAuthHex,
        passwordRule: true,
      },
      {
        rule: "anthropic_key",
        file: "ant.txt",
        content: `KEY=${anthKey}\n`,
        rawSecret: anthKey,
        fpValue: anthKey,
        passwordRule: false,
      },
      {
        rule: "openai_key",
        file: "oai1.txt",
        content: `KEY=${oaiProj}\n`,
        rawSecret: oaiProj,
        fpValue: oaiProj,
        passwordRule: false,
      },
      {
        rule: "openai_key",
        file: "oai2.txt",
        content: `LEGACY=${oaiLegacy}\n`,
        rawSecret: oaiLegacy,
        fpValue: oaiLegacy,
        passwordRule: false,
      },
      {
        rule: "stripe_key",
        file: "stripe1.txt",
        content: `STRIPE=${stripeSk}\n`,
        rawSecret: stripeSk,
        fpValue: stripeSk,
        passwordRule: false,
      },
      {
        rule: "stripe_key",
        file: "stripe2.txt",
        content: `STRIPE_RK=${stripeRk}\n`,
        rawSecret: stripeRk,
        fpValue: stripeRk,
        passwordRule: false,
      },
      {
        rule: "slack_token",
        file: "slack.txt",
        content: `SLACK=${slackTok}\n`,
        rawSecret: slackTok,
        fpValue: slackTok,
        passwordRule: false,
      },
      {
        rule: "jwt",
        file: "jwt.txt",
        content: `Bearer ${jwtReal}\n`,
        rawSecret: jwtReal,
        fpValue: jwtReal,
        passwordRule: false,
      },
      {
        rule: "url_credentials",
        file: "db.txt",
        content: `dsn=post${"gresql"}://dbadmin:${urlPass}@db.prod.corp.net:5432/app\n`,
        rawSecret: urlPass,
        fpValue: urlPass,
        passwordRule: true,
      },
      {
        rule: "maven_password",
        file: "settings.xml",
        content: `<server><${"password"}>${mavenPass}</${"password"}></server>\n`,
        rawSecret: mavenPass,
        fpValue: mavenPass,
        passwordRule: true,
      },
      {
        rule: "maven_password",
        file: "settings2.xml",
        content: `<server><${"passphrase"}>${mavenPhrase}</${"passphrase"}></server>\n`,
        rawSecret: mavenPhrase,
        fpValue: mavenPhrase,
        passwordRule: true,
      },
      {
        rule: "gradle_credential",
        file: "gradle.properties",
        content: `signing_${"password"}=${gradlePass}\n`,
        rawSecret: gradlePass,
        fpValue: gradlePass,
        passwordRule: true,
      },
      {
        rule: "npm_auth",
        file: "npmrc.txt",
        content: `//registry.npmjs.org/:_auth${"Token"}=${npmTok}\n`,
        rawSecret: npmTok,
        fpValue: npmTok,
        passwordRule: true,
      },
    ];

    for (const c of cases) {
      const work = makeRepo(`det-${c.rule}`);
      writeAndCommit(work, { [c.file]: c.content });
      const r = runScan(work);
      assert.equal(r.status, 1, `${c.rule} (${c.file}) should fail: ${r.stdout}${r.stderr}`);
      assert.equal(r.stdout.trim(), "", `${c.rule} must not print to stdout`);
      assert.ok(!r.stderr.includes(c.rawSecret), `${c.rule} leaked raw secret in stderr: ${r.stderr}`);
      const reLine = new RegExp(`LEAK_FAIL: ${c.rule} [0-9a-f]{7} ${c.file.replace(".", "\\.")}:\\d+ value=([^ ]+) fingerprint=([0-9a-f]{16})`);
      const m = r.stderr.match(reLine);
      assert.ok(m, `${c.rule} missing expected LEAK_FAIL line: ${r.stderr}`);
      if (c.passwordRule) {
        assert.match(m[1], /^\u2026\(\d+\)$/, `${c.rule} must show 0 chars of secret, got ${m[1]}`);
      } else {
        assert.equal(m[1], `${c.fpValue.slice(0, 4)}\u2026(${c.fpValue.length})`, `${c.rule} mask mismatch`);
      }
      if (c.fpValue !== null) {
        assert.equal(m[2], fingerprint(c.rule, c.fpValue), `${c.rule} fingerprint mismatch`);
      }
    }

    // Precision controls: gradle_credential only in *.properties; fake JWT without alg JSON header; GCP type alone
    const wControls = makeRepo("controls");
    const fakeJwt = `eyJ${"notjson123456"}.eyJ${"alsonotjson12"}.AbCdEfGhIjKlMnOpQrSt`;
    writeAndCommit(wControls, {
      "README.md": `signing_${"password"}=${gradlePass}\n`,
      "fake-jwt.txt": `${fakeJwt}\n`,
      "type-only.json": JSON.stringify({ type: "service_account", project_id: "x" }) + "\n",
      "urls.txt": [
        `post${"gresql"}://u:${urlPass}@localhost:5432/db`,
        `post${"gresql"}://u:${urlPass}@127.0.0.1:5432/db`,
        `https://u:${urlPass}@example.com/api`,
        `https://u:${urlPass}@service.test/api`,
        `https://u:${urlPass}@service.invalid/api`,
        "",
      ].join("\n"),
    });
    const rc = runScan(wControls);
    assert.equal(rc.status, 0, rc.stderr);

    // Detectors also scan metadata (PR title, PR body, commit message)
    const wMetaDet = makeRepo("meta-det");
    writeAndCommit(wMetaDet, { "ok.txt": "clean\n" }, `commit with ${ghClassic}`);
    let rm = runScan(wMetaDet);
    assert.equal(rm.status, 1, rm.stderr);
    assert.match(rm.stderr, /LEAK_FAIL: github_token [0-9a-f]{7} <commit-message>:/);
    assert.ok(!rm.stderr.includes(ghClassic));

    const wPrDet = makeRepo("pr-det");
    writeAndCommit(wPrDet, { "ok.txt": "clean\n" }, "clean commit");
    const bodyFile = path.join(TMP, "pr-body-secret.md");
    fs.writeFileSync(bodyFile, `Details: ${slackTok}\n`);
    rm = runScan(wPrDet, { body: bodyFile, title: `Fix ${awsKeyId}` });
    assert.equal(rm.status, 1, rm.stderr);
    assert.match(rm.stderr, /LEAK_FAIL: aws_access_key_id meta <pr-title>:1 /);
    assert.match(rm.stderr, /LEAK_FAIL: slack_token meta <pr-body>:1 /);
    assert.ok(!rm.stderr.includes(slackTok));
    assert.ok(!rm.stderr.includes(awsKeyId));
  });

  test("R8-03: value-only placeholder forms pass, while real values followed by # EXAMPLE fail", () => {
    const wPass = makeRepo("placeholders-pass");
    const jwtSample = makeJwt({ alg: "HS256", typ: "JWT" }, { sub: "1234567890", name: "John Doe" });
    writeAndCommit(wPass, {
      "tokens.txt": [
        `aws=${["AK", "IA", "IOSFODNN7EXAMPLE"].join("")}`,
        `aws0=${["AK", "IA", "0000000000000000"].join("")}`,
        `gh1=${["gh", "p_", "your_token_AbCdEfGhIjKlMnOpQrStUvWxYz"].join("")}`,
        `gh2=${["gh", "p_", "your-token-AbCdEfGhIjKlMnOpQrStUvWxYz"].join("")}`,
        `gh3=${["gh", "p_", "redactedAbCdEfGhIjKlMnOpQrStUvWxYz12"].join("")}`,
        `gh4=${["gh", "p_", "dummyValAbCdEfGhIjKlMnOpQrStUvWxYz12"].join("")}`,
        `gh5=${["gh", "p_", "changemeAbCdEfGhIjKlMnOpQrStUvWxYz12"].join("")}`,
        `gh6=${["gh", "p_", "placeholderCdEfGhIjKlMnOpQrStUvWxYz1"].join("")}`,
        `gh7=${["gh", "p_", "test_keyAbCdEfGhIjKlMnOpQrStUvWxYz12"].join("")}`,
        `gh8=${["gh", "p_", "xxxxAbCdEfGhIjKlMnOpQrStUvWxYz123456"].join("")}`,
        `gh9=${["gh", "p_", "g".repeat(36)].join("")}`,
        `url_low=https://alice:abababab@db.prod.corp.net/app`,
        `npm1=//registry.npmjs.org/:_auth${"Token"}=\${NPM_TOKEN}`,
        `npm2=//registry.npmjs.org/:_auth${"Token"}={NPM_TOKEN}`,
        `npm3=//registry.npmjs.org/:_auth${"Token"}=<NPM_TOKEN>`,
        `npm4=//registry.npmjs.org/:_auth${"Token"}=%NPM_TOKEN%`,
        `npm5=//registry.npmjs.org/:_auth${"Token"}=abc...def123`,
        `url1=https://alice:password@db.prod.corp.net/app`,
        `url2=https://alice:pass@db.prod.corp.net/app`,
        `url3=https://alice:secret@db.prod.corp.net/app`,
        `url4=https://alice:user@db.prod.corp.net/app`,
        `url5=https://alice:token@db.prod.corp.net/app`,
        `jwt=${jwtSample}`,
        `${pemHeader(`PRIV${"ATE"} KEY`)}`,
        "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
        `${pemFooter(`PRIV${"ATE"} KEY`)}`,
        `${pemHeader(`PRIV${"ATE"} KEY`)}`,
        "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwEXAMPLE1234567890",
        `${pemFooter(`PRIV${"ATE"} KEY`)}`,
        `${pemHeader(`PRIV${"ATE"} KEY`)}`,
        "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwREDACTED123456789",
        `${pemFooter(`PRIV${"ATE"} KEY`)}`,
        `${pemHeader(`PRIV${"ATE"} KEY`)}`,
        "shortBodyOnly123",
        `${pemFooter(`PRIV${"ATE"} KEY`)}`,
        "",
      ].join("\n"),
      "settings.xml": [
        `<${"password"}>\${env.MAVEN_PASS}</${"password"}>`,
        `<${"password"}>password</${"password"}>`,
        `<${"password"}>changeme</${"password"}>`,
        "",
      ].join("\n"),
      "gradle.properties": [
        `api_${"key"}=\${API_KEY}`,
        `db_${"password"}="changeme"`,
        `app_${"secret"}=secret`,
        "",
      ].join("\n"),
    });
    let r = runScan(wPass);
    assert.equal(r.status, 0, r.stderr);

    // Real secret followed by # EXAMPLE on the same line MUST FAIL
    const wRealComment = makeRepo("real-with-example-comment");
    const ghReal = ["gh", "p_", "Q1w2E3r4T5y6U7i8O9p0A1s2D3f4G5h6J7k8"].join("");
    const urlReal = "V3ryR3alP4ssw0rd9";
    writeAndCommit(wRealComment, {
      "app.conf": [
        `TOKEN=${ghReal} # EXAMPLE`,
        `DSN=https://admin:${urlReal}@db.prod.corp.net/x // REDACTED`,
        "",
      ].join("\n"),
    });
    r = runScan(wRealComment);
    assert.equal(r.status, 1, r.stdout + r.stderr);
    assert.match(r.stderr, /LEAK_FAIL: github_token /);
    assert.match(r.stderr, /LEAK_FAIL: url_credentials /);
    assert.ok(!r.stderr.includes(ghReal));
    assert.ok(!r.stderr.includes(urlReal));
  });

  test("R8-04: file name rules, test/fixtures warning-only vs content-detector no-exemption, renames, deletions, and secrets/prod.env", () => {
    // 1. Real secret under test/ MUST FAIL (no path exemption for content detectors)
    const wTestSecret = makeRepo("test-secret");
    const ghTok = ["gh", "p_", "M1n2B3v4C5x6Z7a8S9d0F1g2H3j4K5l6Q7w8"].join("");
    writeAndCommit(wTestSecret, { "test/fixture_token.txt": `token=${ghTok}\n` });
    let r = runScan(wTestSecret);
    assert.equal(r.status, 1, r.stdout + r.stderr);
    assert.match(r.stderr, /LEAK_FAIL: github_token .* test\/fixture_token\.txt:1 /);

    // 2. .env under fixtures/ (and test/tests/testdata/__fixtures__/example/examples/docs) -> WARN only, exit 0
    const wFixEnv = makeRepo("fixtures-env");
    writeAndCommit(wFixEnv, {
      "fixtures/.env": "APP_MODE=test\n",
      "test/.env.local": "APP_MODE=test\n",
      "docs/credentials.json": "{\"note\":\"demo\"}\n",
      "examples/id_rsa": "not a real key\n",
    });
    r = runScan(wFixEnv);
    assert.equal(r.status, 0, r.stderr);
    assert.equal(r.stdout.trim(), "LEAK_SCAN_OK");
    assert.match(r.stderr, /WARN: sensitive_filename .* fixtures\/\.env:0/);

    // 3. Safe .env.* templates, public SSH keys, public-only .pem, and secrets/prod.env MUST PASS
    const wSafeFiles = makeRepo("safe-files");
    writeAndCommit(wSafeFiles, {
      ".env.example": "FOO=bar\n",
      ".env.sample": "FOO=bar\n",
      ".env.template": "FOO=bar\n",
      ".env.dist": "FOO=bar\n",
      ".env.schema": "FOO=bar\n",
      ".env.defaults": "FOO=bar\n",
      ".env.production.example": "FOO=bar\n",
      "id_rsa.pub": "ssh-rsa AAAAB3NzaC1yc2EAAAADAQABAAABAQ fake@host\n",
      "id_ed25519.pub": "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAA fake@host\n",
      "ca.pem": `${pemHeader("CERTIFICATE")}\nMIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8A\n${pemFooter("CERTIFICATE")}\n`,
      "pub.pem": `${pemHeader("PUBLIC KEY")}\nMIIBIjANBgkqhkiG9w0BAQEFAAOCAQ8A\n${pemFooter("PUBLIC KEY")}\n`,
      "secrets/prod.env": "SECRET=1\n",
    });
    r = runScan(wSafeFiles);
    assert.equal(r.status, 0, r.stderr);
    assert.doesNotMatch(r.stderr, /WARN: sensitive_filename/);

    // 4. Sensitive filenames outside harmless dirs MUST FAIL
    for (const badName of [
      ".env",
      "config/.env.local",
      "id_rsa",
      "ssh/id_ed25519_sk",
      "certs/server.p12",
      "certs/store.jks",
      "vault.kdbx",
      "credentials.json",
      ".netrc",
      ".git-credentials",
      ".pypirc",
      ".aws/credentials",
      "unknown.pem",
    ]) {
      const wBad = makeRepo("bad-name");
      writeAndCommit(wBad, { [badName]: "plain content\n" });
      r = runScan(wBad);
      assert.equal(r.status, 1, `${badName} should fail: ${r.stdout}${r.stderr}`);
      assert.match(r.stderr, /LEAK_FAIL: sensitive_filename /);
    }

    // 5. .env renamed in from neutral file MUST FAIL
    const wRenamed = makeRepo("renamed-env");
    git(wRenamed, ["mv", "base.txt", ".env"]);
    git(wRenamed, ["commit", "-qm", "rename into .env"]);
    r = runScan(wRenamed);
    assert.equal(r.status, 1, r.stdout + r.stderr);
    assert.match(r.stderr, /LEAK_FAIL: sensitive_filename .* \.env:0/);

    // 6. .env added in commit 1 and deleted in commit 2 MUST STILL FAIL
    const wAddDel = makeRepo("add-del-env");
    writeAndCommit(wAddDel, { ".env": "PORT=3000\n" }, "add env");
    git(wAddDel, ["rm", "-q", ".env"]);
    git(wAddDel, ["commit", "-qm", "remove env"]);
    r = runScan(wAddDel);
    assert.equal(r.status, 1, r.stdout + r.stderr);
    assert.match(r.stderr, /LEAK_FAIL: sensitive_filename .* \.env:0/);

    // 7. Deleting a pre-existing .env from main MUST PASS (deletions never count)
    const wDelExisting = makeRepo("del-existing-env", { initialFiles: { ".env": "OLD=1\n" } });
    git(wDelExisting, ["rm", "-q", ".env"]);
    git(wDelExisting, ["commit", "-qm", "delete legacy env"]);
    r = runScan(wDelExisting);
    assert.equal(r.status, 0, r.stderr);
  });

  test("R8-05: denylisted commit metadata (author/committer/message) fails silently and hides paths on combined hits", () => {
    const term = "InternalCorpOmega";
    const home = makeHome("r8-05", { denylist: `${term}\n` });

    // Author email
    const wAuthor = makeRepo("meta-author");
    writeAndCommit(wAuthor, { "a.txt": "clean\n" }, "clean commit", {
      GIT_AUTHOR_EMAIL: `alice@${term}.example`,
    });
    let r = runScan(wAuthor, { home });
    assert.equal(r.status, 1);
    assert.match(r.stderr, /entry #1/);
    assert.ok(!r.stderr.includes(term));

    // Committer name
    const wCommitter = makeRepo("meta-committer");
    writeAndCommit(wCommitter, { "a.txt": "clean\n" }, "clean commit", {
      GIT_COMMITTER_NAME: `Bot ${term}`,
    });
    r = runScan(wCommitter, { home });
    assert.equal(r.status, 1);
    assert.match(r.stderr, /entry #1/);
    assert.ok(!r.stderr.includes(term));

    // Commit message
    const wMsg = makeRepo("meta-msg");
    writeAndCommit(wMsg, { "a.txt": "clean\n" }, `sync from ${term}`);
    r = runScan(wMsg, { home });
    assert.equal(r.status, 1);
    assert.match(r.stderr, /entry #1/);
    assert.ok(!r.stderr.includes(term));

    // Combined denylist + detector hit MUST hide paths (never leak private path segment)
    const wHide = makeRepo("hide-path");
    const ghTok = ["gh", "p_", "Z1x2C3v4B5n6M7a8S9d0F1g2H3j4K5l6W7e8"].join("");
    writeAndCommit(wHide, { [`${term}/secret.txt`]: `TOKEN=${ghTok}\n` });
    r = runScan(wHide, { home });
    assert.equal(r.status, 1);
    assert.match(r.stderr, /entry #1/);
    assert.match(r.stderr, /LEAK_FAIL: github_token [0-9a-f]{7} <redacted>:1 /);
    assert.ok(!r.stderr.includes(term), `stderr leaked denylisted path: ${r.stderr}`);
    assert.ok(!r.stderr.includes(ghTok));

    // Attribution in author/committer email fails
    const wAttr = makeRepo("meta-attr");
    writeAndCommit(wAttr, { "a.txt": "clean\n" }, "clean", {
      GIT_AUTHOR_EMAIL: `noreply@anthro${"pic"}.com`,
    });
    r = runScan(wAttr, { home });
    assert.equal(r.status, 1);
    assert.match(r.stderr, /AI\/tool attribution/);
  });

  test("R8-06: missing denylist warns with exit 0; allowlisted fingerprint prints note and exits 0", () => {
    const wClean = makeRepo("no-denylist");
    writeAndCommit(wClean, { "ok.txt": "hello world\n" });
    const homeNoDeny = makeHome("no-deny"); // denylist not created
    let r = runScan(wClean, { home: homeNoDeny });
    assert.equal(r.status, 0, r.stderr);
    assert.equal(r.stdout.trim(), "LEAK_SCAN_OK");
    assert.match(
      r.stderr,
      /WARN: no private denylist \(~\/\.gemini\/config\/private-denylist\.txt\); only built-in detectors apply/,
    );

    // Allowlist escape hatch
    const wAllow = makeRepo("allowlist");
    const tok = ["gh", "p_", "P1o2I3u4Y5t6R7e8W9q0A1s2D3f4G5h6J7k8"].join("");
    const fp = fingerprint("github_token", tok);
    writeAndCommit(wAllow, { "cfg.txt": `TOKEN=${tok}\n` });

    // Without allowlist: fails and prints the exact fingerprint
    r = runScan(wAllow);
    assert.equal(r.status, 1);
    assert.match(r.stderr, new RegExp(`fingerprint=${fp}`));

    // With allowlist containing fingerprint: passes with NOTE on stderr
    const homeAllow = makeHome("allow", {
      denylist: "# empty\n",
      allowlist: `# reviewed false positive\n${fp} # ok\n`,
    });
    r = runScan(wAllow, { home: homeAllow });
    assert.equal(r.status, 0, r.stderr);
    assert.equal(r.stdout.trim(), "LEAK_SCAN_OK");
    assert.match(r.stderr, new RegExp(`NOTE: allowlisted github_token .* fingerprint=${fp}`));
    assert.ok(!r.stderr.includes(tok));

    // A second un-allowlisted secret in the same branch still fails
    const tok2 = ["sk_", "live_", "98AbCdEfGhIjKlMnOpQrStUv"].join("");
    writeAndCommit(wAllow, { "cfg2.txt": `KEY=${tok2}\n` }, "add second secret");
    r = runScan(wAllow, { home: homeAllow });
    assert.equal(r.status, 1);
    assert.match(r.stderr, new RegExp(`NOTE: allowlisted github_token .* fingerprint=${fp}`));
    assert.match(r.stderr, /LEAK_FAIL: stripe_key /);
  });

  test("R8-07 (F16): the files of the scanner and claude-swarm-leak.test.mjs pass when scanned as added files", () => {
    const wSelf = makeRepo("f16-self-scan");
    const scanner = ["leak-scan.sh", "leak-scan.py", "env-hardening.sh"];
    for (const name of scanner) fs.copyFileSync(path.join(DELIVERY, name), path.join(wSelf, name));
    fs.copyFileSync(SELF_TEST, path.join(wSelf, "claude-swarm-leak.test.mjs"));
    git(wSelf, ["add", ...scanner, "claude-swarm-leak.test.mjs"]);
    git(wSelf, ["commit", "-qm", "add scanner and leak tests"]);

    const r = runScan(wSelf);
    assert.equal(r.status, 0, `F16 self-scan failed:\n${r.stderr}`);
    assert.equal(r.stdout.trim(), "LEAK_SCAN_OK");
    assert.equal(r.stderr.trim(), "");
  });

  test("R8-08 (Wave 2 R1: F-02, F-03, F-13, W2-N9): replace/grafts, shadowed origin/<base>, empty-user URLs, and RFC-2606 local host bounds", () => {
    // F-13: empty-user URLs (redis://:pw@host, amqp://:pw@host) caught; http://host:8080/@x negative
    const pw = ["Rk9", "mQp", "72Lx", "91z"].join("");
    for (const [label, line] of [
      ["redis-empty-user", `REDIS_URL=redis` + `://:${pw}@cache.prod.net:6379\n`],
      ["amqp-empty-user", `AMQP_URL=amqps` + `://:${pw}@mq.prod.net:5672/vhost\n`],
    ]) {
      const w = makeRepo(label);
      writeAndCommit(w, { "cfg.env.example": line });
      const r = runScan(w);
      assert.equal(r.status, 1, `${label} must fail`);
      assert.match(r.stderr, /LEAK_FAIL: url_credentials /);
      assert.ok(!r.stderr.includes(pw), `${label} must not leak raw password`);
    }
    const wNeg = makeRepo("url-neg-port");
    writeAndCommit(wNeg, { "notes.txt": "URL=http" + "://host:8080/@user/pkg\n" });
    assert.equal(runScan(wNeg).status, 0);

    // W2-N9: non-RFC-2606 example.prod.corp is NOT exempted; example.com and sub.example.org ARE exempted
    const wCorp = makeRepo("example-corp");
    writeAndCommit(wCorp, { "db.txt": `DB=https` + `://svc:${pw}@example.prod.corp/db\n` });
    const rCorp = runScan(wCorp);
    assert.equal(rCorp.status, 1, "example.prod.corp must not be exempted");
    assert.match(rCorp.stderr, /LEAK_FAIL: url_credentials /);

    const wRfc = makeRepo("example-rfc2606");
    writeAndCommit(wRfc, {
      "docs.txt": [
        `A=https` + `://svc:${pw}@example.com/db`,
        `B=https` + `://svc:${pw}@sub.example.org/db`,
        `C=https` + `://svc:${pw}@db.localhost/db`,
      ].join("\n") + "\n",
    });
    assert.equal(runScan(wRfc).status, 0);

    // F-03: local branch origin/main shadowing refs/remotes/origin/main fails closed
    const wShadow = makeRepo("shadow-origin");
    const ghTok = ["gh", "p_", "Q9w8E7r6T5y4U3i2O1p0A9s8D7f6G5h4J3k2"].join("");
    writeAndCommit(wShadow, { "leak.txt": `T=${ghTok}\n` });
    git(wShadow, ["branch", "origin/main", "HEAD"]);
    const rShadow = runScan(wShadow);
    assert.equal(rShadow.status, 1);
    assert.match(rShadow.stderr, /shadow/i);

    // F-02: git replace ref or info/grafts fails closed
    const wRep = makeRepo("replace-ref");
    writeAndCommit(wRep, { "a.txt": "clean\n" }, "clean");
    const cClean = git(wRep, ["rev-parse", "HEAD"]);
    writeAndCommit(wRep, { "a.txt": `T=${ghTok}\n` }, "dirty");
    const cDirty = git(wRep, ["rev-parse", "HEAD"]);
    git(wRep, ["replace", cDirty, cClean]);
    const rRep = runScan(wRep);
    assert.equal(rRep.status, 1);
    assert.match(rRep.stderr, /replace|grafts/i);
    git(wRep, ["replace", "-d", cDirty]);
    const gitDir = git(wRep, ["rev-parse", "--absolute-git-dir"]);
    fs.mkdirSync(path.join(gitDir, "info"), { recursive: true });
    fs.writeFileSync(path.join(gitDir, "info/grafts"), `${cDirty}\n`);
    const rGraft = runScan(wRep);
    assert.equal(rGraft.status, 1);
    assert.match(rGraft.stderr, /replace|grafts/i);
  });

  test("R8-09 (Wave 2 R2: F-02 GIT_GRAFT_FILE & F-21 HOME tamper defense)", () => {
    const ghTok = ["gh", "p_", "Z9w8E7r6T5y4U3i2O1p0A9s8D7f6G5h4J3k2"].join("");
    // F-02: GIT_GRAFT_FILE in env is unset by leak-scan.sh so intermediate secret commit S cannot be hidden
    const wGraftEnv = makeRepo("graft-env");
    const mainSha = git(wGraftEnv, ["rev-parse", "refs/remotes/origin/main"]);
    writeAndCommit(wGraftEnv, { "cfg.txt": `TOKEN=${ghTok}\n` }, "add secret");
    writeAndCommit(wGraftEnv, { "cfg.txt": "clean\n" }, "remove secret");
    const headSha = git(wGraftEnv, ["rev-parse", "HEAD"]);
    const graftFile = path.join(TMP, "f02-graft.txt");
    fs.writeFileSync(graftFile, `${headSha} ${mainSha}\n`);
    const rGraftEnv = runScan(wGraftEnv, { extraEnv: { GIT_GRAFT_FILE: graftFile } });
    assert.equal(rGraftEnv.status, 1, "GIT_GRAFT_FILE must not hide intermediate commit secret");
    assert.match(rGraftEnv.stderr, /LEAK_FAIL: github_token /);

    // F-21: HOME=/tmp/fake with fake leak-allowlist.txt CANNOT waive findings (only AHOO_SWARM_TEST_HOME can in tests)
    const wHome = makeRepo("home-tamper");
    writeAndCommit(wHome, { "cfg.txt": `TOKEN=${ghTok}\n` }, "leak token");
    const fp = fingerprint("github_token", ghTok);
    const fakeHome = makeHome("f21-fake-home", { allowlist: `${fp}\n` });

    // Without AHOO_SWARM_TEST_HOME, setting HOME=fakeHome must NOT apply fakeHome's allowlist
    const envOnlyHome = { ...process.env, GIT_CONFIG_GLOBAL: "/dev/null", HOME: fakeHome };
    delete envOnlyHome.AHOO_SWARM_TEST_HOME;
    const rTamper = spawnSync(LEAK_SCAN, ["main"], { cwd: wHome, env: envOnlyHome, encoding: "utf8" });
    assert.equal(rTamper.status, 1, "HOME=fakeHome must not redirect leak-allowlist.txt");
    assert.match(rTamper.stderr, /LEAK_FAIL: github_token /);

    // Control: AHOO_SWARM_TEST_HOME=fakeHome (denied by hooks in agent runs) DOES allow tests to inject allowlist
    const rTestHome = runScan(wHome, { home: fakeHome });
    assert.equal(rTestHome.status, 0, rTestHome.stderr);
    assert.match(rTestHome.stderr, /NOTE: allowlisted/);
  });

  test("R8-10 (Wave 2 R3: R3-F-02 shallow boundary, FRESH-F-06 detector spellings, FRESH-F-07 placeholder boundary)", () => {
    const ghTok = ["gh", "p_", "X9w8E7r6T5y4U3i2O1p0A9s8D7f6G5h4J3k2"].join("");
    const aws40 = ["wJalrXUtnFEMI/", "K7MDENG/bPxRfiCY", "9zQ8mN7pK3"].join("");
    const pw = ["K9mQ", "7xP2vL8n"].join("");

    // R3-F-02: GIT_SHALLOW_FILE in env is ignored AND a $GITDIR/shallow boundary inside the scanned range fails closed
    {
      const wShallow = makeRepo("shallow-boundary");
      writeAndCommit(wShallow, { "side.txt": `TOKEN=${ghTok}\n` }, "secret commit");
      writeAndCommit(wShallow, { "side.txt": "clean\n" }, "cleanup commit");
      const headSha = git(wShallow, ["rev-parse", "HEAD"]);
      const shallowTmp = path.join(TMP, "r3-f02-shallow.txt");
      fs.writeFileSync(shallowTmp, `${headSha}\n`);
      // Env GIT_SHALLOW_FILE must be unset by leak-scan.sh so the secret in HEAD~1 is still found
      const rEnv = runScan(wShallow, { extraEnv: { GIT_SHALLOW_FILE: shallowTmp } });
      assert.equal(rEnv.status, 1, "GIT_SHALLOW_FILE must not hide parent secret");
      assert.match(rEnv.stderr, /LEAK_FAIL: github_token /);

      // Actual $GITDIR/shallow inside scanned range fails closed with shallow_history_boundary
      const gitDir = git(wShallow, ["rev-parse", "--absolute-git-dir"]);
      fs.writeFileSync(path.join(gitDir, "shallow"), `${headSha}\n`);
      const rBound = runScan(wShallow);
      assert.equal(rBound.status, 1, "shallow boundary inside scanned range must fail closed");
      assert.match(rBound.stderr, /LEAK_FAIL: shallow_history_boundary/);
    }

    // FRESH-F-06: url_credentials driver suffixes + mssql/sqlserver AND aws_secret_key variants
    {
      const wDet = makeRepo("fresh-f06-detectors");
      writeAndCommit(wDet, {
        "db.py": [
          `DSN1 = "post${"gresql"}+asyncpg://app:${pw}@db.corp.net/x"`,
          `DSN2 = "my${"sql"}+pymysql://app:${pw}@db.corp.net/x"`,
          `DSN3 = "ms${"sql"}://sa:${pw}@db.corp.net/x"`,
          `DSN4 = "sql${"server"}://sa:${pw}@db.corp.net/x"`,
          `DSN5 = "post${"gresql"}+psycopg-binary://app:${pw}@db.corp.net/x"`,
          `JSON = {"Secret${"AccessKey"}": "${aws40}"}`,
          `YAML = "aws-secret-${"access-key"}: ${aws40}"`,
          `PY1 = "secret_${"key"} = '${aws40}'"`,
          `PY2 = "aws_secret_${"access_key"}: str = '${aws40}'"`,
          "",
        ].join("\n"),
      });
      const r = runScan(wDet);
      assert.equal(r.status, 1, "FRESH-F-06 spellings must be detected");
      const lines = r.stderr.split("\n").filter((l) => l.startsWith("LEAK_FAIL:"));
      const urlHits = lines.filter((l) => l.includes("url_credentials"));
      const awsHits = lines.filter((l) => l.includes("aws_secret_key"));
      assert.equal(urlHits.length, 5, `expected 5 url_credentials hits, got:\n${r.stderr}`);
      assert.equal(awsHits.length, 4, `expected 4 aws_secret_key hits, got:\n${r.stderr}`);
    }

    // FRESH-F-07: embedded substring placeholder word (mytest_...) must NOT suppress a real secret
    {
      const wPh = makeRepo("fresh-f07-placeholder");
      const embedded = ["my", "test_", "hK8TqZ2vLm9w"].join("");
      writeAndCommit(wPh, {
        "dsn.txt": `URL=https` + `://u:${embedded}@h.corp.net/db\n`,
      });
      const r = runScan(wPh);
      assert.equal(r.status, 1, "FRESH-F-07: mytest_... must NOT be treated as a placeholder");
      assert.match(r.stderr, /LEAK_FAIL: url_credentials /);
    }
  });
});

describe("the files that leak-scan.sh and ship.sh cannot do without (A4)", () => {
  /** A copy of the scripts of pr-delivery without `missing`. What only it holds must not be found elsewhere either. */
  function scriptsWithout(...missing) {
    const scripts = path.join(TMP, `delivery-${++repoSeq}`);
    fs.cpSync(DELIVERY, scripts, { recursive: true });
    for (const name of missing) fs.rmSync(path.join(scripts, name));
    return scripts;
  }

  /** One call of a copied script in a repository, with the environment of runScan(). */
  function runCopy(script, args, work, extraEnv = {}) {
    const home = makeHome("copy", { denylist: "# empty\n" });
    const env = { ...process.env, GIT_CONFIG_GLOBAL: "/dev/null", HOME: home, AHOO_SWARM_TEST_HOME: home, ...extraEnv };
    return spawnSync(script, args, { cwd: work, env, encoding: "utf8" });
  }

  test("leak-scan.sh lets nothing through without leak-scan.py or env-hardening.sh", () => {
    const work = makeRepo("missing-parts");
    writeAndCommit(work, { "ok.txt": "hello world\n" });
    const whole = runCopy(path.join(scriptsWithout(), "leak-scan.sh"), ["main"], work);
    assert.deepEqual([whole.status, whole.stdout], [0, "LEAK_SCAN_OK\n"], whole.stderr);

    for (const name of ["leak-scan.py", "env-hardening.sh"]) {
      const scripts = scriptsWithout(name);
      const refused = () => {
        const r = runCopy(path.join(scripts, "leak-scan.sh"), ["main"], work);
        assert.deepEqual([r.status, r.stdout], [1, ""], `${name}: ${r.stderr}`);
        assert.equal(r.stderr, `LEAK_FAIL: ${name} not found: ${fs.realpathSync(scripts)}/${name}\n`);
      };
      refused();
      fs.mkdirSync(path.join(scripts, name)); // nor does a directory of that name do
      refused();
    }
  });

  test("leak-scan.sh fails when leak-scan.py ends with any error", () => {
    const work = makeRepo("broken-detectors");
    writeAndCommit(work, { "ok.txt": "hello world\n" });
    const scripts = scriptsWithout();
    for (const text of ["raise SystemExit(3)\n", "this is no Python\n"]) {
      fs.writeFileSync(path.join(scripts, "leak-scan.py"), text);
      const r = runCopy(path.join(scripts, "leak-scan.sh"), ["main"], work);
      assert.deepEqual([r.status, r.stdout], [1, ""], text);
    }
  });

  test("leak-scan.sh lets nothing through when leak-scan.py exits 0 without its completion marker, or the other way round", () => {
    const work = makeRepo("cut-detectors");
    writeAndCommit(work, { "ok.txt": "hello world\n" });
    const whole = fs.readFileSync(path.join(DELIVERY, "leak-scan.py"), "utf8");
    const call = whole.indexOf("\ntry:\n    status = main()");
    const marker = whole.lastIndexOf("\nif status == 0:\n");
    assert.ok(call > 0 && marker > call, "leak-scan.py ends with the call of main() and then the marker");
    const scripts = scriptsWithout();
    for (const [what, text] of [
      ["0 bytes", ""],
      ["cut before main() is called", whole.slice(0, call + 1)],
      ["cut before the marker", whole.slice(0, marker + 1)],
      ["another marker", 'print("LEAK_SCAN_PY_OK, nearly")\n'],
      ["the marker, but an error", 'print("LEAK_SCAN_PY_OK")\nraise SystemExit(3)\n'],
      ["the marker, but the exit code of a finding", 'print("LEAK_SCAN_PY_OK")\nraise SystemExit(1)\n'],
      ["an error that is no finding", "raise SystemExit(2)\n"],
    ]) {
      fs.writeFileSync(path.join(scripts, "leak-scan.py"), text);
      const r = runCopy(path.join(scripts, "leak-scan.sh"), ["main"], work);
      assert.deepEqual([r.status, r.stdout], [1, ""], `${what}: ${r.stderr}`);
      assert.equal(r.stderr, "LEAK_FAIL: leak-scan.py did not complete cleanly\n", what);
    }
  });

  test("F2: a finding is all that leak-scan.sh reports, and not that the scanner is broken", () => {
    const work = makeRepo("one-finding");
    writeAndCommit(work, { "store.jks": "x\n" });
    const found = runScan(work);
    assert.deepEqual([found.status, found.stdout], [1, ""], found.stderr);
    assert.match(found.stderr, /^LEAK_FAIL: sensitive_filename [0-9a-f]{7} store\.jks:0 value=\S+ fingerprint=[0-9a-f]{16}\n$/);
    assert.doesNotMatch(found.stderr, /did not complete cleanly/);

    // The same goes for what leak-scan.py cannot use, once it has said so itself.
    const clean = makeRepo("no-finding");
    writeAndCommit(clean, { "ok.txt": "hello world\n" });
    const invalid = runScan(clean, { home: makeHome("invalid-regex", { denylist: "(\n" }) });
    assert.deepEqual([invalid.status, invalid.stdout], [1, ""], invalid.stderr);
    assert.match(invalid.stderr, /^LEAK_FAIL: invalid regex in private-denylist entry #1$/m);
    assert.doesNotMatch(invalid.stderr, /did not complete cleanly/);
  });

  test("leak-scan.sh, ship-gate.sh and ship.sh stop when env-hardening.sh did not run to its end, whatever the caller says", () => {
    const work = makeRepo("cut-hardening");
    writeAndCommit(work, { "ok.txt": "hello world\n" });
    const whole = fs.readFileSync(path.join(DELIVERY, "env-hardening.sh"), "utf8");
    assert.match(whole, /\nAHOO_SWARM_ENV_HARDENED=1\n$/);
    const scripts = scriptsWithout();
    const hardening = path.join(scripts, "env-hardening.sh");
    for (const text of ["", whole.slice(0, whole.lastIndexOf("AHOO_SWARM_ENV_HARDENED=1"))]) {
      fs.writeFileSync(hardening, text);
      for (const [name, args, label] of [["leak-scan.sh", ["main"], "LEAK_FAIL"], ["ship-gate.sh", [], "REJECT"], ["ship.sh", [], "ERROR"]]) {
        for (const extraEnv of [{}, { AHOO_SWARM_ENV_HARDENED: "1" }]) {
          const r = runCopy(path.join(scripts, name), args, work, extraEnv);
          assert.deepEqual([r.status, r.stdout], [1, ""], `${name}, ${text.length} bytes: ${r.stderr}`);
          assert.equal(r.stderr, `${label}: env-hardening.sh did not complete: ${fs.realpathSync(hardening)}\n`);
        }
      }
    }
  });

  test("ship.sh stops without env-hardening.sh, before it looks at the call", () => {
    const work = makeRepo("missing-hardening");
    const usage = runCopy(path.join(scriptsWithout(), "ship.sh"), [], work);
    assert.equal(usage.status, 64, usage.stderr);
    const scripts = scriptsWithout("env-hardening.sh");
    const r = runCopy(path.join(scripts, "ship.sh"), [], work);
    assert.deepEqual([r.status, r.stdout], [1, ""], r.stderr);
    assert.equal(r.stderr, `ERROR: env-hardening.sh not found: ${fs.realpathSync(scripts)}/env-hardening.sh\n`);
  });

  test("the scripts are executable, and leave no bytecode", () => {
    for (const name of ["leak-scan.sh", "ship-gate.sh", "ship.sh", "env-hardening.sh"]) {
      const file = path.join(DELIVERY, name);
      assert.notEqual(fs.statSync(file).mode & 0o111, 0, name);
      assert.match(fs.readFileSync(file, "utf8"), /^#!\/usr\/bin\/env bash\n/, name);
    }
    const work = makeRepo("no-bytecode");
    writeAndCommit(work, { "ok.txt": "hello world\n" });
    assert.equal(runScan(work).status, 0);
    assert.deepEqual(fs.readdirSync(DELIVERY, { recursive: true }).filter((name) => /__pycache__|\.pyc$/.test(name)), []);
  });
});
