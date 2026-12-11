#!/usr/bin/env python3
from __future__ import annotations

import argparse
import itertools
import json
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
PLUGIN_ROOT = SCRIPT_DIR.parent
TEMPLATES_DIR = SCRIPT_DIR / "templates"
AUDIT_SCRIPT = SCRIPT_DIR / "ldd-audit.lean"
REFLECT_SCRIPT = SCRIPT_DIR / "ldd-reflect.lean"
HOST_TS_SCRIPT = SCRIPT_DIR / "host_ts.mjs"
HOST_ELIXIR_SCRIPT = SCRIPT_DIR / "host_elixir.exs"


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
    cwd_arg = str(probe_cwd) if probe_cwd and probe_cwd.exists() else None
    for candidate in candidates:
        if candidate.exists() and os.access(candidate, os.X_OK):
            try:
                res = subprocess.run(
                    [str(candidate), "--version"],
                    cwd=cwd_arg,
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
            Path.home() / ".elan" / "bin" / "lean",
            Path("/opt/homebrew/bin/lean"),
            Path.home() / ".asdf" / "shims" / "lean",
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


def to_snake_case(name: str) -> str:
    s1 = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", name)
    s2 = re.sub(r"([a-z\d])([A-Z])", r"\1_\2", s1)
    return re.sub(r"[^a-z0-9_]+", "_", s2.lower()).strip("_")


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
            continue
        mods.append(".".join(rel.with_suffix("").parts))
    return mods


def resolve_audit_modules(cwd: Path, cfg: Dict[str, Any]) -> List[str]:
    if cfg.get("auditModules"):
        return list(cfg["auditModules"])
    mods: List[str] = []
    for b in cfg.get("bindings") or []:
        lean_fn = b.get("lean", "")
        if "." in lean_fn:
            mod = lean_fn.rsplit(".", 1)[0]
            if mod not in mods:
                mods.append(mod)
    if mods:
        return mods
    return discover_lean_modules(cwd / cfg.get("formalDir", "formal"))


def cmd_init(args: argparse.Namespace) -> int:
    cwd = Path.cwd()
    ns = sanitize_namespace(args.project_name or cwd.name)
    snake_ns = to_snake_case(ns) or "app_formal"
    lang = args.lang
    toolchain = detect_lean_toolchain()

    lakefile_toml = (
        f'name = "{ns.lower()}"\n'
        f'defaultTargets = ["{ns}"]\n\n'
        f"[[lean_lib]]\n"
        f'name = "{ns}"\n'
        f'globs = ["{ns}.+"]\n'
    )

    spec_src = (TEMPLATES_DIR / "ExampleSpec.lean").read_text(encoding="utf-8").replace("__PROJECT_NAMESPACE__", ns)

    if lang == "typescript":
        host_path = cwd / "src" / "discount_policy.ts"
        host_src = (TEMPLATES_DIR / "ExampleHost.ts").read_text(encoding="utf-8")
        binding_host = "src/discount_policy.ts#evaluateDiscount"
    else:
        host_path = cwd / "lib" / snake_ns / "discount_policy.ex"
        host_src = (TEMPLATES_DIR / "ExampleHost.ex").read_text(encoding="utf-8").replace("__PROJECT_NAMESPACE__", ns)
        binding_host = f"{ns}.DiscountPolicy.evaluate_discount/1"

    ldd_cfg = {
        "schemaVersion": 1,
        "formalDir": "formal",
        "lang": lang,
        "auditModules": [f"{ns}.DiscountPolicy"],
        "lockFile": "formal/theorems.lock.json",
        "toolchainSync": {"enabled": False, "toolVersions": ".tool-versions"},
        "bindings": [
            {
                "lean": f"{ns}.DiscountPolicy.evaluateDiscount",
                "host": binding_host,
            }
        ],
    }

    planned: List[Tuple[Path, str]] = [
        (cwd / "ldd.json", json.dumps(ldd_cfg, indent=2) + "\n"),
        (cwd / "formal" / "lean-toolchain", toolchain + "\n"),
        (cwd / "formal" / "lakefile.toml", lakefile_toml),
        (cwd / "formal" / ns / "DiscountPolicy.lean", spec_src),
        (host_path, host_src),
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

    print(f"Initialized LDD ({lang}, namespace={ns}, toolchain={toolchain}).")
    print("Next steps:")
    print("  1. Audit Lean proofs:     ldd audit --update-lock")
    print("  2. Eyeball Lean outputs:  ldd sample")
    print("  3. Run auto-fuzz verify:  ldd verify")
    return 0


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

    if not verify_cmd and not live_verify_cmd:
        return fail("Could not auto-detect --verify-cmd. Pass --verify-cmd explicitly.")

    toolchain_sync = {
        "enabled": bool(args.toolchain_sync or (cwd / ".tool-versions").exists()),
        "toolVersions": ".tool-versions",
    }

    cfg = {
        "schemaVersion": 1,
        "formalDir": args.formal_dir,
        "auditModules": audit_modules,
        "lockFile": f"{args.formal_dir}/theorems.lock.json",
        "verifyCommand": verify_cmd or live_verify_cmd,
        "liveVerifyCommand": live_verify_cmd or verify_cmd,
        "toolchainSync": toolchain_sync,
    }

    write_file_safe(cfg_path, json.dumps(cfg, indent=2) + "\n", force=True)
    print(f"Created {cfg_path} (non-destructive brownfield adoption).")
    print(f"  auditModules: {audit_modules}")
    print(f"  verifyCommand: {cfg['verifyCommand']}")
    print(f"  liveVerifyCommand: {cfg['liveVerifyCommand']}")
    print("Next: run `ldd audit --update-lock` and `ldd doctor`.")
    return 0


def run_lake_build(formal_dir: Path, lake_bin: str) -> Tuple[int, str]:
    res = subprocess.run(
        [lake_bin, "build"],
        cwd=str(formal_dir),
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    return res.returncode, res.stdout


def run_kernel_audit(cwd: Path, cfg: Dict[str, Any], lake_bin: str) -> Tuple[int, Optional[Dict[str, Any]], str]:
    formal_dir = cwd / cfg.get("formalDir", "formal")
    modules = resolve_audit_modules(cwd, cfg)
    if not modules:
        return 1, None, "No auditModules or bindings configured in ldd.json."

    b_rc, b_out = run_lake_build(formal_dir, lake_bin)
    if b_rc != 0:
        return b_rc, None, f"`lake build` failed:\n{b_out}"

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

    formal_dir = cwd / cfg.get("formalDir", "formal")
    lake_bin = resolve_lake_binary(formal_dir)
    if not lake_bin:
        return fail("Lean 4 `lake` binary not found in PATH, ~/.elan/bin, ~/.asdf/shims, or mise shims.")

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

    print(
        f"Kernel audit: {'PASS' if report.get('ok') else 'FAIL'} "
        f"({report.get('theoremCount', 0)} theorems across {', '.join(report.get('modules', []))})"
    )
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


def reflect_bindings(cwd: Path, cfg: Dict[str, Any], lake_bin: str) -> Tuple[Optional[Dict[str, Any]], str]:
    formal_dir = cwd / cfg.get("formalDir", "formal")
    modules = resolve_audit_modules(cwd, cfg)
    fns = [b["lean"] for b in (cfg.get("bindings") or [])]
    if not modules or not fns:
        return None, "No bindings configured in ldd.json."

    res = subprocess.run(
        [
            lake_bin,
            "env",
            "lean",
            "--run",
            str(REFLECT_SCRIPT),
            "--",
            "--modules",
            ",".join(modules),
            "--fns",
            ",".join(fns),
        ],
        cwd=str(formal_dir),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if res.returncode != 0 or not res.stdout.strip():
        return None, f"ldd-reflect failed:\n{res.stderr}\n{res.stdout}"
    try:
        return json.loads(res.stdout.strip().splitlines()[-1]), ""
    except json.JSONDecodeError as exc:
        return None, f"Failed to parse ldd-reflect output ({exc}):\n{res.stdout}"


def safe_ident(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_]", "_", name)


def collect_named_types(schema: Dict[str, Any], seen: Set[str], out: List[Dict[str, Any]]) -> None:
    kind = schema.get("kind")
    if kind in {"option", "list"}:
        collect_named_types(schema["inner"], seen, out)
    elif kind == "struct":
        for f in schema["fields"]:
            collect_named_types(f["type"], seen, out)
        name = schema["name"]
        if name not in seen:
            seen.add(name)
            out.append(schema)
    elif kind == "enum":
        name = schema["name"]
        if name not in seen:
            seen.add(name)
            out.append(schema)


def lean_decode_expr(schema: Dict[str, Any], var_name: str) -> str:
    kind = schema["kind"]
    if kind == "int":
        return f"Lean.fromJson? (α := Int) {var_name}"
    if kind == "nat":
        return f"Lean.fromJson? (α := Nat) {var_name}"
    if kind == "bool":
        return f"Lean.fromJson? (α := Bool) {var_name}"
    if kind == "string":
        return f"Lean.fromJson? (α := String) {var_name}"
    if kind == "option":
        inner = lean_decode_expr(schema["inner"], "v")
        return f"(match {var_name} with | .null => .ok none | v => ({inner}).map some)"
    if kind == "list":
        inner = lean_decode_expr(schema["inner"], "v")
        map_expr = f"(do let arr ← {var_name}.getArr?; let xs ← arr.toList.mapM (fun v => {inner})"
        if schema.get("isArray"):
            return map_expr + "; return xs.toArray)"
        return map_expr + "; return xs)"
    if kind in {"enum", "struct"}:
        return f"decode_{safe_ident(schema['name'])} {var_name}"
    raise ValueError(f"Unsupported schema kind: {kind}")


def lean_encode_expr(schema: Dict[str, Any], var_name: str) -> str:
    kind = schema["kind"]
    if kind in {"int", "nat", "bool", "string"}:
        return f"Lean.toJson {var_name}"
    if kind == "option":
        inner = lean_encode_expr(schema["inner"], "v")
        return f"(match {var_name} with | none => Lean.Json.null | some v => {inner})"
    if kind == "list":
        inner = lean_encode_expr(schema["inner"], "v")
        if schema.get("isArray"):
            return f"Lean.Json.arr ({var_name}.map (fun v => {inner}))"
        return f"Lean.Json.arr ({var_name}.toArray.map (fun v => {inner}))"
    if kind in {"enum", "struct"}:
        return f"encode_{safe_ident(schema['name'])} {var_name}"
    raise ValueError(f"Unsupported schema kind: {kind}")


def generate_lean_runner(reflection: Dict[str, Any], out_path: Path) -> None:
    seen: Set[str] = set()
    named_types: List[Dict[str, Any]] = []
    for fn in reflection.get("functions", []):
        for p in fn.get("params", []):
            collect_named_types(p["type"], seen, named_types)
        collect_named_types(fn["returnType"], seen, named_types)

    lines: List[str] = ["import Lean"]
    for mod in reflection.get("modules", []):
        lines.append(f"import {mod}")
    lines.append("")
    lines.append("open Lean")
    lines.append("")

    for t in named_types:
        sname = t["name"]
        ident = safe_ident(sname)
        if t["kind"] == "enum":
            lines.append(f"private def decode_{ident} (j : Json) : Except String {sname} := do")
            lines.append("  match j with")
            for c in t["ctors"]:
                lines.append(f'  | .str "{c}" => return .{c}')
            lines.append(f'  | other => throw s!"Invalid {sname}: {{other.compress}}"')
            lines.append("")
            lines.append(f"private def encode_{ident} (x : {sname}) : Json := match x with")
            for c in t["ctors"]:
                lines.append(f'  | .{c} => Json.str "{c}"')
            lines.append("")
        elif t["kind"] == "struct":
            field_names = [f["name"] for f in t["fields"]]
            allowed_lit = "[" + ", ".join(f'"{fn}"' for fn in field_names) + "]"
            lines.append(f"private def decode_{ident} (j : Json) : Except String {sname} := do")
            lines.append("  let obj ← j.getObj?")
            lines.append(f"  let allowed : List String := {allowed_lit}")
            lines.append("  for (k, _) in obj.toArray do")
            lines.append("    if !allowed.contains k then")
            lines.append('      throw s!"Unknown JSON field \'{k}\'"')
            for f in t["fields"]:
                fn = f["name"]
                ft = f["type"]
                if ft["kind"] == "option":
                    dec = lean_decode_expr(ft, "rawVal")
                    lines.append(f'  let f_{fn} ← match obj.get? "{fn}" with')
                    lines.append("    | none => pure none")
                    lines.append(f"    | some rawVal => {dec}")
                else:
                    dec = lean_decode_expr(ft, "rawVal")
                    lines.append(f'  let f_{fn} ← match obj.get? "{fn}" with')
                    lines.append(f'    | none => throw "Missing required field \'{fn}\'"')
                    lines.append(f"    | some rawVal => {dec}")
            struct_assigns = ", ".join(f"{fn} := f_{fn}" for fn in field_names)
            lines.append(f"  return {{ {struct_assigns} }}")
            lines.append("")
            field_pairs = ", ".join(
                f'("{fn}", {lean_encode_expr(f["type"], f"x.{fn}")})' for f in t["fields"] for fn in [f["name"]]
            )
            lines.append(f"private def encode_{ident} (x : {sname}) : Json :=")
            lines.append(f"  Json.mkObj [{field_pairs}]")
            lines.append("")

    lines.append("private def dispatchFn (fnName : String) (args : Array Json) : Except String Json := do")
    lines.append("  match fnName with")
    for fn in reflection.get("functions", []):
        fname = fn["name"]
        params = fn.get("params", [])
        lines.append(f'  | "{fname}" =>')
        lines.append(f"    if args.size != {len(params)} then")
        lines.append(f'      throw s!"Expected {len(params)} args for {fname}, got {{args.size}}"')
        arg_vars = []
        for idx, p in enumerate(params):
            dec = lean_decode_expr(p["type"], f"args[{idx}]!")
            lines.append(f"    let a{idx} ← {dec}")
            arg_vars.append(f"a{idx}")
        call_expr = f"{fname} {' '.join(arg_vars)}".strip()
        lines.append(f"    let res := {call_expr}")
        enc = lean_encode_expr(fn["returnType"], "res")
        lines.append(f"    return {enc}")
    lines.append('  | other => throw s!"Unknown Lean function: {other}"')
    lines.append("")
    lines.extend(
        [
            "private def handleLine (line : String) : String :=",
            "  match Json.parse line with",
            '  | .error err => (Json.mkObj [("ok", Json.bool false), ("error", Json.str err)]).compress',
            "  | .ok j =>",
            '    let reqId := (j.getObjVal? "id").toOption.getD Json.null',
            '    match j.getObjValAs? String "fn", j.getObjVal? "args" with',
            "    | .ok fnName, .ok (.arr args) =>",
            "      match dispatchFn fnName args with",
            '      | .ok res => (Json.mkObj [("id", reqId), ("ok", Json.bool true), ("result", res)]).compress',
            '      | .error err => (Json.mkObj [("id", reqId), ("ok", Json.bool false), ("error", Json.str err)]).compress',
            '    | _, _ => (Json.mkObj [("id", reqId), ("ok", Json.bool false), ("error", Json.str "Expected {fn, args}")]).compress',
            "",
            "partial def streamLoop (stdin stdout : IO.FS.Stream) : IO Unit := do",
            "  let line ← stdin.getLine",
            "  if line.isEmpty then return ()",
            "  let trimmed := line.trimAscii.toString",
            "  if !trimmed.isEmpty then",
            "    stdout.putStrLn (handleLine trimmed)",
            "    stdout.flush",
            "  streamLoop stdin stdout",
            "",
            "def main : IO UInt32 := do",
            "  streamLoop (← IO.getStdin) (← IO.getStdout)",
            "  return 0",
        ]
    )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def build_int_pool(literals: List[int], non_negative: bool) -> List[int]:
    vals: Set[int] = {0, 1, 2, 100, 10000}
    if not non_negative:
        vals.update({-1000, -1})
    for lit in literals:
        for cand in (lit - 1, lit, lit + 1):
            if not non_negative or cand >= 0:
                vals.add(cand)
        if not non_negative and -lit not in vals:
            vals.add(-lit)
    return sorted(vals)


def build_string_pool(string_literals: List[str]) -> Tuple[List[str], List[str]]:
    exact = list(dict.fromkeys(string_literals))
    variants: List[str] = []
    seen: Set[str] = set()
    for s in exact:
        for cand in (s, s.upper(), s.lower(), f" {s} "):
            if cand not in seen:
                seen.add(cand)
                variants.append(cand)
    for default_s in ("", " ", "alice@example.com", "ALICE@EXAMPLE.COM", "sample"):
        if default_s not in seen:
            seen.add(default_s)
            variants.append(default_s)
    return exact, variants


def boundary_values_for_type(
    schema: Dict[str, Any],
    int_pool: List[int],
    nat_pool: List[int],
    exact_strings: List[str],
) -> List[Any]:
    kind = schema["kind"]
    if kind == "int":
        return int_pool[:8] if len(int_pool) > 8 else int_pool
    if kind == "nat":
        return nat_pool[:8] if len(nat_pool) > 8 else nat_pool
    if kind == "bool":
        return [False, True]
    if kind == "string":
        return list(dict.fromkeys(exact_strings[:8] + ["", " ", "sample"]))
    if kind == "enum":
        return list(schema["ctors"])
    if kind == "option":
        return [None] + boundary_values_for_type(schema["inner"], int_pool, nat_pool, exact_strings)[:4]
    if kind == "list":
        inner_vals = boundary_values_for_type(schema["inner"], int_pool, nat_pool, exact_strings)
        return [[], [inner_vals[0]], inner_vals[:2]]
    if kind == "struct":
        fields = schema["fields"]
        per_field = [boundary_values_for_type(f["type"], int_pool, nat_pool, exact_strings) for f in fields]
        max_len = max((len(v) for v in per_field), default=1)
        out = []
        for idx in range(max_len):
            obj = {}
            for f, choices in zip(fields, per_field):
                obj[f["name"]] = choices[idx % len(choices)]
            out.append(obj)
        return out
    return [None]


def random_value_for_type(
    schema: Dict[str, Any],
    rng: random.Random,
    int_pool: List[int],
    nat_pool: List[int],
    exact_strings: List[str],
    string_pool: List[str],
) -> Any:
    kind = schema["kind"]
    if kind == "int":
        if rng.random() < 0.8:
            return rng.choice(int_pool)
        return rng.randint(-100000, 100000)
    if kind == "nat":
        if rng.random() < 0.8:
            return rng.choice(nat_pool)
        return rng.randint(0, 100000)
    if kind == "bool":
        return rng.random() < 0.5
    if kind == "string":
        if exact_strings and rng.random() < 0.5:
            return rng.choice(exact_strings)
        return rng.choice(string_pool)
    if kind == "enum":
        return rng.choice(schema["ctors"])
    if kind == "option":
        if rng.random() < 0.25:
            return None
        return random_value_for_type(schema["inner"], rng, int_pool, nat_pool, exact_strings, string_pool)
    if kind == "list":
        length = rng.choice([0, 1, 2, 3])
        return [
            random_value_for_type(schema["inner"], rng, int_pool, nat_pool, exact_strings, string_pool)
            for _ in range(length)
        ]
    if kind == "struct":
        return {
            f["name"]: random_value_for_type(f["type"], rng, int_pool, nat_pool, exact_strings, string_pool)
            for f in schema["fields"]
        }
    return None


def generate_cases_for_fn(fn_schema: Dict[str, Any], count: int, seed: int) -> List[List[Any]]:
    rng = random.Random(seed)
    literals = fn_schema.get("literals", [])
    str_literals = fn_schema.get("stringLiterals", [])
    int_pool = build_int_pool(literals, non_negative=False)
    nat_pool = build_int_pool(literals, non_negative=True)
    exact_strings, string_pool = build_string_pool(str_literals)
    params = fn_schema.get("params", [])

    cases: List[List[Any]] = []
    if params:
        per_param = [boundary_values_for_type(p["type"], int_pool, nat_pool, exact_strings) for p in params]
        max_b = max(len(x) for x in per_param)
        for i in range(min(max_b, count)):
            cases.append([choices[i % len(choices)] for choices in per_param])

    while len(cases) < count:
        cases.append(
            [random_value_for_type(p["type"], rng, int_pool, nat_pool, exact_strings, string_pool) for p in params]
        )
    return cases


def summarize_return_coverage(ret_schema: Dict[str, Any], results: List[Any]) -> List[str]:
    notes: List[str] = []
    if ret_schema["kind"] == "bool":
        t = sum(1 for r in results if r is True)
        f = sum(1 for r in results if r is False)
        notes.append(f"bool(true={t}, false={f})")
    elif ret_schema["kind"] == "enum":
        counts = {c: sum(1 for r in results if r == c) for c in ret_schema["ctors"]}
        notes.append("enum(" + ", ".join(f"{k}={v}" for k, v in counts.items()) + ")")
    elif ret_schema["kind"] == "struct":
        for f in ret_schema["fields"]:
            fn = f["name"]
            ft = f["type"]
            if ft["kind"] == "bool":
                t = sum(1 for r in results if isinstance(r, dict) and r.get(fn) is True)
                fl = sum(1 for r in results if isinstance(r, dict) and r.get(fn) is False)
                notes.append(f"{fn}(true={t}, false={fl})")
            elif ft["kind"] == "enum":
                counts = {c: sum(1 for r in results if isinstance(r, dict) and r.get(fn) == c) for c in ft["ctors"]}
                notes.append(f"{fn}(" + ", ".join(f"{k}={v}" for k, v in counts.items()) + ")")
    return notes


def cmd_sample(args: argparse.Namespace) -> int:
    cwd = Path.cwd()
    cfg, err = load_config(cwd)
    if err or cfg is None:
        return fail(err or "Failed to load ldd.json")

    formal_dir = cwd / cfg.get("formalDir", "formal")
    lake_bin = resolve_lake_binary(formal_dir)
    if not lake_bin:
        return fail("`ldd sample` requires Lean 4 `lake`.")

    b_rc, b_out = run_lake_build(formal_dir, lake_bin)
    if b_rc != 0:
        return fail(f"`lake build` failed:\n{b_out}")

    reflection, r_err = reflect_bindings(cwd, cfg, lake_bin)
    if reflection is None:
        return fail(r_err)

    runner_path = formal_dir / ".lake" / "ldd_runner.lean"
    generate_lean_runner(reflection, runner_path)

    proc = subprocess.Popen(
        [lake_bin, "env", "lean", "--run", str(runner_path)],
        cwd=str(formal_dir),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdin is not None and proc.stdout is not None

    custom_inputs: List[Any] = []
    for raw_inp in (args.input or []):
        try:
            custom_inputs.append(json.loads(raw_inp))
        except json.JSONDecodeError as exc:
            proc.kill()
            return fail(f"Invalid JSON passed to --input: {exc}")

    req_id = 0
    records: List[Dict[str, Any]] = []
    for fn_schema in reflection["functions"]:
        if args.fn and fn_schema["name"] != args.fn:
            continue
        param_count = len(fn_schema.get("params", []))
        if custom_inputs:
            cases = []
            for item in custom_inputs:
                if param_count == 1:
                    cases.append([item])
                elif isinstance(item, list) and len(item) == param_count:
                    cases.append(item)
                else:
                    proc.kill()
                    return fail(
                        f"--input for {fn_schema['name']} (arity {param_count}) must be a JSON array of {param_count} args."
                    )
        else:
            cases = generate_cases_for_fn(fn_schema, args.count, args.seed)

        for case_args in cases:
            req_id += 1
            req = {"id": req_id, "fn": fn_schema["name"], "args": case_args}
            proc.stdin.write(json.dumps(req) + "\n")
            proc.stdin.flush()
            line = proc.stdout.readline()
            if not line:
                err_out = proc.stderr.read() if proc.stderr else ""
                proc.kill()
                return fail(f"Lean runner exited unexpectedly: {err_out}")
            resp = json.loads(line)
            if not resp.get("ok"):
                proc.kill()
                return fail(f"Lean runner error: {resp.get('error')}")
            inp_val = case_args[0] if len(case_args) == 1 else case_args
            records.append(
                {
                    "index": req_id,
                    "fn": fn_schema["name"],
                    "input": inp_val,
                    "output": resp["result"],
                }
            )

    proc.stdin.close()
    proc.wait()

    if args.json:
        print(json.dumps(records, indent=2))
        return 0

    for rec in records:
        inp_s = json.dumps(rec["input"], separators=(",", ":"))
        out_s = json.dumps(rec["output"], separators=(",", ":"))
        print(f"Scenario #{rec['index']} ({rec['fn']})")
        print(f"  Input:  {inp_s}")
        print(f"  Output: {out_s}")
    return 0


def start_host_runner(cwd: Path, cfg: Dict[str, Any], reflection: Dict[str, Any]) -> Tuple[Optional[subprocess.Popen[str]], Optional[Path], str]:
    lang = cfg.get("lang")
    bindings_cfg = cfg.get("bindings") or []
    if not lang:
        if any("#" in b.get("host", "") for b in bindings_cfg):
            lang = "typescript"
        else:
            lang = "elixir"

    fn_map = {fn["name"]: fn for fn in reflection.get("functions", [])}
    enriched_bindings = []
    for b in bindings_cfg:
        fn_meta = fn_map.get(b["lean"], {})
        enriched_bindings.append(
            {
                **b,
                "params": fn_meta.get("params", []),
                "returnType": fn_meta.get("returnType", {}),
            }
        )

    fd, tmp_name = tempfile.mkstemp(prefix="ldd_bindings_", suffix=".json")
    os.close(fd)
    tmp_path = Path(tmp_name)
    tmp_path.write_text(json.dumps({"bindings": enriched_bindings}), encoding="utf-8")

    host_cmd = cfg.get("hostCommand")
    if host_cmd:
        proc = subprocess.Popen(
            host_cmd,
            cwd=str(cwd),
            env={**os.environ, "LDD_BINDINGS_FILE": str(tmp_path)},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            shell=True,
        )
        return proc, tmp_path, ""

    if lang == "typescript":
        node_bin = shutil.which("node") or str(Path.home() / ".asdf" / "shims" / "node")
        cmd = [node_bin, str(HOST_TS_SCRIPT), str(tmp_path)]
    elif lang == "elixir":
        mix_bin = shutil.which("mix")
        if not mix_bin:
            return None, tmp_path, "`mix` binary not found in PATH."
        cmd = [mix_bin, "run", "--no-start", str(HOST_ELIXIR_SCRIPT), "--", str(tmp_path)]
    else:
        return None, tmp_path, f"Unsupported lang '{lang}' in ldd.json (use 'typescript', 'elixir', or set 'hostCommand')."

    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    return proc, tmp_path, ""


def run_auto_fuzz_verify(cwd: Path, cfg: Dict[str, Any], lake_bin: str, args: argparse.Namespace) -> int:
    formal_dir = cwd / cfg.get("formalDir", "formal")
    reflection, r_err = reflect_bindings(cwd, cfg, lake_bin)
    if reflection is None:
        return fail(r_err)

    runner_path = formal_dir / ".lake" / "ldd_runner.lean"
    generate_lean_runner(reflection, runner_path)

    lean_proc = subprocess.Popen(
        [lake_bin, "env", "lean", "--run", str(runner_path)],
        cwd=str(formal_dir),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    host_proc, tmp_bindings_path, host_err = start_host_runner(cwd, cfg, reflection)
    if host_proc is None:
        lean_proc.kill()
        if tmp_bindings_path and tmp_bindings_path.exists():
            tmp_bindings_path.unlink()
        return fail(host_err)

    try:
        assert lean_proc.stdin is not None and lean_proc.stdout is not None
        assert host_proc.stdin is not None and host_proc.stdout is not None

        total_checked = 0
        for fn_schema in reflection["functions"]:
            fname = fn_schema["name"]
            all_cases = generate_cases_for_fn(fn_schema, args.cases, args.seed)
            indices = [args.case - 1] if args.case is not None else list(range(len(all_cases)))
            results: List[Any] = []

            for idx in indices:
                if idx < 0 or idx >= len(all_cases):
                    return fail(f"--case {args.case} out of range (1..{len(all_cases)})")
                case_args = all_cases[idx]
                case_num = idx + 1
                req = {"id": case_num, "fn": fname, "args": case_args}
                req_line = json.dumps(req) + "\n"

                lean_proc.stdin.write(req_line)
                lean_proc.stdin.flush()
                host_proc.stdin.write(req_line)
                host_proc.stdin.flush()

                lean_line = lean_proc.stdout.readline()
                if not lean_line:
                    err_s = lean_proc.stderr.read() if lean_proc.stderr else ""
                    return fail(f"Lean runner exited unexpectedly at {fname} case #{case_num}: {err_s}")

                host_line = ""
                while True:
                    raw_host_line = host_proc.stdout.readline()
                    if not raw_host_line:
                        err_s = host_proc.stderr.read() if host_proc.stderr else ""
                        return fail(f"Host runner exited unexpectedly at {fname} case #{case_num}: {err_s}")
                    stripped_host = raw_host_line.strip()
                    if stripped_host.startswith("LDD_JSON:"):
                        host_line = stripped_host[len("LDD_JSON:"):]
                        break

                lean_resp = json.loads(lean_line)
                host_resp = json.loads(host_line)

                if lean_resp.get("id") != case_num or not lean_resp.get("ok"):
                    return fail(f"Lean error on {fname} case #{case_num}: {lean_resp}")
                if host_resp.get("id") != case_num or not host_resp.get("ok"):
                    return fail(f"Host error on {fname} case #{case_num}: {host_resp}")

                lean_val = lean_resp["result"]
                host_val = host_resp["result"]
                if lean_val != host_val:
                    print(f"ldd: MISMATCH in {fname} (seed={args.seed}, case={case_num})", file=sys.stderr)
                    print(f"  input: {json.dumps(case_args)}", file=sys.stderr)
                    print(f"  lean:  {json.dumps(lean_val)}", file=sys.stderr)
                    print(f"  host:  {json.dumps(host_val)}", file=sys.stderr)
                    print(f"  replay: ldd verify --seed {args.seed} --case {case_num}", file=sys.stderr)
                    return 1

                results.append(lean_val)
                total_checked += 1

            cov = summarize_return_coverage(fn_schema["returnType"], results)
            cov_str = f" [{'; '.join(cov)}]" if cov else ""
            print(f"✓ Auto-fuzz parity passed: {fname} ({len(indices)}/{len(indices)} cases, seed={args.seed}){cov_str}")

        print(f"All LDD auto-fuzz checks passed ({total_checked} total evaluations).")
        return 0
    finally:
        for p in (lean_proc, host_proc):
            try:
                if p.stdin:
                    p.stdin.close()
            except OSError:
                pass
            try:
                p.wait(timeout=5)
            except subprocess.TimeoutExpired:
                p.kill()
        if tmp_bindings_path and tmp_bindings_path.exists():
            tmp_bindings_path.unlink()


def cmd_verify(args: argparse.Namespace) -> int:
    cwd = Path.cwd()
    cfg, err = load_config(cwd)
    if err or cfg is None:
        return fail(err or "Failed to load ldd.json")

    sync_ok, sync_msg = check_toolchain_sync(cwd, cfg)
    if not sync_ok:
        return fail(f"Toolchain sync failed: {sync_msg}")

    formal_dir = cwd / cfg.get("formalDir", "formal")
    has_bindings = bool(cfg.get("bindings"))

    if has_bindings:
        lake_bin = resolve_lake_binary(formal_dir)
        if not lake_bin:
            return fail("`ldd verify` with auto-fuzzing requires Lean 4 `lake`.")
        if not args.skip_audit:
            audit_rc = cmd_audit(argparse.Namespace(update_lock=False, json=False))
            if audit_rc != 0:
                return audit_rc
        return run_auto_fuzz_verify(cwd, cfg, lake_bin, args)

    # Brownfield verifyCommand / liveVerifyCommand path (e.g. gbad)
    if args.live:
        lake_bin = resolve_lake_binary(formal_dir)
        if not lake_bin:
            return fail("`ldd verify --live` requires Lean 4 `lake`, which was not found.")
        if not args.skip_audit:
            audit_rc = cmd_audit(argparse.Namespace(update_lock=False, json=False))
            if audit_rc != 0:
                return audit_rc
        cmd = cfg.get("liveVerifyCommand") or cfg.get("verifyCommand")
        if not cmd:
            return fail("No liveVerifyCommand or verifyCommand configured in ldd.json.")
        print("Mode: live (Lean kernel audit + brownfield verifier)")
        res = subprocess.run(cmd, cwd=str(cwd), shell=True)
        return res.returncode

    cmd = cfg.get("verifyCommand")
    if not cmd:
        return fail("No bindings or verifyCommand configured in ldd.json.")
    print("Mode: brownfield verifyCommand")
    res = subprocess.run(cmd, cwd=str(cwd), shell=True)
    return res.returncode


def cmd_doctor(args: argparse.Namespace) -> int:
    cwd = Path.cwd()
    checks: List[Dict[str, Any]] = []

    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    checks.append({"name": "python3", "ok": sys.version_info >= (3, 9), "detail": py_ver})

    formal_probe = (cwd / "formal") if (cwd / "formal").exists() else cwd
    lake_bin = resolve_lake_binary(formal_probe)
    lake_detail = "not found"
    if lake_bin:
        res = subprocess.run(
            [lake_bin, "--version"],
            cwd=str(formal_probe),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        lake_detail = f"{lake_bin} ({res.stdout.strip()})"
    checks.append({"name": "lake", "ok": lake_bin is not None, "detail": lake_detail})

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

        lock_path = cwd / cfg.get("lockFile", "formal/theorems.lock.json")
        checks.append({
            "name": "lockFile",
            "ok": lock_path.exists(),
            "optional": True,
            "detail": str(lock_path) if lock_path.exists() else "not created yet (run `ldd audit --update-lock`)",
        })

    node_bin = shutil.which("node") or (str(Path.home() / ".asdf" / "shims" / "node") if (Path.home() / ".asdf" / "shims" / "node").exists() else None)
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

    p_init = sub.add_parser("init", help="Bootstrap a minimal Lean 4 + host LDD workspace")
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

    p_sample = sub.add_parser("sample", help="Evaluate Lean spec on boundary or --input scenarios for sign-off")
    p_sample.add_argument("--count", type=int, default=8)
    p_sample.add_argument("--seed", type=int, default=20261211)
    p_sample.add_argument("--fn", default=None)
    p_sample.add_argument("--input", action="append", default=None, help="JSON input value (repeatable)")
    p_sample.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_sample.set_defaults(func=cmd_sample)

    p_verify = sub.add_parser("verify", help="Run kernel audit and type-driven differential auto-fuzzing")
    p_verify.add_argument("--cases", type=int, default=2000)
    p_verify.add_argument("--seed", type=int, default=20261211)
    p_verify.add_argument("--case", type=int, default=None)
    p_verify.add_argument("--skip-audit", action="store_true")
    p_verify.add_argument("--live", action="store_true")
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
