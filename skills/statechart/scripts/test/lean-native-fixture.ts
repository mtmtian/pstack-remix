// Exercise the inner resolver only against synthetic, test-owned toolchains.
import { extractNativeBatch } from "../lean/run.ts";

try {
  await extractNativeBatch({ file: process.argv[2], theorems: ["main"] });
} catch (error) {
  console.error(error instanceof Error ? error.message : "Resolver failed");
  process.exitCode = 2;
}
