#!/usr/bin/env node
import { readFileSync, realpathSync } from "node:fs";
import path from "node:path";
import readline from "node:readline";
import { pathToFileURL } from "node:url";

const cfgPath = process.argv[2];
if (!cfgPath) {
  console.error("Usage: host_ts.mjs <bindings-json-file>");
  process.exit(2);
}

function canonicalPath(p) {
  const abs = path.resolve(process.cwd(), p);
  try {
    return realpathSync(abs);
  } catch {
    return abs;
  }
}

function emit(obj) {
  let payload;
  try {
    payload = JSON.stringify(obj);
  } catch (err) {
    payload = JSON.stringify({
      id: obj && "id" in obj ? obj.id : null,
      ok: false,
      error: `Unserializable host result: ${err instanceof Error ? err.message : String(err)}`,
    });
  }
  process.stdout.write("\nLDD_JSON:" + payload + "\n");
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
  const sourcePaths = new Set([canonicalPath(absPath)]);
  if (binding.source) {
    sourcePaths.add(canonicalPath(binding.source));
  }
  bindingsMeta.push({ lean: binding.lean, sourcePaths, exportName });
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
        const origAbs = canonicalPath(req.origPath);
        const mutantAbs = path.resolve(process.cwd(), req.mutantPath);
        const mod = await import(`${pathToFileURL(mutantAbs).href}?t=${Date.now()}_${Math.random()}`);
        let rebound = 0;
        for (const meta of bindingsMeta) {
          if (meta.sourcePaths.has(origAbs)) {
            const fn = meta.exportName === "default" ? mod.default : mod[meta.exportName];
            if (typeof fn !== "function") {
              throw new Error(`Export '${meta.exportName}' in ${mutantAbs} is not a function.`);
            }
            dispatch.set(meta.lean, fn);
            rebound += 1;
          }
        }
        if (rebound === 0) {
          throw new Error(`load_mutant rebound 0 functions: no binding resolves to ${origAbs}`);
        }
        emit({ cmd: "load_mutant", ok: true, rebound });
      } catch (loadErr) {
        emit({
          cmd: "load_mutant",
          ok: false,
          error: loadErr instanceof Error ? loadErr.message : String(loadErr),
        });
      }
      continue;
    }

    reqId = req.id ?? null;
    const fn = dispatch.get(req.fn);
    if (!fn) {
      emit({ id: reqId, ok: false, error: `Unbound function: ${req.fn}` });
      continue;
    }
    const result = await fn(...(req.args || []));
    emit({ id: reqId, ok: true, result: result === undefined ? null : result });
  } catch (err) {
    emit({ id: reqId, ok: false, error: err instanceof Error ? err.message : String(err) });
  }
}
