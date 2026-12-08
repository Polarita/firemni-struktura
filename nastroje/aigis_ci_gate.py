#!/usr/bin/env python3
"""
Architektonická a bezpečnostní brána pro Gitea Actions i lokální smyčku Worker/Judge.

Kombinuje tři vrstvy kontroly (stdlib pouze):
1. Nativní AigisCode vrstva (<native-dir>/kontrola.py + ověření SHA256SUMS).
2. Deterministická AST analýza cyklických závislostí (Tarjan SCC).
3. Deterministická bezpečnostní brána (AST + regulární výrazy).

Použití:
    python3 nastroje/aigis_ci_gate.py [root] [--require-native | --skip-native]
                                      [--native-dir DIR] [--json-out FILE]
                                      [--fail-on-warn]
"""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

IGNORE_DIRS: frozenset[str] = frozenset({
    ".git",
    "__pycache__",
    ".venv",
    "venv",
    "node_modules",
})

DEFAULT_NATIVE_DIR = Path("/opt/polarita-aigis")
NATIVE_TIMEOUT_SECONDS = 900
SEC_OK_MARKER = "# polarita-sec-ok:"

# Regulární výrazy pro odhalení tvrdě zapsaných tajných klíčů (sestaveno bez zakázaných tokenů).
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "PRIVATE_KEY",
        re.compile(r"-----BEGIN " + r"(?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    ),
    (
        "GOOGLE_KEY",
        re.compile(r"(?<![A-Za-z0-9_-])" + "A" + r"Iza[0-9A-Za-z_-]{20,}"),
    ),
    (
        "OPENAI_KEY",
        re.compile(r"(?<![A-Za-z0-9_-])" + r"sk-[a-zA-Z0-9]{24,}"),
    ),
    (
        "GITHUB_TOKEN",
        re.compile(r"(?<![A-Za-z0-9_-])" + r"ghp_[a-zA-Z0-9]{20,}"),
    ),
)

_SQL_KEYWORD_RE = re.compile(r"\b(?:SELECT|INSERT|UPDATE|DELETE)\b", re.IGNORECASE)
_SUBPROCESS_CALLS = frozenset({"run", "Popen", "call", "check_output", "check_call"})
_NATIVE_VERDICT_RE = re.compile(r"\bverdikt\s+(Allow|Warn|Block)\b")


def _iter_python_files(root_path: Path) -> list[Path]:
    """Deterministicky najde všechny .py soubory v root_path mimo ignorované složky."""
    if root_path.is_file():
        return [root_path] if root_path.suffix == ".py" else []

    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root_path, topdown=True, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in IGNORE_DIRS)
        base = Path(dirpath)
        for filename in sorted(filenames):
            if filename.endswith(".py"):
                files.append(base / filename)
    files.sort(key=lambda p: p.relative_to(root_path).as_posix())
    return files


def _is_type_checking_guard(test: ast.expr) -> bool:
    """Vrátí True pro `if TYPE_CHECKING:` nebo `if typing.TYPE_CHECKING:`."""
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    if isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING":
        return True
    return False


class _ImportExtractor(ast.NodeVisitor):
    """Extrahuje top-level i lokální importy, přeskakuje větve `if TYPE_CHECKING:`."""

    def __init__(self) -> None:
        self.imports: list[tuple[int, str | None, list[str] | None]] = []

    def visit_If(self, node: ast.If) -> None:
        if _is_type_checking_guard(node.test):
            for stmt in node.orelse:
                self.visit(stmt)
            return
        self.generic_visit(node)

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            self.imports.append((0, alias.name, None))

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        self.imports.append((node.level, node.module, [alias.name for alias in node.names]))


def _resolve_in_base(
    base_dir: Path,
    mod_parts: tuple[str, ...],
    path_to_rel: dict[Path, str],
) -> str | None:
    """Vyhledá modul `mod_parts` vůči adresáři `base_dir` (soubor .py nebo balíček __init__.py)."""
    if not mod_parts:
        return None
    file_candidate = base_dir.joinpath(*mod_parts).with_suffix(".py")
    if file_candidate in path_to_rel:
        return path_to_rel[file_candidate]
    pkg_candidate = base_dir.joinpath(*mod_parts, "__init__.py")
    if pkg_candidate in path_to_rel:
        return path_to_rel[pkg_candidate]
    return None


