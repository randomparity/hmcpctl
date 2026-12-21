"""Check both Python trees against ADR 0470's per-occurrence UUID inventory."""

from __future__ import annotations

import ast
import os
import re
import sys
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

GROUP_LENGTHS = [8, 4, 4, 4, 12]
SCHEMA_TYPES = {"UUID", "UUID1", "UUID3", "UUID4", "UUID5", "UUID6", "UUID7", "UUID8"}
OWNER = "src/hmcpctl/_resource_uuid.py"
INVENTORY = "scripts/resource_uuid_sites.tsv"
MIGRATIONS = {
    "#2363",
    "#2366",
    "#2369",
    "#2370",
    "#2371",
    "#2372",
    "#2373",
    "#2374",
    "#2375",
    "#2376",
    "#2380",
    "#2381",
    "#2382",
    "#2383",
}
REPLACEMENT = {
    "parse": "is_uuid",
    "shape": "is_uuid",
    "pattern": "is_uuid or ResourceUUID",
    "schema": "ResourceUUID",
    "fold": "resource_uuid_key",
    "compare": "resource_uuid_key",
    "key": "resource_uuid_key",
    "wrapper": "is_uuid or resource_uuid_key",
}
# Tab-separated fields after the owner (or test reference and rationale).
Site = tuple[str, str, str, str, str]


def _name(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _uuid(name: str) -> bool:
    return not name.endswith(("name_or_uuid", "uuid_key")) and bool(
        re.search(r"(?:^|_)uuids?(?:_|$)|(?:UUID|Uuid)s?$", name)
    )


def _field(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and _uuid(node.value)
    )


def _raw_call(node: ast.Call) -> bool:
    name = _name(node.func)
    if name == "removeprefix" and node.args and isinstance(node.args[0], ast.Constant):
        return node.args[0].value == "urn:uuid:"
    if name in {"_scalar", "scalar", "findtext", "read"}:
        return any(
            _field(arg.right if isinstance(arg, ast.BinOp) else arg)
            for arg in node.args
        )
    if name == "get":
        return bool(node.args and _field(node.args[0]))
    if name == "str" and node.args:
        return _raw(node.args[0])
    if isinstance(node.func, ast.Attribute) and name in {
        "strip",
        "lstrip",
        "rstrip",
    }:
        return _raw(node.func.value)
    return _uuid(name) and name != "is_uuid"


def _raw(node: ast.AST) -> bool:
    """Recognize operands without looking through calls that may validate them."""
    if isinstance(node, ast.Subscript):
        return _field(node.slice) or _uuid(_name(node.value))
    if isinstance(node, ast.Call):
        return _raw_call(node)
    if isinstance(node, ast.BoolOp):
        return any(map(_raw, node.values))
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return any(map(_raw, node.elts))
    if isinstance(node, ast.IfExp):
        return _raw(node.body) or _raw(node.orelse)
    return _uuid(_name(node))


def _hyphens(item: ast.AST, method: str) -> bool:
    return (
        isinstance(item, ast.Call)
        and _name(item.func) == method
        and bool(item.args)
        and isinstance(item.args[0], ast.Constant)
        and item.args[0].value == "-"
    )


def _shape(node: ast.Compare, uuid_context: bool) -> bool:
    parts = [node.left, *node.comparators]
    constants = [item.value for item in parts if isinstance(item, ast.Constant)]
    for item in parts:
        if _hyphens(item, "count") and 4 in constants:
            return True
        if (
            isinstance(item, ast.Call)
            and _name(item.func) == "len"
            and 32 in constants
            and any(_hyphens(x, "replace") for x in item.args)
        ):
            return True
        if (
            isinstance(item, ast.Call)
            and _name(item.func) == "len"
            and 36 in constants
            and (uuid_context or any(map(_raw, item.args)))
        ):
            return True
        if (
            isinstance(item, ast.Subscript)
            and "-" in constants
            and isinstance(item.slice, ast.Constant)
            and item.slice.value in (8, 13, 18, 23)
        ):
            return True
        if (
            isinstance(item, (ast.List, ast.Tuple))
            and [getattr(x, "value", None) for x in item.elts] == GROUP_LENGTHS
        ):
            return True
    return False


def _missing(node: ast.expr) -> bool:
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return all(
            isinstance(n, ast.Constant) and n.value in (None, "") for n in node.elts
        )
    return isinstance(node, ast.Constant) and node.value in (None, "")


def _pattern(text: str) -> bool:
    return ("{8}" in text and "{4}" in text and "{12}" in text and "-" in text) or (
        "{36}" in text and ("a-f" in text.lower() or "0-9" in text)
    )


def _local_nodes(node: ast.AST) -> Iterator[ast.AST]:
    for child in ast.iter_child_nodes(node):
        if not isinstance(
            child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)
        ):
            yield child
            yield from _local_nodes(child)


