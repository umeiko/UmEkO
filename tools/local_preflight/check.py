"""Developer-only Python source audit. Never imports scanned files."""
from __future__ import annotations

import argparse
import ast
import builtins
from collections import Counter
from dataclasses import dataclass
from difflib import SequenceMatcher
import json
from pathlib import Path
import re
import subprocess
import sys
from tempfile import TemporaryDirectory
import tokenize

RULES = {
    "Q01": ("error", "Use logging for diagnostics, not direct stdout writes."),
    "Q02": ("error", "Catch the parent exception without its redundant subclasses."),
    "Q03": ("error", "Use an absolute package import."),
    "Q04": ("error", "Use a synthetic test identity, such as test_owner."),
    "Q05": ("warning", "Use isinstance(value, bool) rather than comparing type(value)."),
    "Q06": ("warning", "Do not rebind a module import inside a function."),
    "Q07": ("warning", "Unused self: consider a static method if the interface permits it."),
    "Q08": ("warning", "Bind loop variables explicitly in deferred functions."),
    "Q09": ("warning", "Review this function's three or more explicit returns."),
    "Q10": ("warning", "Review float equality and use an appropriate tolerance if needed."),
    "Q11": ("warning", "Manage urllib responses with a with statement."),
    "Q12": ("warning", "Review imports guarded by try for partially initialized bindings."),
    "Q13": ("warning", "Chain the new exception explicitly."),
    "Q14": ("warning", "Avoid shadowing a Python builtin or the legacy name file."),
    "Q15": ("warning", "Remove unused imports and local assignments or declare an intentional re-export."),
    "Q16": ("warning", "Use an explicit exception for runtime checks."),
    "Q17": ("convention", "Keep physical lines at or below 120 characters."),
    "Q18": ("convention", "Keep Python modules at or below 1000 physical lines."),
    "PARSE": ("error", "Unable to parse this Python source."),
}
SKILL_SOURCE_PREFIXES = (
    "skills/", "skillhub/", "scripts/skillhub/", "umeko/builtin_skills/", "umeko/server/admin_skill/",
)
RUFF_RULES = {
    "PLR6301": "Q07", "B023": "Q08", "B904": "Q13",
    "A001": "Q14", "A002": "Q14", "A004": "Q14", "A006": "Q14", "F401": "Q15", "F841": "Q15",
}
SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)
FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
TEST_ID = re.compile(r"(?<![a-zA-Z0-9_])[a-zA-Z][0-9]{8}(?![a-zA-Z0-9_])")


@dataclass(frozen=True, order=True)
class Finding:
    path: str
    line: int
    column: int
    rule: str

    def as_dict(self):
        severity, message = RULES[self.rule]
        return {
            "path": self.path, "line": self.line, "column": self.column,
            "rule": self.rule, "severity": severity, "message": message,
        }


def imports(node):
    """Return (binding, qualified name) pairs for an import statement."""
    if isinstance(node, ast.Import):
        for alias in node.names:
            first = alias.name.split(".")[0]
            yield alias.asname or first, alias.name if alias.asname else first
    if isinstance(node, ast.ImportFrom):
        prefix = "." * node.level + (node.module or "")
        for alias in node.names:
            if alias.name != "*":
                yield alias.asname or alias.name, f"{prefix}.{alias.name}"


def walk_scope(node):
    yield node
    if not isinstance(node, SCOPES):
        for child in ast.iter_child_nodes(node):
            yield from walk_scope(child)


def is_test(path):
    parts = Path(path).parts
    name = parts[-1]
    return (
        "tests" in parts[:-1] or "test" in parts[:-1] or name.startswith("test_")
        or name.endswith("_test.py") or name == "conftest.py"
    )


