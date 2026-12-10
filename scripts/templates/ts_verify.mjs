#!/usr/bin/env node
import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import { readFile, writeFile } from "node:fs/promises";
import path from "node:path";
import readline from "node:readline";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const ROOT_DIR = path.resolve(__dirname, "..");
const FORMAL_DIR = path.join(ROOT_DIR, "formal");
const VECTORS_PATH = path.join(FORMAL_DIR, "vectors.ndjson");
const ORACLE_BIN = path.join(FORMAL_DIR, ".lake", "build", "bin", "oracle");

// Replace this with an import from your pure TypeScript module, e.g.:
// import { evaluateDiscount } from "../src/discount_policy.ts";
function evaluateDiscount(input) {
  const clampPercent = (p) => (p < 0 ? 0 : p > 100 ? 100 : p);
  const safeSubtotal = input.subtotalCents < 0 ? 0 : Math.trunc(input.subtotalCents);
  const tierBonus = input.tier === "vip" ? 10 : 0;
  const rawPercent = clampPercent(Math.trunc(input.couponPercent)) + tierBonus;
  const safeCap = clampPercent(Math.trunc(input.hardCapPercent));
  const applied = rawPercent > safeCap ? safeCap : rawPercent;
  const discount = Math.trunc((safeSubtotal * applied) / 100);
  return {
    appliedPercent: applied,
    finalCents: safeSubtotal - discount,
    capped: rawPercent > safeCap,
  };
}

function evaluateHostOp(op, input) {
  switch (op) {
    case "evaluateDiscount":
      return evaluateDiscount(input);
    default:
      throw new Error(`Unknown host op: ${op}`);
  }
}

async function runVectorsCheck() {
  const raw = await readFile(VECTORS_PATH, "utf-8");
  const lines = raw.split(/\r?\n/).filter((l) => l.trim().length > 0);
  assert.ok(lines.length > 0, "formal/vectors.ndjson must contain at least one vector");
  for (let i = 0; i < lines.length; i++) {
    const vec = JSON.parse(lines[i]);
    const actual = evaluateHostOp(vec.op, vec.input);
    assert.deepEqual(
      actual,
      vec.expected,
      `Vector mismatch at line ${i + 1} (${vec.scenario || vec.op}): input=${JSON.stringify(vec.input)}`
    );
  }
  console.log(`✓ Vectors conformance passed (${lines.length} cases, no Lean required)`);
}

function createSeededRng(seed = 20261210) {
  let state = seed >>> 0;
  return () => {
    state = (Math.imul(1664525, state) + 1013904223) >>> 0;
    return state / 0x100000000;
  };
}

function pick(rng, arr) {
  return arr[Math.floor(rng() * arr.length)];
}

function generateFuzzCases(count = 1000, seed = 20261210) {
  const rng = createSeededRng(seed);
  const cases = [];
  for (let i = 0; i < count; i++) {
    cases.push({
      id: i + 1,
      op: "evaluateDiscount",
      input: {
        subtotalCents: pick(rng, [-100, 0, 1, 99, 100, 999, 10000, 250000]),
        tier: rng() < 0.5 ? "standard" : "vip",
        couponPercent: pick(rng, [-10, 0, 5, 25, 50, 95, 120]),
        hardCapPercent: pick(rng, [-5, 0, 10, 30, 50, 100, 120]),
      },
    });
  }
  return cases;
}

async function runLiveDifferential(seed = 20261210) {
  const liveVectorsRaw = execFileSync(ORACLE_BIN, ["--emit-vectors"], {
    cwd: FORMAL_DIR,
    encoding: "utf-8",
  }).trim();
  const checkedInRaw = (await readFile(VECTORS_PATH, "utf-8")).trim();
  assert.deepEqual(
    liveVectorsRaw.split(/\r?\n/).map((l) => JSON.parse(l)),
    checkedInRaw.split(/\r?\n/).map((l) => JSON.parse(l)),
    "formal/vectors.ndjson is out of date with the Lean oracle. Run `node formal/ts_verify.mjs --update-vectors`."
  );
  console.log("✓ Live Lean oracle vectors match checked-in formal/vectors.ndjson");

  const child = spawn(ORACLE_BIN, ["--eval"], {
    cwd: FORMAL_DIR,
    stdio: ["pipe", "pipe", "inherit"],
  });
  const rl = readline.createInterface({ input: child.stdout, crlfDelay: Infinity });
  const lineIter = rl[Symbol.asyncIterator]();

  const cases = generateFuzzCases(1000, seed);
  let cappedTrue = 0;
  let cappedFalse = 0;

  for (const tc of cases) {
    child.stdin.write(`${JSON.stringify(tc)}\n`);
    const next = await lineIter.next();
    assert.ok(!next.done, "Oracle exited unexpectedly during --eval stream");
    const resp = JSON.parse(next.value);
    assert.equal(resp.id, tc.id, `Oracle correlation id mismatch: expected ${tc.id}, got ${resp.id}`);
    assert.equal(resp.ok, true, `Oracle error for case #${tc.id}: ${resp.error}`);

    const hostResult = evaluateHostOp(tc.op, tc.input);
    assert.deepEqual(
      hostResult,
      resp.result,
      `Lean ↔ TS mismatch (seed=${seed}, case=${tc.id}): input=${JSON.stringify(tc.input)}`
    );
    if (hostResult.capped) cappedTrue++;
    else cappedFalse++;
  }

  child.stdin.end();
  rl.close();
  const exitCode = await new Promise((resolve) => child.on("close", resolve));
  assert.equal(exitCode, 0, `Oracle exited with status ${exitCode}`);
  assert.ok(cappedTrue > 0 && cappedFalse > 0, "Fuzzer must exercise both capped=true and capped=false branches");
  console.log(`✓ Live streaming differential fuzzing passed (${cases.length}/${cases.length} matches, seed=${seed})`);
}

if (process.argv.includes("--update-vectors")) {
  const raw = execFileSync(ORACLE_BIN, ["--emit-vectors"], {
    cwd: FORMAL_DIR,
    encoding: "utf-8",
  });
  await writeFile(VECTORS_PATH, raw, "utf-8");
  console.log("✓ Updated formal/vectors.ndjson from Lean oracle");
} else if (process.argv.includes("--live")) {
  await runVectorsCheck();
  await runLiveDifferential();
} else {
  await runVectorsCheck();
}