class Scanner(ast.NodeVisitor):
    def __init__(self, path: str, source: str):
        self.path = path
        self.lines = source.encode().splitlines(keepends=True)
        self.aliases: dict[str, str] = {}
        self.scope: list[str] = []
        self.counts: Counter[tuple[str, str, str]] = Counter()
        self.sites: dict[Site, int] = {}
        self.checked: set[str] = set()
        self.typed: set[str] = set()

    def record(self, node: ast.expr | ast.stmt, rule: str) -> None:
        # AST columns count UTF-8 bytes. Slice only the expression's lines to
        # avoid splitting a large module once per match.
        assert node.end_lineno is not None and node.end_col_offset is not None
        lines = self.lines[node.lineno - 1 : node.end_lineno]
        lines[-1] = lines[-1][: node.end_col_offset]
        lines[0] = lines[0][node.col_offset :]
        text = (
            b"".join(lines)
            .decode()
            .replace("\\", "\\\\")
            .replace("\n", "\\n")
            .replace("\t", "\\t")
        )
        scope = ".".join(self.scope) or "<module>"
        key = scope, rule, text
        self.counts[key] += 1
        self.sites[self.path, scope, rule, str(self.counts[key]), text] = node.lineno

    def visit_Module(self, node: ast.Module) -> None:
        self.inspect_scope(node)

    def inspect_scope(
        self, node: ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
    ) -> None:
        aliases, checked, typed = self.aliases, self.checked, self.typed
        self.aliases = aliases.copy()
        self.checked = set()
        self.typed = set()
        # Normalization can precede the validation that identifies its operand.
        for part in _local_nodes(node):
            if isinstance(part, (ast.Import, ast.ImportFrom)):
                self.visit_Import(part)
            if isinstance(part, ast.Call) and self.resolve(part.func) == "is_uuid":
                self.checked.update(
                    arg.id for arg in part.args if isinstance(arg, ast.Name)
                )
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self.wrapper(node)
        self.aliases = aliases.copy()
        self.generic_visit(node)
        self.aliases, self.checked, self.typed = aliases, checked, typed

    def visit_ClassDef(
        self, node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
    ) -> None:
        self.scope.append(node.name)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            self.annotation(node.returns)
        self.inspect_scope(node)
        self.scope.pop()

    visit_FunctionDef = visit_AsyncFunctionDef = visit_ClassDef

    def wrapper(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        if re.fullmatch(r"_*(same|equal|compare|matches?)_uuids?", node.name):
            self.record(node, "wrapper")
            return
        body = [
            n
            for n in node.body
            if not isinstance(n, (ast.Expr, ast.Import, ast.ImportFrom))
        ]
        if not body or not isinstance(body[-1], ast.Return):
            return
        if len(body) > 1 and not (
            _uuid(node.name) and all(isinstance(n, ast.If) for n in body[:-1])
        ):
            return
        value = body[-1].value
        if value is None:
            return
        helpers = {"is_uuid", "resource_uuid_key"}
        candidates = ast.walk(value) if _uuid(node.name) else (value,)
        if any(
            isinstance(n, ast.Call) and self.resolve(n.func) in helpers
            for n in candidates
        ):
            self.record(value, "wrapper")

    def visit_Import(self, node: ast.Import | ast.ImportFrom) -> None:
        for item in node.names:
            self.aliases[item.asname or item.name] = item.name

    visit_ImportFrom = visit_Import

    def resource(self, node: ast.expr) -> bool:
        return _raw(node) or (isinstance(node, ast.Name) and node.id in self.typed)

    def identity(self, node: ast.expr) -> bool:
        return self.resource(node) or (
            isinstance(node, ast.Name) and node.id in self.checked
        )

    def resolve(self, node: ast.AST) -> str:
        name = _name(node)
        return self.aliases.get(name, name) if isinstance(node, ast.Name) else name

    def visit_Assign(self, node: ast.Assign) -> None:
        value = node.value
        if isinstance(value, (ast.Name, ast.Attribute, ast.BinOp)) or (
            isinstance(value, ast.Subscript)
            and not isinstance(value.slice, ast.Constant)
        ):
            self.annotation(value)
        self.generic_visit(node)
        for target in node.targets:
            if isinstance(target, ast.Name):
                self.aliases[target.id] = self.resolve(node.value)

    def visit_Call(self, node: ast.Call) -> None:
        name = self.resolve(node.func)
        if name == "UUID":
            self.record(node, "parse")
        elif (
            name in {"match", "fullmatch", "search"}
            and isinstance(node.func, ast.Attribute)
            and "uuid" in _name(node.func.value).lower()
        ):
            self.record(node, "pattern")
        elif name in {"Field", "StringConstraints", "constr"} and any(
            (
                kw.arg == "min_length"
                and isinstance(kw.value, ast.Constant)
                and kw.value.value == 36
            )
            or (kw.arg in {"pattern", "regex"} and "uuid" in _name(kw.value).lower())
            for kw in node.keywords
        ):
            self.record(node, "schema")
        elif name in {"lower", "casefold", "upper"} and isinstance(
            node.func, ast.Attribute
        ):
            operand = (
                node.args[0]
                if node.args and _name(node.func.value) == "str"
                else node.func.value
            )
            if self.identity(operand) or (self.scope and _uuid(self.scope[-1])):
                self.record(node, "fold")
        elif name in {"add", "get", "setdefault", "set", "frozenset"} and node.args:
            first = node.args[0]
            if self.identity(
                first.elt if isinstance(first, ast.GeneratorExp) else first
            ):
                self.record(node, "key")
        self.generic_visit(node)

    def uuid_type(self, expression: ast.expr, types: set[str]) -> bool:
        if isinstance(expression, ast.Constant) and isinstance(expression.value, str):
            try:
                expression = ast.parse(expression.value, mode="eval").body
            except SyntaxError:
                return False
        if isinstance(expression, ast.Subscript):
            return self.resolve(expression.value) != "Literal" and self.uuid_type(
                expression.slice, types
            )
        if isinstance(expression, ast.Tuple):
            return any(self.uuid_type(item, types) for item in expression.elts)
        if isinstance(expression, ast.BinOp) and isinstance(expression.op, ast.BitOr):
            return self.uuid_type(expression.left, types) or self.uuid_type(
                expression.right, types
            )
        return self.resolve(expression) in types

    def annotation(self, node: ast.expr | None) -> None:
        if node is not None and self.uuid_type(node, SCHEMA_TYPES):
            self.record(node, "schema")

    def visit_arg(self, node: ast.arg) -> None:
        self.annotation(node.annotation)
        if node.annotation and self.uuid_type(node.annotation, {"ResourceUUID"}):
            self.typed.add(node.arg)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self.annotation(node.annotation)
        if isinstance(node.target, ast.Name) and self.uuid_type(
            node.annotation, {"ResourceUUID"}
        ):
            self.typed.add(node.target.id)
        if self.resolve(node.annotation) == "TypeAlias":
            self.annotation(node.value)
        if (
            _uuid(_name(node.target))
            and isinstance(node.value, ast.Call)
            and any(
                kw.arg == "max_length"
                and isinstance(kw.value, ast.Constant)
                and kw.value.value == 36
                for kw in node.value.keywords
            )
        ):
            self.record(node, "schema")
        self.generic_visit(node)

    def visit_JoinedStr(self, node: ast.JoinedStr) -> None:
        # Constant spans within f-strings changed in Python 3.12.
        literals = [str(v.value) for v in node.values if isinstance(v, ast.Constant)]
        if _pattern("".join(literals)):
            self.record(node, "pattern")
        for item in node.values:
            if isinstance(item, ast.FormattedValue):
                self.visit(item)

    def visit_Set(self, node: ast.Set) -> None:
        for item in node.elts:
            if self.identity(item):
                self.record(item, "key")
        self.generic_visit(node)

    def identity_pair(self, left: ast.expr, op: ast.cmpop, right: ast.expr) -> bool:
        # is_uuid can also select the exact-name branch of a mixed selector.
        if isinstance(op, (ast.In, ast.NotIn)):
            return self.identity(left) or self.resource(right)
        return self.resource(left) or self.resource(right)

    def visit_Compare(self, node: ast.Compare) -> None:
        if _shape(node, bool(self.scope and _uuid(self.scope[-1]))):
            self.record(node, "shape")
        else:
            left = node.left
            for op, right in zip(node.ops, node.comparators, strict=True):
                if (
                    isinstance(op, (ast.Eq, ast.NotEq, ast.In, ast.NotIn))
                    and not _missing(left)
                    and not _missing(right)
                    and self.identity_pair(left, op, right)
                ):
                    self.record(node, "compare")
                    break
                left = right
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, str) and _pattern(node.value):
            self.record(node, "pattern")

    def visit_Subscript(self, node: ast.Subscript) -> None:
        if self.identity(node.slice):
            self.record(node, "key")
        self.generic_visit(node)

    def visit_SetComp(self, node: ast.SetComp) -> None:
        if self.identity(node.elt):
            self.record(node.elt, "key")
        self.generic_visit(node)

    def visit_DictComp(self, node: ast.DictComp) -> None:
        if self.identity(node.key):
            self.record(node.key, "key")
        self.generic_visit(node)

    def visit_Dict(self, node: ast.Dict) -> None:
        for key in node.keys:
            if key and self.identity(key):
                self.record(key, "key")
        self.generic_visit(node)


