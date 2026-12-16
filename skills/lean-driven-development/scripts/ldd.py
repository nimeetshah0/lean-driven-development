#!/usr/bin/env python3
from __future__ import annotations

import argparse
import collections
import hashlib
import itertools
import json
import math
import os
import queue
import random
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
SKILL_DIR = SCRIPT_DIR.parent
TEMPLATES_DIR = SCRIPT_DIR / "templates"
AUDIT_SCRIPT = SCRIPT_DIR / "ldd-audit.lean"
REFLECT_SCRIPT = SCRIPT_DIR / "ldd-reflect.lean"
HOST_TS_SCRIPT = SCRIPT_DIR / "host_ts.mjs"
HOST_ELIXIR_SCRIPT = SCRIPT_DIR / "host_elixir.exs"


def fail(msg: str, code: int = 1) -> int:
    print(f"ldd: error: {msg}", file=sys.stderr)
    return code


HOST_PREFIX = "LDD_JSON:"
LEAN_BOOT_TIMEOUT_S = 300.0
LEAN_LSP_HINT = (
    "Tip (optional): add `lean-lsp-mcp` (`uvx lean-lsp-mcp`) to your MCP config "
    "for faster proof iteration (see README for Claude Code / Codex / Antigravity)."
)


def is_ci_env() -> bool:
    return os.environ.get("CI", "").strip().lower() in {"1", "true", "yes"}


class ManagedProcess:
    """Line-oriented subprocess with background stdout/stderr draining and read timeouts.

    stdout lines are pushed onto a queue by a daemon thread so reads can time out instead of
    blocking forever; stderr is continuously drained into a bounded ring buffer so a chatty child
    (Lean panics, console.error, compiler warnings) can never deadlock on a full stderr pipe.
    """

    _EOF = object()

    def __init__(
        self,
        cmd: Any,
        cwd: Path,
        env: Optional[Dict[str, str]] = None,
        shell: bool = False,
        stderr_lines: int = 400,
    ) -> None:
        self.proc = subprocess.Popen(
            cmd,
            cwd=str(cwd),
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            shell=shell,
            start_new_session=(os.name == "posix"),
        )
        self._stdout_q: "queue.Queue[Any]" = queue.Queue()
        self._stderr_buf: "collections.deque[str]" = collections.deque(maxlen=stderr_lines)
        self._eof = False
        self._t_out = threading.Thread(target=self._pump_stdout, daemon=True)
        self._t_err = threading.Thread(target=self._pump_stderr, daemon=True)
        self._t_out.start()
        self._t_err.start()

    def _pump_stdout(self) -> None:
        assert self.proc.stdout is not None
        try:
            for line in self.proc.stdout:
                self._stdout_q.put(line)
        except (OSError, ValueError):
            pass
        finally:
            self._stdout_q.put(self._EOF)

    def _pump_stderr(self) -> None:
        assert self.proc.stderr is not None
        try:
            for line in self.proc.stderr:
                self._stderr_buf.append(line)
        except (OSError, ValueError):
            pass

    def send(self, line: str) -> Optional[str]:
        """Write one line; returns an error string if the child's stdin is gone."""
        if self.proc.stdin is None:
            return "stdin closed"
        try:
            self.proc.stdin.write(line if line.endswith("\n") else line + "\n")
            self.proc.stdin.flush()
            return None
        except (BrokenPipeError, OSError, ValueError) as exc:
            return f"host runner closed pipe ({exc.__class__.__name__})"

    def read_line(self, timeout: float) -> Tuple[Optional[str], str]:
        """Returns (line, status) where status is 'ok', 'eof', or 'timeout'."""
        if self._eof:
            return None, "eof"
        try:
            item = self._stdout_q.get(timeout=max(0.001, timeout))
        except queue.Empty:
            return None, "timeout"
        if item is self._EOF:
            self._eof = True
            return None, "eof"
        return item, "ok"

    def stderr_tail(self, wait: float = 0.5) -> str:
        self._t_err.join(timeout=wait)
        return "".join(self._stderr_buf)

    def alive(self) -> bool:
        return self.proc.poll() is None

    def kill(self) -> None:
        if self.proc.poll() is None:
            try:
                if os.name == "posix":
                    os.killpg(self.proc.pid, signal.SIGKILL)
                else:
                    self.proc.kill()
            except (ProcessLookupError, PermissionError, OSError):
                try:
                    self.proc.kill()
                except OSError:
                    pass
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass

    def close(self, timeout: float = 5.0) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            pass
        # Always reap the whole process group (hostCommand runs via `sh -c`, whose children
        # would otherwise be orphaned holding our pipes).
        self.kill()


def read_json_response(
    mp: ManagedProcess, timeout: float, context: str, prefix: Optional[str] = HOST_PREFIX
) -> Tuple[Optional[Dict[str, Any]], str, str]:
    """Read the next protocol response. Returns (resp, status, error).

    status is 'ok', 'eof', 'timeout', or 'bad_json'. With a prefix, non-protocol lines (user
    logging) are skipped and the LAST occurrence of the prefix on a line is used, so partial
    writes without a trailing newline cannot swallow a response.
    """
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None, "timeout", f"timed out after {timeout:g}s waiting for response ({context})"
        line, status = mp.read_line(remaining)
        if status == "timeout":
            return None, "timeout", f"timed out after {timeout:g}s waiting for response ({context})"
        if status == "eof":
            mp.kill()
            return None, "eof", f"runner exited unexpectedly ({context}): {mp.stderr_tail().strip()}"
        assert line is not None
        if prefix is None:
            payload = line.strip()
            if not payload:
                continue
        else:
            idx = line.rfind(prefix)
            if idx == -1:
                continue
            payload = line[idx + len(prefix):].strip()
        try:
            resp = json.loads(payload)
        except json.JSONDecodeError as exc:
            return None, "bad_json", f"invalid JSON from runner ({context}): {exc}: {payload[:500]}"
        if not isinstance(resp, dict):
            return None, "bad_json", f"non-object JSON from runner ({context}): {payload[:500]}"
        return resp, "ok", ""


