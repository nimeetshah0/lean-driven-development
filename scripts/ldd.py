#!/usr/bin/env python3
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPT_DIR.parent
TEMPLATES_DIR = SCRIPT_DIR / "templates"
AUDIT_SCRIPT = SCRIPT_DIR / "ldd-audit.lean"

INITIAL_VECTORS_NDJSON = (
    '{"id":1,"scenario":"zero_subtotal","op":"evaluateDiscount","input":{"subtotalCents":0,"tier":"standard","couponPercent":20,"hardCapPercent":50},"expected":{"appliedPercent":20,"finalCents":0,"capped":false}}\n'
    '{"id":2,"scenario":"negative_subtotal_clamped","op":"evaluateDiscount","input":{"subtotalCents":-500,"tier":"vip","couponPercent":25,"hardCapPercent":50},"expected":{"appliedPercent":35,"finalCents":0,"capped":false}}\n'
    '{"id":3,"scenario":"zero_hard_cap","op":"evaluateDiscount","input":{"subtotalCents":10000,"tier":"vip","couponPercent":30,"hardCapPercent":0},"expected":{"appliedPercent":0,"finalCents":10000,"capped":true}}\n'
    '{"id":4,"scenario":"vip_hits_cap","op":"evaluateDiscount","input":{"subtotalCents":10000,"tier":"vip","couponPercent":45,"hardCapPercent":50},"expected":{"appliedPercent":50,"finalCents":5000,"capped":true}}\n'
    '{"id":5,"scenario":"standard_under_cap","op":"evaluateDiscount","input":{"subtotalCents":10000,"tier":"standard","couponPercent":25,"hardCapPercent":50},"expected":{"appliedPercent":25,"finalCents":7500,"capped":false}}\n'
    '{"id":6,"scenario":"coupon_over_100_clamped","op":"evaluateDiscount","input":{"subtotalCents":10000,"tier":"standard","couponPercent":150,"hardCapPercent":80},"expected":{"appliedPercent":80,"finalCents":2000,"capped":true}}\n'
)


def fail(msg: str, code: int = 1) -> int:
    print(f"ldd: error: {msg}", file=sys.stderr)
    return code


def resolve_lake_binary(probe_cwd: Optional[Path] = None) -> Optional[str]:
    home = Path.home()
    asdf_dir = Path(os.environ.get("ASDF_DATA_DIR", str(home / ".asdf")))
    candidates: List[Path] = []
    which_lake = shutil.which("lake")
    if which_lake:
        candidates.append(Path(which_lake))
    candidates.extend(
        [
            home / ".elan" / "bin" / "lake",
            Path("/opt/homebrew/bin/lake"),
            Path("/usr/local/bin/lake"),
            asdf_dir / "shims" / "lake",
            home / ".local" / "share" / "mise" / "shims" / "lake",
        ]
    )
    for candidate in candidates:
        if candidate.exists() and os.access(candidate, os.X_OK):
            try:
                res = subprocess.run(
                    [str(candidate), "--version"],
                    cwd=str(probe_cwd) if probe_cwd and probe_cwd.exists() else None,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=10,
                )
                if res.returncode == 0:
                    return str(candidate)
            except (OSError, subprocess.SubprocessError):
                continue
    return None