def _protocol(root: Path, ref: str, reason: str) -> bool:
    if not reason.strip() or not re.fullmatch(
        r"tests/(?:\w+/)*test_\w+\.py::test_\w+", ref
    ):
        return False
    file, name = ref.split("::")
    path = root / file
    if not path.is_file() or not path.resolve().is_relative_to(root / "tests"):
        return False
    tree = ast.parse(path.read_text(encoding="utf-8"))
    return any(
        isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name
        for n in tree.body
    )


def _inventory(root: Path, errors: list[str]) -> dict[Site, int]:
    entries = {}
    for number, row in enumerate(
        (root / INVENTORY).read_text(encoding="utf-8").splitlines(), 1
    ):
        fields = row.split("\t")
        location = f"{INVENTORY}:{number}"
        if not (
            (len(fields) == 6 and fields[0] in MIGRATIONS)
            or (len(fields) == 7 and _protocol(root, *fields[:2]))
        ):
            errors.append(
                f"{location}: supply a migration owner or protocol test and rationale"
            )
            continue
        path, scope, rule, ordinal, text = fields[-5:]
        site = (path, scope, rule, ordinal, text)
        if site in entries:
            errors.append(
                f"{location}: duplicate site already owned at line {entries[site]}"
            )
        entries[site] = number
    return entries