def json_strict_equal(a: Any, b: Any) -> bool:
    """Type-strict JSON equality: True != 1, 2.0 != 2, recursively through lists and objects."""
    if type(a) is not type(b):
        return False
    if isinstance(a, list):
        return len(a) == len(b) and all(json_strict_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(json_strict_equal(a[k], b[k]) for k in a)
    return a == b


def resolve_runtime_binary(
    name: str,
    probe_cwd: Optional[Path] = None,
    probe_args: Optional[List[str]] = None,
) -> Optional[str]:
    home = Path.home()
    asdf_dir = Path(os.environ.get("ASDF_DATA_DIR", str(home / ".asdf")))
    candidates: List[Path] = []
    which_bin = shutil.which(name)
    if which_bin:
        candidates.append(Path(which_bin))
    if name in {"lake", "lean"}:
        candidates.append(home / ".elan" / "bin" / name)
    candidates.extend(
        [
            Path(f"/opt/homebrew/bin/{name}"),
            Path(f"/usr/local/bin/{name}"),
            asdf_dir / "shims" / name,
            home / ".local" / "share" / "mise" / "shims" / name,
        ]
    )
    if name == "node":
        candidates.append(home / ".volta" / "bin" / "node")

    cwd_arg = str(probe_cwd) if probe_cwd and probe_cwd.exists() else None
    seen: Set[Path] = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        if candidate.exists() and os.access(candidate, os.X_OK):
            if not probe_args:
                return str(candidate)
            try:
                res = subprocess.run(
                    [str(candidate), *probe_args],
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


def resolve_lake_binary(probe_cwd: Optional[Path] = None) -> Optional[str]:
    return resolve_runtime_binary("lake", probe_cwd=probe_cwd, probe_args=["--version"])


def detect_lean_toolchain() -> str:
    lean_bin = resolve_runtime_binary("lean")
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
                m = re.search(r"version\s+(\d+)\.(\d+)\.(\d+(?:-rc\d+)?)", res.stdout)
                if m:
                    major, minor, patch = int(m.group(1)), int(m.group(2)), m.group(3)
                    if (major, minor) < (4, 22):
                        print(
                            f"[WARN] Detected Lean {major}.{minor}.{patch}; LDD is tested on Lean >= 4.22 (e.g. 4.36.0) "
                            "and older versions may lack `grind` or recent metaprogramming APIs.",
                            file=sys.stderr,
                        )
                    return f"leanprover/lean4:v{major}.{minor}.{patch}"
        except (OSError, subprocess.SubprocessError):
            pass
    return "leanprover/lean4:v4.36.0"


def resolve_config_path(cwd: Path, config_arg: Optional[str] = None) -> Path:
    raw = config_arg or os.environ.get("LDD_CONFIG") or "ldd.json"
    p = Path(raw).expanduser()
    return p if p.is_absolute() else (cwd / p)


def resolve_formal_dir(cwd: Path, cfg: Dict[str, Any]) -> Path:
    raw = cfg.get("formalDir", "formal")
    p = Path(str(raw)).expanduser()
    return p if p.is_absolute() else (cwd / p)


def display_path(p: Path, cwd: Path) -> str:
    try:
        return str(p.relative_to(cwd))
    except ValueError:
        return str(p)


def resolve_lock_path(cwd: Path, cfg: Dict[str, Any]) -> Tuple[Path, str]:
    if cfg.get("lockFile"):
        raw = str(cfg["lockFile"])
        p = Path(raw).expanduser()
        lock_path = p if p.is_absolute() else (cwd / p)
        return lock_path, raw
    lock_path = resolve_formal_dir(cwd, cfg) / "theorems.lock.json"
    return lock_path, display_path(lock_path, cwd)


def load_config(cwd: Path, config_arg: Optional[str] = None) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    cfg_path = resolve_config_path(cwd, config_arg)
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
    formal_dir = resolve_formal_dir(cwd, cfg)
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
    mods: List[str] = []
    if cfg.get("auditModules"):
        # Explicit auditModules are a floor, never a replacement: binding modules are always audited.
        for mod in cfg["auditModules"]:
            if mod not in mods:
                mods.append(str(mod))
    else:
        for mod in discover_lean_modules(resolve_formal_dir(cwd, cfg)):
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
    cfg_path = resolve_config_path(cwd, getattr(args, "config", None))
    is_external_cfg = cfg_path.resolve() != (cwd / "ldd.json").resolve()
    if args.formal_dir:
        formal_rel = args.formal_dir
        fp = Path(formal_rel).expanduser()
        formal_dir = fp if fp.is_absolute() else (cwd / fp)
    elif cfg_path.resolve().parent != cwd.resolve():
        formal_dir = cfg_path.parent / "formal"
        formal_rel = str(formal_dir)
    else:
        formal_rel = "formal"
        formal_dir = cwd / "formal"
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
            (cfg_path, json.dumps(ldd_cfg, indent=2) + "\n"),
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
        cfg_flag = f" --config {display_path(cfg_path, cwd)}" if is_external_cfg else ""
        print(f"Initialized LDD example ({lang}, namespace={ns}, toolchain={toolchain}).")
        print("Next steps:")
        print(f"  1. Eyeball Lean outputs:  ldd sample{cfg_flag}")
        print(f"  2. Run auto-fuzz verify:  ldd verify{cfg_flag} --mutate")
        print(LEAN_LSP_HINT)
        return 0

    ldd_cfg["bindings"] = []
    plumbing: List[Tuple[Path, str]] = [
        (cfg_path, json.dumps(ldd_cfg, indent=2) + "\n"),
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

    created_names = ", ".join(display_path(p, cwd) for p, _ in to_write)
    cfg_flag = f" --config {display_path(cfg_path, cwd)}" if is_external_cfg else ""
    cfg_label = display_path(cfg_path, cwd)
    print(f"Initialized LDD ({created_names}; namespace={ns}, toolchain={toolchain}).")
    if existing_mods:
        print(f"Detected existing Lean modules: {', '.join(existing_mods)}")
    print("Next steps:")
    print(f"  1. Write spec in {formal_rel}/{ns}/<Module>.lean, then run: ldd sample{cfg_flag} --fn {ns}.<Module>.<fn>")
    print(f"  2. Implement pure host code, add binding to {cfg_label}, and run: ldd verify{cfg_flag} --mutate")
    print(LEAN_LSP_HINT)
    return 0


def run_lake_build(formal_dir: Path, lake_bin: str) -> Tuple[int, str]:
    try:
        res = subprocess.run(
            [lake_bin, "build"],
            cwd=str(formal_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            timeout=LEAN_BOOT_TIMEOUT_S,
        )
        return res.returncode, res.stdout
    except subprocess.TimeoutExpired:
        return 1, f"`lake build` timed out after {LEAN_BOOT_TIMEOUT_S:g}s."


def run_kernel_audit(
    cwd: Path, cfg: Dict[str, Any], lake_bin: str, extra_fns: Optional[List[str]] = None
) -> Tuple[int, Optional[Dict[str, Any]], str]:
    formal_dir = resolve_formal_dir(cwd, cfg)
    modules = resolve_audit_modules(cwd, cfg, extra_fns=extra_fns)
    if not modules:
        return 1, None, "No Lean modules found under formalDir or bindings in ldd.json."

    b_rc, b_out = run_lake_build(formal_dir, lake_bin)
    if b_rc != 0:
        return b_rc, None, f"`lake build` failed:\n{b_out}"

    bound_fns = list(
        dict.fromkeys([b["lean"] for b in (cfg.get("bindings") or []) if b.get("lean")] + list(extra_fns or []))
    )
    audit_cmd = [lake_bin, "env", "lean", "--run", str(AUDIT_SCRIPT), "--"]
    if bound_fns:
        audit_cmd.extend(["--bindings", ",".join(bound_fns)])
    audit_cmd.extend(modules)

    try:
        audit_res = subprocess.run(
            audit_cmd,
            cwd=str(formal_dir),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=LEAN_BOOT_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return 1, None, f"ldd-audit timed out after {LEAN_BOOT_TIMEOUT_S:g}s."

    raw_out = audit_res.stdout.strip()
    if not raw_out:
        return 1, None, f"ldd-audit produced no output. stderr:\n{audit_res.stderr}"

    last_line = raw_out.splitlines()[-1]
    try:
        report = json.loads(last_line)
    except json.JSONDecodeError as exc:
        return 1, None, f"Could not parse ldd-audit JSON ({exc}):\n{raw_out}\n{audit_res.stderr}"
    for thm in report.get("theorems", []):
        canon = thm.pop("exprCanonical", None)
        if isinstance(canon, str):
            thm["exprHash"] = hashlib.sha256(canon.encode("utf-8")).hexdigest()[:32]
    return audit_res.returncode, report, audit_res.stderr


def strip_private_suffix(thm_name: str) -> str:
    return thm_name[:-10] if thm_name.endswith(" (private)") else thm_name


def normalize_lock_targets(raw_targets: Optional[List[str]]) -> Optional[List[str]]:
    if raw_targets is None:
        return None
    out: List[str] = []
    for item in raw_targets:
        for part in str(item).split(","):
            cleaned = part.strip()
            if cleaned and cleaned not in out:
                out.append(cleaned)
    return out


def matches_lock_target(thm_name: str, targets: List[str]) -> bool:
    base = strip_private_suffix(thm_name)
    return any(thm_name == t or base == t or base.startswith(t + ".") for t in targets)


def theorem_lock_diff(entry: Dict[str, Any], cur: Dict[str, Any]) -> Optional[str]:
    name = entry.get("name", "")
    old_type = entry.get("type")
    old_hash = entry.get("exprHash")
    if cur.get("type") != old_type:
        return (
            f"Locked theorem signature changed: {name}\n"
            f"  expected: {old_type}\n"
            f"  actual:   {cur.get('type')}"
        )
    if old_hash and cur.get("exprHash") and cur["exprHash"] != old_hash:
        return (
            f"Locked theorem elaborated expression changed: {name}\n"
            f"  expected hash: {old_hash}\n"
            f"  actual hash:   {cur['exprHash']}"
        )
    return None


def check_or_update_lock(
    cwd: Path,
    cfg: Dict[str, Any],
    report: Dict[str, Any],
    update_targets: Optional[List[str]],
    auto_create: bool = False,
) -> Tuple[bool, List[str], Optional[str], List[str]]:
    lock_path, lock_rel = resolve_lock_path(cwd, cfg)
    current_theorems = report.get("theorems", [])
    current_by_name = {t["name"]: t for t in current_theorems}

    if update_targets is not None:
        if not report.get("ok"):
            return (
                False,
                ["Refusing to update theorem lockfile: kernel audit failed (fix violations first)."],
                None,
                [],
            )
        if not lock_path.exists():
            if update_targets:
                missing_targets = [
                    t for t in update_targets if not any(matches_lock_target(n, [t]) for n in current_by_name)
                ]
                if missing_targets:
                    return (
                        False,
                        [f"--update-lock target '{t}' matched no current theorems." for t in missing_targets],
                        None,
                        [],
                    )
                selected = [t for t in current_theorems if matches_lock_target(t["name"], update_targets)]
            else:
                selected = current_theorems
            lock_doc = {
                "schemaVersion": 1,
                "modules": report.get("modules", []),
                "theorems": selected,
            }
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            lock_path.write_text(json.dumps(lock_doc, indent=2) + "\n", encoding="utf-8")
            return True, [], "created", []

        try:
            lock_doc = json.loads(lock_path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            return False, [f"Invalid JSON in {lock_path}: {exc}"], None, []

        existing_theorems = list(lock_doc.get("theorems", []))
        locked_names = {e.get("name") for e in existing_theorems if e.get("name")}

        if update_targets:
            all_known = locked_names | set(current_by_name.keys())
            missing_targets = [
                t for t in update_targets if not any(matches_lock_target(n, [t]) for n in all_known)
            ]
            if missing_targets:
                return (
                    False,
                    [
                        f"--update-lock target '{t}' matched no locked or current theorems."
                        for t in missing_targets
                    ],
                    None,
                    [],
                )
            non_target_diffs: List[str] = []
            non_target_names: List[str] = []
            for entry in existing_theorems:
                name = entry.get("name")
                if not name or matches_lock_target(name, update_targets):
                    continue
                if name not in current_by_name:
                    non_target_diffs.append(f"Locked theorem removed or renamed (outside --update-lock scope): {name}")
                    non_target_names.append(strip_private_suffix(name))
                    continue
                diff = theorem_lock_diff(entry, current_by_name[name])
                if diff:
                    non_target_diffs.append(diff + " (outside --update-lock scope)")
                    non_target_names.append(strip_private_suffix(name))
            if non_target_diffs:
                return False, non_target_diffs, None, non_target_names

        updated_cnt = 0
        added_cnt = 0
        removed_cnt = 0
        preserved_cnt = 0
        merged_theorems: List[Dict[str, Any]] = []

        for entry in existing_theorems:
            name = entry.get("name")
            if not name:
                continue
            in_scope = (not update_targets) or matches_lock_target(name, update_targets)
            if not in_scope:
                merged_theorems.append(entry)
                preserved_cnt += 1
            elif name not in current_by_name:
                removed_cnt += 1
            elif theorem_lock_diff(entry, current_by_name[name]) is None:
                merged_theorems.append(entry)
                preserved_cnt += 1
            else:
                merged_theorems.append(current_by_name[name])
                updated_cnt += 1

        for t in current_theorems:
            name = t["name"]
            if name not in locked_names and ((not update_targets) or matches_lock_target(name, update_targets)):
                merged_theorems.append(t)
                added_cnt += 1

        merged_theorems.sort(key=lambda t: t.get("name", ""))
        existing_mods = list(lock_doc.get("modules", []))
        if update_targets:
            active_mods = set(report.get("modules", []))
            merged_mods_set = set(existing_mods) | {
                m for m in active_mods if any(t.get("name", "").startswith(m + ".") for t in merged_theorems)
            }
            merged_mods = existing_mods if merged_mods_set == set(existing_mods) else sorted(merged_mods_set)
        else:
            merged_mods = (
                existing_mods
                if set(existing_mods) == set(report.get("modules", []))
                else report.get("modules", [])
            )

        if updated_cnt or added_cnt or removed_cnt or merged_mods != existing_mods:
            updated_doc = {
                "schemaVersion": lock_doc.get("schemaVersion", 1),
                "modules": merged_mods,
                "theorems": merged_theorems,
            }
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            lock_path.write_text(json.dumps(updated_doc, indent=2) + "\n", encoding="utf-8")

        summary = (
            f"updated ({updated_cnt} updated, {added_cnt} added, {removed_cnt} removed; "
            f"{preserved_cnt} unchanged preserved)"
        )
        return True, [], summary, []

    if not lock_path.exists():
        if auto_create and report.get("ok") and not is_ci_env():
            lock_doc = {
                "schemaVersion": 1,
                "modules": report.get("modules", []),
                "theorems": current_theorems,
            }
            lock_path.parent.mkdir(parents=True, exist_ok=True)
            lock_path.write_text(json.dumps(lock_doc, indent=2) + "\n", encoding="utf-8")
            return True, [], "created", []
        return True, [], None, []

    try:
        lock_doc = json.loads(lock_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        return False, [f"Invalid JSON in {lock_path}: {exc}"], None, []

    diffs: List[str] = []
    changed_names: List[str] = []
    locked_names: Set[str] = set()
    for entry in lock_doc.get("theorems", []):
        name = entry.get("name")
        if not name:
            continue
        locked_names.add(name)
        if name not in current_by_name:
            diffs.append(f"Locked theorem removed or renamed: {name}")
            changed_names.append(strip_private_suffix(name))
            continue
        diff = theorem_lock_diff(entry, current_by_name[name])
        if diff:
            diffs.append(diff)
            changed_names.append(strip_private_suffix(name))
    if diffs:
        return False, diffs, None, changed_names

    if auto_create and report.get("ok") and not is_ci_env():
        new_thms = [t for t in current_theorems if t["name"] not in locked_names]
        if new_thms:
            merged_thms = sorted(list(lock_doc.get("theorems", [])) + new_thms, key=lambda t: t.get("name", ""))
            merged_mods = sorted(set(lock_doc.get("modules", [])) | set(report.get("modules", [])))
            updated_doc = {
                "schemaVersion": lock_doc.get("schemaVersion", 1),
                "modules": merged_mods,
                "theorems": merged_thms,
            }
            lock_path.write_text(json.dumps(updated_doc, indent=2) + "\n", encoding="utf-8")
            return True, [], f"appended {len(new_thms)}", []

    return True, [], None, []


def run_audit_and_lock(
    cwd: Path,
    cfg: Dict[str, Any],
    lake_bin: str,
    update_lock: Optional[List[str]] = None,
    quiet: bool = False,
    extra_fns: Optional[List[str]] = None,
    audit_out: Optional[Dict[str, Any]] = None,
    auto_create_lock: bool = False,
) -> int:
    rc, report, stderr = run_kernel_audit(cwd, cfg, lake_bin, extra_fns=extra_fns)
    if report is None:
        return fail(stderr)

    update_targets = normalize_lock_targets(update_lock)
    lock_ok, lock_diffs, lock_action, changed_names = check_or_update_lock(
        cwd, cfg, report, update_targets=update_targets, auto_create=auto_create_lock
    )
    overall_ok = bool(report.get("ok")) and lock_ok

    if not quiet:
        print(
            f"Kernel audit: {'PASS' if report.get('ok') else 'FAIL'} "
            f"({report.get('theoremCount', 0)} theorems across {', '.join(report.get('modules', []))})"
        )
    # Warnings always surface; in quiet mode (e.g. `ldd sample --json`) they go to stderr so
    # stdout stays machine-readable JSON.
    for w in report.get("warnings", []):
        print(f"  [WARN:{w['kind']}] {w['decl']}: {w['detail']}", file=sys.stderr if quiet else sys.stdout)
    for v in report.get("violations", []):
        print(f"  [VIOLATION:{v['kind']}] {v['decl']}: {v['detail']}", file=sys.stderr)

    lock_path, lock_rel = resolve_lock_path(cwd, cfg)
    if audit_out is not None:
        audit_out.update(
            {
                "modules": report.get("modules", []),
                "theoremCount": report.get("theoremCount", 0),
                "warnings": len(report.get("warnings", [])),
                "lockChecked": lock_path.exists(),
            }
        )
    if lock_action and lock_action.startswith("updated"):
        if not quiet:
            detail = lock_action[len("updated"):].strip()
            suffix = f" {detail}" if detail else ""
            print(f"Updated theorem lockfile: {lock_rel}{suffix}")
    elif lock_action == "created":
        if not quiet:
            print(f"Created theorem lockfile: {lock_rel}")
    elif lock_action and lock_action.startswith("appended "):
        if not quiet:
            n_added = lock_action.split(" ", 1)[1]
            print(f"Appended {n_added} new theorem(s) to theorem lockfile: {lock_rel}")
    elif update_targets is not None:
        print("Theorem lockfile update refused:", file=sys.stderr)
        for d in lock_diffs:
            print(f"  {d}", file=sys.stderr)
    elif not lock_ok:
        if changed_names:
            scoped_cmd = "ldd verify --update-lock " + " ".join(changed_names)
            print(f"Theorem lockfile check: FAIL (if intentional, run: {scoped_cmd})", file=sys.stderr)
        else:
            print(
                "Theorem lockfile check: FAIL (use `ldd verify --update-lock <TheoremOrModule>` if change is intentional)",
                file=sys.stderr,
            )
        for d in lock_diffs:
            print(f"  {d}", file=sys.stderr)
    elif not quiet and lock_path.exists():
        print(f"Theorem lockfile check: PASS ({lock_rel})")

    return 0 if overall_ok else 1


def reflect_bindings(
    cwd: Path, cfg: Dict[str, Any], lake_bin: str, fns_override: Optional[List[str]] = None
) -> Tuple[Optional[Dict[str, Any]], str]:
    formal_dir = resolve_formal_dir(cwd, cfg)
    fns = list(fns_override) if fns_override is not None else [b["lean"] for b in (cfg.get("bindings") or []) if b.get("lean")]
    fns = list(dict.fromkeys(fns))
    modules = resolve_audit_modules(cwd, cfg, extra_fns=fns)
    if not modules or not fns:
        return None, "No Lean functions to reflect. Pass --fn <Module.fn> or add bindings in ldd.json."

    try:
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
            timeout=LEAN_BOOT_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        return None, f"ldd-reflect timed out after {LEAN_BOOT_TIMEOUT_S:g}s."
    if res.returncode != 0 or not res.stdout.strip():
        return None, f"ldd-reflect failed:\n{res.stderr}\n{res.stdout}"
    try:
        return json.loads(res.stdout.strip().splitlines()[-1]), ""
    except json.JSONDecodeError as exc:
        return None, f"Failed to parse ldd-reflect output ({exc}):\n{res.stdout}"


def safe_ident(name: str) -> str:
    out: List[str] = []
    for ch in name:
        if ch == "_":
            out.append("_u_")
        elif ch == ".":
            out.append("_d_")
        elif ch.isalnum():
            out.append(ch)
        else:
            out.append(f"_x{ord(ch):x}_")
    return "".join(out)


def json_field_key(lean_field: str) -> str:
    if len(lean_field) >= 2 and lean_field.startswith("«") and lean_field.endswith("»"):
        return lean_field[1:-1]
    return lean_field


LEAN_KEYWORDS = {
    "match", "with", "do", "let", "in", "if", "then", "else", "fun", "for", "return",
    "where", "def", "theorem", "structure", "inductive", "class", "instance", "namespace",
    "section", "end", "open", "import", "variable", "universe", "by", "have", "show",
    "from", "at", "type", "Type", "Prop", "Sort", "true", "false", "mut", "try", "catch",
}


def lean_field_ref(lean_field: str) -> str:
    if len(lean_field) >= 2 and lean_field.startswith("«") and lean_field.endswith("»"):
        return lean_field
    if lean_field in LEAN_KEYWORDS or not re.match(r"^[A-Za-z_][A-Za-z0-9_']*$", lean_field):
        return f"«{lean_field}»"
    return lean_field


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
        return f"(match {var_name} with | .null => Except.ok none | v => ({inner}).map some)"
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
                c_json = json.dumps(json_field_key(c))
                lines.append(f"  | .str {c_json} => return .{c}")
            lines.append(f'  | other => throw s!"Invalid {sname}: {{other.compress}}"')
            lines.append("")
            lines.append(f"private def encode_{ident} (x : {sname}) : Json := match x with")
            for c in t["ctors"]:
                c_json = json.dumps(json_field_key(c))
                lines.append(f"  | .{c} => Json.str {c_json}")
            lines.append("")
        elif t["kind"] == "struct":
            field_names = [f["name"] for f in t["fields"]]
            field_keys = [json_field_key(fn) for fn in field_names]
            allowed_lit = "[" + ", ".join(json.dumps(k) for k in field_keys) + "]"
            lines.append(f"private def decode_{ident} (j : Json) : Except String {sname} := do")
            lines.append("  let obj ← j.getObj?")
            lines.append(f"  let allowed : List String := {allowed_lit}")
            lines.append("  for (k, _) in obj.toArray do")
            lines.append("    if !allowed.contains k then")
            lines.append('      throw s!"Unknown JSON field \'{k}\'"')
            for idx, f in enumerate(t["fields"]):
                fn = f["name"]
                fk = json_field_key(fn)
                fk_lit = json.dumps(fk)
                ft = f["type"]
                if ft["kind"] == "option":
                    dec = lean_decode_expr(ft, "rawVal")
                    lines.append(f"  let f{idx} ← match obj.get? {fk_lit} with")
                    lines.append("    | none => pure none")
                    lines.append(f"    | some rawVal => {dec}")
                else:
                    dec = lean_decode_expr(ft, "rawVal")
                    lines.append(f"  let f{idx} ← match obj.get? {fk_lit} with")
                    lines.append(f'    | none => throw "Missing required field \'{fk}\'"')
                    lines.append(f"    | some rawVal => {dec}")
            struct_assigns = ", ".join(f"{lean_field_ref(fn)} := f{idx}" for idx, fn in enumerate(field_names))
            lines.append(f"  return {{ {struct_assigns} }}")
            lines.append("")
            field_pairs = ", ".join(
                f'({json.dumps(json_field_key(fn))}, {lean_encode_expr(f["type"], f"x.{lean_field_ref(fn)}")})'
                for f in t["fields"]
                for fn in [f["name"]]
            )
            lines.append(f"private def encode_{ident} (x : {sname}) : Json :=")
            lines.append(f"  Json.mkObj [{field_pairs}]")
            lines.append("")

    lines.append("private def dispatchFn (fnName : String) (args : Array Json) : Except String Json := do")
    lines.append("  match fnName with")
    emitted_fns: Set[str] = set()
    for fn in reflection.get("functions", []):
        fname = fn["name"]
        if fname in emitted_fns:
            continue
        emitted_fns.add(fname)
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


def combine_boundary_tuples(per_slot: List[List[Any]]) -> List[List[Any]]:
    """Combine per-field/per-param boundary choices without diagonal aliasing on small domains."""
    if not per_slot:
        return []
    safe_slots = [choices if choices else [None] for choices in per_slot]
    max_len = max((len(c) for c in safe_slots), default=1)
    small_indices = [k for k, c in enumerate(safe_slots) if len(c) <= 4]
    small_prod = math.prod(max(1, len(safe_slots[k])) for k in small_indices) if small_indices else 1
    total = min(12, max(max_len, small_prod))

    strides: Dict[int, int] = {}
    stride = 1
    for k in small_indices:
        if stride < total:
            strides[k] = stride
            stride *= max(1, len(safe_slots[k]))

    out: List[List[Any]] = []
    for idx in range(total):
        row: List[Any] = []
        for k, choices in enumerate(safe_slots):
            if k in strides:
                row.append(choices[(idx // strides[k]) % len(choices)])
            else:
                row.append(choices[(idx + k) % len(choices)])
        out.append(row)
    return out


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
        if not inner_vals:
            return [[]]
        return [[], [inner_vals[0]], inner_vals[:2]]
    if kind == "struct":
        fields = schema["fields"]
        if not fields:
            return [{}]
        per_field = [boundary_values_for_type(f["type"], int_pool, nat_pool, exact_strings) for f in fields]
        return [
            {f["name"]: val for f, val in zip(fields, combo)}
            for combo in combine_boundary_tuples(per_field)
        ]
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
        cases.extend(combine_boundary_tuples(per_param)[:count])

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
    formal_dir = resolve_formal_dir(cwd, cfg)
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


def sample_state_path(cwd: Path, cfg: Optional[Dict[str, Any]] = None) -> Path:
    formal_dir = resolve_formal_dir(cwd, cfg or {}).resolve()
    repo_key = hashlib.sha256(f"{cwd.resolve()}|{formal_dir}".encode("utf-8")).hexdigest()[:16]
    return Path(tempfile.gettempdir()) / f"ldd_sample_state_{repo_key}.json"


def cmd_sample(args: argparse.Namespace) -> int:
    cwd = Path.cwd()
    cfg, err = load_config(cwd, getattr(args, "config", None))
    if err or cfg is None:
        return fail(err or "Failed to load ldd.json")

    sync_ok, sync_msg = check_toolchain_sync(cwd, cfg)
    if not sync_ok:
        return fail(f"Toolchain sync failed: {sync_msg}")

    formal_dir = resolve_formal_dir(cwd, cfg)
    lake_bin = resolve_lake_binary(formal_dir)
    if not lake_bin:
        return fail("`ldd sample` requires Lean 4 `lake`.")

    target_fns = [args.fn] if args.fn else [b["lean"] for b in (cfg.get("bindings") or []) if b.get("lean")]
    if not target_fns:
        return fail("No Lean functions to sample. Pass --fn <Module.fn> or add bindings in ldd.json.")

    if not args.skip_audit:
        audit_rc = run_audit_and_lock(
            cwd, cfg, lake_bin, update_lock=None, quiet=args.json, extra_fns=target_fns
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

    proc = ManagedProcess([lake_bin, "env", "lean", "--run", str(runner_path)], cwd=formal_dir)

    try:
        custom_inputs: List[Any] = []
        for raw_inp in (args.input or []):
            try:
                custom_inputs.append(json.loads(raw_inp))
            except json.JSONDecodeError as exc:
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
                        return fail(
                            f"--input for {fn_schema['name']} (arity {param_count}) must be a JSON array of {param_count} args."
                        )
            else:
                cases = generate_cases_for_fn(fn_schema, args.count, args.seed)

            for case_args in cases:
                req_id += 1
                req = {"id": req_id, "fn": fn_schema["name"], "args": case_args}
                send_err = proc.send(json.dumps(req))
                if send_err:
                    return fail(f"Lean runner exited unexpectedly: {send_err}: {proc.stderr_tail().strip()}")
                resp, _status, read_err = read_json_response(
                    proc, lean_timeout(args, first=(req_id == 1)), f"Lean {fn_schema['name']} #{req_id}", prefix=None
                )
                if resp is None:
                    return fail(f"Lean {read_err}")
                if not resp.get("ok"):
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

    finally:
        proc.close()
        if runner_path.exists():
            runner_path.unlink()

    sample_state_path(cwd, cfg).write_text(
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


def lean_timeout(args: argparse.Namespace, first: bool = False) -> float:
    """Lean runner deadline: generous on the first request (elaboration + imports), then bounded."""
    per_eval = float(getattr(args, "timeout", 5.0) or 5.0)
    if first:
        return max(LEAN_BOOT_TIMEOUT_S, per_eval)
    return max(30.0, per_eval * 6)


def write_bindings_file(cfg: Dict[str, Any], reflection: Dict[str, Any]) -> Path:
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
    return tmp_path


def spawn_host(cwd: Path, cfg: Dict[str, Any], lang: str, bindings_path: Path) -> Tuple[Optional[ManagedProcess], str]:
    host_cmd = cfg.get("hostCommand")
    try:
        if host_cmd:
            mp = ManagedProcess(
                host_cmd,
                cwd=cwd,
                env={**os.environ, "LDD_BINDINGS_FILE": str(bindings_path)},
                shell=True,
            )
            return mp, ""

        if lang == "typescript":
            node_bin = resolve_runtime_binary("node")
            if not node_bin:
                return None, "`node` binary not found in PATH (Node >= 22.18 is required for the TypeScript host)."
            cmd = [node_bin, str(HOST_TS_SCRIPT), str(bindings_path)]
        elif lang == "elixir":
            mix_bin = resolve_runtime_binary("mix")
            if not mix_bin:
                return None, "`mix` binary not found in PATH."
            cmd = [mix_bin, "run", "--no-start", str(HOST_ELIXIR_SCRIPT), "--", str(bindings_path)]
        else:
            return None, f"Unsupported lang '{lang}' in ldd.json (use 'typescript', 'elixir', or set 'hostCommand')."

        return ManagedProcess(cmd, cwd=cwd), ""
    except OSError as exc:
        return None, f"Failed to start host runner: {exc}"


def locate_host_source(cwd: Path, binding: Dict[str, Any], lang: str) -> Optional[Path]:
    if binding.get("source"):
        p = (cwd / str(binding["source"])).resolve()
        return p if p.exists() else None
    host = str(binding.get("host", ""))
    if lang == "typescript" and "#" in host:
        rel = host.rsplit("#", 1)[0]
        p = (cwd / rel).resolve()
        return p if p.exists() else None
    if lang == "elixir":
        m = re.match(r"^(.+?)\.[a-zA-Z0-9_!?]+/\d+$", host)
        if m:
            mod_name = m.group(1)
            mod_pat = re.compile(r"^\s*defmodule\s+" + re.escape(mod_name) + r"(?![\w.])", re.MULTILINE)
            lib_dirs = [cwd / "lib"] + sorted(p for p in (cwd / "apps").glob("*/lib") if p.is_dir())
            for lib_dir in lib_dirs:
                if not lib_dir.exists():
                    continue
                for ex_file in sorted(lib_dir.rglob("*.ex")):
                    try:
                        if mod_pat.search(ex_file.read_text(encoding="utf-8")):
                            return ex_file.resolve()
                    except OSError:
                        continue
    return None


def extract_executable_spans(source: str, suffix: str) -> List[Tuple[int, int, int, str]]:
    """Return (line_no, span_start, span_end, span_text) for non-comment, non-string code."""
    spans: List[Tuple[int, int, int, str]] = []
    n = len(source)
    i = 0
    line_no = 1
    in_block_comment = False
    in_heredoc = False
    in_template = False
    heredoc_delim = ""
    is_js_ts = suffix in {".ts", ".tsx", ".js", ".jsx", ".mjs"}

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
        elif in_template:
            j = line_start
            while j < line_end:
                if source[j] == "\\":
                    j += 2
                    continue
                if source[j] == "`":
                    j += 1
                    in_template = False
                    break
                j += 1
            if in_template:
                i = line_end + 1 if nl != -1 else n
                line_no += 1
                continue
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
                closed = False
                while j < line_end:
                    if source[j] == "\\":
                        j += 2
                        continue
                    if source[j] == quote:
                        j += 1
                        closed = True
                        break
                    j += 1
                if quote == "`" and is_js_ts and not closed:
                    in_template = True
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


def extract_function_blocks(source: str, suffix: str) -> Tuple[Dict[str, Set[int]], Set[str]]:
    """Map top-level JS/TS or Elixir function names to their line numbers and return exported names."""
    lines = source.splitlines()
    fn_to_lines: Dict[str, Set[int]] = {}
    exported: Set[str] = set()
    n = len(lines)

    if suffix in {".ts", ".tsx", ".js", ".jsx", ".mjs"}:
        fn_def_pat = re.compile(
            r"^(export\s+)?(?:default\s+)?(?:async\s+)?function\s+([A-Za-z_$][\w$]*)\b"
        )
        arrow_def_pat = re.compile(
            r"^(export\s+)?(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::[^=]+)?=\s*"
            r"(?:async\s+)?(?:function\b|\([^)]*\)\s*(?::[^=]+)?=>|[A-Za-z_$][\w$]*\s*=>)"
        )
        top_decl_pat = re.compile(
            r"^(?:export\s+|(?:async\s+)?function\s+|const\s+|let\s+|var\s+|type\s+|interface\s+|class\s+)"
        )
        starts: List[Tuple[int, str, bool]] = []
        for idx, line in enumerate(lines, start=1):
            m = fn_def_pat.match(line) or arrow_def_pat.match(line)
            if m:
                is_exp = bool(m.group(1))
                name = m.group(2)
                starts.append((idx, name, is_exp))
                if is_exp:
                    exported.add(name)
        for s_idx, (start_line, name, _) in enumerate(starts):
            next_start = starts[s_idx + 1][0] if s_idx + 1 < len(starts) else n + 1
            end_line = min(next_start, start_line + 200)
            block: Set[int] = set()
            for ln in range(start_line, end_line):
                if ln > start_line and top_decl_pat.match(lines[ln - 1]):
                    break
                block.add(ln)
            fn_to_lines.setdefault(name, set()).update(block)
        return fn_to_lines, exported

    if suffix in {".ex", ".exs"}:
        ex_def_pat = re.compile(r"^(\s*)(def|defp)\s+([a-zA-Z0-9_!?]+)")
        i = 0
        while i < n:
            m = ex_def_pat.match(lines[i])
            if not m:
                i += 1
                continue
            indent, kw, name = m.group(1), m.group(2), m.group(3)
            if kw == "def" and not name.startswith("__"):
                exported.add(name)
            start_line = i + 1
            block = {start_line}
            if ", do:" not in lines[i]:
                end_pat = re.compile(r"^" + re.escape(indent) + r"end\b")
                same_def_pat = re.compile(r"^" + re.escape(indent) + r"(?:def|defp)\s+")
                j = i + 1
                limit = min(n, i + 200)
                while j < limit:
                    if same_def_pat.match(lines[j]):
                        break
                    block.add(j + 1)
                    if end_pat.match(lines[j]):
                        j += 1
                        break
                    j += 1
                i = j
            else:
                i += 1
            fn_to_lines.setdefault(name, set()).update(block)
        return fn_to_lines, exported

    return fn_to_lines, exported


def bound_fn_line_set(source: str, suffix: str, fn_names: Set[str]) -> Tuple[Set[int], Set[str]]:
    """Return (lines belonging to bound functions + transitive same-file callees, reachable fn names)."""
    if not fn_names:
        return set(), set()
    fn_to_lines, _ = extract_function_blocks(source, suffix)
    reachable = set(fn_names) & set(fn_to_lines.keys())
    if not reachable:
        return set(), set()
    lines = source.splitlines()
    other_pats = {
        name: re.compile(r"\b" + re.escape(name) + r"\b")
        for name in fn_to_lines
    }
    changed = True
    while changed:
        changed = False
        for cur in list(reachable):
            cur_text = "\n".join(lines[ln - 1] for ln in sorted(fn_to_lines[cur]) if 1 <= ln <= len(lines))
            for cand, pat in other_pats.items():
                if cand not in reachable and pat.search(cur_text):
                    reachable.add(cand)
                    changed = True
    scoped: Set[int] = set()
    for name in reachable:
        scoped.update(fn_to_lines[name])
    return scoped, reachable


def generate_mutants(source: str, suffix: str, fn_names: Set[str], max_mutants: int) -> List[Dict[str, Any]]:
    spans = extract_executable_spans(source, suffix)
    scoped_lines, _ = bound_fn_line_set(source, suffix, fn_names)
    lines = source.splitlines()

    by_cat: Dict[str, List[Dict[str, Any]]] = {"equality": [], "relational": [], "boolean": [], "arithmetic": []}
    seen_offsets: Set[Tuple[int, str]] = set()

    for line_no, span_start, span_end, span_text in spans:
        if scoped_lines and line_no not in scoped_lines:
            continue
        is_prio = 0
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


class TerminationGuard:
    """Convert SIGINT/SIGTERM/SIGHUP into exceptions exactly once so `finally` blocks always run.

    Python's default SIGTERM/SIGHUP disposition kills the interpreter without running `finally`,
    which would leave an in-place hostCommand mutant (or `.ldd_mutant_*` temp files) behind when CI
    cancels a job or a terminal closes. Repeated signals are ignored while cleanup is in progress.
    """

    def __init__(self) -> None:
        self._prev: Dict[int, Any] = {}
        self._fired = False

    def _handler(self, signum: int, _frame: Any) -> None:
        if self._fired:
            return
        self._fired = True
        if signum == signal.SIGINT:
            raise KeyboardInterrupt
        raise SystemExit(128 + signum)

    def __enter__(self) -> "TerminationGuard":
        if threading.current_thread() is not threading.main_thread():
            return self
        for name in ("SIGINT", "SIGTERM", "SIGHUP"):
            sig = getattr(signal, name, None)
            if sig is None:
                continue
            try:
                self._prev[sig] = signal.signal(sig, self._handler)
            except (ValueError, OSError):
                continue
        return self

    def __exit__(self, *_exc: Any) -> bool:
        for sig, prev in self._prev.items():
            try:
                signal.signal(sig, prev)
            except (ValueError, OSError, TypeError):
                pass
        return False


def eval_mutant_cases(
    mp: ManagedProcess,
    file_bindings: List[Dict[str, Any]],
    baseline_cases: Dict[str, List[Tuple[List[Any], Any]]],
    timeout: float,
    first_timeout: float,
) -> Tuple[str, str]:
    """Run baseline cases against a (mutated) host. Returns (outcome, detail).

    outcome: 'survived', 'killed', 'timeout' (counted as killed), or 'error' (runner problem).
    """
    first = True
    for b in file_bindings:
        lean_fn = b["lean"]
        for case_idx, (case_args, expected_val) in enumerate(baseline_cases.get(lean_fn, []), start=1):
            send_err = mp.send(json.dumps({"id": case_idx, "fn": lean_fn, "args": case_args}))
            if send_err:
                return "error", f"{send_err} on {lean_fn} case #{case_idx}: {mp.stderr_tail().strip()}"
            wait_s = first_timeout if first else timeout
            first = False
            resp, status, err = read_json_response(mp, wait_s, f"mutant {lean_fn}#{case_idx}")
            if status == "timeout":
                return "timeout", f"timeout ({wait_s:g}s) on {lean_fn} case #{case_idx}"
            if resp is None:
                return "error", err.strip()
            if resp.get("id") != case_idx:
                return "error", f"response id mismatch on {lean_fn} case #{case_idx}: {resp}"
            if not resp.get("ok"):
                err_msg = str(resp.get("error", ""))
                if err_msg.startswith("Unbound function:") or err_msg.startswith("Arity mismatch"):
                    return "error", err_msg
                return "killed", f"runtime error on {lean_fn} case #{case_idx}: {err_msg}"
            if "result" not in resp:
                return "error", f"host response missing 'result' on {lean_fn} case #{case_idx}"
            if not json_strict_equal(resp["result"], expected_val):
                return "killed", f"mismatch on {lean_fn} case #{case_idx}"
    return "survived", ""


def run_mutation_check(
    cwd: Path,
    cfg: Dict[str, Any],
    lang: str,
    host_holder: Dict[str, Optional[ManagedProcess]],
    bindings_path: Path,
    baseline_cases: Dict[str, List[Tuple[List[Any], Any]]],
    args: argparse.Namespace,
    mut_out: Optional[Dict[str, Any]] = None,
) -> int:
    with TerminationGuard():
        return _run_mutation_check(cwd, cfg, lang, host_holder, bindings_path, baseline_cases, args, mut_out)


def _run_mutation_check(
    cwd: Path,
    cfg: Dict[str, Any],
    lang: str,
    host_holder: Dict[str, Optional[ManagedProcess]],
    bindings_path: Path,
    baseline_cases: Dict[str, List[Tuple[List[Any], Any]]],
    args: argparse.Namespace,
    mut_out: Optional[Dict[str, Any]] = None,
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
        return fail(
            "Mutation check could not locate any host source file; set \"source\" on bindings "
            "(required for hostCommand) so --mutate actually tests something."
        )

    eval_timeout = float(args.timeout)
    load_timeout = max(float(args.load_timeout), eval_timeout)
    boot_timeout = max(float(args.boot_timeout), eval_timeout)
    persistent = lang in {"typescript", "elixir"}
    host_fresh = False

    def restart_host() -> Optional[str]:
        nonlocal host_fresh
        old = host_holder.get("host")
        if old is not None:
            old.kill()
        new_host, spawn_err = spawn_host(cwd, cfg, lang, bindings_path)
        host_holder["host"] = new_host
        host_fresh = True
        return spawn_err if new_host is None else None

    tested = 0
    killed = 0
    survived = 0
    compile_errors = 0
    total_mutants = 0

    for src_path, file_bindings in file_to_bindings.items():
        orig_source = src_path.read_text(encoding="utf-8")
        fn_names: Set[str] = set()
        for b in file_bindings:
            h = str(b.get("host", ""))
            if "#" in h:
                fn_names.add(h.rsplit("#", 1)[1])
            elif "/" in h:
                fn_names.add(h.rsplit("/", 1)[0].rsplit(".", 1)[-1])
            else:
                fn_names.add(h)

        mutants = generate_mutants(orig_source, src_path.suffix, fn_names, args.max_mutants)
        if not mutants:
            continue
        total_mutants += len(mutants)

        rel_src = str(src_path.relative_to(cwd)) if src_path.is_relative_to(cwd) else str(src_path)
        if lang == "typescript":
            for stale in src_path.parent.glob(".ldd_mutant_*"):
                try:
                    if stale.is_file():
                        stale.unlink()
                except OSError:
                    pass
        orig_stat = src_path.stat() if lang == "custom" else None
        host_dirty = False
        try:
            for m_idx, mutant in enumerate(mutants, start=1):
                tmp_mutant_path: Optional[Path] = None
                outcome = "error"
                detail = ""
                try:
                    if persistent:
                        host = host_holder.get("host")
                        if host is None or not host.alive():
                            spawn_err = restart_host()
                            if spawn_err:
                                return fail(f"Could not restart host runner during --mutate: {spawn_err}")
                            host = host_holder["host"]
                        assert host is not None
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

                        host_dirty = True
                        send_err = host.send(json.dumps(load_req))
                        if send_err:
                            outcome, detail = "error", f"load_mutant: {send_err}: {host.stderr_tail().strip()}"
                            restart_host()
                        else:
                            wait_s = boot_timeout if host_fresh else load_timeout
                            host_fresh = False
                            load_resp, load_status, load_err = read_json_response(
                                host, wait_s, f"load_mutant {rel_src}:{mutant['line']}"
                            )
                            if load_resp is None:
                                outcome, detail = "error", f"load_mutant: {load_err.strip()}"
                                restart_host()
                            elif not load_resp.get("ok"):
                                outcome, detail = "error", f"mutant failed to load: {load_resp.get('error', '')}".strip()
                            else:
                                outcome, detail = eval_mutant_cases(
                                    host, file_bindings, baseline_cases, eval_timeout, eval_timeout
                                )
                                if outcome in {"timeout", "error"}:
                                    # A fresh worker has the original code loaded, so no restore is needed.
                                    if restart_host() is None:
                                        host_dirty = False
                    else:
                        # custom hostCommand with explicit "source": mutate in place, restore in finally.
                        src_path.write_text(mutant["source"], encoding="utf-8")
                        custom_host, custom_err = spawn_host(cwd, cfg, lang, bindings_path)
                        if custom_host is None:
                            outcome, detail = "error", custom_err
                        else:
                            try:
                                outcome, detail = eval_mutant_cases(
                                    custom_host, file_bindings, baseline_cases, eval_timeout, boot_timeout
                                )
                            finally:
                                custom_host.close(timeout=5)
                                src_path.write_text(orig_source, encoding="utf-8")

                    if outcome == "error":
                        compile_errors += 1
                        print(f"  [ERROR]    {rel_src}:{mutant['line']} ({mutant['desc']}): {detail}")
                    else:
                        tested += 1
                        if outcome in {"killed", "timeout"}:
                            killed += 1
                            print(f"  [KILLED]   {rel_src}:{mutant['line']} ({mutant['desc']}) via {detail}")
                        else:
                            survived += 1
                            print(f"  [SURVIVED] {rel_src}:{mutant['line']} ({mutant['desc']}): {mutant['snippet']}")
                finally:
                    if tmp_mutant_path and tmp_mutant_path.exists():
                        tmp_mutant_path.unlink()
                    if lang == "custom" and src_path.read_text(encoding="utf-8") != orig_source:
                        src_path.write_text(orig_source, encoding="utf-8")
        finally:
            if orig_stat is not None:
                try:
                    os.utime(src_path, (orig_stat.st_atime, orig_stat.st_mtime))
                except OSError:
                    pass

        if persistent and host_dirty:
            host = host_holder.get("host")
            restored = False
            if host is not None and host.alive():
                restore_req = (
                    {"cmd": "load_mutant", "origPath": str(src_path), "mutantPath": str(src_path)}
                    if lang == "typescript"
                    else {"cmd": "load_mutant", "mutantPath": str(src_path)}
                )
                if not host.send(json.dumps(restore_req)):
                    restore_resp, _st, _err = read_json_response(host, load_timeout, f"restore {rel_src}")
                    restored = bool(restore_resp and restore_resp.get("ok"))
            if not restored:
                spawn_err = restart_host()
                if spawn_err:
                    return fail(f"Could not restore host runner after mutating {rel_src}: {spawn_err}")

    print(
        f"Mutation check: {killed}/{tested} killed"
        + (f" ({survived} survived" if survived else " (0 survived")
        + (f", {compile_errors} compile/runner errors)" if compile_errors else ")")
    )
    if mut_out is not None:
        mut_out.update(
            {
                "killed": killed,
                "tested": tested,
                "survived": survived,
                "compileErrors": compile_errors,
            }
        )
    if total_mutants == 0:
        print("[WARN] No mutation operators matched in the located host source files; nothing was mutated.")
    if tested == 0 and compile_errors > 0:
        return fail("Mutation check failed: all mutants failed to run (compile/runner errors).")
    if tested > 0 and killed == 0:
        return fail("Mutation check killed 0 mutants; check bindings or test coverage.")
    if args.strict_mutate and survived > 0:
        return fail(f"Mutation check failed (--strict-mutate): {survived} mutant(s) survived.")
    return 0


def extract_host_fn_name(host_spec: str) -> Optional[str]:
    h = str(host_spec or "").strip()
    if not h:
        return None
    if "#" in h:
        return h.rsplit("#", 1)[1]
    if "/" in h:
        return h.rsplit("/", 1)[0].rsplit(".", 1)[-1]
    return h


SEAM_SKIP_DIRS: Set[str] = {
    ".git",
    "node_modules",
    ".lake",
    "_build",
    "deps",
    "dist",
    "build",
    ".next",
    ".plasmo",
    "coverage",
    "formal",
    "__pycache__",
    ".venv",
    ".turbo",
}


def is_test_source_path(rel_path: str) -> bool:
    norm = "/" + rel_path.replace("\\", "/").lower()
    return (
        "/test/" in norm
        or "/tests/" in norm
        or "/__tests__/" in norm
        or ".test." in norm
        or ".spec." in norm
        or norm.endswith("_test.exs")
        or ".stories." in norm
    )


def collect_seam_report(cwd: Path, cfg: Dict[str, Any], lang: str) -> Dict[str, Any]:
    """Identify unbound exports in bound files and external call sites of bound host functions."""
    if lang not in {"typescript", "elixir"}:
        return {"unboundExports": {}, "callSites": {}}

    bindings_cfg = cfg.get("bindings") or []
    file_to_fns: Dict[Path, Set[str]] = {}
    bound_fn_names: Set[str] = set()
    for b in bindings_cfg:
        fn_name = extract_host_fn_name(b.get("host", ""))
        if fn_name:
            bound_fn_names.add(fn_name)
        src_path = locate_host_source(cwd, b, lang)
        if src_path is not None and fn_name:
            file_to_fns.setdefault(src_path, set()).add(fn_name)

    unbound_exports: Dict[str, List[str]] = {}
    for src_path, fn_names in sorted(file_to_fns.items(), key=lambda kv: str(kv[0])):
        try:
            src_text = src_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        _, exported_fns = extract_function_blocks(src_text, src_path.suffix)
        _, reachable = bound_fn_line_set(src_text, src_path.suffix, fn_names)
        unbound = sorted(exported_fns - reachable)
        if unbound:
            unbound_exports[display_path(src_path, cwd)] = unbound

    scan_fns = sorted(fn for fn in bound_fn_names if len(fn) >= 3)
    call_sites: Dict[str, List[str]] = {fn: [] for fn in scan_fns}
    if scan_fns:
        exts = {".ts", ".tsx", ".js", ".jsx", ".mjs"} if lang == "typescript" else {".ex", ".exs"}
        skip_line_pat = re.compile(r"^\s*(?://|#|/\*|\*|import\s|export\s+\{|alias\s)")
        fn_call_pats: Dict[str, re.Pattern[str]] = {}
        for fn in scan_fns:
            if lang == "elixir":
                fn_call_pats[fn] = re.compile(
                    r"(?:(?<![.\w])" + re.escape(fn) + r"\s*\(|\." + re.escape(fn) + r"\s*\(|\|>\s*(?:[\w.]+\.)?" + re.escape(fn) + r"\b)"
                )
            else:
                fn_call_pats[fn] = re.compile(r"(?:(?<![.\w])" + re.escape(fn) + r"\s*\(|\." + re.escape(fn) + r"\s*\()")

        bound_resolved = {p.resolve() for p in file_to_fns}
        scanned = 0
        for root, dirnames, filenames in os.walk(cwd):
            dirnames[:] = sorted(d for d in dirnames if d not in SEAM_SKIP_DIRS)
            for fname in sorted(filenames):
                if scanned >= 2000:
                    break
                if fname.startswith(".ldd_mutant_"):
                    continue
                fpath = Path(root) / fname
                if fpath.suffix not in exts:
                    continue
                if fpath.resolve() in bound_resolved:
                    continue
                rel = display_path(fpath, cwd)
                if is_test_source_path(rel):
                    continue
                scanned += 1
                try:
                    if fpath.stat().st_size > 512 * 1024:
                        continue
                    lines = fpath.read_text(encoding="utf-8", errors="replace").splitlines()
                except OSError:
                    continue
                for line_no, line in enumerate(lines, start=1):
                    if skip_line_pat.match(line):
                        continue
                    for fn, pat in fn_call_pats.items():
                        if pat.search(line):
                            loc = f"{rel}:{line_no}"
                            if loc not in call_sites[fn]:
                                call_sites[fn].append(loc)
            if scanned >= 2000:
                break

    filtered_sites = {fn: sites for fn, sites in call_sites.items() if sites}
    return {"unboundExports": unbound_exports, "callSites": filtered_sites}


def format_pr_markdown(
    audit_info: Optional[Dict[str, Any]],
    fn_summaries: List[Dict[str, Any]],
    mut_info: Optional[Dict[str, Any]],
    args: argparse.Namespace,
    seam_report: Optional[Dict[str, Any]] = None,
) -> str:
    lines: List[str] = ["### LDD Verification Summary", ""]
    if getattr(args, "skip_audit", False) or not audit_info:
        lines.append("- **Lean Kernel Audit:** SKIPPED (`--skip-audit`)")
    else:
        mods = ", ".join(audit_info.get("modules", []))
        lock_note = "; lockfile PASS" if audit_info.get("lockChecked") else "; lockfile not present"
        lines.append(
            f"- **Lean Kernel Audit:** PASS ({audit_info.get('theoremCount', 0)} theorems across {mods}; kernel-replayed{lock_note})"
        )

    total_evals = sum(s["cases"] for s in fn_summaries)
    if args.case is not None:
        lines.append(f"- **Auto-Fuzz Parity:** SINGLE-CASE REPLAY (case #{args.case}, seed `{args.seed}`)")
    else:
        lines.append(f"- **Auto-Fuzz Parity:** PASS ({total_evals} evaluations, seed `{args.seed}`)")

    if mut_info is not None:
        lines.append(
            f"- **Mutation Check:** {mut_info.get('killed', 0)}/{mut_info.get('tested', 0)} killed "
            f"({mut_info.get('survived', 0)} survived)"
        )

    lines.extend(["", "| Binding | Cases | Buckets | Coverage |", "| --- | --- | --- | --- |"])
    for s in fn_summaries:
        cov_txt = "; ".join(s["coverage"]) if s["coverage"] else "—"
        lines.append(f"| `{s['lean']}` → `{s['host']}` | {s['cases']} | {s['buckets']} | {cov_txt} |")

    if seam_report:
        unbound = seam_report.get("unboundExports") or {}
        sites = seam_report.get("callSites") or {}
        if unbound or sites:
            lines.extend(["", "#### Seam & Call-Site Audit", ""])
            for rel_file, exports in unbound.items():
                exp_str = ", ".join(f"`{e}`" for e in exports)
                lines.append(f"- Unbound export(s) in `{rel_file}`: {exp_str}")
            for fn_name, locs in sites.items():
                preview = ", ".join(f"`{loc}`" for loc in locs[:5])
                if len(locs) > 5:
                    preview += f" (+{len(locs) - 5} more)"
                lines.append(f"- Call sites of `{fn_name}`: {preview}")

    return "\n".join(lines)


def run_auto_fuzz_verify(
    cwd: Path,
    cfg: Dict[str, Any],
    lake_bin: str,
    args: argparse.Namespace,
    audit_info: Optional[Dict[str, Any]] = None,
) -> int:
    formal_dir = resolve_formal_dir(cwd, cfg)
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

    lean_proc = ManagedProcess([lake_bin, "env", "lean", "--run", str(runner_path)], cwd=formal_dir)
    tmp_bindings_path = write_bindings_file(cfg, reflection)
    host_proc, host_err = spawn_host(cwd, cfg, lang, tmp_bindings_path)
    if host_proc is None:
        lean_proc.kill()
        if tmp_bindings_path.exists():
            tmp_bindings_path.unlink()
        if runner_path.exists():
            runner_path.unlink()
        return fail(host_err)
    host_holder: Dict[str, Optional[ManagedProcess]] = {"host": host_proc}

    eval_timeout = float(args.timeout)
    boot_timeout = max(float(args.boot_timeout), eval_timeout)
    lean_first = True
    host_first = True

    try:
        binding_by_lean = {b["lean"]: b for b in (cfg.get("bindings") or []) if b.get("lean")}
        total_checked = 0
        baseline_cases: Dict[str, List[Tuple[List[Any], Any]]] = {}
        fn_summaries: List[Dict[str, Any]] = []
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
                boundary_cases = combine_boundary_tuples(per_param)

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
                req_line = json.dumps(req)
                send_to_host = args.case is None or case_num == args.case
                replay_hint = f"replay: ldd verify --cases {args.cases} --seed {args.seed} --case {case_num}"

                lean_send_err = lean_proc.send(req_line)
                if lean_send_err:
                    return fail(
                        f"Lean runner exited unexpectedly at {fname} case #{case_num}: {lean_proc.stderr_tail().strip()}"
                    )
                if send_to_host:
                    host_send_err = host_proc.send(req_line)
                    if host_send_err:
                        return fail(
                            f"Host runner exited unexpectedly at {fname} case #{case_num}: "
                            f"{host_proc.stderr_tail().strip()}"
                        )

                lean_resp, _lean_status, lean_err = read_json_response(
                    lean_proc,
                    lean_timeout(args, first=lean_first),
                    f"Lean {fname} case #{case_num}",
                    prefix=None,
                )
                lean_first = False
                if lean_resp is None:
                    return fail(f"Lean {lean_err}")
                if lean_resp.get("id") != case_num or not lean_resp.get("ok"):
                    return fail(f"Lean error on {fname} case #{case_num}: {lean_resp}")
                lean_val = lean_resp["result"]

                if send_to_host:
                    host_wait = boot_timeout if host_first else eval_timeout
                    host_first = False
                    host_resp, host_status, host_read_err = read_json_response(
                        host_proc, host_wait, f"{fname} case #{case_num}"
                    )
                    if host_resp is None:
                        if host_status == "timeout":
                            print(f"  input: {json.dumps(case_args)}", file=sys.stderr)
                            print(f"  {replay_hint}", file=sys.stderr)
                            return fail(
                                f"Host {host_read_err}; raise --timeout/--boot-timeout if the host is just slow."
                            )
                        return fail(f"Host {host_read_err}")
                    if host_resp.get("id") != case_num or not host_resp.get("ok"):
                        return fail(f"Host error on {fname} case #{case_num}: {host_resp}")
                    if "result" not in host_resp:
                        return fail(f"Host response for {fname} case #{case_num} is missing \"result\": {host_resp}")

                    host_val = host_resp["result"]
                    if not json_strict_equal(lean_val, host_val):
                        print(f"ldd: MISMATCH in {fname} (seed={args.seed}, case={case_num})", file=sys.stderr)
                        print(f"  input: {json.dumps(case_args)}", file=sys.stderr)
                        print(f"  lean:  {json.dumps(lean_val)}", file=sys.stderr)
                        print(f"  host:  {json.dumps(host_val)}", file=sys.stderr)
                        if lean_val == host_val:
                            print(
                                "  note:  values are loosely equal but JSON types differ (e.g. bool vs number, int vs float)",
                                file=sys.stderr,
                            )
                        print(f"  {replay_hint}", file=sys.stderr)
                        seed_val = case_args[0] if len(case_args) == 1 else case_args
                        print(
                            f"  seed:  add {json.dumps(seed_val)} to seedInputs for {fname} once fixed",
                            file=sys.stderr,
                        )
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
            host_label = binding_by_lean.get(fname, {}).get("host", "?")
            fn_summaries.append(
                {
                    "lean": fname,
                    "host": host_label,
                    "cases": checked_for_fn,
                    "buckets": len(corpus),
                    "coverage": cov,
                }
            )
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

        if args.case is not None:
            print(f"Single-case replay passed (case #{args.case}, seed={args.seed}; {total_checked} host evaluations).")
        else:
            print(f"All LDD auto-fuzz checks passed ({total_checked} total evaluations).")

        mut_info: Optional[Dict[str, Any]] = None
        if args.mutate:
            lean_proc.close(timeout=5)
            if lang == "custom":
                # hostCommand mutation spawns one fresh worker per mutant.
                host_proc.close(timeout=5)
                host_holder["host"] = None
            mut_info = {}
            mut_rc = run_mutation_check(
                cwd, cfg, lang, host_holder, tmp_bindings_path, baseline_cases, args, mut_out=mut_info
            )
            if mut_rc != 0:
                return mut_rc

        seam_report: Optional[Dict[str, Any]] = None
        if args.case is None:
            seam_report = collect_seam_report(cwd, cfg, lang)
            for rel_file, exports in seam_report.get("unboundExports", {}).items():
                print(
                    f"[NOTE] Unbound export(s) in {rel_file}: {', '.join(exports)} — "
                    "confirm no pure parsing/scaling/rule logic on the data path was left unbound."
                )
            for fn_name, sites in seam_report.get("callSites", {}).items():
                preview = ", ".join(sites[:5])
                if len(sites) > 5:
                    preview += f" (+{len(sites) - 5} more)"
                print(
                    f"[SEAM] Call sites of `{fn_name}`: {preview} — "
                    "verify argument units/semantics and caller tests."
                )

        if getattr(args, "markdown", False):
            print("")
            print(format_pr_markdown(audit_info, fn_summaries, mut_info, args, seam_report=seam_report))

        return 0
    finally:
        lean_proc.close(timeout=5)
        final_host = host_holder.get("host")
        for p in {id(host_proc): host_proc, id(final_host): final_host}.values():
            if p is not None:
                p.close(timeout=5)
        if tmp_bindings_path.exists():
            tmp_bindings_path.unlink()
        if runner_path.exists():
            runner_path.unlink()


def cmd_verify(args: argparse.Namespace) -> int:
    cwd = Path.cwd()
    cfg, err = load_config(cwd, getattr(args, "config", None))
    if err or cfg is None:
        return fail(err or "Failed to load ldd.json")

    if is_ci_env():
        if args.skip_audit:
            return fail("`--skip-audit` is forbidden when CI is set.")
        if args.update_lock is not None:
            return fail("`--update-lock` is forbidden when CI is set.")
        if args.case is not None:
            return fail("`--case` single-case replay is forbidden when CI is set.")
        if args.cases < 2000:
            return fail(f"`--cases {args.cases}` is below the required minimum (2000) when CI is set.")

    sync_ok, sync_msg = check_toolchain_sync(cwd, cfg)
    if not sync_ok:
        return fail(f"Toolchain sync failed: {sync_msg}")

    formal_dir = resolve_formal_dir(cwd, cfg)
    lake_bin = resolve_lake_binary(formal_dir)
    if not lake_bin:
        return fail("`ldd verify` requires Lean 4 `lake`.")

    audit_info: Optional[Dict[str, Any]] = None
    if not args.skip_audit:
        audit_info = {}
        audit_rc = run_audit_and_lock(
            cwd,
            cfg,
            lake_bin,
            update_lock=normalize_lock_targets(args.update_lock),
            quiet=False,
            audit_out=audit_info,
            auto_create_lock=True,
        )
        if audit_rc != 0:
            return audit_rc

    state_file = sample_state_path(cwd, cfg)
    if not state_file.exists():
        if not os.environ.get("CI"):
            print(
                "[WARN] No prior `ldd sample` record found for this workspace — run `ldd sample` and confirm "
                "scenarios with the reviewer before relying on `ldd verify`."
            )
    else:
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
        if args.update_lock is not None:
            return 0
        return fail("No bindings configured in ldd.json.")

    return run_auto_fuzz_verify(cwd, cfg, lake_bin, args, audit_info=audit_info)


def positive_int(raw: str) -> int:
    try:
        val = int(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected an integer, got {raw!r}")
    if val < 1:
        raise argparse.ArgumentTypeError(f"must be >= 1 (got {val})")
    return val


def positive_float(raw: str) -> float:
    try:
        val = float(raw)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected a number of seconds, got {raw!r}")
    if not (val > 0):
        raise argparse.ArgumentTypeError(f"must be > 0 (got {raw})")
    return val


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="ldd", description="Lean-Driven Development (LDD) CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Idempotently initialize Lean 4 + LDD config (or --example)")
    p_init.add_argument("--config", default=None, help="Path to ldd.json (default: ./ldd.json or $LDD_CONFIG)")
    p_init.add_argument("--project-name", default=None)
    p_init.add_argument("--formal-dir", default=None)
    p_init.add_argument("--example", choices=["typescript", "elixir"], default=None)
    p_init.add_argument("--force", action="store_true")
    p_init.set_defaults(func=cmd_init)

    p_sample = sub.add_parser("sample", help="Kernel-audit and evaluate Lean spec on boundary or --input scenarios")
    p_sample.add_argument("--config", default=None, help="Path to ldd.json (default: ./ldd.json or $LDD_CONFIG)")
    p_sample.add_argument("--count", type=positive_int, default=8)
    p_sample.add_argument("--seed", type=int, default=20261211)
    p_sample.add_argument("--fn", default=None, help="Lean function to sample (e.g. MyApp.Policy.decide)")
    p_sample.add_argument("--input", action="append", default=None, help="JSON input value (repeatable)")
    p_sample.add_argument("--json", action="store_true", help="Emit machine-readable JSON")
    p_sample.add_argument("--skip-audit", action="store_true")
    p_sample.add_argument(
        "--timeout", type=positive_float, default=5.0, help="Per-evaluation deadline in seconds (Lean gets 6x, min 30s)"
    )
    p_sample.set_defaults(func=cmd_sample)

    p_verify = sub.add_parser("verify", help="Run kernel audit, type-driven differential auto-fuzzing, and optional --mutate")
    p_verify.add_argument("--config", default=None, help="Path to ldd.json (default: ./ldd.json or $LDD_CONFIG)")
    p_verify.add_argument("--cases", type=positive_int, default=2000)
    p_verify.add_argument("--seed", type=int, default=20261211)
    p_verify.add_argument("--case", type=int, default=None)
    p_verify.add_argument("--mutate", action="store_true", help="Run automated host-code mutation check")
    p_verify.add_argument("--max-mutants", type=positive_int, default=12)
    p_verify.add_argument("--strict-mutate", action="store_true", help="Fail if any mutant survives")
    p_verify.add_argument(
        "--update-lock",
        nargs="*",
        default=None,
        metavar="TARGET",
        help="Update formal/theorems.lock.json (optionally scoped to specific theorem or module names); unchanged entries are preserved verbatim",
    )
    p_verify.add_argument("--skip-audit", action="store_true")
    p_verify.add_argument(
        "--markdown",
        action="store_true",
        help="Emit a copy-pasteable PR verification summary in Markdown",
    )
    p_verify.add_argument(
        "--timeout",
        type=positive_float,
        default=5.0,
        help="Per-evaluation host deadline in seconds; during --mutate a timeout kills the mutant (default 5)",
    )
    p_verify.add_argument(
        "--load-timeout",
        type=positive_float,
        default=15.0,
        help="Deadline in seconds for loading/compiling each mutant (default 15)",
    )
    p_verify.add_argument(
        "--boot-timeout",
        type=positive_float,
        default=60.0,
        help="Deadline in seconds for a freshly started host's first response, e.g. `mix run` compiling (default 60)",
    )
    p_verify.set_defaults(func=cmd_verify)

    return parser


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
