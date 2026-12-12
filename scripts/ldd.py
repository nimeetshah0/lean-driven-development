#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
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
        return None, f"Missing {cfg_path}. Run `ldd init` first."
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return None, f"Invalid JSON in {cfg_path}: {exc}"
    if not isinstance(data, dict):
        return None, f"{cfg_path} must be a JSON object."
    schema_ver = data.get("schemaVersion", 1)
    if schema_ver != 1:
        return None, f"Unsupported schemaVersion in {cfg_path}: expected 1, got {schema_ver!r}"
    return data, None


def infer_lang(cfg: Dict[str, Any]) -> Tuple[Optional[str], Optional[str]]:
    if cfg.get("hostCommand"):
        return "custom", None
    if cfg.get("lang"):
        return str(cfg["lang"]), None
    bindings = cfg.get("bindings") or []
    if not bindings:
        return None, "No bindings configured in ldd.json."
    detected: Set[str] = set()
    for b in bindings:
        host = str(b.get("host", ""))
        if "#" in host:
            detected.add("typescript")
        elif re.match(r"^.+?\.[a-zA-Z0-9_!?]+/\d+$", host):
            detected.add("elixir")
        else:
            return None, f"Cannot infer host language from binding '{host}'. Use 'file.ts#fn', 'Mod.fun/arity', or set 'hostCommand'."
    if len(detected) > 1:
        return None, f"Mixed host languages in bindings ({', '.join(sorted(detected))}); set 'hostCommand' or use one language per ldd.json."
    return next(iter(detected)), None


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
    sync_cfg = cfg.get("toolchainSync")
    if isinstance(sync_cfg, dict) and sync_cfg.get("enabled") is False:
        return True, "toolchainSync disabled"
    explicit_enabled = isinstance(sync_cfg, dict) and sync_cfg.get("enabled") is True
    tv_rel = sync_cfg.get("toolVersions", ".tool-versions") if isinstance(sync_cfg, dict) else ".tool-versions"
    formal_dir = cwd / cfg.get("formalDir", "formal")
    tc_path = formal_dir / "lean-toolchain"
    tv_path = cwd / tv_rel

    if not tv_path.exists():
        if explicit_enabled:
            return False, f"Missing {tv_path}"
        return True, "no .tool-versions"

    tv_ver = None
    for line in tv_path.read_text(encoding="utf-8").splitlines():
        stripped = line.split("#", 1)[0].strip()
        parts = stripped.split()
        if len(parts) >= 2 and parts[0] == "lean4":
            tv_ver = parts[1]
            break
    if tv_ver is None:
        if explicit_enabled:
            return False, f"No `lean4 <version>` entry found in {tv_path}"
        return True, "no lean4 entry in .tool-versions"

    if not tc_path.exists():
        return False, f"Missing {tc_path}"
    tc_raw = tc_path.read_text(encoding="utf-8").strip()
    m = re.match(r"^leanprover/lean4:v?(\S+)$", tc_raw)
    if not m:
        return False, f"Invalid formal/lean-toolchain: {tc_raw!r}"
    tc_ver = m.group(1)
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


def resolve_audit_modules(cwd: Path, cfg: Dict[str, Any], extra_fns: Optional[List[str]] = None) -> List[str]:
    if cfg.get("auditModules"):
        return list(cfg["auditModules"])
    mods: List[str] = []
    for mod in discover_lean_modules(cwd / cfg.get("formalDir", "formal")):
        if mod not in mods:
            mods.append(mod)
    fn_names = [b.get("lean", "") for b in (cfg.get("bindings") or [])] + list(extra_fns or [])
    for lean_fn in fn_names:
        if "." in lean_fn:
            mod = lean_fn.rsplit(".", 1)[0]
            if mod not in mods:
                mods.append(mod)
    return mods