def _search_bases(src_file: Path, root_path: Path) -> list[Path]:
    """Vrátí seřazený seznam kořenů pro vyhledávání absolutních/bratrských importů."""
    bases: list[Path] = [root_path]
    current = src_file.parent
    ancestors: list[Path] = []
    while current != root_path and root_path in current.parents:
        ancestors.append(current)
        current = current.parent
    # Bratrská složka (src_file.parent) a případné nadřazené podsložky až k root_path.
    for ancestor in ancestors:
        if ancestor not in bases:
            bases.append(ancestor)
    return bases


def _resolve_import_targets(
    src_file: Path,
    src_rel: str,
    root_path: Path,
    level: int,
    module: str | None,
    names: list[str] | None,
    path_to_rel: dict[Path, str],
) -> set[str]:
    """Převede jeden AST import na množinu cílových relativních cest v `root_path`."""
    targets: set[str] = set()
    mod_parts = tuple(module.split(".")) if module else ()

    if level > 0:
        base_dir = src_file.parent
        for _ in range(level - 1):
            base_dir = base_dir.parent
        if base_dir != root_path and root_path not in base_dir.parents:
            return targets

        if mod_parts:
            resolved = _resolve_in_base(base_dir, mod_parts, path_to_rel)
            if resolved:
                targets.add(resolved)
        if names:
            for name in names:
                if name == "*":
                    continue
                resolved = _resolve_in_base(base_dir, mod_parts + (name,), path_to_rel)
                if resolved:
                    targets.add(resolved)
        targets.discard(src_rel)
        return targets

    # Absolutní / bratrský import (level == 0)
    bases = _search_bases(src_file, root_path)
    if names is None:
        # `import a.b`
        for base_dir in bases:
            resolved = _resolve_in_base(base_dir, mod_parts, path_to_rel)
            if resolved:
                targets.add(resolved)
                break
    else:
        # `from a.b import c, d`
        for name in names:
            if name == "*":
                continue
            for base_dir in bases:
                resolved = _resolve_in_base(base_dir, mod_parts + (name,), path_to_rel)
                if resolved:
                    targets.add(resolved)
                    break
        if mod_parts:
            for base_dir in bases:
                resolved = _resolve_in_base(base_dir, mod_parts, path_to_rel)
                if resolved:
                    targets.add(resolved)
                    break

    targets.discard(src_rel)
    return targets


def _tarjan_scc(nodes: list[str], graph: dict[str, list[str]]) -> list[list[str]]:
    """Iterativní Tarjanův algoritmus pro silně souvislé komponenty velikosti >= 2."""
    index_counter = 0
    indices: dict[str, int] = {}
    lowlink: dict[str, int] = {}
    on_stack: set[str] = set()
    stack: list[str] = []
    sccs: list[list[str]] = []

    for start in nodes:
        if start in indices:
            continue
        call_stack: list[tuple[str, int]] = [(start, 0)]
        indices[start] = index_counter
        lowlink[start] = index_counter
        index_counter += 1
        stack.append(start)
        on_stack.add(start)

        while call_stack:
            v, edge_idx = call_stack[-1]
            neighbors = graph.get(v, [])
            if edge_idx < len(neighbors):
                call_stack[-1] = (v, edge_idx + 1)
                w = neighbors[edge_idx]
                if w not in indices:
                    indices[w] = index_counter
                    lowlink[w] = index_counter
                    index_counter += 1
                    stack.append(w)
                    on_stack.add(w)
                    call_stack.append((w, 0))
                elif w in on_stack:
                    if indices[w] < lowlink[v]:
                        lowlink[v] = indices[w]
            else:
                call_stack.pop()
                if call_stack:
                    parent = call_stack[-1][0]
                    if lowlink[v] < lowlink[parent]:
                        lowlink[parent] = lowlink[v]
                if lowlink[v] == indices[v]:
                    component: list[str] = []
                    while True:
                        w = stack.pop()
                        on_stack.remove(w)
                        component.append(w)
                        if w == v:
                            break
                    if len(component) >= 2:
                        sccs.append(sorted(component))

    sccs.sort()
    return sccs