class Audit(ast.NodeVisitor):
    def __init__(self, path, tree):
        self.path = path
        self.test = is_test(path)
        self.findings = set()
        self.protected_try = False
        self.function_depth = 0
        self.in_test_case = False
        self.module_imports = dict(
            item for statement in tree.body for node in walk_scope(statement) for item in imports(node)
        )
        self.aliases = self.module_imports.copy()
        self.float_names = self.float_bindings(tree.body)

    def add(self, rule, node):
        self.findings.add(Finding(self.path, node.lineno, node.col_offset + 1, rule))

    def qualified(self, node):
        if isinstance(node, ast.Name):
            return self.aliases.get(node.id, node.id)
        qualified = ""
        if isinstance(node, ast.Attribute):
            qualified = f"{self.qualified(node.value)}.{node.attr}"
        return qualified

    def is_float(self, expr, *, allow_names=True):
        if isinstance(expr, ast.UnaryOp) and isinstance(expr.op, (ast.UAdd, ast.USub)):
            return self.is_float(expr.operand, allow_names=allow_names)
        return (
            (isinstance(expr, ast.Constant) and isinstance(expr.value, float))
            or (allow_names and isinstance(expr, ast.Name) and expr.id in self.float_names)
            or (isinstance(expr, ast.Call) and self.qualified(expr.func) in {"float", "builtins.float"})
        )

    def float_bindings(self, statements):
        found = set()
        for statement in statements:
            for node in walk_scope(statement):
                if isinstance(node, ast.AnnAssign) and self.is_float_annotation(node.annotation):
                    if isinstance(node.target, ast.Name):
                        found.add(node.target.id)
                if isinstance(node, ast.Assign) and self.is_float(node.value, allow_names=False):
                    found.update(target.id for target in node.targets if isinstance(target, ast.Name))
        return found

    def is_float_annotation(self, annotation):
        if isinstance(annotation, ast.Constant):
            return annotation.value in ("float", "builtins.float")
        return self.qualified(annotation) in {"float", "builtins.float"}

    def visit_Import(self, node):
        if self.protected_try:
            self.add("Q12", node)
        bindings = dict(imports(node))
        if self.function_depth and bindings.keys() & self.module_imports.keys():
            self.add("Q06", node)
        if "file" in bindings:
            self.add("Q14", node)

    def visit_ImportFrom(self, node):
        if node.level:
            self.add("Q03", node)
        self.visit_Import(node)

    def visit_Try(self, node):
        previous = self.protected_try
        self.protected_try = True
        for child in node.body:
            self.visit(child)
        self.protected_try = previous
        for child in (*node.handlers, *node.orelse, *node.finalbody):
            self.visit(child)

    visit_TryStar = visit_Try

    def visit_ExceptHandler(self, node):
        if isinstance(node.type, ast.Tuple):
            classes = []
            for expression in node.type.elts:
                name = self.qualified(expression).removeprefix("builtins.")
                cls = getattr(builtins, name, None)
                if isinstance(cls, type) and issubclass(cls, BaseException):
                    classes.append(cls)
            if any(issubclass(child, parent) for i, child in enumerate(classes)
                   for j, parent in enumerate(classes) if i != j):
                self.add("Q02", node)
        self.generic_visit(node)

    def visit_ClassDef(self, node):
        previous = self.aliases
        self.aliases = self.aliases | dict(
            item for statement in node.body for child in walk_scope(statement) for item in imports(child)
        )
        self.generic_visit(node)
        self.aliases = previous

    def visit_FunctionDef(self, node):
        # Decorators, defaults and annotations evaluate outside the function body.
        for decorator in node.decorator_list:
            self.visit(decorator)
        self.visit(node.args)
        if node.returns is not None:
            self.visit(node.returns)
        statements = [child for statement in node.body for child in walk_scope(statement)]
        if sum(isinstance(child, ast.Return) for child in statements) >= 3:
            self.add("Q09", node)
        old_try, old_aliases, old_floats = self.protected_try, self.aliases, self.float_names
        old_test_case = self.in_test_case
        self.in_test_case = self.in_test_case or node.name.startswith("test_")
        self.protected_try = False
        self.function_depth += 1
        params = (
            *node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs,
            node.args.vararg, node.args.kwarg,
        )
        local_names = {param.arg for param in params if param is not None}
        local_names.update(
            child.id for child in statements if isinstance(child, ast.Name) and isinstance(child.ctx, ast.Store)
        )
        self.aliases = {name: value for name, value in old_aliases.items() if name not in local_names}
        self.aliases.update(item for child in statements for item in imports(child))
        self.float_names = (old_floats - local_names) | self.float_bindings(node.body)
        self.float_names.update(
            param.arg for param in params if param is not None and self.is_float_annotation(param.annotation)
        )
        for statement in node.body:
            self.visit(statement)
        self.function_depth -= 1
        self.in_test_case = old_test_case
        self.protected_try, self.aliases, self.float_names = old_try, old_aliases, old_floats

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_Call(self, node):
        if self.qualified(node.func) in {"print", "builtins.print", "sys.stdout.write"}:
            self.add("Q01", node)
        if self.qualified(node.func) == "urllib.request.urlopen" and not getattr(node, "_managed_response", False):
            self.add("Q11", node)
        self.generic_visit(node)

    def visit_With(self, node):
        for item in node.items:
            if isinstance(item.context_expr, ast.Call):
                item.context_expr._managed_response = True
        self.generic_visit(node)

    def visit_Assert(self, node):
        startup_guard = (not self.in_test_case and isinstance(node.test, ast.Attribute) and node.test.attr == "started")
        if not self.test or startup_guard:
            self.add("Q16", node)
        self.generic_visit(node)

    def visit_Name(self, node):
        if isinstance(node.ctx, ast.Store) and node.id == "file":
            self.add("Q14", node)

    def visit_arg(self, node):
        if node.arg == "file":
            self.add("Q14", node)
        self.generic_visit(node)

    def visit_Compare(self, node):
        left = node.left
        for op, right in zip(node.ops, node.comparators):
            if isinstance(op, (ast.Is, ast.IsNot, ast.Eq, ast.NotEq)):
                if self.is_bool_type_check(left, right) or self.is_bool_type_check(right, left):
                    self.add("Q05", node)
            if isinstance(op, (ast.Eq, ast.NotEq)) and (self.is_float(left) or self.is_float(right)):
                self.add("Q10", node)
            left = right
        self.generic_visit(node)

    def is_bool_type_check(self, lhs, rhs):
        return (
            isinstance(lhs, ast.Call) and self.qualified(lhs.func) in {"type", "builtins.type"}
            and len(lhs.args) == 1 and not lhs.keywords and self.qualified(rhs) in {"bool", "builtins.bool"}
        )