def detect_lean_toolchain() -> str:
    lean_bin = shutil.which("lean")
    if not lean_bin:
        for p in [
            Path.home() / ".asdf" / "shims" / "lean",
            Path.home() / ".elan" / "bin" / "lean",
        ]:
            if p.exists():
                lean_bin = str(p)
                break
    if lean_bin:
        try:
            res = subprocess.run(
                [lean_bin, "--version"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                timeout=10,
            )
            if res.returncode == 0:
                m = re.search(r"version\s+(\d+\.\d+\.\d+(?:-rc\d+)?)", res.stdout)
                if m:
                    return f"leanprover/lean4:v{m.group(1)}"
        except (OSError, subprocess.SubprocessError):
            pass
    return "leanprover/lean4:v4.36.0"


def load_config(cwd: Path) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    cfg_path = cwd / "ldd.json"
    if not cfg_path.exists():
        return None, f"Missing {cfg_path}. Run `ldd init` or `ldd adopt` first."
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return None, f"Invalid JSON in {cfg_path}: {exc}"
    if not isinstance(data, dict):
        return None, f"{cfg_path} must be a JSON object."
    if data.get("schemaVersion") != 1:
        return None, f"Unsupported schemaVersion in {cfg_path}: expected 1, got {data.get('schemaVersion')!r}"
    return data, None


def write_file_safe(path: Path, content: str, force: bool) -> None:
    if path.exists() and not force:
        raise FileExistsError(f"Refusing to overwrite existing file: {path} (pass --force to overwrite)")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def sanitize_namespace(name: str) -> str:
    parts = re.split(r"[^A-Za-z0-9]+", name.strip())
    cleaned = "".join(p[:1].upper() + p[1:] for p in parts if p)
    if not cleaned or cleaned[0].isdigit():
        return "AppFormal"
    return cleaned


def check_toolchain_sync(cwd: Path, cfg: Dict[str, Any]) -> Tuple[bool, str]:
    sync_cfg = cfg.get("toolchainSync") or {}
    if not sync_cfg.get("enabled"):
        return True, "toolchainSync disabled"
    formal_dir = cwd / cfg.get("formalDir", "formal")
    tc_path = formal_dir / "lean-toolchain"
    tv_path = cwd / sync_cfg.get("toolVersions", ".tool-versions")
    if not tc_path.exists():
        return False, f"Missing {tc_path}"
    if not tv_path.exists():
        return False, f"Missing {tv_path}"
    tc_raw = tc_path.read_text(encoding="utf-8").strip()
    m = re.match(r"^leanprover/lean4:v?(\S+)$", tc_raw)
    if not m:
        return False, f"Invalid formal/lean-toolchain: {tc_raw!r}"
    tc_ver = m.group(1)
    tv_ver = None
    for line in tv_path.read_text(encoding="utf-8").splitlines():
        stripped = line.split("#", 1)[0].strip()
        parts = stripped.split()
        if len(parts) >= 2 and parts[0] == "lean4":
            tv_ver = parts[1]
            break
    if tv_ver is None:
        return False, f"No `lean4 <version>` entry found in {tv_path}"
    if tv_ver != tc_ver:
        return False, f".tool-versions lean4 ({tv_ver}) != formal/lean-toolchain ({tc_ver})"
    return True, f"synced at {tc_ver}"


def cmd_init(args: argparse.Namespace) -> int:
    cwd = Path.cwd()
    ns = sanitize_namespace(args.project_name or cwd.name)
    lang = args.lang
    toolchain = detect_lean_toolchain()

    lakefile_toml = (
        f'name = "{ns.lower()}"\n'
        f"defaultTargets = [\"oracle\"]\n\n"
        f"[[lean_lib]]\n"
        f'name = "StrictJson"\n\n'
        f"[[lean_lib]]\n"
        f'name = "{ns}"\n\n'
        f"[[lean_exe]]\n"
        f'name = "oracle"\n'
        f'root = "Oracle"\n'
    )

    spec_src = (TEMPLATES_DIR / "ExampleSpec.lean").read_text(encoding="utf-8").replace("__PROJECT_NAMESPACE__", ns)
    oracle_src = (TEMPLATES_DIR / "ExampleOracle.lean").read_text(encoding="utf-8").replace("__PROJECT_NAMESPACE__", ns)
    strict_json_src = (TEMPLATES_DIR / "StrictJson.lean").read_text(encoding="utf-8")

    if lang == "typescript":
        verify_cmd = "node formal/ts_verify.mjs"
        live_verify_cmd = "node formal/ts_verify.mjs --live"
        runner_path = cwd / "formal" / "ts_verify.mjs"
        runner_src = (TEMPLATES_DIR / "ts_verify.mjs").read_text(encoding="utf-8")
    else:
        verify_cmd = "mix run --no-start formal/elixir_verify.exs"
        live_verify_cmd = "mix run --no-start formal/elixir_verify.exs --live"
        runner_path = cwd / "formal" / "elixir_verify.exs"
        runner_src = (TEMPLATES_DIR / "elixir_verify.exs").read_text(encoding="utf-8")

    ldd_cfg = {
        "schemaVersion": 1,
        "formalDir": "formal",
        "auditModules": [f"{ns}.DiscountPolicy"],
        "lockFile": "formal/theorems.lock.json",
        "vectorsFile": "formal/vectors.ndjson",
        "verifyCommand": verify_cmd,
        "liveVerifyCommand": live_verify_cmd,
        "toolchainSync": {"enabled": False, "toolVersions": ".tool-versions"},
        "modules": [],
    }

    planned: List[Tuple[Path, str]] = [
        (cwd / "ldd.json", json.dumps(ldd_cfg, indent=2) + "\n"),
        (cwd / "formal" / "lean-toolchain", toolchain + "\n"),
        (cwd / "formal" / "lakefile.toml", lakefile_toml),
        (cwd / "formal" / "StrictJson.lean", strict_json_src),
        (cwd / "formal" / ns / "DiscountPolicy.lean", spec_src),
        (cwd / "formal" / "Oracle.lean", oracle_src),
        (cwd / "formal" / "vectors.ndjson", INITIAL_VECTORS_NDJSON),
        (runner_path, runner_src),
    ]

    if not args.force:
        conflicts = [str(p) for p, _ in planned if p.exists()]
        if conflicts:
            return fail(
                "Refusing to overwrite existing files without --force:\n  - "
                + "\n  - ".join(conflicts)
            )

    for path, content in planned:
        write_file_safe(path, content, force=args.force)

    gitattr = cwd / ".gitattributes"
    attr_line = "formal/vectors.ndjson linguist-generated=true\n"
    if gitattr.exists():
        existing = gitattr.read_text(encoding="utf-8")
        if "formal/vectors.ndjson" not in existing:
            if existing and not existing.endswith("\n"):
                existing += "\n"
            gitattr.write_text(existing + attr_line, encoding="utf-8")
    else:
        gitattr.write_text(attr_line, encoding="utf-8")

    print(f"Initialized LDD ({lang}, namespace={ns}, toolchain={toolchain}).")
    print("Next steps:")
    print("  1. Build Lean oracle:   cd formal && lake build")
    print("  2. Create theorem lock: ldd audit --update-lock")
    print("  3. Run zero-Lean check: ldd verify")
    print("  4. Run live fuzz check: ldd verify --live")
    return 0


def discover_lean_modules(formal_dir: Path) -> List[str]:
    mods: List[str] = []
    if not formal_dir.exists():
        return mods
    for lean_file in sorted(formal_dir.rglob("*.lean")):
        if ".lake" in lean_file.parts:
            continue
        rel = lean_file.relative_to(formal_dir)
        if len(rel.parts) == 1 and rel.stem in {"Oracle", "StrictJson", "Main"}:
            continue
        if len(rel.parts) == 1 and (formal_dir / rel.stem).is_dir():
            # Top-level barrel file like Badgy.lean
            continue
        mods.append(".".join(rel.with_suffix("").parts))
    return mods


def cmd_adopt(args: argparse.Namespace) -> int:
    cwd = Path.cwd()
    cfg_path = cwd / "ldd.json"
    if cfg_path.exists() and not args.force:
        return fail(f"{cfg_path} already exists (pass --force to overwrite).")

    formal_dir = cwd / args.formal_dir
    if not formal_dir.exists():
        return fail(f"Formal directory {formal_dir} does not exist. Use `ldd init` for greenfield setup.")

    audit_modules = args.audit_modules or discover_lean_modules(formal_dir)
    if not audit_modules:
        return fail(f"Could not detect Lean spec modules under {formal_dir}. Pass --audit-modules.")

    verify_cmd = args.verify_cmd
    live_verify_cmd = args.live_verify_cmd
    if (cwd / "package.json").exists():
        pkg = json.loads((cwd / "package.json").read_text(encoding="utf-8"))
        scripts = pkg.get("scripts", {})
        if not live_verify_cmd and "verify:formal" in scripts:
            live_verify_cmd = "pnpm run verify:formal"
        if not verify_cmd and (cwd / "scripts" / "lean-conformance.test.mjs").exists():
            verify_cmd = "node scripts/lean-conformance.test.mjs"
    if not verify_cmd and (cwd / "mix.exs").exists():
        verify_cmd = "mix run --no-start formal/elixir_verify.exs"
        live_verify_cmd = live_verify_cmd or "mix run --no-start formal/elixir_verify.exs --live"

    if not verify_cmd:
        return fail("Could not auto-detect --verify-cmd. Pass --verify-cmd explicitly.")

    vectors_file = "formal/vectors.ndjson"
    if (formal_dir / "golden-vectors.json").exists() and not (formal_dir / "vectors.ndjson").exists():
        vectors_file = "formal/golden-vectors.json"

    toolchain_sync = {
        "enabled": bool(args.toolchain_sync or (cwd / ".tool-versions").exists()),
        "toolVersions": ".tool-versions",
    }

    cfg = {
        "schemaVersion": 1,
        "formalDir": args.formal_dir,
        "auditModules": audit_modules,
        "lockFile": f"{args.formal_dir}/theorems.lock.json",
        "vectorsFile": vectors_file,
        "verifyCommand": verify_cmd,
        "liveVerifyCommand": live_verify_cmd or verify_cmd,
        "toolchainSync": toolchain_sync,
        "modules": [],
    }

    write_file_safe(cfg_path, json.dumps(cfg, indent=2) + "\n", force=True)
    print(f"Created {cfg_path} (non-destructive brownfield adoption).")
    print(f"  auditModules: {audit_modules}")
    print(f"  verifyCommand: {cfg['verifyCommand']}")
    print(f"  liveVerifyCommand: {cfg['liveVerifyCommand']}")
    print("Next: run `ldd audit --update-lock` and `ldd doctor`.")
    return 0


def run_kernel_audit(cwd: Path, cfg: Dict[str, Any], lake_bin: str) -> Tuple[int, Optional[Dict[str, Any]], str]:
    formal_dir = cwd / cfg.get("formalDir", "formal")
    modules = cfg.get("auditModules") or []
    if not modules:
        return 1, None, "No auditModules configured in ldd.json."

    build_res = subprocess.run(
        [lake_bin, "build"],
        cwd=str(formal_dir),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    if build_res.returncode != 0:
        return build_res.returncode, None, f"`lake build` failed:\n{build_res.stdout}"

    audit_res = subprocess.run(
        [lake_bin, "env", "lean", "--run", str(AUDIT_SCRIPT), "--", *modules],
        cwd=str(formal_dir),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    raw_out = audit_res.stdout.strip()
    if not raw_out:
        return 1, None, f"ldd-audit produced no output. stderr:\n{audit_res.stderr}"

    last_line = raw_out.splitlines()[-1]
    try:
        report = json.loads(last_line)
    except json.JSONDecodeError as exc:
        return 1, None, f"Could not parse ldd-audit JSON ({exc}):\n{raw_out}\n{audit_res.stderr}"
    return audit_res.returncode, report, audit_res.stderr


def check_or_update_lock(
    cwd: Path, cfg: Dict[str, Any], report: Dict[str, Any], update_lock: bool
) -> Tuple[bool, List[str]]:
    lock_rel = cfg.get("lockFile", "formal/theorems.lock.json")
    lock_path = cwd / lock_rel
    current_map = {t["name"]: t["type"] for t in report.get("theorems", [])}

    if update_lock:
        lock_doc = {
            "schemaVersion": 1,
            "modules": report.get("modules", []),
            "theorems": report.get("theorems", []),
        }
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_path.write_text(json.dumps(lock_doc, indent=2) + "\n", encoding="utf-8")
        return True, []

    if not lock_path.exists():
        return True, []

    try:
        lock_doc = json.loads(lock_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return False, [f"Invalid JSON in {lock_path}: {exc}"]

    diffs: List[str] = []
    for entry in lock_doc.get("theorems", []):
        name = entry.get("name")
        old_type = entry.get("type")
        if name not in current_map:
            diffs.append(f"Locked theorem removed or renamed: {name}")
        elif current_map[name] != old_type:
            diffs.append(
                f"Locked theorem signature changed: {name}\n  expected: {old_type}\n  actual:   {current_map[name]}"
            )
    return len(diffs) == 0, diffs


def cmd_audit(args: argparse.Namespace) -> int:
    cwd = Path.cwd()
    cfg, err = load_config(cwd)
    if err or cfg is None:
        return fail(err or "Failed to load ldd.json")

    lake_bin = resolve_lake_binary(cwd / cfg.get("formalDir", "formal") if cfg else cwd)
    if not lake_bin:
        return fail("Lean 4 `lake` binary not found in PATH, ~/.asdf/shims, ~/.elan/bin, or mise shims.")

    rc, report, stderr = run_kernel_audit(cwd, cfg, lake_bin)
    if report is None:
        return fail(stderr)

    lock_ok, lock_diffs = check_or_update_lock(cwd, cfg, report, update_lock=args.update_lock)
    overall_ok = bool(report.get("ok")) and lock_ok

    if args.json:
        out = dict(report)
        out["lockOk"] = lock_ok
        out["lockDiffs"] = lock_diffs
        out["ok"] = overall_ok
        print(json.dumps(out, indent=2))
        return 0 if overall_ok else 1

    print(f"Kernel audit: {'PASS' if report.get('ok') else 'FAIL'} ({report.get('theoremCount', 0)} theorems across {', '.join(report.get('modules', []))})")
    for v in report.get("violations", []):
        print(f"  [VIOLATION:{v['kind']}] {v['decl']}: {v['detail']}", file=sys.stderr)
    if args.update_lock and report.get("ok"):
        print(f"Updated theorem lockfile: {cfg.get('lockFile', 'formal/theorems.lock.json')}")
    elif not lock_ok:
        print("Theorem lockfile check: FAIL (use `ldd audit --update-lock` if change is intentional)", file=sys.stderr)
        for d in lock_diffs:
            print(f"  {d}", file=sys.stderr)
    elif (cwd / cfg.get("lockFile", "formal/theorems.lock.json")).exists():
        print(f"Theorem lockfile check: PASS ({cfg.get('lockFile', 'formal/theorems.lock.json')})")

    return 0 if overall_ok else 1


def cmd_verify(args: argparse.Namespace) -> int:
    cwd = Path.cwd()
    cfg, err = load_config(cwd)
    if err or cfg is None:
        return fail(err or "Failed to load ldd.json")

    sync_ok, sync_msg = check_toolchain_sync(cwd, cfg)
    if not sync_ok:
        return fail(f"Toolchain sync failed: {sync_msg}")

    if args.live:
        lake_bin = resolve_lake_binary(cwd / cfg.get("formalDir", "formal") if cfg else cwd)
        if not lake_bin:
            return fail("`ldd verify --live` requires Lean 4 `lake`, which was not found.")
        if not args.skip_audit:
            audit_rc = cmd_audit(argparse.Namespace(update_lock=False, json=False))
            if audit_rc != 0:
                return audit_rc
        cmd = cfg.get("liveVerifyCommand") or cfg.get("verifyCommand")
        if not cmd:
            return fail("No liveVerifyCommand or verifyCommand configured in ldd.json.")
        print("Mode: live (Lean kernel audit + differential verification)")
        res = subprocess.run(cmd, cwd=str(cwd), shell=True)
        return res.returncode

    cmd = cfg.get("verifyCommand")
    if not cmd:
        return fail("No verifyCommand configured in ldd.json.")
    print("Mode: vectors-only (no Lean run)")
    res = subprocess.run(cmd, cwd=str(cwd), shell=True)
    return res.returncode


def cmd_doctor(args: argparse.Namespace) -> int:
    cwd = Path.cwd()
    checks: List[Dict[str, Any]] = []

    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    checks.append({"name": "python3", "ok": sys.version_info >= (3, 9), "detail": py_ver})

    lake_bin = resolve_lake_binary()
    lake_detail = "not found (vectors-only mode still works)"
    if lake_bin:
        res = subprocess.run([lake_bin, "--version"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        lake_detail = f"{lake_bin} ({res.stdout.strip()})"
    checks.append({"name": "lake", "ok": lake_bin is not None, "optional": True, "detail": lake_detail})

    cfg, cfg_err = load_config(cwd)
    checks.append({"name": "ldd.json", "ok": cfg is not None, "detail": cfg_err or "schemaVersion=1 valid"})

    if cfg is not None:
        formal_dir = cwd / cfg.get("formalDir", "formal")
        tc_path = formal_dir / "lean-toolchain"
        checks.append({
            "name": "lean-toolchain",
            "ok": tc_path.exists(),
            "detail": tc_path.read_text(encoding="utf-8").strip() if tc_path.exists() else f"missing {tc_path}",
        })
        sync_ok, sync_msg = check_toolchain_sync(cwd, cfg)
        checks.append({"name": "toolchainSync", "ok": sync_ok, "detail": sync_msg})

        vec_path = cwd / cfg.get("vectorsFile", "formal/vectors.ndjson")
        checks.append({"name": "vectorsFile", "ok": vec_path.exists(), "detail": str(vec_path)})

        lock_path = cwd / cfg.get("lockFile", "formal/theorems.lock.json")
        checks.append({
            "name": "lockFile",
            "ok": lock_path.exists(),
            "optional": True,
            "detail": str(lock_path) if lock_path.exists() else "not created yet (run `ldd audit --update-lock`)",
        })

    node_bin = shutil.which("node")
    mix_bin = shutil.which("mix")
    checks.append({
        "name": "hostRuntimes",
        "ok": bool(node_bin or mix_bin),
        "detail": f"node={node_bin or 'none'}, mix={mix_bin or 'none'}",
    })

    required_ok = all(c["ok"] for c in checks if not c.get("optional"))
    if args.json:
        print(json.dumps({"ok": required_ok, "checks": checks}, indent=2))
        return 0 if required_ok else 1

    print(f"LDD Doctor: {'OK' if required_ok else 'ISSUES FOUND'}")
    for c in checks:
        tag = "PASS" if c["ok"] else ("WARN" if c.get("optional") else "FAIL")
        print(f"  [{tag}] {c['name']}: {c['detail']}")
    return 0 if required_ok else 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ldd", description="Lean-Driven Development (LDD) CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Bootstrap a new LDD formal/ workspace")
    p_init.add_argument("--lang", choices=["typescript", "elixir"], required=True)
    p_init.add_argument("--project-name", default=None)
    p_init.add_argument("--force", action="store_true")
    p_init.set_defaults(func=cmd_init)

    p_adopt = sub.add_parser("adopt", help="Create ldd.json for an existing Lean 4 repo without overwriting files")
    p_adopt.add_argument("--formal-dir", default="formal")
    p_adopt.add_argument("--audit-modules", nargs="*", default=None)
    p_adopt.add_argument("--verify-cmd", default=None)
    p_adopt.add_argument("--live-verify-cmd", default=None)
    p_adopt.add_argument("--toolchain-sync", action="store_true")
    p_adopt.add_argument("--force", action="store_true")
    p_adopt.set_defaults(func=cmd_adopt)

    p_audit = sub.add_parser("audit", help="Build Lean modules and run kernel axiom/implemented_by/lockfile audit")
    p_audit.add_argument("--update-lock", action="store_true")
    p_audit.add_argument("--json", action="store_true")
    p_audit.set_defaults(func=cmd_audit)

    p_verify = sub.add_parser("verify", help="Run conformance verification (vectors-only by default, or --live)")
    p_verify.add_argument("--live", action="store_true")
    p_verify.add_argument("--skip-audit", action="store_true")
    p_verify.set_defaults(func=cmd_verify)

    p_doctor = sub.add_parser("doctor", help="Inspect toolchain, manifest, and runtime readiness")
    p_doctor.add_argument("--json", action="store_true")
    p_doctor.set_defaults(func=cmd_doctor)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