def _scan_python_cycles_detailed(
    root: str | Path,
) -> tuple[list[list[str]], int, list[dict[str, str]]]:
    """Interní varianta vracející cykly, počet souborů a případná varování z parsování."""
    root_path = Path(root).resolve()
    py_files = _iter_python_files(root_path)
    if root_path.is_file():
        root_dir = root_path.parent
    else:
        root_dir = root_path

    path_to_rel: dict[Path, str] = {
        path: path.relative_to(root_dir).as_posix() for path in py_files
    }
    nodes = sorted(path_to_rel.values())
    graph: dict[str, list[str]] = {node: [] for node in nodes}
    parse_warnings: list[dict[str, str]] = []

    for path in py_files:
        src_rel = path_to_rel[path]
        try:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=src_rel)
        except (OSError, UnicodeDecodeError, SyntaxError) as exc:
            parse_warnings.append({
                "code": "PYTHON_PARSE_WARNING",
                "file": src_rel,
                "message": f"Nelze analyzovat AST souboru {src_rel}: {exc}",
            })
            continue

        extractor = _ImportExtractor()
        extractor.visit(tree)
        targets: set[str] = set()
        for level, module, names in extractor.imports:
            targets.update(
                _resolve_import_targets(
                    path, src_rel, root_dir, level, module, names, path_to_rel
                )
            )
        graph[src_rel] = sorted(targets)

    cycles = _tarjan_scc(nodes, graph)
    return cycles, len(py_files), parse_warnings


def scan_python_cycles(root: str | Path) -> list[list[str]]:
    """
    Najde všechny cykly importů mezi .py soubory v `root` (Tarjan SCC velikosti >= 2).

    Vrací deterministicky seřazený seznam cyklů; každý cyklus je seřazený seznam
    relativních POSIX cest k `root`.
    """
    cycles, _, _ = _scan_python_cycles_detailed(root)
    return cycles


def _is_sec_ok(lines: list[str], start_line: int, end_line: int | None = None) -> bool:
    """Zjistí, zda řádky uzlu obsahují schválenou výjimku `# polarita-sec-ok:`."""
    last = end_line if end_line is not None and end_line >= start_line else start_line
    for lineno in range(start_line, last + 1):
        idx = lineno - 1
        if 0 <= idx < len(lines) and SEC_OK_MARKER in lines[idx]:
            return True
    return False


def _get_kwarg(call: ast.Call, name: str) -> ast.expr | None:
    for kw in call.keywords:
        if kw.arg == name:
            return kw.value
    return None


def _is_constant_literal(expr: ast.expr) -> bool:
    return isinstance(expr, ast.Constant)


def _is_safe_shell_cmd(expr: ast.expr) -> bool:
    if isinstance(expr, ast.Constant) and isinstance(expr.value, (str, bytes)):
        return True
    if isinstance(expr, (ast.List, ast.Tuple)):
        return all(
            isinstance(elem, ast.Constant) and isinstance(elem.value, (str, bytes))
            for elem in expr.elts
        )
    return False


def _is_safe_yaml_loader(
    expr: ast.expr,
    yaml_mods: set[str],
    safe_yaml_loaders: set[str],
) -> bool:
    if isinstance(expr, ast.Name) and expr.id in safe_yaml_loaders:
        return True
    if (
        isinstance(expr, ast.Attribute)
        and isinstance(expr.value, ast.Name)
        and expr.value.id in (yaml_mods | {"yaml"})
        and expr.attr in {"SafeLoader", "CSafeLoader"}
    ):
        return True
    return False