def _raise(error: OSError) -> None:
    raise error


def scan(root: Path, errors: list[str]) -> dict[Site, int]:
    sites = {}
    for name in ("src", "scripts"):
        for directory, _, files in os.walk(root / name, onerror=_raise):
            for file in sorted(files):
                if not file.endswith(".py"):
                    continue
                path = Path(directory) / file
                relative = path.relative_to(root).as_posix()
                if relative == OWNER:
                    continue
                try:
                    source = path.read_text(encoding="utf-8")
                    tree = ast.parse(source)
                except (SyntaxError, UnicodeError, OSError) as error:
                    errors.append(
                        f"{relative}: cannot read Python ({type(error).__name__})"
                    )
                    continue
                scanner = Scanner(relative, source)
                scanner.visit(tree)
                sites.update(scanner.sites)
    return sites


def check(root: Path) -> list[str]:
    errors: list[str] = []
    try:
        entries = _inventory(root, errors)
    except (OSError, UnicodeError, SyntaxError) as error:
        return [
            f"{INVENTORY}: cannot read inventory or protocol tests ({type(error).__name__})"
        ]
    try:
        sites = scan(root, errors)
    except OSError as error:
        return [f"cannot scan Python trees ({type(error).__name__})"]
    for site, number in sorted(sites.items()):
        if entries.pop(site, None) is None:
            path, scope, rule, _, _ = site
            errors.append(
                f"{path}:{number}: {scope}: local UUID {rule}, "
                f"use hmcpctl._resource_uuid.{REPLACEMENT[rule]}"
            )
    for site, line in entries.items():
        errors.append(
            f"{INVENTORY}:{line}: stale occurrence in {site[0]} {site[1]}, remove the row"
        )
    return errors


if __name__ == "__main__":
    failures = check(Path(__file__).resolve().parents[1])
    for failure in failures:
        print(failure, file=sys.stderr)
    sys.exit(int(bool(failures)))