def audit_file(root, path):
    with tokenize.open(root / path) as reader:
        source = reader.read()
    lines = source.split("\n")
    if lines[-1] == "":
        lines.pop()
    findings = {
        Finding(path, number, 121, "Q17") for number, line in enumerate(lines, 1) if len(line) > 120
    }
    if len(lines) > 1000:
        findings.add(Finding(path, 1001, 1, "Q18"))
    if is_test(path):
        for number, line in enumerate(lines, 1):
            match = TEST_ID.search(line)
            if match:
                findings.add(Finding(path, number, match.start() + 1, "Q04"))
    try:
        tree = ast.parse(source, filename=path)
    except SyntaxError as exc:
        findings.add(Finding(path, exc.lineno or 1, exc.offset or 1, "PARSE"))
        return findings
    auditor = Audit(path, tree)
    auditor.visit(tree)
    return findings | auditor.findings


def git(root, *args):
    return subprocess.check_output(["git", *args], cwd=root)


def baseline_commit(root, base):
    ref = git(root, "rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}").decode().strip()
    return git(root, "merge-base", ref, "HEAD").decode().strip()


def collect_paths(root, baseline, paths):
    if baseline is None:
        output = git(root, "ls-files", "-z", "--", "*.py")
    else:
        output = git(root, "diff", "--no-ext-diff", "--name-only", "-z", "--diff-filter=ACMRT", baseline,
                     "--", "*.py")
    inventory = {name.decode("utf-8", "surrogateescape") for name in output.split(b"\0") if name}
    if paths:
        requested = {Path(path).as_posix().rstrip("/") for path in paths}
        inventory = {
            name for name in inventory
            if any(path == "." or name == path or name.startswith(path + "/") for path in requested)
        }
    safe = []
    for path in sorted(inventory):
        candidate = root / path
        if candidate.is_file() and candidate.resolve() == candidate:
            safe.append(path)
    if paths and not safe:
        raise ValueError("No tracked Python files matched the requested paths.")
    return safe


def audit_ruff(root, paths):
    findings = set()
    for start in range(0, len(paths), 60):
        result = subprocess.run(
            [sys.executable, "-m", "ruff", "check", "--isolated", "--preview", "--ignore-noqa",
             "--no-cache", "--output-format=json", "--select", ",".join(RUFF_RULES), "--",
             *paths[start:start + 60]],
            cwd=root, capture_output=True, text=True, check=False,
        )
        if result.returncode not in (0, 1) or not result.stdout.strip():
            raise ValueError("Ruff failed; install the pinned dependency from tools/local_preflight/requirements.txt.")
        for item in json.loads(result.stdout):
            rule = RUFF_RULES.get(item["code"])
            if rule is None:
                continue
            location = item["location"]
            path = Path(item["filename"]).relative_to(root).as_posix()
            findings.add(Finding(path, location["row"], location["column"], rule))
    return findings


def audit_paths(root, paths):
    findings = audit_ruff(root, paths)
    for path in paths:
        try:
            findings.update(audit_file(root, path))
        except (SyntaxError, UnicodeError):
            findings.add(Finding(path, 1, 1, "PARSE"))
    return findings


