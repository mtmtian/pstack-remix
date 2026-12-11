// Docker entrypoint. Only the private tmpfs is writable. Never run project
// tooling in the mounted source directory.
import fs from "node:fs";
import path from "node:path";
import { extractNativeBatch } from "./run.ts";

const [relative, ...theorems] = process.argv.slice(2);
const project = fs.mkdtempSync("/tmp/lean-project-");
fs.cpSync("/input", project, { recursive: true });
const file = path.resolve(project, relative);
if (!file.startsWith(project + "/")) throw new Error("Expected a staged source path.");
const lines = await extractNativeBatch({ file, theorems });
process.stdout.write(lines.join("\n") + "\n");
