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
    def test_manifests_valid_json_and_obsolete_files_removed(self):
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
        self.assertFalse((REPO_ROOT / "skills" / "lean-driven-development" / "references" / "ndjson-protocol.md").exists())
        self.assertFalse((REPO_ROOT / "scripts" / "templates" / "StrictJson.lean").exists())
        self.assertFalse((REPO_ROOT / "scripts" / "templates" / "ExampleOracle.lean").exists())
        self.assertFalse((REPO_ROOT / "scripts" / "templates" / "ts_verify.mjs").exists())
        self.assertFalse((REPO_ROOT / "scripts" / "templates" / "elixir_verify.exs").exists())
        self.assertTrue((REPO_ROOT / "skills" / "lean-driven-development" / "SKILL.md").exists())

    def test_init_elixir_scaffold_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "my_elixir_app"
            proj.mkdir()
            res = run_cmd([str(LDD_BIN), "init", "--lang", "elixir"], cwd=proj)
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            self.assertTrue((proj / "ldd.json").exists())
            self.assertTrue((proj / "lib" / "my_elixir_app" / "discount_policy.ex").exists())
            self.assertFalse((proj / "formal" / "Oracle.lean").exists())
            self.assertFalse((proj / "formal" / "vectors.ndjson").exists())

            cfg = json.loads((proj / "ldd.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg["lang"], "elixir")
            self.assertEqual(
                cfg["bindings"],
                [{"lean": "MyElixirApp.DiscountPolicy.evaluateDiscount", "host": "MyElixirApp.DiscountPolicy.evaluate_discount/1"}],
            )

            res2 = run_cmd([str(LDD_BIN), "init", "--lang", "elixir"], cwd=proj)
            self.assertNotEqual(res2.returncode, 0)

    def test_adopt_and_doctor_brownfield(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "brownfield"
            (proj / "formal" / "Pkg").mkdir(parents=True)
            (proj / "formal" / "lean-toolchain").write_text("leanprover/lean4:v4.36.0\n", encoding="utf-8")
            (proj / "formal" / "Pkg" / "Rules.lean").write_text("def ok : Bool := true\n", encoding="utf-8")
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

    def test_typescript_auto_fuzz_sample_mutation_and_lockfile(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "acme_billing"
            proj.mkdir()

            res_init = run_cmd(
                [str(LDD_BIN), "init", "--lang", "typescript", "--project-name", "AcmeBilling"],
                cwd=proj,
            )
            self.assertEqual(res_init.returncode, 0, res_init.stderr + res_init.stdout)

            # Auto-sample outputs from Lean without any hand-written test cases
            res_sample = run_cmd([str(LDD_BIN), "sample", "--count", "4"], cwd=proj)
            self.assertEqual(res_sample.returncode, 0, res_sample.stderr + res_sample.stdout)
            self.assertIn("Scenario #1 (AcmeBilling.DiscountPolicy.evaluateDiscount)", res_sample.stdout)

            res_sample_json = run_cmd([str(LDD_BIN), "sample", "--json", "--count", "3"], cwd=proj)
            self.assertEqual(res_sample_json.returncode, 0, res_sample_json.stderr + res_sample_json.stdout)
            parsed_samples = json.loads(res_sample_json.stdout)
            self.assertEqual(len(parsed_samples), 3)

            res_custom = run_cmd(
                [
                    str(LDD_BIN),
                    "sample",
                    "--json",
                    "--input",
                    json.dumps({"subtotalCents": 10000, "tier": "vip", "couponPercent": 30, "hardCapPercent": 0}),
                ],
                cwd=proj,
            )
            self.assertEqual(res_custom.returncode, 0, res_custom.stderr + res_custom.stdout)
            custom_out = json.loads(res_custom.stdout)
            self.assertEqual(custom_out[0]["output"], {"appliedPercent": 0, "finalCents": 10000, "capped": True})

            # Lock theorems
            res_lock = run_cmd([str(LDD_BIN), "audit", "--update-lock"], cwd=proj)
            self.assertEqual(res_lock.returncode, 0, res_lock.stderr + res_lock.stdout)
            self.assertTrue((proj / "formal" / "theorems.lock.json").exists())

            # Zero-boilerplate auto-fuzz verify passes
            res_verify = run_cmd([str(LDD_BIN), "verify", "--cases", "300"], cwd=proj)
            self.assertEqual(res_verify.returncode, 0, res_verify.stderr + res_verify.stdout)
            self.assertIn("300/300 cases", res_verify.stdout)

            # Mutation check: deliberate bug in TypeScript must be caught by auto-fuzzer
            ts_path = proj / "src" / "discount_policy.ts"
            orig_ts = ts_path.read_text(encoding="utf-8")
            ts_path.write_text(orig_ts.replace("tier === \"vip\" ? 10 : 0", "tier === \"vip\" ? 5 : 0"), encoding="utf-8")
            res_mut = run_cmd([str(LDD_BIN), "verify", "--cases", "300"], cwd=proj)
            self.assertNotEqual(res_mut.returncode, 0, "Auto-fuzzer should catch TypeScript mutation")
            self.assertIn("MISMATCH", res_mut.stderr)
            self.assertIn("ldd verify --seed", res_mut.stderr)

            # Revert mutation and verify green again
            ts_path.write_text(orig_ts, encoding="utf-8")
            res_ok = run_cmd([str(LDD_BIN), "verify", "--cases", "100"], cwd=proj)
            self.assertEqual(res_ok.returncode, 0, res_ok.stderr + res_ok.stdout)

            # Mutating a theorem signature must fail lockfile check
            spec_path = proj / "formal" / "AcmeBilling" / "DiscountPolicy.lean"
            spec_text = spec_path.read_text(encoding="utf-8")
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

    @unittest.skipUnless(shutil.which("mix"), "Elixir `mix` not installed locally")
    def test_elixir_auto_fuzz_with_poisoned_test_helper(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "acme_elixir"
            proj.mkdir()
            (proj / "mix.exs").write_text(
                'defmodule AcmeBilling.MixProject do\n'
                '  use Mix.Project\n'
                '  def project, do: [app: :acme_billing, version: "0.1.0", elixir: "~> 1.15"]\n'
                '  def application, do: [extra_applications: [:logger]]\n'
                'end\n',
                encoding="utf-8",
            )
            # Prove mix run --no-start bypasses test_helper.exs (which boots Phoenix/Ecto in real apps)
            (proj / "test").mkdir()
            (proj / "test" / "test_helper.exs").write_text('raise "test_helper.exs must NOT run"\n', encoding="utf-8")

            res_init = run_cmd(
                [str(LDD_BIN), "init", "--lang", "elixir", "--project-name", "AcmeBilling"],
                cwd=proj,
            )
            self.assertEqual(res_init.returncode, 0, res_init.stderr + res_init.stdout)

            res_sample = run_cmd([str(LDD_BIN), "sample", "--count", "6"], cwd=proj)
            self.assertEqual(res_sample.returncode, 0, res_sample.stderr + res_sample.stdout)

            res_verify = run_cmd([str(LDD_BIN), "verify", "--cases", "300"], cwd=proj)
            self.assertEqual(res_verify.returncode, 0, res_verify.stderr + res_verify.stdout)
            self.assertIn("300/300 cases", res_verify.stdout)

            # Inject mutation in Elixir code
            ex_path = proj / "lib" / "acme_billing" / "discount_policy.ex"
            orig_ex = ex_path.read_text(encoding="utf-8")
            ex_path.write_text(orig_ex.replace("if tier == :vip, do: 10, else: 0", "if tier == :vip, do: 5, else: 0"), encoding="utf-8")
            res_mut = run_cmd([str(LDD_BIN), "verify", "--cases", "300"], cwd=proj)
            self.assertNotEqual(res_mut.returncode, 0, "Auto-fuzzer should catch Elixir mutation")
            self.assertIn("MISMATCH", res_mut.stderr)


    def test_string_literal_harvesting_catches_option_string_branch_mutation(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "promo_app"
            (proj / "formal" / "Promo").mkdir(parents=True)
            (proj / "src").mkdir(parents=True)
            (proj / "formal" / "lean-toolchain").write_text("leanprover/lean4:v4.36.0\n", encoding="utf-8")
            (proj / "formal" / "lakefile.toml").write_text(
                'name = "promo"\ndefaultTargets = ["Promo"]\n\n[[lean_lib]]\nname = "Promo"\nglobs = ["Promo.+"]\n',
                encoding="utf-8",
            )
            (proj / "formal" / "Promo" / "PassRule.lean").write_text(
                "namespace Promo.PassRule\n"
                "structure PassInput where\n"
                "  promoCode : Option String\n"
                "  isActive : Bool\n"
                "def allowPass (input : PassInput) : Bool :=\n"
                "  if input.promoCode == some \"pass_24h\" then input.isActive else false\n"
                "theorem pass_24h_requires_active (input : PassInput) :\n"
                "    allowPass input = true -> input.isActive = true := by\n"
                "  unfold allowPass\n"
                "  split <;> simp_all\n"
                "end Promo.PassRule\n",
                encoding="utf-8",
            )
            (proj / "src" / "pass_rule.ts").write_text(
                "export function allowPass(input) {\n"
                "  if (input.promoCode === \"pass_24h\") return input.isActive;\n"
                "  return false;\n"
                "}\n",
                encoding="utf-8",
            )
            (proj / "ldd.json").write_text(
                json.dumps(
                    {
                        "schemaVersion": 1,
                        "formalDir": "formal",
                        "lang": "typescript",
                        "auditModules": ["Promo.PassRule"],
                        "bindings": [
                            {"lean": "Promo.PassRule.allowPass", "host": "src/pass_rule.ts#allowPass"}
                        ],
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )

            res_ok = run_cmd([str(LDD_BIN), "verify", "--cases", "150"], cwd=proj)
            self.assertEqual(res_ok.returncode, 0, res_ok.stderr + res_ok.stdout)
            self.assertIn("bool(true=", res_ok.stdout)
            self.assertNotIn("bool(true=0,", res_ok.stdout)

            # Break only the harvested "pass_24h" branch in TypeScript
            (proj / "src" / "pass_rule.ts").write_text(
                "export function allowPass(input) {\n"
                "  if (input.promoCode === \"pass_24h\") return false;\n"
                "  return false;\n"
                "}\n",
                encoding="utf-8",
            )
            res_mut = run_cmd([str(LDD_BIN), "verify", "--cases", "150"], cwd=proj)
            self.assertNotEqual(res_mut.returncode, 0, "Expected harvested pass_24h mutation to be caught")
            self.assertIn("pass_24h", res_mut.stderr)

    def test_generic_host_command_python_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "py_host"
            (proj / "formal" / "Calc").mkdir(parents=True)
            (proj / "formal" / "lean-toolchain").write_text("leanprover/lean4:v4.36.0\n", encoding="utf-8")
            (proj / "formal" / "lakefile.toml").write_text(
                'name = "calc"\ndefaultTargets = ["Calc"]\n\n[[lean_lib]]\nname = "Calc"\nglobs = ["Calc.+"]\n',
                encoding="utf-8",
            )
            (proj / "formal" / "Calc" / "Double.lean").write_text(
                "namespace Calc.Double\n"
                "def doubleNonNeg (x : Int) : Int := if x < 0 then 0 else x * 2\n"
                "theorem double_non_neg (x : Int) : 0 <= doubleNonNeg x := by\n"
                "  unfold doubleNonNeg; split <;> omega\n"
                "end Calc.Double\n",
                encoding="utf-8",
            )
            (proj / "worker.py").write_text(
                "import json, sys\n"
                "for line in sys.stdin:\n"
                "    line = line.strip()\n"
                "    if not line: continue\n"
                "    req = json.loads(line)\n"
                "    x = req['args'][0]\n"
                "    res = 0 if x < 0 else x * 2\n"
                "    print('LDD_JSON:' + json.dumps({'id': req['id'], 'ok': True, 'result': res}), flush=True)\n",
                encoding="utf-8",
            )
            (proj / "ldd.json").write_text(
                json.dumps(
                    {
                        "schemaVersion": 1,
                        "formalDir": "formal",
                        "hostCommand": "python3 worker.py",
                        "auditModules": ["Calc.Double"],
                        "bindings": [{"lean": "Calc.Double.doubleNonNeg", "host": "double_non_neg"}],
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )

            res = run_cmd([str(LDD_BIN), "verify", "--cases", "100"], cwd=proj)
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            self.assertIn("100/100 cases", res.stdout)


if __name__ == "__main__":
    unittest.main()
