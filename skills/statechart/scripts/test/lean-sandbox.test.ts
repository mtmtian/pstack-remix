import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { spawnSync } from "node:child_process";
import test from "node:test";

const scripts = path.resolve(import.meta.dirname, "..");
const sample = path.join(import.meta.dirname, "lean-corpus", "Clean");
const cli = path.join(scripts, "statechart.ts");
const check = (dir: string, enabled: boolean) => {
  const file = path.join(dir, "Clean.lean");
  fs.copyFileSync(path.join(sample, "Clean.lean"), file);
  fs.writeFileSync(path.join(dir, "lakefile.toml"), 'name = "Local"');
  fs.writeFileSync(path.join(dir, ".env"), "omitted");
  fs.symlinkSync(file, path.join(dir, "linked.lean"));
  const bin = path.join(dir, "bin");
  fs.mkdirSync(bin);
  for (const name of ["lean", "lake", "mise"])
    fs.writeFileSync(path.join(bin, name), "#!/bin/sh\ntouch " + JSON.stringify(path.join(dir, "called")) + "\nexit 3\n", {mode: 0o755});
  fs.writeFileSync(path.join(bin, "docker"), `#!/bin/sh
printf '%s\\n' "$@" > "${dir}/args"
for arg do
  case "$arg" in
    type=bind,src=*,dst=/input,readonly)
      input=\${arg#type=bind,src=}
      ls -1A "\${input%,dst=/input,readonly}" > "${dir}/files";;
  esac
done
cat "${path.join(sample, "facts.json")}" | tr -d '\\n'
`, { mode: 0o755 });
  const result = spawnSync(process.execPath, [cli, file, "main", "--out", path.join(dir, "chart")], {
    encoding: "utf8",
    cwd: dir,
    env: {
      PATH: bin + path.delimiter + process.env.PATH, HOME: dir, STATECHART_INSTALL: "1",
      STATECHART_LEAN_IMAGE: enabled ? "local-lean:4.34.1" : "",
      LEAN_SYSROOT: dir, STATECHART_LEAN_EXTRACT_CMD: file,
    },
  });
  assert.ok(!fs.existsSync(path.join(dir, "called")), "host toolchain started");
  return result;
};

test("no configured image fails closed even with host tools or an installer enabled", (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "lean-host-"));
  t.after(() => fs.rmSync(dir, {recursive: true, force: true}));
  const result = check(dir, false);
  assert.equal(result.status, 2);
  assert.match(result.stderr, /STATECHART_LEAN_IMAGE/);
  assert.ok(!fs.existsSync(path.join(dir, "chart")));
});

test("live checks use an offline disposable container and stage only regular Lean inputs", (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "lean-container-"));
  t.after(() => fs.rmSync(dir, {recursive: true, force: true}));
  const result = check(dir, true);
  assert.equal(result.status, 0, result.stderr);
  const args = fs.readFileSync(path.join(dir, "args"), "utf8").trim().split("\n");
  for (const arg of ["--network=none", "--pull=never", "--read-only", "--cap-drop=ALL",
    "--security-opt=no-new-privileges", "--user=65534:65534", "--rm", "local-lean:4.34.1", "-i"])
    assert.ok(args.includes(arg), arg);
  assert.equal(args.filter(a => a.startsWith("type=bind,") && a.endsWith(",readonly")).length, 2);
  assert.ok(!args.some(a => a.includes(dir)));
  assert.deepEqual(fs.readFileSync(path.join(dir, "files"), "utf8").trim().split("\n").sort(), ["Clean.lean", "lakefile.toml"]);
  assert.ok(fs.existsSync(path.join(dir, "chart", "proof.mmd")));
});
