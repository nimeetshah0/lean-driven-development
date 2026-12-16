#!/usr/bin/env python3
import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
LDD_BIN = REPO_ROOT / "bin" / "ldd"
SKILL_DIR = REPO_ROOT / "skills" / "lean-driven-development"
SKILL_SCRIPTS = SKILL_DIR / "scripts"
SKILL_LDD_BIN = SKILL_SCRIPTS / "ldd"
AUDIT_SCRIPT = SKILL_SCRIPTS / "ldd-audit.lean"
FIXTURES_DIR = REPO_ROOT / "tests" / "lean_audit_fixtures"


def test_env(extra_env=None):
    env = dict(os.environ)
    env.pop("CI", None)
    if (Path.home() / ".asdf" / "shims").exists():
        env.setdefault("ASDF_LEAN4_VERSION", "4.36.0")
        env.setdefault("ASDF_NODEJS_VERSION", "23.9.0")
    if extra_env:
        env.update(extra_env)
    return env


def run_cmd(cmd, cwd, check=False, extra_env=None):
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=test_env(extra_env=extra_env),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        check=check,
    )


def scaffold_formal(proj, ns, rel_module, lean_src):
    """Create formal/<ns>/<rel_module>.lean plus lean-toolchain and lakefile for namespace `ns`."""
    mod_path = proj / "formal" / ns / f"{rel_module}.lean"
    mod_path.parent.mkdir(parents=True, exist_ok=True)
    (proj / "formal" / "lean-toolchain").write_text("leanprover/lean4:v4.36.0\n", encoding="utf-8")
    (proj / "formal" / "lakefile.toml").write_text(
        f'name = "{ns.lower()}"\ndefaultTargets = ["{ns}"]\n\n[[lean_lib]]\nname = "{ns}"\nglobs = ["{ns}.+"]\n',
        encoding="utf-8",
    )
    mod_path.write_text(lean_src, encoding="utf-8")
    return mod_path


def write_ldd_json(proj, cfg):
    (proj / "ldd.json").write_text(json.dumps(cfg, indent=2) + "\n", encoding="utf-8")