def cmd_init(args: argparse.Namespace) -> int:
    cwd = Path.cwd()
    formal_rel = args.formal_dir or "formal"
    formal_dir = cwd / formal_rel
    existing_mods = discover_lean_modules(formal_dir)

    if args.project_name:
        ns = sanitize_namespace(args.project_name)
    elif existing_mods:
        ns = sanitize_namespace(existing_mods[0].split(".", 1)[0])
    else:
        ns = sanitize_namespace(cwd.name)
    snake_ns = to_snake_case(ns) or "app_formal"
    toolchain = detect_lean_toolchain()

    lakefile_toml = (
        f'name = "{ns.lower()}"\n'
        f'defaultTargets = ["{ns}"]\n\n'
        f"[[lean_lib]]\n"
        f'name = "{ns}"\n'
        f'globs = ["{ns}.+"]\n'
    )
    formal_gitignore = ".lake/\nlake-manifest.json\n"

    ldd_cfg: Dict[str, Any] = {}
    if formal_rel != "formal":
        ldd_cfg["formalDir"] = formal_rel

    if args.example:
        lang = args.example
        spec_src = (TEMPLATES_DIR / "ExampleSpec.lean").read_text(encoding="utf-8").replace("__PROJECT_NAMESPACE__", ns)
        if lang == "typescript":
            host_path = cwd / "src" / "discount_policy.ts"
            host_src = (TEMPLATES_DIR / "ExampleHost.ts").read_text(encoding="utf-8")
            binding_host = "src/discount_policy.ts#evaluateDiscount"
        else:
            host_path = cwd / "lib" / snake_ns / "discount_policy.ex"
            host_src = (TEMPLATES_DIR / "ExampleHost.ex").read_text(encoding="utf-8").replace("__PROJECT_NAMESPACE__", ns)
            binding_host = f"{ns}.DiscountPolicy.evaluate_discount/1"
        ldd_cfg["bindings"] = [
            {
                "lean": f"{ns}.DiscountPolicy.evaluateDiscount",
                "host": binding_host,
            }
        ]
        planned: List[Tuple[Path, str]] = [
            (cwd / "ldd.json", json.dumps(ldd_cfg, indent=2) + "\n"),
            (formal_dir / ".gitignore", formal_gitignore),
            (formal_dir / "lean-toolchain", toolchain + "\n"),
            (formal_dir / "lakefile.toml", lakefile_toml),
            (formal_dir / ns / "DiscountPolicy.lean", spec_src),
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
        print(f"Initialized LDD example ({lang}, namespace={ns}, toolchain={toolchain}).")
        print("Next steps:")
        print("  1. Eyeball Lean outputs:  ldd sample")
        print("  2. Run auto-fuzz verify:  ldd verify --mutate")
        return 0

    ldd_cfg["bindings"] = []
    plumbing: List[Tuple[Path, str]] = [
        (cwd / "ldd.json", json.dumps(ldd_cfg, indent=2) + "\n"),
        (formal_dir / ".gitignore", formal_gitignore),
        (formal_dir / "lean-toolchain", toolchain + "\n"),
        (formal_dir / "lakefile.toml", lakefile_toml),
    ]
    to_write = plumbing if args.force else [(p, c) for p, c in plumbing if not p.exists()]
    if not to_write:
        print("LDD already initialized (pass --force to recreate).")
        return 0

    for path, content in to_write:
        write_file_safe(path, content, force=True)

    created_names = ", ".join(str(p.relative_to(cwd)) for p, _ in to_write)
    print(f"Initialized LDD ({created_names}; namespace={ns}, toolchain={toolchain}).")
    if existing_mods:
        print(f"Detected existing Lean modules: {', '.join(existing_mods)}")
    print("Next steps:")
    print(f"  1. Write spec in {formal_rel}/{ns}/<Module>.lean, then run: ldd sample --fn {ns}.<Module>.<fn>")
    print("  2. Implement pure host code, add binding to ldd.json, and run: ldd verify --mutate")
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


def run_kernel_audit(
    cwd: Path, cfg: Dict[str, Any], lake_bin: str, extra_fns: Optional[List[str]] = None
) -> Tuple[int, Optional[Dict[str, Any]], str]:
    formal_dir = cwd / cfg.get("formalDir", "formal")
    modules = resolve_audit_modules(cwd, cfg, extra_fns=extra_fns)
    if not modules:
        return 1, None, "No Lean modules found under formalDir or bindings in ldd.json."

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


def run_audit_and_lock(
    cwd: Path,
    cfg: Dict[str, Any],
    lake_bin: str,
    update_lock: bool = False,
    quiet: bool = False,
    extra_fns: Optional[List[str]] = None,
) -> int:
    rc, report, stderr = run_kernel_audit(cwd, cfg, lake_bin, extra_fns=extra_fns)
    if report is None:
        return fail(stderr)

    lock_ok, lock_diffs = check_or_update_lock(cwd, cfg, report, update_lock=update_lock)
    overall_ok = bool(report.get("ok")) and lock_ok

    if not quiet:
        print(
            f"Kernel audit: {'PASS' if report.get('ok') else 'FAIL'} "
            f"({report.get('theoremCount', 0)} theorems across {', '.join(report.get('modules', []))})"
        )
        for w in report.get("warnings", []):
            print(f"  [WARN:{w['kind']}] {w['decl']}: {w['detail']}")
    for v in report.get("violations", []):
        print(f"  [VIOLATION:{v['kind']}] {v['decl']}: {v['detail']}", file=sys.stderr)

    lock_rel = cfg.get("lockFile", "formal/theorems.lock.json")
    if update_lock and report.get("ok"):
        if not quiet:
            print(f"Updated theorem lockfile: {lock_rel}")
    elif not lock_ok:
        print("Theorem lockfile check: FAIL (use `ldd verify --update-lock` if change is intentional)", file=sys.stderr)
        for d in lock_diffs:
            print(f"  {d}", file=sys.stderr)
    elif not quiet and (cwd / lock_rel).exists():
        print(f"Theorem lockfile check: PASS ({lock_rel})")

    return 0 if overall_ok else 1


def reflect_bindings(
    cwd: Path, cfg: Dict[str, Any], lake_bin: str, fns_override: Optional[List[str]] = None
) -> Tuple[Optional[Dict[str, Any]], str]:
    formal_dir = cwd / cfg.get("formalDir", "formal")
    fns = list(fns_override) if fns_override is not None else [b["lean"] for b in (cfg.get("bindings") or []) if b.get("lean")]
    modules = resolve_audit_modules(cwd, cfg, extra_fns=fns)
    if not modules or not fns:
        return None, "No Lean functions to reflect. Pass --fn <Module.fn> or add bindings in ldd.json."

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


def make_case_pools(
    rng: random.Random,
    int_pool: List[int],
    nat_pool: List[int],
    exact_strings: List[str],
    string_pool: List[str],
) -> Tuple[List[int], List[int], List[str]]:
    local_strs: List[str] = []
    if exact_strings:
        local_strs.extend(rng.sample(exact_strings, min(2, len(exact_strings))))
    rel_candidates = ["id_a", "id_b", "id_c"]
    local_strs.extend(rng.sample(rel_candidates, 2))
    if string_pool:
        local_strs.append(rng.choice(string_pool))
    local_strs = list(dict.fromkeys(local_strs))

    local_ints = list(dict.fromkeys(rng.sample(int_pool, min(2, len(int_pool))) + [rng.choice([0, 1, 2, 5, 10])]))
    local_nats = list(dict.fromkeys(rng.sample(nat_pool, min(2, len(nat_pool))) + [rng.choice([0, 1, 2, 5, 10])]))
    return local_ints, local_nats, local_strs


def random_value_for_type(
    schema: Dict[str, Any],
    rng: random.Random,
    int_pool: List[int],
    nat_pool: List[int],
    exact_strings: List[str],
    string_pool: List[str],
    local_ints: Optional[List[int]] = None,
    local_nats: Optional[List[int]] = None,
    local_strings: Optional[List[str]] = None,
) -> Any:
    kind = schema["kind"]
    if kind == "int":
        r = rng.random()
        if local_ints and r < 0.35:
            return rng.choice(local_ints)
        if r < 0.80:
            return rng.choice(int_pool)
        return rng.randint(-100000, 100000)
    if kind == "nat":
        r = rng.random()
        if local_nats and r < 0.35:
            return rng.choice(local_nats)
        if r < 0.80:
            return rng.choice(nat_pool)
        return rng.randint(0, 100000)
    if kind == "bool":
        return rng.random() < 0.5
    if kind == "string":
        r = rng.random()
        if local_strings and r < 0.45:
            return rng.choice(local_strings)
        if exact_strings and r < 0.80:
            return rng.choice(exact_strings)
        return rng.choice(string_pool)
    if kind == "enum":
        return rng.choice(schema["ctors"])
    if kind == "option":
        if rng.random() < 0.25:
            return None
        return random_value_for_type(
            schema["inner"], rng, int_pool, nat_pool, exact_strings, string_pool, local_ints, local_nats, local_strings
        )
    if kind == "list":
        length = rng.choices([0, 1, 2, 3, 4], weights=[10, 30, 30, 20, 10], k=1)[0]
        return [
            random_value_for_type(
                schema["inner"], rng, int_pool, nat_pool, exact_strings, string_pool, local_ints, local_nats, local_strings
            )
            for _ in range(length)
        ]
    if kind == "struct":
        return {
            f["name"]: random_value_for_type(
                f["type"], rng, int_pool, nat_pool, exact_strings, string_pool, local_ints, local_nats, local_strings
            )
            for f in schema["fields"]
        }
    return None


def extract_outcome_signature(ret_schema: Dict[str, Any], val: Any, exact_strings: List[str]) -> Any:
    kind = ret_schema["kind"]
    if kind in {"bool", "enum"}:
        return val
    if kind == "option":
        if val is None:
            return ("none",)
        return ("some", extract_outcome_signature(ret_schema["inner"], val, exact_strings))
    if kind in {"int", "nat"}:
        if isinstance(val, int) and not isinstance(val, bool):
            return "-" if val < 0 else ("0" if val == 0 else "+")
        return None
    if kind == "string":
        if isinstance(val, str):
            if val in exact_strings:
                return val
            return "empty" if val == "" else "nonempty"
        return None
    if kind == "list":
        if not isinstance(val, list):
            return None
        len_bucket = min(len(val), 2)
        inner = ret_schema["inner"]
        if inner["kind"] in {"bool", "enum", "option", "struct"}:
            item_sigs = list(dict.fromkeys(extract_outcome_signature(inner, x, exact_strings) for x in val[:4]))
            return (len_bucket, tuple(sorted(item_sigs, key=repr)))
        return len_bucket
    if kind == "struct":
        if not isinstance(val, dict):
            return None
        return tuple(
            (f["name"], extract_outcome_signature(f["type"], val.get(f["name"]), exact_strings))
            for f in ret_schema["fields"]
        )
    return None


def collect_snapshot_values(val: Any) -> Tuple[List[int], List[int], List[str]]:
    ints: List[int] = []
    nats: List[int] = []
    strs: List[str] = []

    def walk(x: Any) -> None:
        if isinstance(x, bool) or x is None:
            return
        if isinstance(x, int):
            if x not in ints:
                ints.append(x)
            if x >= 0 and x not in nats:
                nats.append(x)
        elif isinstance(x, str):
            if x not in strs:
                strs.append(x)
        elif isinstance(x, list):
            for item in x:
                walk(item)
        elif isinstance(x, dict):
            for v in x.values():
                walk(v)

    walk(val)
    return ints, nats, strs


def mutate_value_for_type(
    val: Any,
    schema: Dict[str, Any],
    rng: random.Random,
    int_pool: List[int],
    nat_pool: List[int],
    exact_strings: List[str],
    string_pool: List[str],
    snap_ints: List[int],
    snap_nats: List[int],
    snap_strs: List[str],
) -> Any:
    kind = schema["kind"]
    if kind == "bool":
        return not bool(val)
    if kind == "enum":
        ctors = schema["ctors"]
        others = [c for c in ctors if c != val]
        return rng.choice(others) if others else rng.choice(ctors)
    if kind == "int":
        cur = val if isinstance(val, int) and not isinstance(val, bool) else 0
        r = rng.random()
        if r < 0.45:
            return cur + rng.choice([-2, -1, 1, 2])
        if r < 0.80:
            return rng.choice(int_pool)
        return rng.choice(snap_ints) if snap_ints else rng.choice(int_pool)
    if kind == "nat":
        cur = val if isinstance(val, int) and not isinstance(val, bool) and val >= 0 else 0
        r = rng.random()
        if r < 0.45:
            return max(0, cur + rng.choice([-2, -1, 1, 2]))
        if r < 0.80:
            return rng.choice(nat_pool)
        return rng.choice(snap_nats) if snap_nats else rng.choice(nat_pool)
    if kind == "string":
        cur = val if isinstance(val, str) else ""
        r = rng.random()
        if snap_strs and r < 0.40:
            return rng.choice(snap_strs)
        if r < 0.85:
            if exact_strings and rng.random() < 0.5:
                return rng.choice(exact_strings)
            return rng.choice(string_pool)
        return rng.choice([cur.upper(), cur.lower(), f" {cur} ", ""])
    if kind == "option":
        if val is None:
            return random_value_for_type(
                schema["inner"], rng, int_pool, nat_pool, exact_strings, string_pool, snap_ints, snap_nats, snap_strs
            )
        if rng.random() < 0.25:
            return None
        return mutate_value_for_type(
            val, schema["inner"], rng, int_pool, nat_pool, exact_strings, string_pool, snap_ints, snap_nats, snap_strs
        )
    if kind == "list":
        cur_list = list(val) if isinstance(val, list) else []
        inner = schema["inner"]
        if not cur_list:
            return [
                random_value_for_type(
                    inner, rng, int_pool, nat_pool, exact_strings, string_pool, snap_ints, snap_nats, snap_strs
                )
            ]
        r = rng.random()
        if r < 0.60:
            idx = rng.randrange(len(cur_list))
            cur_list[idx] = mutate_value_for_type(
                cur_list[idx], inner, rng, int_pool, nat_pool, exact_strings, string_pool, snap_ints, snap_nats, snap_strs
            )
            return cur_list
        if r < 0.75 and len(cur_list) < 5:
            pos = rng.randint(0, len(cur_list))
            new_item = random_value_for_type(
                inner, rng, int_pool, nat_pool, exact_strings, string_pool, snap_ints, snap_nats, snap_strs
            )
            cur_list.insert(pos, new_item)
            return cur_list
        if r < 0.90:
            idx = rng.randrange(len(cur_list))
            cur_list.pop(idx)
            return cur_list
        if len(cur_list) >= 2:
            i, j = rng.sample(range(len(cur_list)), 2)
            cur_list[i], cur_list[j] = cur_list[j], cur_list[i]
            return cur_list
        cur_list[0] = mutate_value_for_type(
            cur_list[0], inner, rng, int_pool, nat_pool, exact_strings, string_pool, snap_ints, snap_nats, snap_strs
        )
        return cur_list
    if kind == "struct":
        fields = schema["fields"]
        cur_obj = dict(val) if isinstance(val, dict) else {}
        if not fields:
            return cur_obj
        k = 2 if (len(fields) >= 2 and rng.random() < 0.25) else 1
        for f in rng.sample(fields, k):
            fn = f["name"]
            cur_obj[fn] = mutate_value_for_type(
                cur_obj.get(fn), f["type"], rng, int_pool, nat_pool, exact_strings, string_pool, snap_ints, snap_nats, snap_strs
            )
        return cur_obj
    return val


def mutate_args(
    args: List[Any],
    params: List[Dict[str, Any]],
    rng: random.Random,
    int_pool: List[int],
    nat_pool: List[int],
    exact_strings: List[str],
    string_pool: List[str],
) -> List[Any]:
    if not params:
        return []
    snap_ints, snap_nats, snap_strs = collect_snapshot_values(args)
    out = list(args)
    k = 2 if (len(params) > 1 and rng.random() < 0.25) else 1
    for idx in rng.sample(range(len(params)), k):
        out[idx] = mutate_value_for_type(
            out[idx],
            params[idx]["type"],
            rng,
            int_pool,
            nat_pool,
            exact_strings,
            string_pool,
            snap_ints,
            snap_nats,
            snap_strs,
        )
    return out


def normalize_seed_inputs(binding: Optional[Dict[str, Any]], params: List[Dict[str, Any]]) -> Tuple[List[List[Any]], Optional[str]]:
    if not binding:
        return [], None
    raw_seeds = binding.get("seedInputs") or []
    if not isinstance(raw_seeds, list):
        return [], f"seedInputs for {binding.get('lean')} must be a JSON array."
    if not params:
        return [], None
    normalized: List[List[Any]] = []
    for item in raw_seeds:
        if len(params) == 1:
            normalized.append([item])
        elif isinstance(item, list) and len(item) == len(params):
            normalized.append(list(item))
        else:
            return [], f"seedInputs entry for {binding.get('lean')} (arity {len(params)}) must be a JSON array of {len(params)} args."
    return normalized, None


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
        li, ln, ls = make_case_pools(rng, int_pool, nat_pool, exact_strings, string_pool)
        cases.append(
            [
                random_value_for_type(p["type"], rng, int_pool, nat_pool, exact_strings, string_pool, li, ln, ls)
                for p in params
            ]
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
            elif ft["kind"] == "option":
                inner = ft["inner"]
                none_cnt = sum(1 for r in results if isinstance(r, dict) and r.get(fn) is None)
                if inner["kind"] == "enum":
                    counts = {c: sum(1 for r in results if isinstance(r, dict) and r.get(fn) == c) for c in inner["ctors"]}
                    notes.append(f"{fn}(none={none_cnt}, " + ", ".join(f"{k}={v}" for k, v in counts.items()) + ")")
                else:
                    some_cnt = len(results) - none_cnt
                    notes.append(f"{fn}(none={none_cnt}, some={some_cnt})")
    return notes


def find_coverage_warnings(ret_schema: Dict[str, Any], results: List[Any]) -> Tuple[List[str], List[str]]:
    uncovered: List[str] = []
    thin: List[str] = []
    thin_thresh = max(5, len(results) // 100)

    def check_bucket(label: str, count: int) -> None:
        if count == 0:
            uncovered.append(label)
        elif count < thin_thresh:
            thin.append(f"{label} ({count}/{len(results)})")

    if ret_schema["kind"] == "bool":
        check_bucket("true", sum(1 for r in results if r is True))
        check_bucket("false", sum(1 for r in results if r is False))
    elif ret_schema["kind"] == "enum":
        for c in ret_schema["ctors"]:
            check_bucket(c, sum(1 for r in results if r == c))
    elif ret_schema["kind"] == "struct":
        for f in ret_schema["fields"]:
            fn = f["name"]
            ft = f["type"]
            if ft["kind"] == "bool":
                check_bucket(f"{fn}=true", sum(1 for r in results if isinstance(r, dict) and r.get(fn) is True))
                check_bucket(f"{fn}=false", sum(1 for r in results if isinstance(r, dict) and r.get(fn) is False))
            elif ft["kind"] == "enum":
                for c in ft["ctors"]:
                    check_bucket(f"{fn}={c}", sum(1 for r in results if isinstance(r, dict) and r.get(fn) == c))
            elif ft["kind"] == "option":
                inner = ft["inner"]
                none_cnt = sum(1 for r in results if isinstance(r, dict) and r.get(fn) is None)
                check_bucket(f"{fn}=none", none_cnt)
                if inner["kind"] == "enum":
                    for c in inner["ctors"]:
                        check_bucket(f"{fn}={c}", sum(1 for r in results if isinstance(r, dict) and r.get(fn) == c))
                else:
                    check_bucket(f"{fn}=some", len(results) - none_cnt)
    return uncovered, thin


def compute_formal_spec_hash(cwd: Path, cfg: Dict[str, Any]) -> str:
    formal_dir = cwd / cfg.get("formalDir", "formal")
    h = hashlib.sha256()
    if formal_dir.exists():
        for lean_file in sorted(formal_dir.rglob("*.lean")):
            if ".lake" in lean_file.parts:
                continue
            rel = str(lean_file.relative_to(formal_dir))
            h.update(rel.encode("utf-8"))
            h.update(b"\x00")
            h.update(lean_file.read_bytes())
            h.update(b"\x00")
    return h.hexdigest()[:16]


def sample_state_path(cwd: Path) -> Path:
    repo_key = hashlib.sha256(str(cwd.resolve()).encode("utf-8")).hexdigest()[:16]
    return Path(tempfile.gettempdir()) / f"ldd_sample_state_{repo_key}.json"


def cmd_sample(args: argparse.Namespace) -> int:
    cwd = Path.cwd()
    cfg, err = load_config(cwd)
    if err or cfg is None:
        return fail(err or "Failed to load ldd.json")

    sync_ok, sync_msg = check_toolchain_sync(cwd, cfg)
    if not sync_ok:
        return fail(f"Toolchain sync failed: {sync_msg}")

    formal_dir = cwd / cfg.get("formalDir", "formal")
    lake_bin = resolve_lake_binary(formal_dir)
    if not lake_bin:
        return fail("`ldd sample` requires Lean 4 `lake`.")

    target_fns = [args.fn] if args.fn else [b["lean"] for b in (cfg.get("bindings") or []) if b.get("lean")]
    if not target_fns:
        return fail("No Lean functions to sample. Pass --fn <Module.fn> or add bindings in ldd.json.")

    if not args.skip_audit:
        audit_rc = run_audit_and_lock(
            cwd, cfg, lake_bin, update_lock=False, quiet=args.json, extra_fns=target_fns
        )
        if audit_rc != 0:
            return audit_rc
    else:
        b_rc, b_out = run_lake_build(formal_dir, lake_bin)
        if b_rc != 0:
            return fail(f"`lake build` failed:\n{b_out}")

    reflection, r_err = reflect_bindings(cwd, cfg, lake_bin, fns_override=target_fns)
    if reflection is None:
        return fail(r_err)

    fd, tmp_runner = tempfile.mkstemp(prefix="ldd_runner_", suffix=".lean")
    os.close(fd)
    runner_path = Path(tmp_runner)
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

    try:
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
    finally:
        if runner_path.exists():
            runner_path.unlink()

    sample_state_path(cwd).write_text(
        json.dumps({"formalHash": compute_formal_spec_hash(cwd, cfg)}) + "\n",
        encoding="utf-8",
    )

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
    lang, lang_err = infer_lang(cfg)
    if lang_err or not lang:
        return None, None, lang_err or "Cannot determine host language."
    bindings_cfg = cfg.get("bindings") or []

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


def read_host_json_line(host_proc: subprocess.Popen[str], context: str) -> Tuple[Optional[Dict[str, Any]], str]:
    assert host_proc.stdout is not None
    while True:
        raw_host_line = host_proc.stdout.readline()
        if not raw_host_line:
            err_s = host_proc.stderr.read() if host_proc.stderr else ""
            return None, f"Host runner exited unexpectedly ({context}): {err_s}"
        stripped_host = raw_host_line.strip()
        if stripped_host.startswith("LDD_JSON:"):
            payload = stripped_host[len("LDD_JSON:"):]
            try:
                return json.loads(payload), ""
            except json.JSONDecodeError as exc:
                return None, f"Invalid JSON from host runner ({context}): {exc}: {payload}"


def locate_host_source(cwd: Path, binding: Dict[str, Any], lang: str) -> Optional[Path]:
    if binding.get("source"):
        p = (cwd / str(binding["source"])).resolve()
        return p if p.exists() else None
    host = str(binding.get("host", ""))
    if lang == "typescript" and "#" in host:
        rel = host.split("#", 1)[0]
        p = (cwd / rel).resolve()
        return p if p.exists() else None
    if lang == "elixir":
        m = re.match(r"^(.+?)\.[a-zA-Z0-9_!?]+/\d+$", host)
        if m:
            mod_name = m.group(1)
            mod_pat = re.compile(r"^\s*defmodule\s+" + re.escape(mod_name) + r"\b", re.MULTILINE)
            lib_dir = cwd / "lib"
            if lib_dir.exists():
                for ex_file in sorted(lib_dir.rglob("*.ex")):
                    try:
                        if mod_pat.search(ex_file.read_text(encoding="utf-8")):
                            return ex_file.resolve()
                    except OSError:
                        continue
    return None


def extract_executable_spans(source: str, suffix: str) -> List[Tuple[int, int, int, str]]:
    """Return (line_no, line_start_idx, span_start, span_end) for non-comment, non-string code."""
    spans: List[Tuple[int, int, int, str]] = []
    n = len(source)
    i = 0
    line_no = 1
    in_block_comment = False
    in_heredoc = False
    heredoc_delim = ""

    while i < n:
        line_start = i
        nl = source.find("\n", i)
        line_end = nl if nl != -1 else n
        line_text = source[line_start:line_end]
        stripped = line_text.lstrip()

        if in_block_comment:
            end_bc = line_text.find("*/")
            if end_bc == -1:
                i = line_end + 1 if nl != -1 else n
                line_no += 1
                continue
            j = line_start + end_bc + 2
            in_block_comment = False
        elif in_heredoc:
            end_hd = line_text.find(heredoc_delim)
            if end_hd == -1:
                i = line_end + 1 if nl != -1 else n
                line_no += 1
                continue
            j = line_start + end_hd + len(heredoc_delim)
            in_heredoc = False
        else:
            j = line_start

        if j == line_start and (
            stripped.startswith("import ")
            or stripped.startswith("export type ")
            or stripped.startswith("export interface ")
            or stripped.startswith("type ")
        ):
            i = line_end + 1 if nl != -1 else n
            line_no += 1
            continue

        cur_span_start: Optional[int] = None
        while j < line_end:
            ch = source[j]
            two = source[j:j + 2]
            three = source[j:j + 3]

            if three in ('"""', "'''") and suffix in {".ex", ".exs", ".py"}:
                if cur_span_start is not None:
                    spans.append((line_no, cur_span_start, j, source[cur_span_start:j]))
                    cur_span_start = None
                close_idx = source.find(three, j + 3, line_end)
                if close_idx == -1:
                    in_heredoc = True
                    heredoc_delim = three
                    j = line_end
                    break
                j = close_idx + 3
                continue

            if two == "/*" and suffix in {".ts", ".tsx", ".js", ".jsx", ".mjs"}:
                if cur_span_start is not None:
                    spans.append((line_no, cur_span_start, j, source[cur_span_start:j]))
                    cur_span_start = None
                close_idx = source.find("*/", j + 2, line_end)
                if close_idx == -1:
                    in_block_comment = True
                    j = line_end
                    break
                j = close_idx + 2
                continue

            if two == "//" and suffix in {".ts", ".tsx", ".js", ".jsx", ".mjs"}:
                break

            if ch == "#" and suffix in {".ex", ".exs", ".py"}:
                break

            if ch in ('"', "'", "`"):
                if cur_span_start is not None:
                    spans.append((line_no, cur_span_start, j, source[cur_span_start:j]))
                    cur_span_start = None
                quote = ch
                j += 1
                while j < line_end:
                    if source[j] == "\\":
                        j += 2
                        continue
                    if source[j] == quote:
                        j += 1
                        break
                    j += 1
                continue

            if cur_span_start is None:
                cur_span_start = j
            j += 1

        if cur_span_start is not None and j > cur_span_start:
            spans.append((line_no, cur_span_start, j, source[cur_span_start:j]))

        i = line_end + 1 if nl != -1 else n
        line_no += 1

    return spans


MUTATION_RULES: List[Tuple[str, re.Pattern[str], str]] = [
    ("equality", re.compile(r" === "), " !== "),
    ("equality", re.compile(r" !== "), " === "),
    ("equality", re.compile(r"(?<![=!]) == (?!=)"), " != "),
    ("equality", re.compile(r" != (?!=)"), " == "),
    ("relational", re.compile(r" <= "), " < "),
    ("relational", re.compile(r" < "), " <= "),
    ("relational", re.compile(r" >= "), " > "),
    ("relational", re.compile(r" > "), " >= "),
    ("boolean", re.compile(r" && "), " || "),
    ("boolean", re.compile(r" \|\| "), " && "),
    ("boolean", re.compile(r" and "), " or "),
    ("boolean", re.compile(r" or "), " and "),
    ("boolean", re.compile(r"\btrue\b"), "false"),
    ("boolean", re.compile(r"\bfalse\b"), "true"),
    ("arithmetic", re.compile(r" \+ "), " - "),
    ("arithmetic", re.compile(r" - "), " + "),
    ("arithmetic", re.compile(r" \* "), " + "),
]


def bound_fn_line_set(source: str, fn_names: Set[str]) -> Set[int]:
    lines = source.splitlines()
    prioritized: Set[int] = set()
    if not fn_names:
        return prioritized
    fn_pats = [
        re.compile(r"\b(?:function|const|let|var|def|defp)\s+" + re.escape(fn) + r"\b")
        for fn in fn_names
    ]
    in_target = False
    remaining = 0
    for idx, line in enumerate(lines, start=1):
        if any(p.search(line) for p in fn_pats):
            in_target = True
            remaining = 45
        elif in_target and re.match(r"^(?:export\s+(?:const|function|async\s+function)|def\s+|defp\s+)", line):
            in_target = False
        if in_target:
            prioritized.add(idx)
            remaining -= 1
            if remaining <= 0:
                in_target = False
    return prioritized


def generate_mutants(source: str, suffix: str, fn_names: Set[str], max_mutants: int) -> List[Dict[str, Any]]:
    spans = extract_executable_spans(source, suffix)
    prioritized_lines = bound_fn_line_set(source, fn_names)
    lines = source.splitlines()

    by_cat: Dict[str, List[Dict[str, Any]]] = {"equality": [], "relational": [], "boolean": [], "arithmetic": []}
    seen_offsets: Set[Tuple[int, str]] = set()

    for line_no, span_start, span_end, span_text in spans:
        is_prio = 0 if line_no in prioritized_lines else 1
        line_snippet = lines[line_no - 1].strip() if 0 <= line_no - 1 < len(lines) else span_text.strip()
        for cat, pat, repl in MUTATION_RULES:
            for m in pat.finditer(span_text):
                if cat == "arithmetic":
                    if (m.start() == 0 and span_start > 0 and source[span_start - 1] in ('"', "'", "`")) or (
                        m.end() == len(span_text) and span_end < len(source) and source[span_end] in ('"', "'", "`")
                    ):
                        continue
                abs_start = span_start + m.start()
                abs_end = span_start + m.end()
                key = (abs_start, repl)
                if key in seen_offsets:
                    continue
                seen_offsets.add(key)
                mutated_src = source[:abs_start] + repl + source[abs_end:]
                by_cat[cat].append(
                    {
                        "category": cat,
                        "line": line_no,
                        "desc": f"{m.group(0).strip()} -> {repl.strip()}",
                        "snippet": line_snippet,
                        "source": mutated_src,
                        "prio": is_prio,
                    }
                )

    for cat_list in by_cat.values():
        cat_list.sort(key=lambda item: (item["prio"], item["line"]))

    selected: List[Dict[str, Any]] = []
    cats = ["equality", "relational", "boolean", "arithmetic"]
    idx = 0
    while len(selected) < max_mutants:
        added = False
        for c in cats:
            if idx < len(by_cat[c]):
                selected.append(by_cat[c][idx])
                added = True
                if len(selected) >= max_mutants:
                    break
        if not added:
            break
        idx += 1
    return selected


def run_mutation_check(
    cwd: Path,
    cfg: Dict[str, Any],
    lang: str,
    reflection: Dict[str, Any],
    host_proc: Optional[subprocess.Popen[str]],
    baseline_cases: Dict[str, List[Tuple[List[Any], Any]]],
    args: argparse.Namespace,
) -> int:
    bindings_cfg = cfg.get("bindings") or []
    file_to_bindings: Dict[Path, List[Dict[str, Any]]] = {}
    for b in bindings_cfg:
        src_path = locate_host_source(cwd, b, lang)
        if src_path is None:
            if lang == "custom":
                print(f"[WARN] Skipping mutation check for {b['lean']}: set \"source\" on binding for hostCommand.")
            else:
                print(f"[WARN] Skipping mutation check for {b['lean']}: could not locate host source file.")
            continue
        file_to_bindings.setdefault(src_path, []).append(b)

    if not file_to_bindings:
        print("Mutation check: 0/0 tested (no host source files located).")
        return 0

    tested = 0
    killed = 0
    survived = 0
    compile_errors = 0

    for src_path, file_bindings in file_to_bindings.items():
        orig_source = src_path.read_text(encoding="utf-8")
        fn_names: Set[str] = set()
        for b in file_bindings:
            h = str(b.get("host", ""))
            if "#" in h:
                fn_names.add(h.split("#", 1)[1])
            elif "/" in h:
                fn_names.add(h.rsplit("/", 1)[0].rsplit(".", 1)[-1])
            else:
                fn_names.add(h)

        mutants = generate_mutants(orig_source, src_path.suffix, fn_names, args.max_mutants)
        if not mutants:
            continue

        rel_src = str(src_path.relative_to(cwd)) if src_path.is_relative_to(cwd) else str(src_path)
        for m_idx, mutant in enumerate(mutants, start=1):
            tmp_mutant_path: Optional[Path] = None
            try:
                if lang in {"typescript", "elixir"}:
                    assert host_proc is not None and host_proc.stdin is not None
                    if lang == "typescript":
                        tmp_mutant_path = src_path.parent / f".ldd_mutant_{os.getpid()}_{m_idx}{src_path.suffix}"
                        tmp_mutant_path.write_text(mutant["source"], encoding="utf-8")
                        load_req = {"cmd": "load_mutant", "origPath": str(src_path), "mutantPath": str(tmp_mutant_path)}
                    else:
                        fd, tmp_ex = tempfile.mkstemp(prefix="ldd_mutant_", suffix=".ex")
                        os.close(fd)
                        tmp_mutant_path = Path(tmp_ex)
                        tmp_mutant_path.write_text(mutant["source"], encoding="utf-8")
                        load_req = {"cmd": "load_mutant", "mutantPath": str(tmp_mutant_path)}

                    host_proc.stdin.write(json.dumps(load_req) + "\n")
                    host_proc.stdin.flush()
                    load_resp, load_err = read_host_json_line(host_proc, f"load_mutant {rel_src}:{mutant['line']}")
                    if load_resp is None or not load_resp.get("ok"):
                        compile_errors += 1
                        continue

                    outcome = "survived"
                    kill_detail = ""
                    error_detail = ""
                    for b in file_bindings:
                        lean_fn = b["lean"]
                        for case_idx, (case_args, expected_val) in enumerate(baseline_cases.get(lean_fn, []), start=1):
                            eval_req = {"id": case_idx, "fn": lean_fn, "args": case_args}
                            try:
                                host_proc.stdin.write(json.dumps(eval_req) + "\n")
                                host_proc.stdin.flush()
                            except BrokenPipeError:
                                outcome = "error"
                                error_detail = f"host runner closed pipe on {lean_fn} case #{case_idx}"
                                break
                            eval_resp, eval_err = read_host_json_line(host_proc, f"mutant {lean_fn}#{case_idx}")
                            if eval_resp is None:
                                outcome = "error"
                                error_detail = eval_err.strip()
                                break
                            if not eval_resp.get("ok"):
                                err_msg = str(eval_resp.get("error", ""))
                                if err_msg.startswith("Unbound function:") or err_msg.startswith("Arity mismatch"):
                                    outcome = "error"
                                    error_detail = err_msg
                                    break
                                outcome = "killed"
                                kill_detail = f"runtime error on {lean_fn} case #{case_idx}: {err_msg}"
                                break
                            if eval_resp["result"] != expected_val:
                                outcome = "killed"
                                kill_detail = f"mismatch on {lean_fn} case #{case_idx}"
                                break
                        if outcome != "survived":
                            break
                else:
                    # custom hostCommand with explicit "source"
                    src_path.write_text(mutant["source"], encoding="utf-8")
                    custom_proc, custom_tmp, custom_err = start_host_runner(cwd, cfg, reflection)
                    if custom_proc is None:
                        if custom_tmp and custom_tmp.exists():
                            custom_tmp.unlink()
                        compile_errors += 1
                        print(f"  [ERROR]    {rel_src}:{mutant['line']} ({mutant['desc']}): {custom_err}")
                        continue
                    try:
                        assert custom_proc.stdin is not None
                        outcome = "survived"
                        kill_detail = ""
                        error_detail = ""
                        for b in file_bindings:
                            lean_fn = b["lean"]
                            for case_idx, (case_args, expected_val) in enumerate(baseline_cases.get(lean_fn, []), start=1):
                                eval_req = {"id": case_idx, "fn": lean_fn, "args": case_args}
                                try:
                                    custom_proc.stdin.write(json.dumps(eval_req) + "\n")
                                    custom_proc.stdin.flush()
                                except BrokenPipeError:
                                    outcome = "error"
                                    error_detail = f"host runner closed pipe on {lean_fn} case #{case_idx}"
                                    break
                                eval_resp, eval_err = read_host_json_line(custom_proc, f"mutant {lean_fn}#{case_idx}")
                                if eval_resp is None:
                                    outcome = "error"
                                    error_detail = eval_err.strip()
                                    break
                                if not eval_resp.get("ok"):
                                    err_msg = str(eval_resp.get("error", ""))
                                    if err_msg.startswith("Unbound function:") or err_msg.startswith("Arity mismatch"):
                                        outcome = "error"
                                        error_detail = err_msg
                                        break
                                    outcome = "killed"
                                    kill_detail = f"runtime error on {lean_fn} case #{case_idx}: {err_msg}"
                                    break
                                if eval_resp["result"] != expected_val:
                                    outcome = "killed"
                                    kill_detail = f"mismatch on {lean_fn} case #{case_idx}"
                                    break
                            if outcome != "survived":
                                break
                    finally:
                        try:
                            if custom_proc.stdin:
                                custom_proc.stdin.close()
                        except OSError:
                            pass
                        try:
                            custom_proc.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            custom_proc.kill()
                        if custom_tmp and custom_tmp.exists():
                            custom_tmp.unlink()
                        src_path.write_text(orig_source, encoding="utf-8")

                if outcome == "error":
                    compile_errors += 1
                    print(f"  [ERROR]    {rel_src}:{mutant['line']} ({mutant['desc']}): {error_detail}")
                else:
                    tested += 1
                    if outcome == "killed":
                        killed += 1
                        print(f"  [KILLED]   {rel_src}:{mutant['line']} ({mutant['desc']}) via {kill_detail}")
                    else:
                        survived += 1
                        print(f"  [SURVIVED] {rel_src}:{mutant['line']} ({mutant['desc']}): {mutant['snippet']}")
            finally:
                if tmp_mutant_path and tmp_mutant_path.exists():
                    tmp_mutant_path.unlink()
                if lang == "custom" and src_path.read_text(encoding="utf-8") != orig_source:
                    src_path.write_text(orig_source, encoding="utf-8")

        if lang in {"typescript", "elixir"} and host_proc is not None and host_proc.stdin is not None:
            restore_req = (
                {"cmd": "load_mutant", "origPath": str(src_path), "mutantPath": str(src_path)}
                if lang == "typescript"
                else {"cmd": "load_mutant", "mutantPath": str(src_path)}
            )
            host_proc.stdin.write(json.dumps(restore_req) + "\n")
            host_proc.stdin.flush()
            read_host_json_line(host_proc, f"restore {rel_src}")

    print(
        f"Mutation check: {killed}/{tested} killed"
        + (f" ({survived} survived" if survived else " (0 survived")
        + (f", {compile_errors} compile/runner errors)" if compile_errors else ")")
    )
    if tested == 0 and compile_errors > 0:
        return fail("Mutation check failed: all mutants failed to run (compile/runner errors).")
    if tested > 0 and killed == 0:
        return fail("Mutation check killed 0 mutants; check bindings or test coverage.")
    if args.strict_mutate and survived > 0:
        return fail(f"Mutation check failed (--strict-mutate): {survived} mutant(s) survived.")
    return 0


def run_auto_fuzz_verify(cwd: Path, cfg: Dict[str, Any], lake_bin: str, args: argparse.Namespace) -> int:
    formal_dir = cwd / cfg.get("formalDir", "formal")
    reflection, r_err = reflect_bindings(cwd, cfg, lake_bin)
    if reflection is None:
        return fail(r_err)

    lang, lang_err = infer_lang(cfg)
    if lang_err or not lang:
        return fail(lang_err or "Cannot determine host language.")

    fd, tmp_runner = tempfile.mkstemp(prefix="ldd_runner_", suffix=".lean")
    os.close(fd)
    runner_path = Path(tmp_runner)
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
        if runner_path.exists():
            runner_path.unlink()
        return fail(host_err)

    try:
        assert lean_proc.stdin is not None and lean_proc.stdout is not None
        assert host_proc.stdin is not None and host_proc.stdout is not None

        binding_by_lean = {b["lean"]: b for b in (cfg.get("bindings") or []) if b.get("lean")}
        total_checked = 0
        baseline_cases: Dict[str, List[Tuple[List[Any], Any]]] = {}
        for fn_schema in reflection["functions"]:
            fname = fn_schema["name"]
            params = fn_schema.get("params", [])
            ret_schema = fn_schema["returnType"]
            literals = fn_schema.get("literals", [])
            str_literals = fn_schema.get("stringLiterals", [])
            int_pool = build_int_pool(literals, non_negative=False)
            nat_pool = build_int_pool(literals, non_negative=True)
            exact_strings, string_pool = build_string_pool(str_literals)

            if args.case is not None and (args.case < 1 or args.case > args.cases):
                return fail(f"--case {args.case} out of range (1..{args.cases})")

            seed_cases, seed_err = normalize_seed_inputs(binding_by_lean.get(fname), params)
            if seed_err:
                return fail(seed_err)

            boundary_cases: List[List[Any]] = []
            if params:
                per_param = [boundary_values_for_type(p["type"], int_pool, nat_pool, exact_strings) for p in params]
                max_b = max(len(x) for x in per_param)
                for i in range(max_b):
                    boundary_cases.append([choices[i % len(choices)] for choices in per_param])

            initial_cases = (seed_cases + boundary_cases)[: args.cases]
            explore_end = max(len(initial_cases), min(args.cases, max(64, args.cases // 4)))
            target_end = args.case if args.case is not None else args.cases

            rng = random.Random(args.seed)
            corpus: Dict[Any, List[List[Any]]] = {}
            corpus_pairs: Dict[Any, List[Tuple[List[Any], Any]]] = {}
            bucket_counts: Dict[Any, int] = {}
            bucket_attempts: Dict[Any, int] = {}
            results: List[Any] = []
            initial_pairs: List[Tuple[List[Any], Any]] = []
            all_pairs: List[Tuple[List[Any], Any]] = []
            checked_for_fn = 0

            for case_num in range(1, target_end + 1):
                if case_num <= len(initial_cases):
                    case_args = initial_cases[case_num - 1]
                elif case_num <= explore_end or not corpus or rng.random() >= 0.80:
                    li, ln, ls = make_case_pools(rng, int_pool, nat_pool, exact_strings, string_pool)
                    case_args = [
                        random_value_for_type(p["type"], rng, int_pool, nat_pool, exact_strings, string_pool, li, ln, ls)
                        for p in params
                    ]
                else:
                    buckets = list(corpus.keys())
                    weights = [
                        1.0 / ((bucket_counts[b] + 1.0) * (1.0 + 0.25 * bucket_attempts.get(b, 0)))
                        for b in buckets
                    ]
                    chosen_bucket = rng.choices(buckets, weights=weights, k=1)[0]
                    bucket_attempts[chosen_bucket] = bucket_attempts.get(chosen_bucket, 0) + 1
                    parent_args = rng.choice(corpus[chosen_bucket])
                    case_args = mutate_args(
                        parent_args, params, rng, int_pool, nat_pool, exact_strings, string_pool
                    )

                req = {"id": case_num, "fn": fname, "args": case_args}
                req_line = json.dumps(req) + "\n"
                send_to_host = args.case is None or case_num == args.case

                lean_proc.stdin.write(req_line)
                lean_proc.stdin.flush()
                if send_to_host:
                    host_proc.stdin.write(req_line)
                    host_proc.stdin.flush()

                lean_line = lean_proc.stdout.readline()
                if not lean_line:
                    err_s = lean_proc.stderr.read() if lean_proc.stderr else ""
                    return fail(f"Lean runner exited unexpectedly at {fname} case #{case_num}: {err_s}")

                lean_resp = json.loads(lean_line)
                if lean_resp.get("id") != case_num or not lean_resp.get("ok"):
                    return fail(f"Lean error on {fname} case #{case_num}: {lean_resp}")
                lean_val = lean_resp["result"]

                if send_to_host:
                    host_resp, host_read_err = read_host_json_line(host_proc, f"{fname} case #{case_num}")
                    if host_resp is None:
                        return fail(host_read_err)
                    if host_resp.get("id") != case_num or not host_resp.get("ok"):
                        return fail(f"Host error on {fname} case #{case_num}: {host_resp}")

                    host_val = host_resp["result"]
                    if lean_val != host_val:
                        print(f"ldd: MISMATCH in {fname} (seed={args.seed}, case={case_num})", file=sys.stderr)
                        print(f"  input: {json.dumps(case_args)}", file=sys.stderr)
                        print(f"  lean:  {json.dumps(lean_val)}", file=sys.stderr)
                        print(f"  host:  {json.dumps(host_val)}", file=sys.stderr)
                        print(f"  replay: ldd verify --cases {args.cases} --seed {args.seed} --case {case_num}", file=sys.stderr)
                        return 1

                    results.append(lean_val)
                    checked_for_fn += 1
                    total_checked += 1

                sig = extract_outcome_signature(ret_schema, lean_val, exact_strings)
                bucket_counts[sig] = bucket_counts.get(sig, 0) + 1
                if sig not in corpus:
                    corpus[sig] = []
                    corpus_pairs[sig] = []
                if len(corpus[sig]) < 16:
                    corpus[sig].append(case_args)
                    corpus_pairs[sig].append((case_args, lean_val))

                if args.mutate and send_to_host:
                    if case_num <= len(initial_cases):
                        initial_pairs.append((case_args, lean_val))
                    elif len(all_pairs) < 400:
                        all_pairs.append((case_args, lean_val))

            if args.mutate:
                fn_baseline: List[Tuple[List[Any], Any]] = []
                seen_baseline: Set[str] = set()

                def add_baseline(pair: Tuple[List[Any], Any]) -> None:
                    if len(fn_baseline) >= 400:
                        return
                    key = json.dumps(pair[0], sort_keys=True)
                    if key not in seen_baseline:
                        seen_baseline.add(key)
                        fn_baseline.append(pair)

                for pair in initial_pairs:
                    add_baseline(pair)
                max_bucket_len = max((len(v) for v in corpus_pairs.values()), default=0)
                for b_idx in range(max_bucket_len):
                    if len(fn_baseline) >= 400:
                        break
                    for b_key in corpus_pairs:
                        if b_idx < len(corpus_pairs[b_key]):
                            add_baseline(corpus_pairs[b_key][b_idx])
                for pair in all_pairs:
                    add_baseline(pair)
                baseline_cases[fname] = fn_baseline

            cov = summarize_return_coverage(ret_schema, results)
            cov_str = f" [{'; '.join(cov)}]" if cov else ""
            print(
                f"✓ Auto-fuzz parity passed: {fname} ({checked_for_fn}/{checked_for_fn} cases, "
                f"seed={args.seed}, {len(corpus)} buckets){cov_str}"
            )
            if args.case is None and args.cases >= 50:
                uncovered, thin = find_coverage_warnings(ret_schema, results)
                if uncovered:
                    print(f"[WARN] Uncovered return variant(s) in {fname}: {', '.join(uncovered)}")
                if thin:
                    print(f"[WARN] Thin coverage (<1%) in {fname}: {', '.join(thin)} (consider adding \"seedInputs\" in ldd.json)")

        print(f"All LDD auto-fuzz checks passed ({total_checked} total evaluations).")

        if args.mutate:
            try:
                if lean_proc.stdin:
                    lean_proc.stdin.close()
                lean_proc.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                lean_proc.kill()
            if lang == "custom":
                try:
                    if host_proc.stdin:
                        host_proc.stdin.close()
                    host_proc.wait(timeout=5)
                except (OSError, subprocess.TimeoutExpired):
                    host_proc.kill()
                return run_mutation_check(cwd, cfg, lang, reflection, None, baseline_cases, args)
            return run_mutation_check(cwd, cfg, lang, reflection, host_proc, baseline_cases, args)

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
        if runner_path.exists():
            runner_path.unlink()


def cmd_verify(args: argparse.Namespace) -> int:
    cwd = Path.cwd()
    cfg, err = load_config(cwd)
    if err or cfg is None:
        return fail(err or "Failed to load ldd.json")

    sync_ok, sync_msg = check_toolchain_sync(cwd, cfg)
    if not sync_ok:
        return fail(f"Toolchain sync failed: {sync_msg}")

    formal_dir = cwd / cfg.get("formalDir", "formal")
    lake_bin = resolve_lake_binary(formal_dir)
    if not lake_bin:
        return fail("`ldd verify` requires Lean 4 `lake`.")

    if not args.skip_audit:
        audit_rc = run_audit_and_lock(cwd, cfg, lake_bin, update_lock=args.update_lock, quiet=False)
        if audit_rc != 0:
            return audit_rc

    state_file = sample_state_path(cwd)
    if state_file.exists():
        try:
            saved_hash = json.loads(state_file.read_text(encoding="utf-8")).get("formalHash")
            if saved_hash and saved_hash != compute_formal_spec_hash(cwd, cfg):
                print(
                    "[WARN] Lean spec changed since last `ldd sample` — re-run `ldd sample` and re-confirm scenarios if rules changed."
                )
        except (OSError, json.JSONDecodeError):
            pass

    bindings = cfg.get("bindings") or []
    if not bindings:
        if args.update_lock:
            return 0
        return fail("No bindings configured in ldd.json.")

    return run_auto_fuzz_verify(cwd, cfg, lake_bin, args)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ldd", description="Lean-Driven Development (LDD) CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Idempotently initialize Lean 4 + LDD config (or --example)")
    p_init.add_argument("--project-name", default=None)
    p_init.add_argument("--formal-dir", default="formal")
    p_init.add_argument("--example", choices=["typescript", "elixir"], default=None)
    p_init.add_argument("--force", action="store_true")
    p_init.set_defaults(func=cmd_init)

    p_sample = sub.add_parser("sample", help="Kernel-audit and evaluate Lean spec on boundary or --input scenarios")
    p_sample.add_argument("--count", type=int, default=8)
    p_sample.add_argument("--seed", type=int, default=20261211)
    p_sample.add_argument("--fn", default=None, help="Lean function to sample (e.g. MyApp.Policy.decide)")
    p_sample.add_argument("--input", action="append", default=None, help="JSON input value (repeatable)")
    p_sample.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_sample.add_argument("--skip-audit", action="store_true")
    p_sample.set_defaults(func=cmd_sample)

    p_verify = sub.add_parser("verify", help="Run kernel audit, type-driven differential auto-fuzzing, and optional --mutate")
    p_verify.add_argument("--cases", type=int, default=2000)
    p_verify.add_argument("--seed", type=int, default=20261211)
    p_verify.add_argument("--case", type=int, default=None)
    p_verify.add_argument("--mutate", action="store_true", help="Run automated host-code mutation check")
    p_verify.add_argument("--max-mutants", type=int, default=12)
    p_verify.add_argument("--strict-mutate", action="store_true", help="Fail if any mutant survives")
    p_verify.add_argument("--update-lock", action="store_true", help="Create or update formal/theorems.lock.json")
    p_verify.add_argument("--skip-audit", action="store_true")
    p_verify.set_defaults(func=cmd_verify)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
