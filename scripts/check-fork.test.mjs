import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { cpSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { checkFork, readPin, REQUIRED, scanDenylist, validateLinks, validateManifests, validateRequired, validateSkills } from "./check-fork.mjs";

const root = path.resolve(import.meta.dirname, "..");
const cli = path.join(root, "scripts/check-fork.mjs");

function copyRepo(t) {
  const dir = mkdtempSync(path.join(os.tmpdir(), "pstack-fork-guard-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  cpSync(root, dir, { recursive: true, filter: (source) => ![".git", "node_modules"].includes(path.basename(source)) });
  return dir;
}

function edit(dir, rel, change) {
  const file = path.join(dir, rel);
  const before = readFileSync(file, "utf8");
  const after = change(before);
  assert.notEqual(after, before, `planting into ${rel} changed nothing`);
  writeFileSync(file, after);
}

test("Given the maintained tree, When the fork guards run, Then they report nothing", () => {
  assert.deepEqual(checkFork(root), []);
});

test("Given upstream wording for each Cursor-only primitive, When it lands in a shipped playbook, Then its rule names the line", (t) => {
  const dir = copyRepo(t);
  const rel = "skills/poteto-mode/playbooks/shipping.md";
  const planted = [
    ["cursor-model-sheet", "Use the `interrogate reviewers` line in pstack-models.mdc."],
    ["fixed-loop", "Re-arm the audit with `/loop 1h`."],
    ["control-drivers", "Drive the UI through control-ui."],
    ["cursor-cloud-agents", "Hand each unit to a Cursor cloud agent."],
    ["cursor-paths", "Resolve poteto-mode from ~/.cursor/plugins/."],
    ["cursor-transcripts", "Read the workspace's agent-transcripts directory."],
    ["cursor-task-tool", "Spawn it with subagent_type: generalPurpose."],
    ["cursor-task-tool", "Pass readonly: false to the writer."],
    ["model-invocation", "Set disable-model-invocation on the skill."],
    ["effort-model-slug", "Default to claude-opus-5-5-xhigh for the judge."],
    ["effort-model-slug", "Run the panel on grok-4.7-xhigh-fast."],
    ["cursor-ui", "Render the chart with /visualize."],
  ];
  let first;
  edit(dir, rel, (text) => {
    const base = text.endsWith("\n") ? text : `${text}\n`;
    first = base.split("\n").length;
    return `${base}${planted.map(([, line]) => line).join("\n")}\n`;
  });

  const problems = scanDenylist(dir);

  for (const [index, [rule]] of planted.entries()) {
    const prefix = `${rel}:${first + index}: ${rule}: `;
    assert.ok(problems.some((problem) => problem.startsWith(prefix)), `missing ${prefix}\n${problems.join("\n")}`);
  }
  assert.ok(problems.every((problem) => problem.startsWith(`${rel}:`)), problems.join("\n"));
});

test("Given an adapter that lists forbidden fields, When its sentence moves into a skill, Then only the skill copy fails", (t) => {
  const dir = copyRepo(t);
  const sentence = readFileSync(path.join(dir, "references/codex-runtime.md"), "utf8")
    .split("\n").find((line) => line.includes("cloud_base_branch"));
  assert.ok(sentence);
  edit(dir, "skills/tdd/SKILL.md", (text) => `${text}\n${sentence}\n`);

  const problems = scanDenylist(dir);

  assert.ok(problems.length > 0);
  assert.ok(problems.every((problem) => problem.startsWith("skills/tdd/SKILL.md:")), problems.join("\n"));
  assert.ok(problems.some((problem) => problem.includes(": cursor-task-tool: ")));
  assert.ok(problems.some((problem) => problem.includes(": cursor-cloud-agents: ")));
});

test("Given an allowed file no longer names its pattern, When scanned, Then the stale allowance is reported", (t) => {
  const dir = copyRepo(t);
  edit(dir, "references/runtime.md", (text) => text.replace("`deslop`, `control-ui`, and `control-cli` dependencies are", "`deslop` dependency is"));

  assert.deepEqual(scanDenylist(dir), [
    "references/runtime.md: control-drivers: allowed here but no longer matches; remove it from the allow list",
  ]);
});

test("Given skills that drift from the fork's contract, When validated, Then each drift is reported", (t) => {
  const dir = copyRepo(t);
  edit(dir, "skills/poteto-mode/SKILL.md", (text) => text.replace("name: poteto-mode", "name: Poteto Mode"));
  edit(dir, "skills/sharpen/SKILL.md", (text) => text.replace(/^description: .*$/m, 'description: ""'));
  edit(dir, "skills/ketchup/SKILL.md", (text) => text.split("\n").filter((line) => !line.includes("references/runtime.md")).join("\n"));
  edit(dir, "skills/tdd/SKILL.md", (text) => text.replace("# ", "Read [the shared runtime contract](../../references/runtime.md) before this workflow.\n\n# "));
  rmSync(path.join(dir, "skills/teach"), { recursive: true });
  edit(dir, "agents/comment-sicko.md", (text) => text.replace("name: comment-sicko", "name: Comment Sicko"));
  mkdirSync(path.join(dir, "skills/new-upstream-skill/references"), { recursive: true });
  writeFileSync(path.join(dir, "skills/new-upstream-skill/references/notes.md"), "Notes.\n");

  assert.deepEqual(validateSkills(dir), [
    "skills/ketchup/SKILL.md: no link to the shared runtime contract references/runtime.md",
    "skills/new-upstream-skill/SKILL.md: missing",
    'skills/poteto-mode/SKILL.md:1: frontmatter name "Poteto Mode" must be "poteto-mode"',
    "skills/sharpen/SKILL.md:1: frontmatter description is missing or empty",
    "skills/tdd/SKILL.md: links the shared runtime contract, but STANDALONE in scripts/check-fork.mjs lists it; remove one",
    "scripts/check-fork.mjs: STANDALONE lists teach, which is not a skill",
    'agents/comment-sicko.md:1: frontmatter name "Comment Sicko" must be "comment-sicko"',
  ]);
});

test("Given upstream-era Codex metadata that hides a skill, When it lands in a skill, Then model-invocation names it", (t) => {
  const dir = copyRepo(t);
  mkdirSync(path.join(dir, "skills/swarm/agents"));
  writeFileSync(path.join(dir, "skills/swarm/agents/openai.yaml"), "policy:\n  allow_implicit_invocation: false\n");
  rmSync(path.join(dir, "skills/poteto-help/agents/openai.yaml"));

  assert.deepEqual(scanDenylist(dir), [
    'skills/swarm/agents/openai.yaml:2: model-invocation: "allow_implicit_invocation: false"; skills stay model-invocable on Claude Code and Codex; poteto-help is the one recorded exception',
    "skills/poteto-help/agents/openai.yaml: model-invocation: allowed here but no longer matches; remove it from the allow list",
  ]);
});

test("Given broken local links outside code, When validated, Then missing and escaping targets are reported", (t) => {
  const dir = copyRepo(t);
  const rel = "skills/how/SKILL.md";
  let first;
  edit(dir, rel, (text) => {
    const base = text.endsWith("\n") ? text : `${text}\n`;
    first = base.split("\n").length;
    return `${base}${[
      "See [the guide](../../docs/guide/99-missing.md).",
      "See [outside](../../../outside.md).",
      "See [the parent](../../..).",
      "```md",
      "[example](does-not-exist.md)",
      "```",
      "Literal `[example](does-not-exist.md)` stays code. [Web](https://example.com) and [anchor](#how) are not files.",
      "See [the contract](../../references/runtime.md#authorization-and-execution).",
    ].join("\n")}\n`;
  });

  assert.deepEqual(validateLinks(dir), [
    `${rel}:${first}: link ../../docs/guide/99-missing.md: missing`,
    `${rel}:${first + 1}: link ../../../outside.md: escapes the repository`,
    `${rel}:${first + 2}: link ../../..: escapes the repository`,
  ]);
});

// A fixture with the heading shapes GitHub slugs differently from a plain ASCII rule.
const ANCHOR_FIXTURE = [
  "# Anchors",
  "## Repeat",
  "## Repeat",
  "## Repeat",
  "## What's new? (v2.0) & more",
  "## The `--once` flag and `snake_case`",
  "## 验证与交付 2",
  "## Closing hashes ##",
  "## See [the guide](ci.md) and ![logo](../assets/logo.png)",
  "## _Under_ **bold** and snake_case_name",
  "### 100% <kbd>Ctrl</kbd>",
  "```md",
  "## Only in a fence",
  "```",
  "",
].join("\n");

test("Given links whose heading anchor does not exist, When validated, Then each names the file, line, link and missing anchor", (t) => {
  const dir = copyRepo(t);
  const rel = "skills/how/SKILL.md";
  let first;
  edit(dir, rel, (text) => {
    const base = text.endsWith("\n") ? text : `${text}\n`;
    first = base.split("\n").length + 3;
    return `${base}${[
      "```md",
      "[a fence before the links shifts offsets, not lines](gone.md#nope)",
      "```",
      "See [the guide](../../ADAPTATION.md#verificaton).",
      "See [it](../../ADAPTATION.md#verification) and [the contract](../../references/runtime.md#Authorization-and-execution).",
      "See [here](#no-such-heading).",
      "[ref]: ../../ADAPTATION.md#gone",
    ].join("\n")}\n`;
  });

  assert.deepEqual(validateLinks(dir), [
    `${rel}:${first}: link ../../ADAPTATION.md#verificaton: no heading #verificaton in ADAPTATION.md`,
    `${rel}:${first + 1}: link ../../references/runtime.md#Authorization-and-execution: no heading #Authorization-and-execution in references/runtime.md`,
    `${rel}:${first + 2}: link #no-such-heading: no heading #no-such-heading in ${rel}`,
    `${rel}:${first + 3}: link ../../ADAPTATION.md#gone: no heading #gone in ADAPTATION.md`,
  ]);
});

test("Given links to GitHub's heading ids, When validated, Then repeats, punctuation, code, CJK and encoded fragments pass", (t) => {
  const dir = copyRepo(t);
  writeFileSync(path.join(dir, "docs/anchors.md"), ANCHOR_FIXTURE);
  const ids = [
    "anchors",
    "repeat", "repeat-1", "repeat-2",
    "whats-new-v20--more",
    "the---once-flag-and-snake_case",
    "验证与交付-2",
    "%E9%AA%8C%E8%AF%81%E4%B8%8E%E4%BA%A4%E4%BB%98-2",
    "closing-hashes",
    "see-the-guide-and-logo",
    "under-bold-and-snake_case_name",
    "100-ctrl",
  ];
  writeFileSync(path.join(dir, "docs/links.md"), `${ids.map((id) => `[x](./anchors.md#${id})`).join("\n")}\n[same](#links-heading)\n\n# Links heading\n`);

  assert.deepEqual(validateLinks(dir), []);
});

test("Given anchors GitHub does not generate, When linked, Then they are reported", (t) => {
  const dir = copyRepo(t);
  writeFileSync(path.join(dir, "docs/anchors.md"), ANCHOR_FIXTURE);
  const ids = ["repeat-3", "only-in-a-fence", "whats-new-v2.0-more", "the---once-flag-and-snakecase", "%E0%A4%A"];
  writeFileSync(path.join(dir, "docs/links.md"), `${ids.map((id) => `[x](./anchors.md#${id})`).join("\n")}\n`);

  assert.deepEqual(validateLinks(dir), [
    "docs/links.md:1: link ./anchors.md#repeat-3: no heading #repeat-3 in docs/anchors.md",
    "docs/links.md:2: link ./anchors.md#only-in-a-fence: no heading #only-in-a-fence in docs/anchors.md",
    "docs/links.md:3: link ./anchors.md#whats-new-v2.0-more: no heading #whats-new-v2.0-more in docs/anchors.md",
    "docs/links.md:4: link ./anchors.md#the---once-flag-and-snakecase: no heading #the---once-flag-and-snakecase in docs/anchors.md",
    "docs/links.md:5: link ./anchors.md#%E0%A4%A: invalid URI encoding",
  ]);
});

test("Given fragments in code, on URLs, on non-Markdown files or on directories, When validated, Then none is checked", (t) => {
  const dir = copyRepo(t);
  writeFileSync(path.join(dir, "docs/links.md"), [
    "# Links",
    "```md",
    "[in a fence](../ADAPTATION.md#nope)",
    "```",
    "Literal `[in a span](../ADAPTATION.md#nope)` stays code.",
    "[Web](https://example.com/page#nope) and [empty](#) and [file only](../ADAPTATION.md).",
    "[Source line](../bin/xagent#L10) and [directory](./guide/#nope).",
    "",
  ].join("\n"));

  assert.deepEqual(validateLinks(dir), []);
});

test("Given fragments with a stray percent or after a query, When validated, Then only a Markdown target's fragment is decoded and checked", (t) => {
  const dir = copyRepo(t);
  writeFileSync(path.join(dir, "docs/links.md"), [
    "[asset](../assets/logo.png#rate%) and [directory](./guide/#%).",
    "[source line](./ci.md?plain=1#L2) and [with a query](./ci.md?plain=1#nope).",
    "[bad encoding](./ci.md#%E0%A4%A) and [asset](../assets/logo.png#%E0%A4%A).",
    "",
  ].join("\n"));

  assert.deepEqual(validateLinks(dir), ["docs/links.md:3: link ./ci.md#%E0%A4%A: invalid URI encoding"]);
});

// The guard does not emulate how GitHub renders HTML comments, entities or backslash escapes.
// A file with `<!--` anywhere, or a heading with an entity or backslash, has its anchors skipped
// and listed, and link paths are checked as before.
function checkLinks(dir) {
  const skipped = new Map();
  return { problems: validateLinks(dir, skipped), skipped: Object.fromEntries(skipped) };
}

test("Given a comment that hides a heading's start, When anchors are linked, Then the file is skipped instead of guessed", (t) => {
  const dir = copyRepo(t);
  writeFileSync(path.join(dir, "docs/that.md"), "<!-- note --># Setup\n# Setup\n");
  writeFileSync(path.join(dir, "docs/links.md"), "[a](./that.md#setup-1) [b](./that.md#setup) [c](./that.md#nope)\n");

  assert.deepEqual(checkLinks(dir), { problems: [], skipped: { "docs/that.md": "HTML comment" } });
});

test("Given backticks on both sides of a comment edge, When validated, Then the path is checked as on main and the file is skipped", (t) => {
  const dir = copyRepo(t);
  // Main blanks the span from the backtick inside the comment to the one after it, so it sees no link.
  writeFileSync(path.join(dir, "docs/edge.md"), "Before <!-- note ` --> [visible](missing.md) ` end\n");

  assert.deepEqual(checkLinks(dir), { problems: [], skipped: { "docs/edge.md": "HTML comment" } });
});

test("Given even backslashes before a comment or an entity, When validated, Then paths are checked as on main and anchors are skipped", (t) => {
  const dir = copyRepo(t);
  writeFileSync(path.join(dir, "docs/slashes.md"), "\\\\<!-- [hidden](hidden.md) -->\n");
  writeFileSync(path.join(dir, "docs/tom.md"), "# Tom \\\\&amp; Jerry\n");
  writeFileSync(path.join(dir, "docs/links.md"), "[a](./tom.md#tom--jerry) [b](./tom.md#nope)\n");

  assert.deepEqual(checkLinks(dir), {
    problems: ["docs/slashes.md:1: link hidden.md: missing"],
    skipped: {
      "docs/slashes.md": "HTML comment",
      "docs/tom.md": "heading with an entity or backslash at line 1",
    },
  });
});

test("Given a heading with an entity next to a literal underscore, When anchors are linked, Then the file is skipped with the heading's line", (t) => {
  const dir = copyRepo(t);
  writeFileSync(path.join(dir, "docs/version.md"), "---\ntitle: x\n---\n# Intro\n# version_&#50;\n");
  writeFileSync(path.join(dir, "docs/links.md"), "[a](./version.md#version_2) [b](./version.md#version_) [c](./version.md#intro)\n");

  assert.deepEqual(checkLinks(dir), { problems: [], skipped: { "docs/version.md": "heading with an entity or backslash at line 5" } });
});

test("Given a `<!--` only inside a fenced block, When validated, Then the plain substring rule skips the file", (t) => {
  const dir = copyRepo(t);
  writeFileSync(path.join(dir, "docs/fenced.md"), "# Real\n```html\n<!-- example -->\n```\n");
  writeFileSync(path.join(dir, "docs/links.md"), "[a](./fenced.md#nope)\n");

  assert.deepEqual(checkLinks(dir), { problems: [], skipped: { "docs/fenced.md": "HTML comment" } });
});

test("Given a skipped file on either side of a link, When validated, Then anchors are not reported but missing paths still are", (t) => {
  const dir = copyRepo(t);
  writeFileSync(path.join(dir, "docs/clean.md"), "# Clean\n");
  writeFileSync(path.join(dir, "docs/noted.md"), "# Noted\n<!-- a comment -->\n[a](./clean.md#nope) [b](#nope) [c](./gone.md) [d](./clean.md#clean)\n");
  writeFileSync(path.join(dir, "docs/links.md"), "[a](./noted.md#nope) [b](./clean.md#nope)\n");

  assert.deepEqual(checkLinks(dir), {
    problems: [
      "docs/links.md:1: link ./clean.md#nope: no heading #nope in docs/clean.md",
      "docs/noted.md:3: link ./gone.md: missing",
    ],
    skipped: { "docs/noted.md": "HTML comment" },
  });
});

test("Given a source file whose own heading holds an entity, When it links a clean file's missing anchor, Then the anchor is still reported and the source is listed", (t) => {
  const dir = copyRepo(t);
  writeFileSync(path.join(dir, "docs/clean.md"), "# Clean\n");
  writeFileSync(path.join(dir, "docs/src.md"), "# A &amp; B\n[x](clean.md#absent) [y](clean.md#clean) [z](#a--b)\n");

  assert.deepEqual(checkLinks(dir), {
    problems: ["docs/src.md:2: link clean.md#absent: no heading #absent in docs/clean.md"],
    skipped: { "docs/src.md": "heading with an entity or backslash at line 1" },
  });
});

test("Given upstream's Agent Plugins root manifest, When the guards run, Then the manifest is rejected and the CLI fails", (t) => {
  const dir = copyRepo(t);
  edit(dir, "plugin.json", (text) => text.replace("{\n", '{\n  "$schema": "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json",\n'));
  edit(dir, ".codex-plugin/plugin.json", (text) => text.replace('"name": "pstack-codex"', '"name": "pstack"'));

  assert.deepEqual(validateManifests(dir, readPin(dir)), [
    "plugin.json: references agent-plugins.org; the root manifest stays the Antigravity manifest without the Agent Plugins $schema",
    '.codex-plugin/plugin.json: name "pstack" must be "pstack-codex"',
  ]);
  const failed = spawnSync(process.execPath, [cli, dir], { encoding: "utf8" });
  assert.equal(failed.status, 1, failed.stdout);
  assert.match(failed.stderr, /^plugin\.json: references agent-plugins\.org/m);
});

test("Given a sync that moves only UPSTREAM.json, When guarded, Then each copy still citing the old pin is reported", (t) => {
  const dir = copyRepo(t);
  const pin = JSON.parse(readFileSync(path.join(dir, "UPSTREAM.json"), "utf8"));
  const moved = { ...pin, version: "0.15.99", commit: "0123456789abcdef0123456789abcdef01234567" };
  writeFileSync(path.join(dir, "UPSTREAM.json"), `${JSON.stringify(moved, null, 2)}\n`);
  const stale = () => checkFork(dir).map((problem) => problem.split(":")[0]);
  const manifests = [".claude-plugin/plugin.json", ".codex-plugin/plugin.json"];
  assert.deepEqual(stale(), [...manifests, "ADAPTATION.md", "README.md", "README.zh-CN.md"]);
  const { version } = JSON.parse(readFileSync(path.join(dir, manifests[0]), "utf8"));
  assert.ok(checkFork(dir).includes(`${manifests[0]}: upstream-pin: version "${version}" must start with "0.15.99-shared.", after UPSTREAM.json`),
    checkFork(dir).join("\n"));
  for (const rel of manifests) edit(dir, rel, (text) => text.replace(`"version": "${pin.version}-shared.`, `"version": "${moved.version}-shared.`));
  // Moving one copy clears only that copy, and the README's short form must move with the full commit.
  edit(dir, "ADAPTATION.md", (text) => text.replace(`Upstream pstack ${pin.version} at \`${pin.commit}\``, `Upstream pstack ${moved.version} at \`${moved.commit}\``));
  edit(dir, "README.md", (text) => text.replace(`pstack ${pin.version} at`, `pstack ${moved.version} at`).replace(`/tree/${pin.commit}/`, `/tree/${moved.commit}/`));
  assert.deepEqual(stale(), ["README.md", "README.zh-CN.md"]);
  edit(dir, "README.md", (text) => text.replace(`[\`${pin.commit.slice(0, 8)}\`]`, `[\`${moved.commit.slice(0, 8)}\`]`));
  assert.deepEqual(stale(), ["README.zh-CN.md"]);
});

test("Given a malformed UPSTREAM.json, When guarded, Then the pin alone is reported", (t) => {
  const dir = copyRepo(t);
  const pin = JSON.parse(readFileSync(path.join(dir, "UPSTREAM.json"), "utf8"));
  for (const [field, value, want] of [
    ["version", "0.15", "x.y.z"],
    ["commit", pin.commit.slice(0, 8), "a full 40-character SHA"],
    ["repository", "https://example.com/cursor/plugins", "https://github.com/<owner>/<repo>"],
    ["path", "../pstack", "a path of word characters, / and -"],
    ["path", undefined, "a path of word characters, / and -"],
  ]) {
    writeFileSync(path.join(dir, "UPSTREAM.json"), JSON.stringify({ ...pin, [field]: value }));
    assert.deepEqual(checkFork(dir), [`UPSTREAM.json: upstream-pin: ${field} must be ${want}`], `${field}: ${value}`);
  }
  writeFileSync(path.join(dir, "UPSTREAM.json"), "null");
  assert.match(checkFork(dir).join("\n"), /^UPSTREAM\.json: upstream-pin: repository must be .+; version must be x\.y\.z$/);
});

test("Given a clean copy, When the CLI runs on it, Then it exits 0", (t) => {
  const dir = copyRepo(t);
  const passed = spawnSync(process.execPath, [cli, dir], { encoding: "utf8" });
  assert.equal(passed.status, 0, passed.stderr);
  assert.match(passed.stdout, /^Fork guards passed/);
  assert.equal(passed.stdout.trim().split("\n").length, 1, "a clean tree lists no skipped file");
});

test("Given a file whose anchors are skipped, When the CLI runs, Then it lists the file on stdout when passing and on stderr when failing", (t) => {
  const dir = copyRepo(t);
  writeFileSync(path.join(dir, "docs/noted.md"), "# Noted\n<!-- a comment -->\n");
  const line = "Heading anchors not checked: docs/noted.md (HTML comment)";

  const passed = spawnSync(process.execPath, [cli, dir], { encoding: "utf8" });
  assert.equal(passed.status, 0, passed.stderr);
  assert.match(passed.stdout, /^Fork guards passed.*\n/);
  assert.ok(passed.stdout.split("\n").includes(line), passed.stdout);

  writeFileSync(path.join(dir, "docs/broken.md"), "[gone](./gone.md)\n");
  const failed = spawnSync(process.execPath, [cli, dir], { encoding: "utf8" });
  assert.equal(failed.status, 1, failed.stdout);
  const lines = failed.stderr.trim().split("\n");
  assert.deepEqual(lines.slice(-2), ["docs/broken.md:1: link ./gone.md: missing", line]);
  assert.equal(failed.stdout, "");
});

test("Given a link into a dot directory the scan does not enter, When its target is skipped or clean, Then the CLI lists the skipped target and still checks the clean one", (t) => {
  const dir = copyRepo(t);
  mkdirSync(path.join(dir, ".github"), { recursive: true });
  const guide = path.join(dir, ".github/guide.md");
  const run = () => spawnSync(process.execPath, [cli, dir], { encoding: "utf8" });
  const listed = (result) => result.stdout.split("\n").filter((line) => line.startsWith("Heading anchors not checked"));
  writeFileSync(path.join(dir, "docs/links.md"), "[a](../.github/guide.md#nope)\n");

  // Built in code so that this file's own text stays free of the opener.
  writeFileSync(guide, `# Guide\n${["<", "!--"].join("")} note -->\n`);
  const comment = run();
  assert.equal(comment.status, 0, comment.stderr);
  assert.deepEqual(listed(comment), ["Heading anchors not checked: .github/guide.md (HTML comment)"]);

  writeFileSync(guide, "# Tom &amp; Jerry\n");
  const entity = run();
  assert.equal(entity.status, 0, entity.stderr);
  assert.deepEqual(listed(entity), ["Heading anchors not checked: .github/guide.md (heading with an entity or backslash at line 1)"]);

  writeFileSync(guide, "# Guide\n");
  const clean = run();
  assert.equal(clean.status, 1, clean.stdout);
  assert.match(clean.stderr, /docs\/links\.md:1: link \.\.\/\.github\/guide\.md#nope: no heading #nope in \.github\/guide\.md/);
  assert.deepEqual(listed(clean), []);
});

// What a sync loses for each required decision: [rule, file, local text, what replaces it].
// Replacements quote upstream's wording at the pin where upstream has its own; null text deletes the file.
const DROPPED = [
  ["no-prose-audit", "skills/no-prose/SKILL.md", "stop before making changes or launching experiments", "proceed with changes"],
  ["no-prose-boundaries", "skills/no-prose/SKILL.md", "and operational safeguards in every condition", "only in the baseline"],
  ["statechart-lean-sandbox", "skills/statechart/scripts/lean/sandbox.ts", '"--network=none", ', ""],
  ["statechart-no-lean-download", "skills/statechart/scripts/lean/run.ts", 'if (process.env.STATECHART_INSTALL !== "1")', "if (false)"],
  ["replay-after-pass", "skills/create-verification-skill/SKILL.md", "Write a replay only after a drive's end-state check passed", ""],
  ["replay-stale-line", "skills/create-verification-skill/SKILL.md", "`stale: <reason> at <step>`", "a failure"],
  ["replay-runs-first", "skills/maintain-verification-skill/SKILL.md", "Run a feature's replay first when it has one", ""],
  ["replay-stale-is-finding", "skills/maintain-verification-skill/SKILL.md", "Never let a passing drive quietly stand in for a stale replay", ""],
  ["verification-skill-personal", "skills/create-verification-skill/SKILL.md", "with its ignore rules in `info/exclude`, never `.gitignore`.", "with its ignore rules in `.gitignore`."],
  ["formal-verification-skill-personal", "skills/create-formal-verification-skill/SKILL.md", "lives outside the repository and is linked", "lives in `.agents/skills/` and is linked"],
  ["verification-skill-exclude", "references/project-skills.md", "`$(git rev-parse --git-common-dir)/info/exclude`", "`.gitignore`"],
  ["verification-link-helper", "references/link-into", "--git-common-dir)/info/exclude\"", "--show-toplevel)/.gitignore\""],
  ["statechart-no-tlc-download", "skills/statechart/scripts/run.ts", 'if (process.env.STATECHART_INSTALL !== "1")', "if (false)"],
  ["statechart-absolute-tools", "skills/statechart/scripts/run.ts", "{ jar: path.resolve(TLA2TOOLS)", "{ jar: TLA2TOOLS"],
  ["statechart-fork-test", "skills/statechart/scripts/test/fork.test.ts", null],
  ["statechart-ask-before-install", "skills/statechart/SKILL.md", "so ask the user before you set it.", "so set it."],
  ["statechart-ask-before-renderer", "skills/statechart/references/render.md", "Installing Pele downloads it, so ask the user first, then install", "Install"],
  ["interrogate-policy-panel", "skills/interrogate/SKILL.md", "Read the `interrogate reviewers` list from the effective policy from `node <plugin-root>/bin/config.mjs show --host <codex|claude|t3>` in place of `arena runners`", "Use the `interrogate reviewers` line in pstack-models.mdc"],
  ["interrogate-adversaries-rw", "skills/interrogate/SKILL.md", "an `xagent:<agent>` adversary runs `rw`", "an `xagent:<agent>` adversary runs `ro`"],
  ["interrogate-parent-rerun", "skills/interrogate/SKILL.md", "by rerunning its command yourself in that adversary's worktree.", "by rerunning its command."],
  ["xagent-skill", "skills/xagent/SKILL.md", null],
  ["xagent-allowlist", "bin/xagent-allowed-commands", null],
  ["runtime-remote-boundary", "references/runtime.md", "Never push the trunk directly. Merges, `--auto`,", "Merges,"],
  ["babysit-merge-authorization", "skills/poteto-mode/playbooks/babysit.md", "Babysitting never authorizes merging. ", ""],
  ["worker-merge-authorization", "skills/poteto-mode/worker.md", "Stop for anything the shared runtime contract's authorization list names, among them a merge, a deploy,", "Stop only for a deploy,"],
  ["pr-language", "skills/poteto-mode/playbooks/opening-a-pr.md", "each rule as far as it fits the text's language; the STE vocabulary rules, one word per action, keep articles, and a plain verb over `-ing` where one works, apply to English text only)", "and apply the STE vocabulary rules: one word per action, keep articles, a plain verb over `-ing` where one works)"],
  ["worker-pr-language", "skills/poteto-mode/worker.md", " In Simplified Chinese the headings are `背景`, `改动`, `范围`, `取舍`, `影响面`, `验证`.", ""],
  ["worker-edit-tool-limit", "skills/poteto-mode/worker.md", " If the named tools cannot make a change, leave it and report what blocked it.", ""],
  ["worker-edit-tool-report", "skills/poteto-mode/worker.md", "- Under such a limit, list each file you created, changed or deleted, with the tool or full command that changed it, at the end of your report and before any final status line your launcher requires.\n", ""],
  ["lead-edit-tool-check", "skills/poteto-mode/SKILL.md", " A changed file missing from the list, or one changed by a command other than a toolchain command the brief did not forbid, breaks the limit; review its diff line by line and say so in your reply.", ""],
  ["auto-merge-on-request", "skills/poteto-mode/playbooks/shipping.md", "only when the user asked for merge-when-ready, and only on a PR", "only on a PR"],
  ["autopilot-merge-authorization", "skills/poteto-mode/playbooks/autopilot-full.md", "Only the operator's explicit authorization to merge this queue, together with your clean verdict, permits the merge.", "Green CI alone never authorizes a merge."],
  ["fast-mode-on-request", "skills/poteto-mode/SKILL.md", "Fast mode and priority service tiers cost more, so use them only when the user asked.", "Use fast mode only when the job is urgent, meaning CI or trunk is red or a person is blocked on the result right now."],
  ["verification-workers-role", "skills/poteto-mode/SKILL.md", "Verification workers, including a swarm's verify lanes and the **show-me-your-work** handback review, read `verification workers`.", ""],
  ["swarm-verify-role", "skills/swarm/SKILL.md", "Workers that verify another agent's work, as in a swarm-verify, read `verification workers` instead.", ""],
  ["handback-review-role", "skills/show-me-your-work/SKILL.md", "on the `verification workers` role from the effective policy, on a different available model family", "on a different model family"],
  ["t3-no-service-tier", "references/t3-runtime.md", "The preview adds no speed or service-tier option; do not add one unless the user asked.", ""],
  ["t3-catalog-preview", "references/t3-runtime.md", "config.mjs resolve --host t3", "removed-by-sync"],
  ["t3-worktree-isolation", "references/t3-runtime.md", 'isolation: "worktree"', "removed-by-sync"],
  ["t3-completed-status", "references/t3-runtime.md", "status: completed", "removed-by-sync"],
  ["t3-result-available", "references/t3-runtime.md", "workState: result_available", "removed-by-sync"],
  ["t3-owned-child-task", "references/t3-runtime.md", "every pstack worker is an explicitly T3-owned child task", "every pstack worker goes through `delegate_task`"],
  ["t3-cross-family-verification", "bin/t3-targets.mjs", 'const CROSS_FAMILY_ROLE = "verification workers";', ""],
  ["watch-pr-once", "skills/poteto-mode/scripts/watch-pr/cli.ts", '"--once"', ""],
  ["watch-pr-once-test", "skills/poteto-mode/scripts/watch-pr/once.test.ts", null],
];

test("Given a sync that drops one recorded local decision, When guarded, Then only that decision's rule fails and cites the guide", (t) => {
  assert.deepEqual(DROPPED.map(([rule]) => rule).sort(), REQUIRED.map((rule) => rule.id).sort(), "each required rule needs one planted loss here");
  const dir = copyRepo(t);
  for (const [rule, rel, text, replacement] of DROPPED) {
    const file = path.join(dir, rel);
    const original = readFileSync(file, "utf8");
    if (text === null) rmSync(file);
    else edit(dir, rel, (body) => body.split(text).join(replacement));

    const problems = validateRequired(dir);

    assert.equal(problems.length, 1, `${rule}:\n${problems.join("\n")}`);
    assert.ok(problems[0].startsWith(`${rel}: ${rule}: ${text === null ? "missing" : "no match for "}`), problems[0]);
    assert.match(problems[0], /\(ADAPTATION\.md#[\w-]+\)$/);
    writeFileSync(file, original);
  }
});

test("Given the guide renames a section that rules cite, When guarded, Then each citing rule is reported", (t) => {
  const dir = copyRepo(t);
  edit(dir, "ADAPTATION.md", (text) => text.replace("## T3 Code overlay", "## T3 overlay"));

  assert.deepEqual(validateRequired(dir), [
    "t3-catalog-preview",
    "t3-worktree-isolation",
    "t3-completed-status",
    "t3-result-available",
    "t3-owned-child-task",
    "t3-cross-family-verification",
    "watch-pr-once",
    "watch-pr-once-test",
  ].map((rule) => `ADAPTATION.md: ${rule}: no section #t3-code-overlay records this decision`));
});

test("Given a guide whose anchors are skipped, When guarded, Then no section is judged but each rule's file and pattern still are", (t) => {
  const dir = copyRepo(t);
  edit(dir, "ADAPTATION.md", (text) => text.replace("## Maintained source", "## Ma&#105;ntained source"));
  const guideLine = "Heading anchors not checked: ADAPTATION.md (heading with an entity or backslash at line 7)";

  assert.deepEqual(validateRequired(dir), []);
  const passed = spawnSync(process.execPath, [cli, dir], { encoding: "utf8" });
  assert.equal(passed.status, 0, passed.stderr);
  assert.ok(passed.stdout.split("\n").includes(guideLine), passed.stdout);

  const [rule] = DROPPED.find(([, , text]) => text === null);
  const rel = DROPPED.find(([id]) => id === rule)[1];
  rmSync(path.join(dir, rel));
  assert.deepEqual(validateRequired(dir).map((problem) => problem.split(": ").slice(0, 2).join(": ")), [`${rel}: ${rule}`]);
  const failed = spawnSync(process.execPath, [cli, dir], { encoding: "utf8" });
  assert.equal(failed.status, 1, failed.stdout);
  assert.match(failed.stderr, new RegExp(`${rel.replaceAll(".", "\\.")}: ${rule}: missing`));
  assert.ok(failed.stderr.split("\n").includes(guideLine), failed.stderr);
});