class TestLddPlugin(unittest.TestCase):
    def test_manifests_version_and_trimmed_skill(self):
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
            if "version" in data:
                self.assertEqual(data["version"], "0.8.0", f"{path} version mismatch")
            if "plugins" in data:
                for p in data["plugins"]:
                    if "version" in p:
                        self.assertEqual(p["version"], "0.8.0", f"{path} plugin version mismatch")

        self.assertFalse((REPO_ROOT / "hooks.json").exists())
        self.assertFalse((REPO_ROOT / "hooks").exists())
        self.assertFalse((REPO_ROOT / "scripts").exists())
        self.assertFalse((SKILL_DIR / "references").exists())
        self.assertTrue(SKILL_LDD_BIN.exists())
        skill_path = SKILL_DIR / "SKILL.md"
        self.assertTrue(skill_path.exists())
        self.assertLessEqual(len(skill_path.read_text(encoding="utf-8").splitlines()), 85)

    def test_init_idempotent_brownfield_and_example_opt_in(self):
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Minimal greenfield init creates only plumbing (no DiscountPolicy)
            proj = Path(tmp) / "minimal_app"
            proj.mkdir()
            res = run_cmd([str(LDD_BIN), "init"], cwd=proj)
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            self.assertIn("lean-lsp-mcp", res.stdout)
            self.assertTrue((proj / "ldd.json").exists())
            self.assertTrue((proj / "formal" / ".gitignore").exists())
            gitignore_txt = (proj / "formal" / ".gitignore").read_text(encoding="utf-8")
            self.assertIn(".lake/", gitignore_txt)
            self.assertIn("lake-manifest.json", gitignore_txt)
            self.assertTrue((proj / "formal" / "lean-toolchain").exists())
            self.assertTrue((proj / "formal" / "lakefile.toml").exists())
            self.assertFalse((proj / "formal" / "MinimalApp" / "DiscountPolicy.lean").exists())
            self.assertFalse((proj / "src" / "discount_policy.ts").exists())
            cfg = json.loads((proj / "ldd.json").read_text(encoding="utf-8"))
            self.assertEqual(cfg, {"bindings": []})

            # Re-running init is idempotent (exits 0)
            res_again = run_cmd([str(LDD_BIN), "init"], cwd=proj)
            self.assertEqual(res_again.returncode, 0, res_again.stderr + res_again.stdout)
            self.assertIn("already initialized", res_again.stdout)
            self.assertNotIn("lean-lsp-mcp", res_again.stdout)

            # 2. Existing formal/ repo is adopted non-destructively
            brown = Path(tmp) / "brownfield"
            (brown / "formal" / "Pkg").mkdir(parents=True)
            (brown / "formal" / "lean-toolchain").write_text("leanprover/lean4:v4.36.0\n", encoding="utf-8")
            (brown / "formal" / "Pkg" / "Rules.lean").write_text("def ok : Bool := true\n", encoding="utf-8")
            res_brown = run_cmd([str(LDD_BIN), "init"], cwd=brown)
            self.assertEqual(res_brown.returncode, 0, res_brown.stderr + res_brown.stdout)
            self.assertTrue((brown / "ldd.json").exists())
            self.assertEqual((brown / "formal" / "Pkg" / "Rules.lean").read_text(encoding="utf-8"), "def ok : Bool := true\n")

            # 3. --example elixir scaffolds example and refuses overwrite without --force
            ex_proj = Path(tmp) / "my_elixir_app"
            ex_proj.mkdir()
            res_ex = run_cmd([str(LDD_BIN), "init", "--example", "elixir"], cwd=ex_proj)
            self.assertEqual(res_ex.returncode, 0, res_ex.stderr + res_ex.stdout)
            self.assertIn("lean-lsp-mcp", res_ex.stdout)
            self.assertTrue((ex_proj / "lib" / "my_elixir_app" / "discount_policy.ex").exists())
            ex_cfg = json.loads((ex_proj / "ldd.json").read_text(encoding="utf-8"))
            self.assertEqual(
                ex_cfg,
                {
                    "bindings": [
                        {
                            "lean": "MyElixirApp.DiscountPolicy.evaluateDiscount",
                            "host": "MyElixirApp.DiscountPolicy.evaluate_discount/1",
                        }
                    ]
                },
            )
            res_ex2 = run_cmd([str(LDD_BIN), "init", "--example", "elixir"], cwd=ex_proj)
            self.assertNotEqual(res_ex2.returncode, 0)

    def test_lean_audit_catches_all_soundness_loopholes_and_blocks_sample(self):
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
        self.assertEqual(clean_json["warnings"], [])

        expected_failures = [
            ("BadSorry", "forbidden_axiom"),
            ("BadAdmit", "forbidden_axiom"),
            ("BadAxiom", "forbidden_axiom"),
            ("BadNativeDecide", "forbidden_axiom"),
            ("BadImplementedBy", "implemented_by_override"),
            ("BadPartial", "opaque_or_partial_decl"),
            ("BadNoTheorems", "no_theorems"),
            ("BadTrivialTheorem", "trivial_theorem"),
            ("BadPrivateSorry", "forbidden_axiom"),
            ("BadPrivateImplementedBy", "implemented_by_override"),
            ("BadSubstringName", "forbidden_axiom"),
            ("BadDefSorry", "forbidden_axiom"),
            ("BadExtOnly", "no_theorems"),
            ("BadCsimp", "csimp_override"),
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

        warn_res = run_cmd(
            ["lake", "env", "lean", "--run", str(AUDIT_SCRIPT), "--", "WarnNatSub"],
            cwd=FIXTURES_DIR,
        )
        self.assertEqual(warn_res.returncode, 0, warn_res.stdout + warn_res.stderr)
        warn_json = json.loads(warn_res.stdout.strip().splitlines()[-1])
        self.assertTrue(warn_json["ok"])
        warn_kinds = {w["kind"] for w in warn_json["warnings"]}
        self.assertIn("nat_saturating_sub", warn_kinds, f"warnings={warn_json['warnings']}")

        # `ldd sample` must automatically block unsound specs containing `sorry`
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "unsound_app"
            (proj / "formal" / "App").mkdir(parents=True)
            (proj / "formal" / "lean-toolchain").write_text("leanprover/lean4:v4.36.0\n", encoding="utf-8")
            (proj / "formal" / "lakefile.toml").write_text(
                'name = "app"\ndefaultTargets = ["App"]\n\n[[lean_lib]]\nname = "App"\nglobs = ["App.+"]\n',
                encoding="utf-8",
            )
            (proj / "formal" / "App" / "Bad.lean").write_text(
                "namespace App.Bad\n"
                "def f (x : Int) : Int := x\n"
                "theorem bad (x : Int) : f x = x + 1 := by sorry\n"
                "end App.Bad\n",
                encoding="utf-8",
            )
            (proj / "ldd.json").write_text('{"bindings": []}\n', encoding="utf-8")
            res_sample = run_cmd([str(LDD_BIN), "sample", "--fn", "App.Bad.f", "--json"], cwd=proj)
            self.assertNotEqual(res_sample.returncode, 0, "ldd sample must fail kernel audit on sorry")
            self.assertIn("sorryAx", res_sample.stderr)

    def test_spec_first_sample_before_host_code_and_ts_verify_mutate_lock(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "acme_billing"
            proj.mkdir()

            # 1. Initialize minimal plumbing (no host code yet)
            res_init = run_cmd([str(LDD_BIN), "init", "--project-name", "AcmeBilling"], cwd=proj)
            self.assertEqual(res_init.returncode, 0, res_init.stderr + res_init.stdout)

            # Write Lean spec BEFORE any host file or binding exists
            spec_src = (SKILL_SCRIPTS / "templates" / "ExampleSpec.lean").read_text(encoding="utf-8").replace(
                "__PROJECT_NAMESPACE__", "AcmeBilling"
            )
            spec_path = proj / "formal" / "AcmeBilling" / "DiscountPolicy.lean"
            spec_path.parent.mkdir(parents=True, exist_ok=True)
            spec_path.write_text(spec_src, encoding="utf-8")

            # Spec-first `ldd sample --fn` works before bindings exist, and --json stdout is strictly valid JSON
            res_sample_json = run_cmd(
                [str(LDD_BIN), "sample", "--fn", "AcmeBilling.DiscountPolicy.evaluateDiscount", "--json", "--count", "3"],
                cwd=proj,
            )
            self.assertEqual(res_sample_json.returncode, 0, res_sample_json.stderr + res_sample_json.stdout)
            parsed_samples = json.loads(res_sample_json.stdout)
            self.assertEqual(len(parsed_samples), 3)

            res_custom = run_cmd(
                [
                    str(LDD_BIN),
                    "sample",
                    "--fn",
                    "AcmeBilling.DiscountPolicy.evaluateDiscount",
                    "--json",
                    "--input",
                    json.dumps({"subtotalCents": 10000, "tier": "vip", "couponPercent": 30, "hardCapPercent": 0}),
                ],
                cwd=proj,
            )
            self.assertEqual(res_custom.returncode, 0, res_custom.stderr + res_custom.stdout)
            custom_out = json.loads(res_custom.stdout)
            self.assertEqual(custom_out[0]["output"], {"appliedPercent": 0, "finalCents": 10000, "capped": True})

            # 2. Now add pure TS host code and 1-line binding in zero-boilerplate ldd.json
            ts_path = proj / "src" / "discount_policy.ts"
            ts_path.parent.mkdir(parents=True, exist_ok=True)
            orig_ts = (SKILL_SCRIPTS / "templates" / "ExampleHost.ts").read_text(encoding="utf-8")
            ts_path.write_text(orig_ts, encoding="utf-8")
            (proj / "ldd.json").write_text(
                json.dumps(
                    {
                        "bindings": [
                            {
                                "lean": "AcmeBilling.DiscountPolicy.evaluateDiscount",
                                "host": "src/discount_policy.ts#evaluateDiscount",
                            }
                        ]
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )

            # 3. Auto-fuzz verify + automated --mutate (no manual edits to user file!)
            tmp_dir = Path(tempfile.gettempdir())
            leak_globs = ("ldd_runner_*.lean", "ldd_bindings_*.json", "ldd_mutant_*.ex")
            before_tmp = {p for g in leak_globs for p in tmp_dir.glob(g)}
            res_verify = run_cmd([str(LDD_BIN), "verify", "--cases", "300", "--mutate", "--markdown"], cwd=proj)
            self.assertEqual(res_verify.returncode, 0, res_verify.stderr + res_verify.stdout)
            self.assertIn("300/300 cases", res_verify.stdout)
            self.assertIn("Mutation check:", res_verify.stdout)
            self.assertIn("[KILLED]", res_verify.stdout)
            self.assertIn("### LDD Verification Summary", res_verify.stdout)
            self.assertIn("- **Lean Kernel Audit:** PASS", res_verify.stdout)
            self.assertIn("lockfile PASS", res_verify.stdout)
            self.assertIn("- **Mutation Check:**", res_verify.stdout)
            lock_path = proj / "formal" / "theorems.lock.json"
            self.assertTrue(lock_path.exists(), "First clean `ldd verify` should auto-create theorems.lock.json")
            lock_data = json.loads(lock_path.read_text(encoding="utf-8"))
            self.assertTrue(all("exprHash" in t for t in lock_data.get("theorems", [])))
            self.assertIn(
                "| `AcmeBilling.DiscountPolicy.evaluateDiscount` → `src/discount_policy.ts#evaluateDiscount` | 300 |",
                res_verify.stdout,
            )
            self.assertEqual(ts_path.read_text(encoding="utf-8"), orig_ts)
            self.assertEqual(list((proj / "src").glob(".ldd_mutant_*")), [])
            after_tmp = {p for g in leak_globs for p in tmp_dir.glob(g)}
            self.assertEqual(after_tmp - before_tmp, set(), "ldd leaked runner/bindings/mutant temp files")

            # Editing formal/*.lean after `ldd sample` triggers spec-drift warning on `ldd verify`
            spec_path.write_text(spec_src + "\n-- post-sample edit\n", encoding="utf-8")
            res_drift = run_cmd([str(LDD_BIN), "verify", "--cases", "50"], cwd=proj)
            self.assertEqual(res_drift.returncode, 0, res_drift.stderr + res_drift.stdout)
            self.assertIn("[WARN] Lean spec changed since last", res_drift.stdout)
            spec_path.write_text(spec_src, encoding="utf-8")

            # Appending a brand-new theorem auto-appends to theorems.lock.json without --update-lock
            spec_with_new_thm = spec_src.replace(
                "end AcmeBilling.DiscountPolicy",
                "theorem extra_applied_nonneg (input : DiscountInput) :\n"
                "    0 ≤ (evaluateDiscount input).appliedPercent := by\n"
                "  unfold evaluateDiscount clampPercent; grind\n\n"
                "end AcmeBilling.DiscountPolicy",
            )
            spec_path.write_text(spec_with_new_thm, encoding="utf-8")
            res_append = run_cmd([str(LDD_BIN), "verify", "--cases", "50"], cwd=proj)
            self.assertEqual(res_append.returncode, 0, res_append.stderr + res_append.stdout)
            self.assertIn("Appended 1 new theorem(s)", res_append.stdout)
            appended_lock = json.loads((proj / "formal" / "theorems.lock.json").read_text(encoding="utf-8"))
            appended_names = {t["name"] for t in appended_lock.get("theorems", [])}
            self.assertIn("AcmeBilling.DiscountPolicy.extra_applied_nonneg", appended_names)
            spec_path.write_text(spec_src, encoding="utf-8")

            # 4. Explicit lockfile update via `ldd verify --update-lock`
            res_lock = run_cmd([str(LDD_BIN), "verify", "--cases", "50", "--update-lock"], cwd=proj)
            self.assertEqual(res_lock.returncode, 0, res_lock.stderr + res_lock.stdout)
            self.assertTrue((proj / "formal" / "theorems.lock.json").exists())

            # Mutating a theorem signature fails lockfile check
            spec_text = spec_path.read_text(encoding="utf-8")
            idx = spec_text.index("theorem final_cents_non_negative")
            end_idx = spec_text.index("theorem zero_cap_forces_zero_discount")
            weakened = (
                spec_text[:idx]
                + "theorem final_cents_non_negative (_input : DiscountInput) : True := trivial\n\n"
                + spec_text[end_idx:]
            )
            spec_path.write_text(weakened, encoding="utf-8")
            res_weak = run_cmd([str(LDD_BIN), "verify", "--cases", "50"], cwd=proj)
            self.assertNotEqual(res_weak.returncode, 0, "Weakened theorem must fail lockfile check")
            self.assertIn("signature changed", res_weak.stderr)

    @unittest.skipUnless(shutil.which("mix"), "Elixir `mix` not installed locally")
    def test_elixir_auto_fuzz_and_mutate_with_poisoned_test_helper(self):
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
            (proj / "test").mkdir()
            (proj / "test" / "test_helper.exs").write_text('raise "test_helper.exs must NOT run"\n', encoding="utf-8")

            res_init = run_cmd(
                [str(LDD_BIN), "init", "--example", "elixir", "--project-name", "AcmeBilling"],
                cwd=proj,
            )
            self.assertEqual(res_init.returncode, 0, res_init.stderr + res_init.stdout)

            res_sample = run_cmd([str(LDD_BIN), "sample", "--count", "6"], cwd=proj)
            self.assertEqual(res_sample.returncode, 0, res_sample.stderr + res_sample.stdout)

            ex_path = proj / "lib" / "acme_billing" / "discount_policy.ex"
            orig_ex = ex_path.read_text(encoding="utf-8")

            res_verify = run_cmd([str(LDD_BIN), "verify", "--cases", "300", "--mutate"], cwd=proj)
            self.assertEqual(res_verify.returncode, 0, res_verify.stderr + res_verify.stdout)
            self.assertIn("300/300 cases", res_verify.stdout)
            self.assertIn("[KILLED]", res_verify.stdout)
            self.assertEqual(ex_path.read_text(encoding="utf-8"), orig_ex)

    @unittest.skipUnless(shutil.which("mix"), "Elixir `mix` not installed locally")
    def test_elixir_option_nil_null_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "option_check"
            (proj / "formal" / "OptionCheck").mkdir(parents=True)
            (proj / "lib" / "option_check").mkdir(parents=True)
            (proj / "mix.exs").write_text(
                'defmodule OptionCheck.MixProject do\n'
                '  use Mix.Project\n'
                '  def project, do: [app: :option_check, version: "0.1.0", elixir: "~> 1.15"]\n'
                '  def application, do: [extra_applications: [:logger]]\n'
                'end\n',
                encoding="utf-8",
            )
            (proj / "formal" / "lean-toolchain").write_text("leanprover/lean4:v4.36.0\n", encoding="utf-8")
            (proj / "formal" / "lakefile.toml").write_text(
                'name = "optioncheck"\ndefaultTargets = ["OptionCheck"]\n\n'
                '[[lean_lib]]\nname = "OptionCheck"\nglobs = ["OptionCheck.+"]\n',
                encoding="utf-8",
            )
            (proj / "formal" / "OptionCheck" / "Rules.lean").write_text(
                "namespace OptionCheck.Rules\n"
                "inductive BlockReason where\n"
                "  | suspended\n"
                "  | cap_exceeded\n"
                "structure CheckInput where\n"
                "  isBlocked : Bool\n"
                "  overrideCode : Option String\n"
                "  tags : List (Option String)\n"
                "structure CheckDecision where\n"
                "  allowed : Bool\n"
                "  blockReason : Option BlockReason\n"
                "  echoCode : Option String\n"
                "def evaluate (input : CheckInput) : CheckDecision :=\n"
                "  if input.isBlocked then\n"
                "    { allowed := false, blockReason := some .suspended, echoCode := input.overrideCode }\n"
                "  else\n"
                "    { allowed := true, blockReason := none, echoCode := input.overrideCode }\n"
                "theorem allowed_has_no_block_reason (input : CheckInput) :\n"
                "    (evaluate input).allowed = true -> (evaluate input).blockReason = none := by\n"
                "  unfold evaluate\n"
                "  split <;> simp_all\n"
                "end OptionCheck.Rules\n",
                encoding="utf-8",
            )
            (proj / "lib" / "option_check" / "rules.ex").write_text(
                "defmodule OptionCheck.Rules do\n"
                "  def evaluate(%{is_blocked: is_blocked, override_code: override_code, tags: _tags}) do\n"
                "    echo = if is_nil(override_code), do: nil, else: override_code\n"
                "    if is_blocked == true do\n"
                "      %{allowed: false, block_reason: :suspended, echo_code: echo}\n"
                "    else\n"
                "      %{allowed: true, block_reason: nil, echo_code: echo}\n"
                "    end\n"
                "  end\n"
                "end\n",
                encoding="utf-8",
            )
            (proj / "ldd.json").write_text(
                json.dumps(
                    {
                        "bindings": [
                            {
                                "lean": "OptionCheck.Rules.evaluate",
                                "host": "OptionCheck.Rules.evaluate/1",
                            }
                        ]
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )

            res = run_cmd([str(LDD_BIN), "verify", "--cases", "200", "--mutate"], cwd=proj)
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            self.assertIn("200/200 cases", res.stdout)
            self.assertIn("[KILLED]", res.stdout)

    def test_string_literal_harvesting_with_minimal_ldd_json(self):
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
                        "bindings": [
                            {"lean": "Promo.PassRule.allowPass", "host": "src/pass_rule.ts#allowPass"}
                        ]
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

    def test_generic_host_command_python_worker_and_mutate(self):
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
            worker_src = (
                "import json, os, sys\n"
                "with open(os.environ['LDD_BINDINGS_FILE']) as f:\n"
                "    bindings = {b['lean']: b for b in json.load(f)['bindings']}\n"
                "for line in sys.stdin:\n"
                "    line = line.strip()\n"
                "    if not line: continue\n"
                "    req = json.loads(line)\n"
                "    b = bindings.get(req['fn'])\n"
                "    if not b or not b.get('params') or not b.get('returnType'):\n"
                "        print('LDD_JSON:' + json.dumps({'id': req['id'], 'ok': False, 'error': f\"Unbound function: {req['fn']}\"}), flush=True)\n"
                "        continue\n"
                "    x = req['args'][0]\n"
                "    res = 0 if x < 0 else x * 2\n"
                "    print('LDD_JSON:' + json.dumps({'id': req['id'], 'ok': True, 'result': res}), flush=True)\n"
            )
            worker_path = proj / "worker.py"
            worker_path.write_text(worker_src, encoding="utf-8")
            (proj / "ldd.json").write_text(
                json.dumps(
                    {
                        "hostCommand": "python3 worker.py",
                        "bindings": [
                            {"lean": "Calc.Double.doubleNonNeg", "host": "double_non_neg", "source": "worker.py"}
                        ],
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )

            res = run_cmd([str(LDD_BIN), "verify", "--cases", "100", "--mutate"], cwd=proj)
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            self.assertIn("100/100 cases", res.stdout)
            self.assertIn("[KILLED]", res.stdout)
            self.assertIn("via mismatch on Calc.Double.doubleNonNeg", res.stdout)
            self.assertEqual(worker_path.read_text(encoding="utf-8"), worker_src)

    def test_mutate_does_not_report_runner_crash_as_fake_kill(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "py_crash"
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
            # Worker passes baseline, but exits(1) on any mutation of `x < 0` or `x * 2`
            worker_src = (
                "import json, sys\n"
                "src = open(__file__).read()\n"
                "if ('x <' + '= 0') in src or ('x +' + ' 2') in src:\n"
                "    sys.exit(1)\n"
                "for line in sys.stdin:\n"
                "    line = line.strip()\n"
                "    if not line: continue\n"
                "    req = json.loads(line)\n"
                "    x = req['args'][0]\n"
                "    res = 0 if x < 0 else x * 2\n"
                "    print('LDD_JSON:' + json.dumps({'id': req['id'], 'ok': True, 'result': res}), flush=True)\n"
            )
            worker_path = proj / "worker.py"
            worker_path.write_text(worker_src, encoding="utf-8")
            (proj / "ldd.json").write_text(
                json.dumps(
                    {
                        "hostCommand": "python3 worker.py",
                        "bindings": [
                            {"lean": "Calc.Double.doubleNonNeg", "host": "double_non_neg", "source": "worker.py"}
                        ],
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )

            res = run_cmd([str(LDD_BIN), "verify", "--cases", "50", "--mutate"], cwd=proj)
            self.assertNotEqual(res.returncode, 0, "Runner crash during --mutate must fail, not report fake kills")
            self.assertIn("[ERROR]", res.stdout)
            self.assertNotIn("[KILLED]", res.stdout)
            self.assertEqual(worker_path.read_text(encoding="utf-8"), worker_src)

    def test_evolutionary_fuzzer_and_shared_ids_boost_deep_guard_cascade(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "router_app"
            (proj / "formal" / "Router").mkdir(parents=True)
            (proj / "src").mkdir(parents=True)
            (proj / "formal" / "lean-toolchain").write_text("leanprover/lean4:v4.36.0\n", encoding="utf-8")
            (proj / "formal" / "lakefile.toml").write_text(
                'name = "router"\ndefaultTargets = ["Router"]\n\n[[lean_lib]]\nname = "Router"\nglobs = ["Router.+"]\n',
                encoding="utf-8",
            )
            (proj / "formal" / "Router" / "Decide.lean").write_text(
                "namespace Router.Decide\n"
                "inductive Region where | na | eu | au\n"
                "  deriving BEq, DecidableEq\n"
                "inductive Action where | skip | assign\n"
                "inductive AssignMode where | standard | newBusinessRotation\n"
                "structure Book where\n"
                "  id : String\n"
                "  openSlots : Nat\n"
                "  isNewBusiness : Bool\n"
                "structure Snapshot where\n"
                "  region : Region\n"
                "  locked : Bool\n"
                "  isNewBusiness : Bool\n"
                "  targetBookId : String\n"
                "  books : List Book\n"
                "structure Decision where\n"
                "  action : Action\n"
                "  mode : Option AssignMode\n"
                "private def findBook (tid : String) : List Book -> Option Book\n"
                "  | [] => none\n"
                "  | b :: bs => if b.id == tid && b.openSlots > 0 then some b else findBook tid bs\n"
                "def decide (s : Snapshot) : Decision :=\n"
                "  if s.region = .au then\n"
                "    { action := .skip, mode := none }\n"
                "  else if s.locked then\n"
                "    { action := .skip, mode := none }\n"
                "  else\n"
                "    match findBook s.targetBookId s.books with\n"
                "    | none => { action := .skip, mode := none }\n"
                "    | some b =>\n"
                "      if s.isNewBusiness && b.isNewBusiness then\n"
                "        { action := .assign, mode := some .newBusinessRotation }\n"
                "      else\n"
                "        { action := .assign, mode := some .standard }\n"
                "theorem au_always_skips (s : Snapshot) :\n"
                "    s.region = .au -> (decide s).action = .skip := by\n"
                "  intro h; simp [decide, h]\n"
                "end Router.Decide\n",
                encoding="utf-8",
            )
            ts_src = (
                "export function decide(s) {\n"
                "  if (s.region === 'au' || s.locked) {\n"
                "    return { action: 'skip', mode: null };\n"
                "  }\n"
                "  const book = s.books.find((b) => b.id === s.targetBookId && b.openSlots > 0);\n"
                "  if (!book) {\n"
                "    return { action: 'skip', mode: null };\n"
                "  }\n"
                "  if (s.isNewBusiness && book.isNewBusiness) {\n"
                "    return { action: 'assign', mode: 'newBusinessRotation' };\n"
                "  }\n"
                "  return { action: 'assign', mode: 'standard' };\n"
                "}\n"
            )
            ts_path = proj / "src" / "decide.ts"
            ts_path.write_text(ts_src, encoding="utf-8")
            (proj / "ldd.json").write_text(
                json.dumps(
                    {
                        "bindings": [
                            {"lean": "Router.Decide.decide", "host": "src/decide.ts#decide"}
                        ]
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )

            res = run_cmd([str(LDD_BIN), "verify", "--cases", "1000"], cwd=proj)
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            m_assign = re.search(r"action\(skip=\d+, assign=(\d+)\)", res.stdout)
            m_nbr = re.search(r"newBusinessRotation=(\d+)", res.stdout)
            self.assertIsNotNone(m_assign, res.stdout)
            self.assertIsNotNone(m_nbr, res.stdout)
            self.assertGreaterEqual(int(m_assign.group(1)), 100, res.stdout)
            self.assertGreaterEqual(int(m_nbr.group(1)), 30, res.stdout)

            # Inject a bug ONLY inside the deep newBusinessRotation branch and verify deterministic --case replay
            ts_path.write_text(ts_src.replace("'newBusinessRotation'", "'standard'"), encoding="utf-8")
            res_bug = run_cmd([str(LDD_BIN), "verify", "--cases", "600"], cwd=proj)
            self.assertNotEqual(res_bug.returncode, 0, "Expected bug in deep newBusinessRotation branch to be caught")
            self.assertIn("MISMATCH", res_bug.stderr)
            self.assertIn("seed:  add ", res_bug.stderr)
            m_replay = re.search(r"ldd verify --cases (\d+) --seed (\d+) --case (\d+)", res_bug.stderr)
            self.assertIsNotNone(m_replay, res_bug.stderr)
            res_replay = run_cmd(
                [
                    str(LDD_BIN),
                    "verify",
                    "--cases",
                    m_replay.group(1),
                    "--seed",
                    m_replay.group(2),
                    "--case",
                    m_replay.group(3),
                ],
                cwd=proj,
            )
            self.assertNotEqual(res_replay.returncode, 0)
            self.assertIn("MISMATCH", res_replay.stderr)
            orig_input = re.search(r"input: (.*)", res_bug.stderr)
            replay_input = re.search(r"input: (.*)", res_replay.stderr)
            self.assertIsNotNone(orig_input, res_bug.stderr)
            self.assertIsNotNone(replay_input, res_replay.stderr)
            self.assertEqual(orig_input.group(1), replay_input.group(1), "--case replay must reproduce the same input")

    def test_seed_inputs_and_thin_coverage_warning(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "narrow_app"
            (proj / "formal" / "Narrow").mkdir(parents=True)
            (proj / "src").mkdir(parents=True)
            (proj / "formal" / "lean-toolchain").write_text("leanprover/lean4:v4.36.0\n", encoding="utf-8")
            (proj / "formal" / "lakefile.toml").write_text(
                'name = "narrow"\ndefaultTargets = ["Narrow"]\n\n[[lean_lib]]\nname = "Narrow"\nglobs = ["Narrow.+"]\n',
                encoding="utf-8",
            )
            (proj / "formal" / "Narrow" / "Gate.lean").write_text(
                "namespace Narrow.Gate\n"
                "structure GateInput where\n"
                "  a : Int\n"
                "  b : Int\n"
                "  enabled : Bool\n"
                "def allow (x : GateInput) : Bool :=\n"
                "  x.enabled && (x.a + x.b == 1337) && (x.a > 500)\n"
                "theorem disabled_never_allows (x : GateInput) :\n"
                "    x.enabled = false -> allow x = false := by\n"
                "  intro h; simp [allow, h]\n"
                "end Narrow.Gate\n",
                encoding="utf-8",
            )
            (proj / "src" / "gate.ts").write_text(
                "export function allow(x) {\n"
                "  return Boolean(x.enabled && x.a + x.b === 1337 && x.a > 500);\n"
                "}\n",
                encoding="utf-8",
            )
            (proj / "ldd.json").write_text(
                json.dumps(
                    {"bindings": [{"lean": "Narrow.Gate.allow", "host": "src/gate.ts#allow"}]},
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )

            # Without seedInputs, narrow branch triggers uncovered warning
            res_no_seed = run_cmd([str(LDD_BIN), "verify", "--cases", "200"], cwd=proj)
            self.assertEqual(res_no_seed.returncode, 0, res_no_seed.stderr + res_no_seed.stdout)
            self.assertIn("[WARN] Uncovered return variant(s)", res_no_seed.stdout)

            # With seedInputs, narrow branch is exercised & --mutate kills bugs inside it
            (proj / "ldd.json").write_text(
                json.dumps(
                    {
                        "bindings": [
                            {
                                "lean": "Narrow.Gate.allow",
                                "host": "src/gate.ts#allow",
                                "seedInputs": [{"a": 600, "b": 737, "enabled": True}],
                            }
                        ]
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            res_seeded = run_cmd([str(LDD_BIN), "verify", "--cases", "200", "--mutate"], cwd=proj)
            self.assertEqual(res_seeded.returncode, 0, res_seeded.stderr + res_seeded.stdout)
            self.assertNotIn("[WARN] Uncovered return variant(s)", res_seeded.stdout)
            self.assertIn("[KILLED]", res_seeded.stdout)

    def test_cli_rejects_non_positive_cases_and_max_mutants(self):
        with tempfile.TemporaryDirectory() as tmp:
            for flag in ("--cases", "--max-mutants"):
                res = run_cmd([str(LDD_BIN), "verify", flag, "0"], cwd=Path(tmp))
                self.assertNotEqual(res.returncode, 0, f"{flag} 0 must be rejected")
                self.assertIn("must be >= 1", res.stderr)
            res_neg = run_cmd([str(LDD_BIN), "verify", "--cases", "-5"], cwd=Path(tmp))
            self.assertNotEqual(res_neg.returncode, 0)
            res_timeout = run_cmd([str(LDD_BIN), "verify", "--timeout", "0"], cwd=Path(tmp))
            self.assertNotEqual(res_timeout.returncode, 0)

    def test_type_strict_parity_bool_int_float(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "strict_app"
            scaffold_formal(
                proj,
                "Strict",
                "Rules",
                "namespace Strict.Rules\n"
                "def isPos (x : Int) : Bool := decide (x > 0)\n"
                "def double (x : Int) : Int := x * 2\n"
                "theorem double_eq_add (x : Int) : double x = x + x := by\n"
                "  unfold double; omega\n"
                "end Strict.Rules\n",
            )
            (proj / "worker.py").write_text(
                "import json, sys\n"
                "mode = open('mode.txt').read().strip()\n"
                "for line in sys.stdin:\n"
                "    line = line.strip()\n"
                "    if not line: continue\n"
                "    req = json.loads(line)\n"
                "    x = req['args'][0]\n"
                "    if req['fn'].endswith('isPos'):\n"
                "        res = (1 if x > 0 else 0) if mode == 'int_for_bool' else (x > 0)\n"
                "    else:\n"
                "        res = float(x * 2) if mode == 'float_for_int' else x * 2\n"
                "    print('LDD_JSON:' + json.dumps({'id': req['id'], 'ok': True, 'result': res}), flush=True)\n",
                encoding="utf-8",
            )
            write_ldd_json(
                proj,
                {
                    "hostCommand": "python3 worker.py",
                    "bindings": [
                        {"lean": "Strict.Rules.isPos", "host": "is_pos", "source": "worker.py"},
                        {"lean": "Strict.Rules.double", "host": "double", "source": "worker.py"},
                    ],
                },
            )

            (proj / "mode.txt").write_text("ok\n", encoding="utf-8")
            res_ok = run_cmd([str(LDD_BIN), "verify", "--cases", "60"], cwd=proj)
            self.assertEqual(res_ok.returncode, 0, res_ok.stderr + res_ok.stdout)

            (proj / "mode.txt").write_text("int_for_bool\n", encoding="utf-8")
            res_bool = run_cmd([str(LDD_BIN), "verify", "--cases", "60", "--skip-audit"], cwd=proj)
            self.assertNotEqual(res_bool.returncode, 0, "host 1/0 must not pass for Lean true/false")
            self.assertIn("MISMATCH in Strict.Rules.isPos", res_bool.stderr)
            self.assertIn("JSON types differ", res_bool.stderr)

            (proj / "mode.txt").write_text("float_for_int\n", encoding="utf-8")
            res_float = run_cmd([str(LDD_BIN), "verify", "--cases", "60", "--skip-audit"], cwd=proj)
            self.assertNotEqual(res_float.returncode, 0, "host 2.0 must not pass for Lean Int 2")
            self.assertIn("MISMATCH in Strict.Rules.double", res_float.stderr)
            self.assertIn("JSON types differ", res_float.stderr)

    def test_ts_undefined_return_stderr_flood_and_partial_stdout(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "opt_app"
            scaffold_formal(
                proj,
                "Opt",
                "Find",
                "namespace Opt.Find\n"
                "def pick (x : Nat) : Option Nat := if x > 5 then some x else none\n"
                "theorem pick_small (x : Nat) (h : x ≤ 5) : pick x = none := by\n"
                "  unfold pick\n"
                "  split\n"
                "  · omega\n"
                "  · rfl\n"
                "end Opt.Find\n",
            )
            (proj / "src").mkdir(parents=True)
            # Returns `undefined` for none, floods stderr (>> 64KB pipe buffer), and writes partial
            # stdout lines without a trailing newline: all three used to crash or hang `ldd verify`.
            (proj / "src" / "pick.ts").write_text(
                "export function pick(x) {\n"
                "  process.stdout.write('noise-without-newline ');\n"
                "  console.error('e'.repeat(2048));\n"
                "  if (x > 5) return x;\n"
                "}\n",
                encoding="utf-8",
            )
            write_ldd_json(proj, {"bindings": [{"lean": "Opt.Find.pick", "host": "src/pick.ts#pick"}]})
            res = run_cmd([str(LDD_BIN), "verify", "--cases", "200"], cwd=proj)
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            self.assertIn("200/200 cases", res.stdout)

    def test_ts_infinite_loop_mutant_killed_by_timeout(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "loop_app"
            scaffold_formal(
                proj,
                "Loop",
                "Sum",
                "namespace Loop.Sum\n"
                "def sumTo (n : Nat) : Nat := n * (n + 1) / 2\n"
                "theorem sumTo_nonneg (n : Nat) : 0 ≤ sumTo n := Nat.zero_le _\n"
                "end Loop.Sum\n",
            )
            (proj / "src").mkdir(parents=True)
            ts_src = (
                "export function sumTo(n) {\n"
                "  let total = 0;\n"
                "  let i = n;\n"
                "  while (i > 0) {\n"
                "    total = total + i;\n"
                "    i = i - 1;\n"
                "  }\n"
                "  return total;\n"
                "}\n"
            )
            ts_path = proj / "src" / "sum.ts"
            ts_path.write_text(ts_src, encoding="utf-8")
            write_ldd_json(proj, {"bindings": [{"lean": "Loop.Sum.sumTo", "host": "src/sum.ts#sumTo"}]})
            res = run_cmd([str(LDD_BIN), "verify", "--cases", "60", "--mutate", "--timeout", "1"], cwd=proj)
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            self.assertIn("via timeout", res.stdout)
            self.assertIn("via mismatch", res.stdout)
            self.assertEqual(ts_path.read_text(encoding="utf-8"), ts_src)
            self.assertEqual(list((proj / "src").glob(".ldd_mutant_*")), [])

    def test_update_lock_refuses_to_write_on_failed_audit(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "lock_app"
            scaffold_formal(
                proj,
                "Lock",
                "Bad",
                "namespace Lock.Bad\n"
                "def f (x : Int) : Int := x\n"
                "theorem bad (x : Int) : f x = x + 1 := by sorry\n"
                "end Lock.Bad\n",
            )
            write_ldd_json(proj, {"bindings": []})
            res = run_cmd([str(LDD_BIN), "verify", "--update-lock"], cwd=proj)
            self.assertNotEqual(res.returncode, 0, res.stderr + res.stdout)
            self.assertIn("Refusing to update theorem lockfile", res.stderr)
            self.assertFalse((proj / "formal" / "theorems.lock.json").exists())

    def test_sample_json_routes_audit_warnings_to_stderr(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "sub_app"
            scaffold_formal(
                proj,
                "Sub",
                "Calc",
                "namespace Sub.Calc\n"
                "def remaining (total used : Nat) : Nat := total - used\n"
                "theorem remaining_le (total used : Nat) : remaining total used ≤ total := by\n"
                "  unfold remaining; omega\n"
                "end Sub.Calc\n",
            )
            write_ldd_json(proj, {"bindings": []})
            res = run_cmd(
                [str(LDD_BIN), "sample", "--fn", "Sub.Calc.remaining", "--json", "--count", "3"], cwd=proj
            )
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            self.assertEqual(len(json.loads(res.stdout)), 3)
            self.assertIn("[WARN:nat_saturating_sub]", res.stderr)

    def test_extends_structure_reflects_as_flat_json(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "ext_app"
            scaffold_formal(
                proj,
                "Ext",
                "Shapes",
                "namespace Ext.Shapes\n"
                "structure Base where\n"
                "  a : Nat\n"
                "structure Wide extends Base where\n"
                "  b : Nat\n"
                "def total (w : Wide) : Nat := w.a + w.b\n"
                "theorem total_ge_b (w : Wide) : w.b ≤ total w := by\n"
                "  unfold total; omega\n"
                "end Ext.Shapes\n",
            )
            write_ldd_json(proj, {"bindings": []})
            res = run_cmd(
                [
                    str(LDD_BIN),
                    "sample",
                    "--fn",
                    "Ext.Shapes.total",
                    "--json",
                    "--input",
                    json.dumps({"a": 2, "b": 3}),
                ],
                cwd=proj,
            )
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            self.assertEqual(json.loads(res.stdout)[0]["output"], 5)

    def test_bin_ldd_works_via_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir()
            abs_link = bin_dir / "ldd-abs"
            abs_link.symlink_to(LDD_BIN)
            res_abs = run_cmd([str(abs_link), "--help"], cwd=Path(tmp))
            self.assertEqual(res_abs.returncode, 0, res_abs.stderr + res_abs.stdout)
            self.assertIn("Lean-Driven Development", res_abs.stdout)

            rel_link = bin_dir / "ldd-rel"
            rel_link.symlink_to(os.path.relpath(LDD_BIN, bin_dir.resolve()))
            res_rel = run_cmd([str(rel_link), "--help"], cwd=Path(tmp))
            self.assertEqual(res_rel.returncode, 0, res_rel.stderr + res_rel.stdout)
            self.assertIn("Lean-Driven Development", res_rel.stdout)

    def test_ci_env_forbids_shortcuts(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "ci_app"
            proj.mkdir()
            (proj / "ldd.json").write_text('{"bindings": []}\n', encoding="utf-8")
            for bad_args, expected_msg in [
                (["--skip-audit"], "--skip-audit"),
                (["--update-lock"], "--update-lock"),
                (["--case", "1"], "--case"),
                (["--cases", "50"], "--cases 50"),
            ]:
                res = run_cmd(
                    [str(LDD_BIN), "verify", *bad_args],
                    cwd=proj,
                    extra_env={"CI": "true"},
                )
                self.assertNotEqual(res.returncode, 0, f"{bad_args} must fail when CI=true")
                self.assertIn(expected_msg, res.stderr)

    def test_per_binding_theorem_coverage_and_expr_hash(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "cov_app"
            scaffold_formal(
                proj,
                "Cov",
                "ModA",
                "namespace Cov.ModA\n"
                "def inc (x : Int) : Int := x + 1\n"
                "theorem inc_gt (x : Int) : inc x > x := by unfold inc; omega\n"
                "end Cov.ModA\n",
            )
            mod_b = proj / "formal" / "Cov" / "ModB.lean"
            mod_b.write_text(
                "namespace Cov.ModB\n"
                "def dec (x : Int) : Int := x - 1\n"
                "end Cov.ModB\n",
                encoding="utf-8",
            )
            (proj / "src").mkdir(parents=True)
            (proj / "src" / "ops.ts").write_text(
                "export function inc(x) { return x + 1; }\n"
                "export function dec(x) { return x - 1; }\n",
                encoding="utf-8",
            )
            write_ldd_json(
                proj,
                {
                    "bindings": [
                        {"lean": "Cov.ModA.inc", "host": "src/ops.ts#inc"},
                        {"lean": "Cov.ModB.dec", "host": "src/ops.ts#dec"},
                    ]
                },
            )

            # 1. ModB has no theorems -> fails with unproven_binding even though ModA has a theorem
            res_unproven = run_cmd([str(LDD_BIN), "verify", "--cases", "50"], cwd=proj)
            self.assertNotEqual(res_unproven.returncode, 0)
            self.assertIn("unproven_binding", res_unproven.stderr)
            self.assertIn("Cov.ModB.dec", res_unproven.stderr)

            # 2. Disconnected stdlib theorem in ModB still fails unproven_binding
            mod_b.write_text(
                "namespace Cov.ModB\n"
                "def dec (x : Int) : Int := x - 1\n"
                "theorem stdlib_only (n : Nat) : n + 0 = n := Nat.add_zero n\n"
                "end Cov.ModB\n",
                encoding="utf-8",
            )
            res_disconnected = run_cmd([str(LDD_BIN), "verify", "--cases", "50"], cwd=proj)
            self.assertNotEqual(res_disconnected.returncode, 0)
            self.assertIn("unproven_binding", res_disconnected.stderr)

            # 3. Real theorem about dec passes and auto-creates lockfile with exprHash
            mod_b.write_text(
                "namespace Cov.ModB\n"
                "def myConst : Int := 1\n"
                "def dec (x : Int) : Int := x - myConst\n"
                "theorem dec_lt (x : Int) : dec x < x := by unfold dec myConst; omega\n"
                "end Cov.ModB\n",
                encoding="utf-8",
            )
            res_ok = run_cmd([str(LDD_BIN), "verify", "--cases", "50"], cwd=proj)
            self.assertEqual(res_ok.returncode, 0, res_ok.stderr + res_ok.stdout)
            lock_data = json.loads((proj / "formal" / "theorems.lock.json").read_text(encoding="utf-8"))
            by_name = {t["name"]: t for t in lock_data["theorems"]}
            self.assertIn("exprHash", by_name["Cov.ModB.dec_lt"])

            # 4. Elaborated AST hash catches ambient/expression change even if pretty-printed `type` matches
            by_name["Cov.ModB.dec_lt"]["exprHash"] = "0" * 32
            (proj / "formal" / "theorems.lock.json").write_text(
                json.dumps(lock_data, indent=2) + "\n", encoding="utf-8"
            )
            res_hash_mismatch = run_cmd([str(LDD_BIN), "verify", "--cases", "50"], cwd=proj)
            self.assertNotEqual(res_hash_mismatch.returncode, 0)
            self.assertIn("elaborated expression changed", res_hash_mismatch.stderr)

    def test_fuzzer_anti_aliasing_template_literals_and_codegen_idents(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location("ldd_mod", SKILL_SCRIPTS / "ldd.py")
        ldd_mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(ldd_mod)

        # 1. Anti-diagonal pairing on 2-Bool struct generates all 4 combinations
        struct_schema = {
            "kind": "struct",
            "name": "Flags",
            "fields": [
                {"name": "a", "type": {"kind": "bool"}},
                {"name": "b", "type": {"kind": "bool"}},
            ],
        }
        combos = {
            (row["a"], row["b"])
            for row in ldd_mod.boundary_values_for_type(struct_schema, [0, 1], [0, 1], [])
        }
        self.assertEqual(combos, {(False, False), (True, False), (False, True), (True, True)})

        # 2. Multi-line JS/TS backtick template literals are not treated as executable code
        ts_src = (
            "export function msg(x: number): string {\n"
            "  const banner = `hello\n"
            "  a + b === true && c <= d\n"
            "  world`;\n"
            "  if (x > 0) return banner;\n"
            "  return '';\n"
            "}\n"
        )
        spans_text = "\n".join(s[3] for s in ldd_mod.extract_executable_spans(ts_src, ".ts"))
        self.assertNotIn("a + b === true", spans_text)
        self.assertIn("x > 0", spans_text)

        # 3. Collision-free safe_ident & guillemet field codegen
        self.assertNotEqual(ldd_mod.safe_ident("Foo.Bar"), ldd_mod.safe_ident("Foo_Bar"))
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "guillemet_app"
            scaffold_formal(
                proj,
                "Guil",
                "Fields",
                "namespace Guil.Fields\n"
                "structure Box where\n"
                "  «match» : Nat\n"
                "def readMatch (b : Box) : Nat := b.«match»\n"
                "theorem readMatch_nonneg (b : Box) : 0 ≤ readMatch b := Nat.zero_le _\n"
                "end Guil.Fields\n",
            )
            write_ldd_json(proj, {"bindings": []})
            res = run_cmd(
                [
                    str(LDD_BIN),
                    "sample",
                    "--fn",
                    "Guil.Fields.readMatch",
                    "--json",
                    "--input",
                    json.dumps({"match": 42}),
                ],
                cwd=proj,
            )
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            self.assertEqual(json.loads(res.stdout)[0]["output"], 42)

    def test_self_contained_skill_bundle_works_standalone(self):
        with tempfile.TemporaryDirectory() as tmp:
            installed_skill = Path(tmp) / "installed_skill"
            shutil.copytree(SKILL_DIR, installed_skill, ignore=shutil.ignore_patterns("__pycache__"))
            solo_ldd = installed_skill / "scripts" / "ldd"
            self.assertTrue(solo_ldd.exists())

            proj = Path(tmp) / "solo_proj"
            proj.mkdir()
            res_init = run_cmd([str(solo_ldd), "init", "--example", "typescript", "--project-name", "SoloApp"], cwd=proj)
            self.assertEqual(res_init.returncode, 0, res_init.stderr + res_init.stdout)

            res_sample = run_cmd([str(solo_ldd), "sample", "--count", "4"], cwd=proj)
            self.assertEqual(res_sample.returncode, 0, res_sample.stderr + res_sample.stdout)

            res_verify = run_cmd([str(solo_ldd), "verify", "--cases", "50"], cwd=proj)
            self.assertEqual(res_verify.returncode, 0, res_verify.stderr + res_verify.stdout)
            self.assertIn("50/50 cases", res_verify.stdout)

    def test_update_lock_preserves_unchanged_entries_and_supports_scoping(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "scoped_lock_app"
            mod_a = scaffold_formal(
                proj,
                "Scoped",
                "ModA",
                "namespace Scoped.ModA\n"
                "def incA (x : Int) : Int := x + 1\n"
                "theorem thm_a (x : Int) : incA x > x := by unfold incA; omega\n"
                "end Scoped.ModA\n",
            )
            mod_b = proj / "formal" / "Scoped" / "ModB.lean"
            mod_b.write_text(
                "namespace Scoped.ModB\n"
                "def decB (x : Int) : Int := x - 1\n"
                "theorem thm_b (x : Int) : decB x < x := by unfold decB; omega\n"
                "end Scoped.ModB\n",
                encoding="utf-8",
            )
            write_ldd_json(proj, {"bindings": []})

            # Legacy lockfile WITHOUT exprHash on either theorem
            legacy_a = {
                "name": "Scoped.ModA.thm_a",
                "type": "∀ (x : Int), GT.gt (Scoped.ModA.incA x) x",
                "axioms": ["propext"],
            }
            legacy_b = {
                "name": "Scoped.ModB.thm_b",
                "type": "∀ (x : Int), Int.instLTInt.lt (Scoped.ModB.decB x) x",
                "axioms": ["propext"],
            }
            lock_path = proj / "formal" / "theorems.lock.json"
            lock_path.write_text(
                json.dumps(
                    {
                        "schemaVersion": 1,
                        "modules": ["Scoped.ModA", "Scoped.ModB"],
                        "theorems": [legacy_a, legacy_b],
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )

            # 1. Change ONLY ModB.thm_b: verify fails and suggests the exact scoped command
            mod_b.write_text(
                "namespace Scoped.ModB\n"
                "def decB (x : Int) : Int := x - 1\n"
                "theorem thm_b (x : Int) : decB x ≤ x := by unfold decB; omega\n"
                "end Scoped.ModB\n",
                encoding="utf-8",
            )
            res_fail = run_cmd([str(LDD_BIN), "verify", "--cases", "50"], cwd=proj)
            self.assertNotEqual(res_fail.returncode, 0)
            self.assertIn("ldd verify --update-lock Scoped.ModB.thm_b", res_fail.stderr)

            # 2. Also change ModA.thm_a: scoped `--update-lock Scoped.ModB.thm_b` must refuse and NOT touch disk
            mod_a.write_text(
                "namespace Scoped.ModA\n"
                "def incA (x : Int) : Int := x + 1\n"
                "theorem thm_a (x : Int) : incA x ≥ x := by unfold incA; omega\n"
                "end Scoped.ModA\n",
                encoding="utf-8",
            )
            lock_before = lock_path.read_text(encoding="utf-8")
            res_refused = run_cmd(
                [str(LDD_BIN), "verify", "--cases", "50", "--update-lock", "Scoped.ModB.thm_b"],
                cwd=proj,
            )
            self.assertNotEqual(res_refused.returncode, 0)
            self.assertIn("Scoped.ModA.thm_a", res_refused.stderr)
            self.assertIn("outside --update-lock scope", res_refused.stderr)
            self.assertEqual(lock_path.read_text(encoding="utf-8"), lock_before)

            # 3. Revert ModA; unknown target must fail cleanly without touching lockfile
            mod_a.write_text(
                "namespace Scoped.ModA\n"
                "def incA (x : Int) : Int := x + 1\n"
                "theorem thm_a (x : Int) : incA x > x := by unfold incA; omega\n"
                "end Scoped.ModA\n",
                encoding="utf-8",
            )
            res_typo = run_cmd(
                [str(LDD_BIN), "verify", "--cases", "50", "--update-lock", "Scoped.DoesNotExist"],
                cwd=proj,
            )
            self.assertNotEqual(res_typo.returncode, 0)
            self.assertIn("matched no locked or current theorems", res_typo.stderr)
            self.assertEqual(lock_path.read_text(encoding="utf-8"), lock_before)

            # 4. Scoped `--update-lock Scoped.ModB.thm_b` updates ONLY thm_b and preserves legacy_a verbatim
            res_scoped = run_cmd(
                [str(LDD_BIN), "verify", "--cases", "50", "--update-lock", "Scoped.ModB.thm_b"],
                cwd=proj,
            )
            self.assertEqual(res_scoped.returncode, 0, res_scoped.stderr + res_scoped.stdout)
            self.assertIn("1 updated", res_scoped.stdout)
            self.assertIn("1 unchanged preserved", res_scoped.stdout)
            after_scoped = json.loads(lock_path.read_text(encoding="utf-8"))
            by_name = {t["name"]: t for t in after_scoped["theorems"]}
            self.assertEqual(by_name["Scoped.ModA.thm_a"], legacy_a)
            self.assertNotIn("exprHash", by_name["Scoped.ModA.thm_a"])
            self.assertIn("exprHash", by_name["Scoped.ModB.thm_b"])

            # 5. Bare `--update-lock` also preserves unchanged legacy_a verbatim without backfilling exprHash
            mod_b.write_text(
                "namespace Scoped.ModB\n"
                "def decB (x : Int) : Int := x - 2\n"
                "theorem thm_b (x : Int) : decB x < x := by unfold decB; omega\n"
                "end Scoped.ModB\n",
                encoding="utf-8",
            )
            res_bare = run_cmd([str(LDD_BIN), "verify", "--cases", "50", "--update-lock"], cwd=proj)
            self.assertEqual(res_bare.returncode, 0, res_bare.stderr + res_bare.stdout)
            self.assertIn("1 updated", res_bare.stdout)
            self.assertIn("1 unchanged preserved", res_bare.stdout)
            after_bare = json.loads(lock_path.read_text(encoding="utf-8"))
            by_name_bare = {t["name"]: t for t in after_bare["theorems"]}
            self.assertEqual(by_name_bare["Scoped.ModA.thm_a"], legacy_a)
            self.assertNotIn("exprHash", by_name_bare["Scoped.ModA.thm_a"])

    def test_out_of_repo_config_and_formal_dir_leaves_repo_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "clean_repo"
            (repo / "src").mkdir(parents=True)
            (repo / "src" / "discount_policy.ts").write_text(
                (SKILL_SCRIPTS / "templates" / "ExampleHost.ts").read_text(encoding="utf-8"),
                encoding="utf-8",
            )
            ext_dir = Path(tmp) / "external_ldd"
            ext_cfg = ext_dir / "ldd.json"

            res_init = run_cmd(
                [str(LDD_BIN), "init", "--config", str(ext_cfg), "--project-name", "ExtApp"],
                cwd=repo,
            )
            self.assertEqual(res_init.returncode, 0, res_init.stderr + res_init.stdout)
            self.assertTrue(ext_cfg.exists())
            self.assertEqual([p.name for p in repo.iterdir()], ["src"])
            cfg_data = json.loads(ext_cfg.read_text(encoding="utf-8"))
            self.assertEqual(Path(cfg_data["formalDir"]).resolve(), (ext_dir / "formal").resolve())

            spec_src = (SKILL_SCRIPTS / "templates" / "ExampleSpec.lean").read_text(encoding="utf-8").replace(
                "__PROJECT_NAMESPACE__", "ExtApp"
            )
            spec_path = ext_dir / "formal" / "ExtApp" / "DiscountPolicy.lean"
            spec_path.parent.mkdir(parents=True, exist_ok=True)
            spec_path.write_text(spec_src, encoding="utf-8")

            res_sample = run_cmd(
                [
                    str(LDD_BIN),
                    "sample",
                    "--config",
                    str(ext_cfg),
                    "--fn",
                    "ExtApp.DiscountPolicy.evaluateDiscount",
                    "--json",
                    "--count",
                    "3",
                ],
                cwd=repo,
            )
            self.assertEqual(res_sample.returncode, 0, res_sample.stderr + res_sample.stdout)
            self.assertEqual(len(json.loads(res_sample.stdout)), 3)

            cfg_data["bindings"] = [
                {
                    "lean": "ExtApp.DiscountPolicy.evaluateDiscount",
                    "host": "src/discount_policy.ts#evaluateDiscount",
                }
            ]
            ext_cfg.write_text(json.dumps(cfg_data, indent=2) + "\n", encoding="utf-8")

            res_verify = run_cmd(
                [str(LDD_BIN), "verify", "--cases", "50", "--mutate"],
                cwd=repo,
                extra_env={"LDD_CONFIG": str(ext_cfg)},
            )
            self.assertEqual(res_verify.returncode, 0, res_verify.stderr + res_verify.stdout)
            self.assertIn("50/50 cases", res_verify.stdout)
            self.assertTrue((ext_dir / "formal" / "theorems.lock.json").exists())
            self.assertFalse((repo / "formal").exists())
            self.assertFalse((repo / "ldd.json").exists())
            self.assertEqual([p.name for p in repo.iterdir()], ["src"])

    def test_mutate_scopes_to_bound_fns_and_reports_unbound_exports_and_call_sites(self):
        with tempfile.TemporaryDirectory() as tmp:
            proj = Path(tmp) / "seam_app"
            scaffold_formal(
                proj,
                "Seam",
                "Rates",
                "namespace Seam.Rates\n"
                "def rateToStore (x : Int) : Int := (if x < 0 then 0 else x + 1) * 10\n"
                "theorem rateToStore_nonneg (x : Int) : 0 ≤ rateToStore x := by\n"
                "  unfold rateToStore; split <;> omega\n"
                "end Seam.Rates\n",
            )
            (proj / "src").mkdir(parents=True)
            (proj / "src" / "rates.ts").write_text(
                "function clampRate(x: number): number {\n"
                "  return x < 0 ? 0 : x + 1;\n"
                "}\n\n"
                "export function rateToStore(x: number): number {\n"
                "  return clampRate(x) * 10;\n"
                "}\n\n"
                "export function rateThousandths(x: number): number {\n"
                "  return x * 1000 + 1;\n"
                "}\n",
                encoding="utf-8",
            )
            (proj / "src" / "checkout.ts").write_text(
                "import { rateToStore } from './rates.ts';\n\n"
                "export function saveRate(rawRate: number): number {\n"
                "  return rateToStore(rawRate);\n"
                "}\n",
                encoding="utf-8",
            )
            write_ldd_json(
                proj,
                {"bindings": [{"lean": "Seam.Rates.rateToStore", "host": "src/rates.ts#rateToStore"}]},
            )

            res = run_cmd(
                [str(LDD_BIN), "verify", "--cases", "100", "--mutate", "--strict-mutate", "--markdown"],
                cwd=proj,
            )
            self.assertEqual(res.returncode, 0, res.stderr + res.stdout)
            self.assertIn("0 survived", res.stdout)
            self.assertIn("[NOTE] Unbound export(s) in src/rates.ts: rateThousandths", res.stdout)
            self.assertIn("[SEAM] Call sites of `rateToStore`: src/checkout.ts:4", res.stdout)
            self.assertIn("#### Seam & Call-Site Audit", res.stdout)
            self.assertIn("- Call sites of `rateToStore`: `src/checkout.ts:4`", res.stdout)


if __name__ == "__main__":
    unittest.main()