def baseline_paths(root, baseline, paths):
    renamed = git(root, "diff", "--no-ext-diff", "--find-renames", "--name-status", "--diff-filter=R", "-z",
                  baseline, "--", "*.py").decode("utf-8", "surrogateescape").split("\0")[:-1]
    originals = {new: old for _, old, new in zip(renamed[::3], renamed[1::3], renamed[2::3])}
    files = set()
    for entry in git(root, "ls-tree", "-r", "-z", baseline).split(b"\0"):
        header, _, name = entry.partition(b"\t")
        if header.startswith((b"100644 blob ", b"100755 blob ")):
            files.add(name.decode("utf-8", "surrogateescape"))
    return {path: originals.get(path, path) for path in paths if originals.get(path, path) in files}


def identical_lines(previous, current):
    try:
        with tokenize.open(previous) as old, tokenize.open(current) as new:
            blocks = SequenceMatcher(None, old.read().splitlines(), new.read().splitlines(), autojunk=False)
    except (SyntaxError, UnicodeError):
        return {}
    return {old + offset + 1: new + offset + 1 for old, new, size in blocks.get_matching_blocks()
            for offset in range(size)}


def inherited_findings(root, baseline, paths):
    previous_paths = baseline_paths(root, baseline, paths)
    destinations = {old: new for new, old in previous_paths.items()}
    mapped_lines = {}
    with TemporaryDirectory(prefix="python-preflight-base-") as directory:
        previous = Path(directory).resolve()
        for path, old_path in previous_paths.items():
            target = previous / old_path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(git(root, "cat-file", "blob", f"{baseline}:{old_path}"))
            mapped_lines[old_path] = identical_lines(target, root / path)
        return {
            Finding(destinations[item.path], item.line if item.rule == "Q18" else mapped_lines[item.path][item.line],
                    item.column, item.rule)
            for item in audit_paths(previous, sorted(destinations))
            if item.rule == "Q18" or item.line in mapped_lines[item.path]
        }


def emit(output, findings, file_count, output_format):
    totals = dict.fromkeys(("error", "warning", "convention"), 0)
    totals.update(Counter(RULES[finding.rule][0] for finding in findings))
    if output_format == "json":
        payload = {"files": file_count, "totals": totals, "findings": [item.as_dict() for item in findings]}
        output.write(json.dumps(payload, ensure_ascii=True, indent=2) + "\n")
        return
    for item in findings:
        severity, message = RULES[item.rule]
        output.write(f"{item.path}:{item.line}:{item.column}: {item.rule} {severity}: {message}\n")
    counts = ", ".join(f"{count} {label}" for label, count in totals.items())
    output.write(f"{file_count} Python files; {counts}\n")


def main():
    parser = argparse.ArgumentParser(description="Local Python preflight for a Git working tree.")
    parser.add_argument("--base", help="scan tracked files changed since the merge base of this ref")
    parser.add_argument("--new-only", action="store_true", help="exclude findings already present on the baseline")
    parser.add_argument("--exclude-skill-sources", action="store_true",
                        help="skip packaged Skill sources, but not the UmEkO Skill runtime")
    parser.add_argument("--format", choices=("text", "json"), default="text")
    parser.add_argument("--fail-on", choices=("all", "warning", "error", "never"), default="all")
    parser.add_argument("paths", nargs="*", help="repository-relative tracked Python files or directories")
    options = parser.parse_args()
    if options.new_only and not options.base:
        parser.error("--new-only requires --base")
    root = Path(__file__).resolve().parents[2]
    try:
        baseline = baseline_commit(root, options.base) if options.base else None
        paths = collect_paths(root, baseline, options.paths)
        if options.exclude_skill_sources:
            paths = [path for path in paths if not path.startswith(SKILL_SOURCE_PREFIXES)]
        findings = audit_paths(root, paths)
        if options.new_only:
            findings.difference_update(inherited_findings(root, baseline, paths))
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        sys.stderr.write(f"Preflight setup failed: {exc}\n")
        return 2
    emit(sys.stdout, sorted(findings), len(paths), options.format)
    thresholds = {
        "all": {"error", "warning", "convention"},
        "warning": {"error", "warning"},
        "error": {"error"},
        "never": set(),
    }
    return int(any(RULES[item.rule][0] in thresholds[options.fail_on] for item in findings))


if __name__ == "__main__":
    raise SystemExit(main())
