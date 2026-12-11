import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

// Killing the Docker client does not necessarily stop its container. Read
// only the client-created ID in the private scratch directory, never /input.
export function stopLeanContainer(temp: string) {
  const cid = path.join(temp, "container.id");
  if (!fs.existsSync(cid)) return;
  const id = fs.readFileSync(cid, "utf8").trim();
  if (/^[0-9a-f]{64}$/.test(id))
    spawnSync("docker", ["rm", "-f", id], { stdio: "ignore", timeout: 5000 });
}

export function stopLeanWorkers(tmp: string) {
  if (!fs.existsSync(tmp)) return;
  for (const entry of fs.readdirSync(tmp, { withFileTypes: true }))
    if (entry.isDirectory() && entry.name.startsWith("lean-sandbox-"))
      stopLeanContainer(path.join(tmp, entry.name));
}

// Stage a source snapshot. Never expose the checkout, its Git metadata, or the
// developer's mount points to Lake. A loose theorem needs only its own file.
function stage(input: string, root: string, file: string, packageMode: boolean) {
  if (!fs.lstatSync(file).isFile()) throw new Error("Expected a regular Lean source file.");
  if (!packageMode) {
    fs.copyFileSync(file, path.join(input, path.basename(file)));
    fs.chmodSync(path.join(input, path.basename(file)), 0o644);
    return;
  }
  const visit = (from: string, into: string) => {
    for (const entry of fs.readdirSync(from, { withFileTypes: true })) {
      if (entry.name.startsWith(".") || entry.name === "node_modules") continue;
      const src = path.join(from, entry.name);
      const dest = path.join(into, entry.name);
      if (entry.isDirectory()) {
        if (src === path.dirname(input)) continue;
        fs.mkdirSync(dest);
        fs.chmodSync(dest, 0o755);
        visit(src, dest);
        if (!fs.readdirSync(dest).length) fs.rmdirSync(dest);
      } else if (entry.isFile() && (entry.name.endsWith(".lean") ||
          ["lean-toolchain", "lakefile.toml", "lake-manifest.json"].includes(entry.name))) {
        fs.copyFileSync(src, dest);
        fs.chmodSync(dest, 0o644);
      }
    }
  };
  visit(root, input);
}

export function sandboxCommand(root: string, file: string, packageMode: boolean, theorems: readonly string[]) {
  const image = process.env.STATECHART_LEAN_IMAGE;
  if (!image || !/^[a-zA-Z0-9][a-zA-Z0-9._/:@-]*$/.test(image))
    throw new Error("Live Lean checks require STATECHART_LEAN_IMAGE with local Node, Lean and Lake. No host fallback.");
  const temp = fs.mkdtempSync(path.join(os.tmpdir(), "lean-sandbox-"));
  const input = path.join(temp, "input");
  const cleanup = () => fs.rmSync(temp, { recursive: true, force: true });
  try {
    fs.mkdirSync(input);
    fs.chmodSync(input, 0o755);
    stage(input, root, file, packageMode);
    const relative = path.relative(root, file).split(path.sep).join("/");
    if (!fs.existsSync(path.join(input, relative))) throw new Error("Lean source outside staged files.");
    const runner = import.meta.dirname;
    if (input.includes(",") || runner.includes(",")) throw new Error("Unsupported mount path containing a comma.");
    const args = [
      "run", "--rm", "--init", "--cidfile", path.join(temp, "container.id"),
      "--pull=never", "--network=none", "--read-only",
      "--cap-drop=ALL", "--security-opt=no-new-privileges", "--user=65534:65534",
      "--pids-limit=256", "--memory=4g", "--cpus=2",
      "--tmpfs", "/tmp:rw,nosuid,nodev,size=1g,mode=1777",
      "--mount", `type=bind,src=${input},dst=/input,readonly`,
      "--mount", `type=bind,src=${runner},dst=/runner,readonly`,
      "--workdir=/tmp", "--entrypoint=/usr/bin/env", image,
      "-i", "HOME=/tmp", "PATH=/opt/lean/bin:/usr/local/bin:/usr/bin:/bin",
      "timeout", "300", "node", "/runner/container.ts", relative, ...theorems,
    ];
    return { args, cleanup, temp };
  } catch (error) {
    cleanup();
    throw error;
  }
}