def _collect_module_context(tree: ast.Module) -> dict[str, set[str]]:
    """Sesbírá lokální importní aliasy a bezpečné podtřídy YAML Loaderu."""
    ctx: dict[str, set[str]] = {
        "subprocess_mods": {"subprocess"},
        "subprocess_funcs": set(),
        "os_mods": {"os"},
        "os_system_funcs": set(),
        "pickle_mods": {"pickle"},
        "pickle_funcs": set(),
        "yaml_mods": {"yaml"},
        "yaml_load_funcs": set(),
        "safe_yaml_loaders": {"SafeLoader", "CSafeLoader"},
    }

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                if alias.name == "subprocess":
                    ctx["subprocess_mods"].add(bound)
                elif alias.name == "os":
                    ctx["os_mods"].add(bound)
                elif alias.name == "pickle":
                    ctx["pickle_mods"].add(bound)
                elif alias.name == "yaml":
                    ctx["yaml_mods"].add(bound)
        elif isinstance(node, ast.ImportFrom) and node.level == 0:
            mod = node.module or ""
            for alias in node.names:
                bound = alias.asname or alias.name
                if mod == "subprocess" and alias.name in _SUBPROCESS_CALLS:
                    ctx["subprocess_funcs"].add(bound)
                elif mod == "os" and alias.name == "system":
                    ctx["os_system_funcs"].add(bound)
                elif mod == "pickle" and alias.name in {"load", "loads"}:
                    ctx["pickle_funcs"].add(bound)
                elif mod == "yaml" and alias.name == "load":
                    ctx["yaml_load_funcs"].add(bound)
                elif mod == "yaml" and alias.name in {"SafeLoader", "CSafeLoader"}:
                    ctx["safe_yaml_loaders"].add(bound)

    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for base in node.bases:
                if _is_safe_yaml_loader(base, ctx["yaml_mods"], ctx["safe_yaml_loaders"]):
                    ctx["safe_yaml_loaders"].add(node.name)
                    break

    return ctx


