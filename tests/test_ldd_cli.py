#!/usr/bin/env python3
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
LDD_BIN = REPO_ROOT / "bin" / "ldd"
AUDIT_SCRIPT = REPO_ROOT / "scripts" / "ldd-audit.lean"
FIXTURES_DIR = REPO_ROOT / "tests" / "lean_audit_fixtures"


def test_env():
    env = dict(os.environ)
    # Allow running in temp dirs even when asdf shims are first on PATH
    if (Path.home() / ".asdf" / "shims").exists():
        env.setdefault("ASDF_LEAN4_VERSION", "4.36.0")
        env.setdefault("ASDF_NODEJS_VERSION", "23.9.0")
    return env


def run_cmd(cmd, cwd, check=False):
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=test_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=check,
    )


class TestLddPlugin(unittest.TestCase):
    def test_manifests_valid_json_and_no_hooks_or_telemetry(self):
        manifest_paths = [
            REPO_ROOT / "plugin.json",
            REPO_ROOT / ".claude-plugin" / "plugin.json",
            REPO_ROOT / ".claude-plugin" / "marketplace.json",
            REPO_ROOT / ".codex-plugin" / "plugin.json",
            REPO_ROOT / ".agents" / "plugins" / "marketplace.json",
        ]
        for path in manifest_paths:
            self.assertTrue(path.exists(), f"Missing manifest: {path}")
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertIsInstance(data, dict)
            self.assertNotIn("hooks", data)

        self.assertFalse((REPO_ROOT / "hooks.json").exists())
        self.assertFalse((REPO_ROOT / "hooks").exists())
        self.assertTrue((REPO_ROOT / "skills" / "lean-driven-development" / "SKILL.md").exists())

    def test_init_elixir_scaffold_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "my_elixir_app"
            proj.mkdir()
            res = run_cmd([str(LDD_BIN), "init", "--lang", "elixir"], cwd=proj)
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            self.assertTrue((proj / "ldd.json").exists())
            self.assertTrue((proj / "formal" / "elixir_verify.exs").exists())
            self.assertTrue((proj / "formal" / "StrictJson.lean").exists())
            self.assertTrue((proj / "formal" / "vectors.ndjson").exists())
            self.assertTrue((proj / ".gitattributes").exists())

            cfg = json.loads((proj / "ldd.json").read_text(encoding="utf-8"))
            self.assertIn("mix run --no-start", cfg["verifyCommand"])

            # Refuses to overwrite without --force
            res2 = run_cmd([str(LDD_BIN), "init", "--lang", "elixir"], cwd=proj)
            self.assertNotEqual(res2.returncode, 0)

    def test_adopt_and_doctor_brownfield(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "brownfield"
            (proj / "formal" / "Pkg").mkdir(parents=True)
            (proj / "formal" / "lean-toolchain").write_text("leanprover/lean4:v4.36.0\n", encoding="utf-8")
            (proj / "formal" / "Pkg" / "Rules.lean").write_text("def ok : Bool := true\n", encoding="utf-8")
            (proj / "formal" / "vectors.ndjson").write_text('{"id":1}\n', encoding="utf-8")
            (proj / "package.json").write_text(
                json.dumps({"name": "brownfield", "scripts": {"verify:formal": "echo live"}}),
                encoding="utf-8",
            )

            res = run_cmd(
                [str(LDD_BIN), "adopt", "--verify-cmd", "echo vectors"],
                cwd=proj,
            )
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            cfg = json.loads((proj / "ldd.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg["auditModules"], ["Pkg.Rules"])
            self.assertEqual(cfg["verifyCommand"], "echo vectors")
            self.assertEqual(cfg["liveVerifyCommand"], "pnpm run verify:formal")

            doc = run_cmd([str(LDD_BIN), "doctor", "--json"], cwd=proj)
            self.assertEqual(doc.returncode, 0, doc.stderr + doc.stdout)
            report = json.loads(doc.stdout)
            self.assertTrue(report["ok"])

    def test_lean_audit_catches_all_soundness_loopholes(self):
        build = run_cmd(["lake", "build"], cwd=FIXTURES_DIR)
        self.assertEqual(build.returncode, 0, build.stdout + build.stderr)

        # Clean module must pass
        clean = run_cmd(
            ["lake", "env", "lean", "--run", str(AUDIT_SCRIPT), "--", "Clean"],
            cwd=FIXTURES_DIR,
        )
        self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
        clean_json = json.loads(clean.stdout.strip().splitlines()[-1])
        self.assertTrue(clean_json["ok"])
        self.assertEqual(clean_json["violations"], [])

        expected_failures = [
            ("BadSorry", "forbidden_axiom"),
            ("BadAdmit", "forbidden_axiom"),
            ("BadAxiom", "forbidden_axiom"),
            ("BadNativeDecide", "forbidden_axiom"),
            ("BadImplementedBy", "implemented_by_override"),
            ("BadPartial", "opaque_or_partial_decl"),
        ]
        for mod, expected_kind in expected_failures:
            res = run_cmd(
                ["lake", "env", "lean", "--run", str(AUDIT_SCRIPT), "--", mod],
                cwd=FIXTURES_DIR,
            )
            self.assertEqual(res.returncode, 1, f"{mod} should have failed audit: {res.stdout}")
            report = json.loads(res.stdout.strip().splitlines()[-1])
            self.assertFalse(report["ok"])
            kinds = {v["kind"] for v in report["violations"]}
            self.assertIn(expected_kind, kinds, f"{mod} violations={report['violations']}")

    def test_typescript_init_end_to_end_with_lean_and_node(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "acme_billing"
            proj.mkdir()

            res_init = run_cmd(
                [str(LDD_BIN), "init", "--lang", "typescript", "--project-name", "AcmeBilling"],
                cwd=proj,
            )
            self.assertEqual(res_init.returncode, 0, res_init.stderr + res_init.stdout)

            # Vectors-only mode must pass immediately with zero Lean build
            res_vec = run_cmd([str(LDD_BIN), "verify"], cwd=proj)
            self.assertEqual(res_vec.returncode, 0, res_vec.stderr + res_vec.stdout)
            self.assertIn("vectors-only", res_vec.stdout)

            # Build Lean oracle & create theorem lockfile
            res_lock = run_cmd([str(LDD_BIN), "audit", "--update-lock"], cwd=proj)
            self.assertEqual(res_lock.returncode, 0, res_lock.stderr + res_lock.stdout)
            self.assertTrue((proj / "formal" / "theorems.lock.json").exists())

            # Audit passes when lock matches
            res_audit = run_cmd([str(LDD_BIN), "audit"], cwd=proj)
            self.assertEqual(res_audit.returncode, 0, res_audit.stderr + res_audit.stdout)

            # Live verify passes (audit + streaming NDJSON fuzzing)
            res_live = run_cmd([str(LDD_BIN), "verify", "--live"], cwd=proj)
            self.assertEqual(res_live.returncode, 0, res_live.stderr + res_live.stdout)

            # StrictJson rejects unknown JSON keys on --eval
            oracle_bin = proj / "formal" / ".lake" / "build" / "bin" / "oracle"
            bad_req = json.dumps({
                "id": 99,
                "op": "evaluateDiscount",
                "input": {
                    "subtotalCents": 1000,
                    "tier": "vip",
                    "couponPercent": 10,
                    "hardCapPercent": 50,
                    "unexpectedField": 123,
                },
            }) + "\n"
            ev = subprocess.run(
                [str(oracle_bin), "--eval"],
                cwd=str(proj / "formal"),
                env=test_env(),
                input=bad_req,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            self.assertEqual(ev.returncode, 0, ev.stderr)
            ev_resp = json.loads(ev.stdout.strip())
            self.assertFalse(ev_resp["ok"])
            self.assertIn("Unknown JSON field", ev_resp["error"])

            # Mutating a theorem signature must fail lockfile check
            spec_path = proj / "formal" / "AcmeBilling" / "DiscountPolicy.lean"
            spec_text = spec_path.read_text(encoding="utf-8")
            spec_text = spec_text.replace(
                "theorem final_cents_non_negative (input : DiscountInput) :\n    0 ≤ (evaluateDiscount input).finalCents := by",
                "theorem final_cents_non_negative (_input : DiscountInput) :\n    True := by\n  trivial --",
            )
            # Cleanly replace whole theorem body
            idx = spec_text.index("theorem final_cents_non_negative")
            end_idx = spec_text.index("theorem zero_cap_forces_zero_discount")
            weakened = (
                spec_text[:idx]
                + "theorem final_cents_non_negative (_input : DiscountInput) : True := trivial\n\n"
                + spec_text[end_idx:]
            )
            spec_path.write_text(weakened, encoding="utf-8")
            res_weak = run_cmd([str(LDD_BIN), "audit"], cwd=proj)
            self.assertNotEqual(res_weak.returncode, 0, "Weakened theorem must fail lockfile check")
            self.assertIn("signature changed", res_weak.stderr)


if __name__ == "__main__":
    unittest.main()
