#!/usr/bin/env node
import { readFileSync } from "node:fs";
import path from "node:path";
import readline from "node:readline";
import { pathToFileURL } from "node:url";

const cfgPath = process.argv[2];
if (!cfgPath) {
  console.error("Usage: host_ts.mjs <bindings-json-file>");
  process.exit(2);
}

const cfg = JSON.parse(readFileSync(cfgPath, "utf-8"));
const dispatch = new Map();
const bindingsMeta = [];

for (const binding of cfg.bindings || []) {
  const hostSpec = binding.host;
  const hashIdx = hostSpec.lastIndexOf("#");
  if (hashIdx === -1) {
    throw new Error(`Invalid TypeScript host binding '${hostSpec}'. Expected 'path/to/file.ts#exportName'.`);
  }
  const relPath = hostSpec.slice(0, hashIdx);
  const exportName = hostSpec.slice(hashIdx + 1);
  const absPath = path.resolve(process.cwd(), relPath);
  const mod = await import(pathToFileURL(absPath).href);
  const fn = exportName === "default" ? mod.default : mod[exportName];
  if (typeof fn !== "function") {
    throw new Error(`Export '${exportName}' in ${absPath} is not a function.`);
  }
  dispatch.set(binding.lean, fn);
  bindingsMeta.push({ lean: binding.lean, origAbsPath: absPath, exportName });
}

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
for await (const line of rl) {
  const trimmed = line.trim();
  if (!trimmed) continue;
  let reqId = null;
  try {
    const req = JSON.parse(trimmed);
    if (req.cmd === "load_mutant") {
      try {
        const origAbs = path.resolve(process.cwd(), req.origPath);
        const mutantAbs = path.resolve(process.cwd(), req.mutantPath);
        const mod = await import(`${pathToFileURL(mutantAbs).href}?t=${Date.now()}_${Math.random()}`);
        for (const meta of bindingsMeta) {
          if (meta.origAbsPath === origAbs) {
            const fn = meta.exportName === "default" ? mod.default : mod[meta.exportName];
            if (typeof fn !== "function") {
              throw new Error(`Export '${meta.exportName}' in ${mutantAbs} is not a function.`);
            }
            dispatch.set(meta.lean, fn);
          }
        }
        process.stdout.write("LDD_JSON:" + JSON.stringify({ cmd: "load_mutant", ok: true }) + "\n");
      } catch (loadErr) {
        process.stdout.write(
          "LDD_JSON:" +
            JSON.stringify({
              cmd: "load_mutant",
              ok: false,
              error: loadErr instanceof Error ? loadErr.message : String(loadErr),
            }) +
            "\n"
        );
      }
      continue;
    }

    reqId = req.id ?? null;
    const fn = dispatch.get(req.fn);
    if (!fn) {
      process.stdout.write("LDD_JSON:" + JSON.stringify({ id: reqId, ok: false, error: `Unbound function: ${req.fn}` }) + "\n");
      continue;
    }
    const result = await fn(...(req.args || []));
    process.stdout.write("LDD_JSON:" + JSON.stringify({ id: reqId, ok: true, result }) + "\n");
  } catch (err) {
    process.stdout.write(
      "LDD_JSON:" + JSON.stringify({ id: reqId, ok: false, error: err instanceof Error ? err.message : String(err) }) + "\n"
    );
  }
}