def _scan_security_in_file(
    path: Path,
    rel_posix: str,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Bezpečnostní kontrola jednoho .py souboru (regex + AST)."""
    findings: list[dict[str, Any]] = []
    warnings: list[dict[str, str]] = []

    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        warnings.append({
            "code": "FILE_READ_WARNING",
            "file": rel_posix,
            "message": f"Nelze přečíst soubor {rel_posix}: {exc}",
        })
        return findings, warnings

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        warnings.append({
            "code": "ENCODING_WARNING",
            "file": rel_posix,
            "message": f"Soubor {rel_posix} není platné UTF-8: {exc}",
        })
        text = raw_bytes.decode("utf-8", errors="replace")

    lines = text.splitlines()

    # 1. HARDCODED_SECRET (regex nad řádky)
    for lineno, line in enumerate(lines, 1):
        if SEC_OK_MARKER in line:
            continue
        for secret_kind, pattern in _SECRET_PATTERNS:
            if pattern.search(line):
                findings.append({
                    "rule_id": "HARDCODED_SECRET",
                    "severity": "HIGH",
                    "file": rel_posix,
                    "line": lineno,
                    "message": f"Podezření na tvrdě zapsaný tajný klíč ({secret_kind}).",
                })
                break

    # 2. AST bezpečnostní pravidla
    try:
        tree = ast.parse(text, filename=rel_posix)
    except SyntaxError as exc:
        warnings.append({
            "code": "PYTHON_PARSE_WARNING",
            "file": rel_posix,
            "message": f"Chyba syntaxe při bezpečnostní AST kontrole {rel_posix}: {exc}",
        })
        return findings, warnings

    ctx = _collect_module_context(tree)

    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        end_lineno = getattr(node, "end_lineno", node.lineno)
        if _is_sec_ok(lines, node.lineno, end_lineno):
            continue

        func = node.func

        # 2a. DANGEROUS_EVAL_EXEC
        if isinstance(func, ast.Name) and func.id in {"eval", "exec"}:
            arg = node.args[0] if node.args else _get_kwarg(node, "source")
            if arg is None or not _is_constant_literal(arg):
                findings.append({
                    "rule_id": "DANGEROUS_EVAL_EXEC",
                    "severity": "HIGH",
                    "file": rel_posix,
                    "line": node.lineno,
                    "message": f"Nebezpečné volání {func.id}(...) s dynamickým vstupem.",
                })
            continue

        # 2b. SHELL_INJECTION (subprocess.* s shell=True a ne-literálovým příkazem)
        is_subprocess_call = (
            (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id in ctx["subprocess_mods"]
                and func.attr in _SUBPROCESS_CALLS
            )
            or (isinstance(func, ast.Name) and func.id in ctx["subprocess_funcs"])
        )
        if is_subprocess_call:
            shell_kw = _get_kwarg(node, "shell")
            if isinstance(shell_kw, ast.Constant) and bool(shell_kw.value):
                cmd_arg = node.args[0] if node.args else _get_kwarg(node, "args")
                if cmd_arg is None or not _is_safe_shell_cmd(cmd_arg):
                    findings.append({
                        "rule_id": "SHELL_INJECTION",
                        "severity": "HIGH",
                        "file": rel_posix,
                        "line": node.lineno,
                        "message": "Volání subprocess(..., shell=True) s ne-literálovým příkazem.",
                    })
            continue

        # 2c. SHELL_INJECTION (os.system s ne-literálem)
        is_os_system = (
            (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id in ctx["os_mods"]
                and func.attr == "system"
            )
            or (isinstance(func, ast.Name) and func.id in ctx["os_system_funcs"])
        )
        if is_os_system:
            cmd_arg = node.args[0] if node.args else _get_kwarg(node, "command")
            if cmd_arg is None or not (
                isinstance(cmd_arg, ast.Constant) and isinstance(cmd_arg.value, (str, bytes))
            ):
                findings.append({
                    "rule_id": "SHELL_INJECTION",
                    "severity": "HIGH",
                    "file": rel_posix,
                    "line": node.lineno,
                    "message": "Volání os.system(...) s ne-literálovým příkazem.",
                })
            continue

        # 2d. UNSAFE_DESERIALIZATION (pickle.load/loads)
        is_pickle_load = (
            (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id in ctx["pickle_mods"]
                and func.attr in {"load", "loads"}
            )
            or (isinstance(func, ast.Name) and func.id in ctx["pickle_funcs"])
        )
        if is_pickle_load:
            findings.append({
                "rule_id": "UNSAFE_DESERIALIZATION",
                "severity": "HIGH",
                "file": rel_posix,
                "line": node.lineno,
                "message": "Nebezpečná deserializace pomocí pickle.load/loads.",
            })
            continue

        # 2e. UNSAFE_DESERIALIZATION (yaml.load bez SafeLoader / CSafeLoader)
        is_yaml_load = (
            (
                isinstance(func, ast.Attribute)
                and isinstance(func.value, ast.Name)
                and func.value.id in ctx["yaml_mods"]
                and func.attr == "load"
            )
            or (isinstance(func, ast.Name) and func.id in ctx["yaml_load_funcs"])
        )
        if is_yaml_load:
            loader_arg = _get_kwarg(node, "Loader")
            if loader_arg is None and len(node.args) >= 2:
                loader_arg = node.args[1]
            if loader_arg is None or not _is_safe_yaml_loader(
                loader_arg, ctx["yaml_mods"], ctx["safe_yaml_loaders"]
            ):
                findings.append({
                    "rule_id": "UNSAFE_DESERIALIZATION",
                    "severity": "HIGH",
                    "file": rel_posix,
                    "line": node.lineno,
                    "message": "Volání yaml.load(...) bez SafeLoader/CSafeLoader.",
                })
            continue

        # 2f. SQL_INTERPOLATION (.execute(f"..."))
        if isinstance(func, ast.Attribute) and func.attr == "execute":
            sql_arg = node.args[0] if node.args else None
            if isinstance(sql_arg, ast.JoinedStr):
                static_text = " ".join(
                    part.value
                    for part in sql_arg.values
                    if isinstance(part, ast.Constant) and isinstance(part.value, str)
                )
                if _SQL_KEYWORD_RE.search(static_text):
                    findings.append({
                        "rule_id": "SQL_INTERPOLATION",
                        "severity": "HIGH",
                        "file": rel_posix,
                        "line": node.lineno,
                        "message": "Interpolace f-stringu v SQL dotazu .execute(...).",
                    })

    return findings, warnings


def _scan_security_detailed(
    root: str | Path,
) -> tuple[list[dict[str, Any]], int, list[dict[str, str]]]:
    """Interní varianta bezpečnostního skenu vracející nálezy, počet souborů a varování."""
    root_path = Path(root).resolve()
    py_files = _iter_python_files(root_path)
    root_dir = root_path.parent if root_path.is_file() else root_path

    all_findings: list[dict[str, Any]] = []
    all_warnings: list[dict[str, str]] = []
    for path in py_files:
        rel_posix = path.relative_to(root_dir).as_posix()
        findings, warnings = _scan_security_in_file(path, rel_posix)
        all_findings.extend(findings)
        all_warnings.extend(warnings)

    all_findings.sort(key=lambda item: (item["file"], item["line"], item["rule_id"], item["message"]))
    return all_findings, len(py_files), all_warnings


def scan_security(root: str | Path) -> list[dict[str, Any]]:
    """
    Prohledá .py soubory v `root` a vrátí deterministicky seřazený seznam nálezů.

    Řádky označené `# polarita-sec-ok:` jsou vynechány jako schválené výjimky.
    """
    findings, _, _ = _scan_security_detailed(root)
    return findings


def _parse_native_stderr(stderr_text: str) -> tuple[list[list[str]], list[dict[str, str]], list[str]]:
    """Parsuje hlášky `Silný cyklus:`, `Prokázaný mrtvý kód:` a `Architektonická brána:`."""
    cycles: list[list[str]] = []
    dead_code: list[dict[str, str]] = []
    guard_blocks: list[str] = []

    for raw_line in stderr_text.splitlines():
        line = raw_line.strip()
        if line.startswith("Silný cyklus:"):
            payload = line[len("Silný cyklus:"):].strip()
            parts = [part.strip() for part in payload.split(",") if part.strip()]
            if parts:
                cycles.append(parts)
        elif line.startswith("Prokázaný mrtvý kód:"):
            payload = line[len("Prokázaný mrtvý kód:"):].strip()
            tokens = payload.split(None, 1)
            dead_code.append({
                "file_path": tokens[0] if tokens else "",
                "name": tokens[1] if len(tokens) > 1 else "",
                "raw": payload,
            })
        elif line.startswith("Architektonická brána:"):
            payload = line[len("Architektonická brána:"):].strip()
            guard_blocks.append(payload)

    return cycles, dead_code, guard_blocks


def _run_native_layer(
    root_path: Path,
    native_dir: Path,
    *,
    require_native: bool,
    skip_native: bool,
) -> dict[str, Any]:
    """Spustí nativní AigisCode bránu nebo vyhodnotí její absenci / přeskočení."""
    result: dict[str, Any] = {
        "status": "skipped",
        "native_dir": str(native_dir),
        "returncode": None,
        "verdict": None,
        "stdout": "",
        "stderr": "",
        "cycles": [],
        "dead_code": [],
        "architectural_guard": [],
        "error_code": None,
    }

    if skip_native and not require_native:
        return result

    kontrola_path = native_dir / "kontrola.py"
    if not kontrola_path.is_file():
        if require_native:
            result["status"] = "missing"
            result["error_code"] = "NATIVE_AIGIS_MISSING"
        else:
            result["status"] = "not_installed"
        return result

    # Ověření integrity SHA256SUMS před spuštěním kontrolního skriptu.
    sums_path = native_dir / "SHA256SUMS"
    if not sums_path.is_file():
        result["status"] = "integrity_failed"
        result["error_code"] = "INTEGRITY_FAILED"
        result["stderr"] = f"Chybí soubor {sums_path}"
        return result

    try:
        sha_proc = subprocess.run(
            ["sha256sum", "-c", "--status", "SHA256SUMS"],
            cwd=str(native_dir),
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        result["status"] = "integrity_failed"
        result["error_code"] = "INTEGRITY_FAILED"
        result["stderr"] = str(exc)
        return result

    if sha_proc.returncode != 0:
        result["status"] = "integrity_failed"
        result["returncode"] = sha_proc.returncode
        result["error_code"] = "INTEGRITY_FAILED"
        result["stdout"] = sha_proc.stdout
        result["stderr"] = sha_proc.stderr or "Selhalo ověření SHA256SUMS"
        return result

    python_bin = "/usr/bin/python3" if Path("/usr/bin/python3").is_file() else sys.executable
    try:
        proc = subprocess.run(
            [python_bin, "-I", str(kontrola_path), str(root_path)],
            capture_output=True,
            text=True,
            timeout=NATIVE_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired as exc:
        result["status"] = "timeout"
        result["error_code"] = "NATIVE_AIGIS_TIMEOUT"
        result["stdout"] = exc.stdout if isinstance(exc.stdout, str) else ""
        result["stderr"] = exc.stderr if isinstance(exc.stderr, str) else ""
        return result
    except OSError as exc:
        result["status"] = "failed"
        result["error_code"] = "NATIVE_AIGIS_EXEC_ERROR"
        result["stderr"] = str(exc)
        return result

    cycles, dead_code, guard_blocks = _parse_native_stderr(proc.stderr)
    verdict_match = _NATIVE_VERDICT_RE.search(proc.stdout)

    result["returncode"] = proc.returncode
    result["verdict"] = verdict_match.group(1) if verdict_match else None
    result["stdout"] = proc.stdout
    result["stderr"] = proc.stderr
    result["cycles"] = cycles
    result["dead_code"] = dead_code
    result["architectural_guard"] = guard_blocks

    if proc.returncode != 0 or cycles or dead_code or guard_blocks:
        result["status"] = "failed"
        result["error_code"] = "NATIVE_AIGIS_BLOCK"
    else:
        result["status"] = "passed"

    return result


def run_gate(
    root: str | Path = ".",
    *,
    require_native: bool = False,
    skip_native: bool = False,
    native_dir: str | Path = DEFAULT_NATIVE_DIR,
    fail_on_warn: bool = False,
) -> dict[str, Any]:
    """
    Spustí kompletní bránu nad `root` a vrátí strukturovaný JSON-kompatibilní report.
    """
    root_path = Path(root).resolve()
    native_dir_path = Path(native_dir)

    native_result = _run_native_layer(
        root_path,
        native_dir_path,
        require_native=require_native,
        skip_native=skip_native,
    )
    cycles, cycle_files, cycle_warnings = _scan_python_cycles_detailed(root_path)
    sec_findings, sec_files, sec_warnings = _scan_security_detailed(root_path)

    # Sloučení varování z obou průchodů (bez duplicit).
    seen_warnings: set[tuple[str, str, str]] = set()
    warnings: list[dict[str, str]] = []
    for item in cycle_warnings + sec_warnings:
        key = (item["code"], item["file"], item["message"])
        if key not in seen_warnings:
            seen_warnings.add(key)
            warnings.append(item)

    if native_result.get("verdict") == "Warn":
        warnings.append({
            "code": "NATIVE_WARN",
            "file": str(root_path),
            "message": "Nativní AigisCode vrátil verdikt Warn.",
        })

    high_count = sum(1 for item in sec_findings if item["severity"] == "HIGH")
    warn_count = sum(1 for item in sec_findings if item["severity"] != "HIGH") + len(warnings)

    block_reasons: list[str] = []
    if native_result["error_code"] is not None:
        block_reasons.append(native_result["error_code"])
    if cycles:
        block_reasons.append("PYTHON_CYCLES")
    if high_count > 0:
        block_reasons.append("SECURITY_HIGH")
    if fail_on_warn and warn_count > 0:
        block_reasons.append("WARN_BLOCKED")

    verdict = "BLOCK" if block_reasons else "ALLOW"
    exit_code = 1 if block_reasons else 0

    return {
        "root": str(root_path),
        "verdict": verdict,
        "exit_code": exit_code,
        "block_reasons": block_reasons,
        "warnings": warnings,
        "native": native_result,
        "ast_cycles": {
            "files_scanned": cycle_files,
            "cycles": cycles,
        },
        "security": {
            "files_scanned": sec_files,
            "findings": sec_findings,
            "high_count": high_count,
            "warn_count": warn_count,
        },
    }


def _print_summary(report: dict[str, Any]) -> None:
    """Vytiskne přehledné shrnutí na stdout a blokující detaily na stderr."""
    native = report["native"]
    ast_cycles = report["ast_cycles"]
    security = report["security"]

    print(
        f"Aigis CI gate [{report['verdict']}]: "
        f"native={native['status']}, "
        f"ast_cycles={len(ast_cycles['cycles'])} ({ast_cycles['files_scanned']} .py), "
        f"security_high={security['high_count']}, "
        f"warnings={len(report['warnings'])}",
        flush=True,
    )

    if native["stdout"]:
        for line in native["stdout"].splitlines():
            print(f"[native] {line}", flush=True)
    if native["stderr"]:
        for line in native["stderr"].splitlines():
            print(f"[native] {line}", file=sys.stderr)

    for cycle in ast_cycles["cycles"]:
        print(f"BLOCK PYTHON_CYCLES: {' -> '.join(cycle)}", file=sys.stderr)

    for finding in security["findings"]:
        print(
            f"BLOCK {finding['rule_id']} ({finding['severity']}): "
            f"{finding['file']}:{finding['line']} - {finding['message']}",
            file=sys.stderr,
        )

    for warning in report["warnings"]:
        print(
            f"WARN {warning['code']}: {warning['file']} - {warning['message']}",
            file=sys.stderr,
        )

    if report["block_reasons"] and native["error_code"]:
        print(
            f"BLOCK {native['error_code']}: {native['native_dir']}",
            file=sys.stderr,
        )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Ostrá architektonická a bezpečnostní brána pro Gitea Actions a Worker/Judge.",
    )
    parser.add_argument(
        "root",
        nargs="?",
        default=".",
        help="Adresář ke kontrole (výchozí: .).",
    )
    native_group = parser.add_mutually_exclusive_group()
    native_group.add_argument(
        "--require-native",
        action="store_true",
        help="Fail-closed, pokud chybí <native-dir>/kontrola.py nebo selže SHA256SUMS.",
    )
    native_group.add_argument(
        "--skip-native",
        action="store_true",
        help="Přeskočí nativní Rust binárku (pro lokální vývojové testy mimo runner).",
    )
    parser.add_argument(
        "--native-dir",
        default=str(DEFAULT_NATIVE_DIR),
        help="Cesta k instalaci AigisCode (výchozí: /opt/polarita-aigis).",
    )
    parser.add_argument(
        "--json-out",
        default=None,
        help="Uloží strukturovaný JSON report do zadaného souboru.",
    )
    parser.add_argument(
        "--fail-on-warn",
        action="store_true",
        help="Blokuje i střední/varovné nálezy.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    args = _build_parser().parse_args(argv)
    root_path = Path(args.root)
    if not root_path.exists():
        print(f"BLOCK: Cílová cesta neexistuje: {root_path}", file=sys.stderr)
        return 1

    report = run_gate(
        root_path,
        require_native=args.require_native,
        skip_native=args.skip_native,
        native_dir=args.native_dir,
        fail_on_warn=args.fail_on_warn,
    )

    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    _print_summary(report)
    return int(report["exit_code"])


if __name__ == "__main__":
    sys.exit(main())
