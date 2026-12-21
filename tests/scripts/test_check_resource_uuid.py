"""Offline resource UUID guard behavior."""

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[2] / "scripts/check_resource_uuid.py"
TABLE = "scripts/resource_uuid_sites.tsv"
SITE = "src/nested/consumer.py"
ROW = f"#2369\t{SITE}\tread\tfold\t1\tsystem_uuid.lower()\n"
FOLD = "def read(system_uuid):\n    return system_uuid.lower()\n"


@pytest.fixture
def tree(tmp_path):
    for name in (SITE, TABLE, "scripts/nested/op.py"):
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("")
    shutil.copy(SCRIPT, tmp_path / "scripts")
    return tmp_path


def run(tree, *, ok=False):
    result = subprocess.run(
        [sys.executable, str(tree / "scripts/check_resource_uuid.py")],
        check=False,
        cwd=tree.parent,
        capture_output=True,
        text=True,
    )
    assert result.returncode == (0 if ok else 1), result
    return result.stderr


@pytest.mark.parametrize(
    ("source", "replacement"),
    [
        ("import uuid as u\nu.UUID(raw)", "is_uuid"),
        ("from uuid import UUID as parse\nparse(raw)", "is_uuid"),
        (
            "from uuid import UUID as U\nclass Model:\n    value: U | None",
            "ResourceUUID",
        ),
        ("import uuid\nread = uuid.UUID\nread(value)", "is_uuid"),
        ('re.compile(r"[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}")', "is_uuid"),
        ('alias = Annotated[str, Field(pattern="^[0-9a-fA-F-]{36}$")]', "ResourceUUID"),
        ("value = Field(min_length=36, max_length=36)", "ResourceUUID"),
        ("len(value) == 36 and value[8] == '-'", "is_uuid"),
        ("tuple(map(len, raw.split('-'))) == (8, 4, 4, 4, 12)", "is_uuid"),
        ("def valid_uuid(x):\n    return is_uuid(x)", "is_uuid"),
        ("def key(s):\n    return resource_uuid_key(s)", "resource_uuid_key"),
        ("def _canonical_uuid(x):\n    return x.casefold()", "resource_uuid_key"),
        ("def read(value: UUID): pass", "ResourceUUID"),
        ("class Data:\n    value: 'uuid.UUID'", "ResourceUUID"),
        ("class Model:\n    value: UUID4", "ResourceUUID"),
        ("a: ResourceUUID = get()\na == b", "resource_uuid_key"),
        (
            (
                "def normalize_uuid(value):\n    if value is None: return None\n"
                "    return resource_uuid_key(value)"
            ),
            "resource_uuid_key",
        ),
        (
            "class Model:\n    value: Annotated[str, StringConstraints(pattern=r'[a-f0-9-]{36}')]",
            "ResourceUUID",
        ),
        ("_UUID_PATTERN.fullmatch(value)", "is_uuid"),
        ("Model = Annotated[str, Field(pattern=_UUID)]", "ResourceUUID"),
        ("import uuid as u\nAlias = u.UUID", "ResourceUUID"),
        ("class Thing:\n    resource_uuid: str = Field(max_length=36)", "ResourceUUID"),
        ("def ok(x):\n    return len(x.replace('-', '')) == 32", "is_uuid"),
        ("def test(x):\n    return len(x) == 36 and x.count('-') == 4", "is_uuid"),
        ("def same_uuid(left, right):\n    return left == right", "resource_uuid_key"),
        ("if len(resource_uuid) == 36: pass", "is_uuid"),
        ('raw.removeprefix("urn:uuid:").casefold()', "resource_uuid_key"),
        ('_scalar(entry, ns + "PartitionUUID").lower()', "resource_uuid_key"),
        (
            "from uuid import UUID as U\nResourceId = Annotated[U, Field()]",
            "ResourceUUID",
        ),
        ("from uuid import UUID\nResourceId: TypeAlias = UUID", "ResourceUUID"),
        (
            'from uuid import UUID as U\nclass Model:\n    field: "U | None"',
            "ResourceUUID",
        ),
        (
            "def is_valid_uuid(value):\n    return isinstance(value,str) and is_uuid(value)",
            "is_uuid",
        ),
        (
            "def normalize_uuid(value):\n    return resource_uuid_key(value) if value else None",
            "resource_uuid_key",
        ),
        (
            "def accepts(value):\n    if is_uuid(value): return value in known",
            "resource_uuid_key",
        ),
        (
            (
                "def add(item):\n    from owner import is_uuid as valid\n"
                "    if valid(item): seen.add(item)"
            ),
            "resource_uuid_key",
        ),
        (
            "def read(uid):\n    uid = uid.lower()\n    if is_uuid(uid): return uid",
            "resource_uuid_key",
        ),
        ("def add(pid):\n    if is_uuid(pid): profiles.add(pid)", "resource_uuid_key"),
        (
            "def save(uid):\n    if is_uuid(uid): peers[uid] = value",
            "resource_uuid_key",
        ),
        ("system_uuid in (None, other_uuid)", "resource_uuid_key"),
        ("found.uuid != wanted", "resource_uuid_key"),
        (
            'from uuid import UUID as U\ndef apply(x: Optional["U"]): pass',
            "ResourceUUID",
        ),
        ('entry.get("UUID") == target', "resource_uuid_key"),
        ('str(row["system_uuid"] or "").strip().casefold()', "resource_uuid_key"),
        ("value in partition_uuids", "resource_uuid_key"),
        ('{x["UUID"] for x in rows}', "resource_uuid_key"),
        ("mapping.get(row.uuid)", "resource_uuid_key"),
        ("{entry.uuid}", "resource_uuid_key"),
        ("str.lower(system_uuid)", "resource_uuid_key"),
        ("seen.add(item.uuid)", "resource_uuid_key"),
        ("{row.uuid: row for row in rows}", "resource_uuid_key"),
        ("by_id[partition_uuid] = entry", "resource_uuid_key"),
        ("candidate_uuid == resource_uuid_key(target)", "resource_uuid_key"),
    ],
)
def test_detection(tree, source, replacement):
    for path in (SITE, "scripts/nested/op.py"):
        (tree / path).write_text(source)
    errors = run(tree)
    for path in (SITE, "scripts/nested/op.py"):
        assert any(
            line.startswith(path + ":") and replacement in line
            for line in errors.splitlines()
        )


@pytest.mark.parametrize("version", [1, 3, 4, 5, 6, 7, 8])
def test_versioned_schema_types(tree, version):
    (tree / SITE).write_text(
        f"from pydantic import UUID{version} as U\nclass Model:\n    partition_uuid: U"
    )
    assert "ResourceUUID" in run(tree)


@pytest.mark.parametrize("expression", ["a == b", "a in ids", "a.lower()", "seen[b]"])
def test_typed_resource_operand(tree, expression):
    (tree / SITE).write_text(
        "from hmcpctl._resource_uuid import ResourceUUID as R\n"
        f"def compare(a: R, b: 'R | None'): return {expression}"
    )
    assert "resource_uuid_key" in run(tree)


def test_local_aliases_do_not_overwrite_other_scopes(tree):
    (tree / SITE).write_text("""from uuid import UUID as parse
def get_id(value):
    return parse(value)
def unrelated(reader):
    parse = reader.decode
    return parse()
""")
    errors = run(tree).splitlines()
    assert len(errors) == 1 and errors[0].startswith(f"{SITE}:3:")


def test_shared_owner_and_callers(tree):
    owner = tree / "src/hmcpctl/_resource_uuid.py"
    owner.parent.mkdir()
    owner.write_text(FOLD)
    (tree / SITE).write_text("""
from hmcpctl._resource_uuid import is_uuid, ResourceUUID, resource_uuid_key as key
from uuid import uuid4
value: ResourceUUID
ref: "ResourceUUID | None"
tag: Literal["UUID"]
record = row["UUID"]
system_uuid in (None, "")
profile_uuid not in {None, ""}
def resolve(selector):
    if is_uuid(selector):
        return key(selector)
    return name == selector
def compare(a: ResourceUUID, b: ResourceUUID):
    return key(a) == key(b)
def unrelated(a, b):
    return a == b
def parse_link(href):
    value = href.removeprefix("urn:uuid:")
    return value if is_uuid(value) else None
if is_uuid(value) and value is not None:
    matches = key(value) == key(row["uuid"])
    seen.add(key(row.uuid))
    seen[key(value)] = row
name.lower() == other
row.name == system_name_or_uuid
record["name"] != lpar_name_or_uuid
uuid_key = key(value)
if uuid_key == other: pass
label = Field(max_length=36)
len(label) == 36
row["uuid"] is None
"UUID" in row
uuid4()
len(label) == 12
re.fullmatch("[0-9a-f]{12}", mac)
raise RuntimeError("do not import")
""")
    assert not run(tree, ok=True)


def test_inventory(tree):
    path = tree / SITE
    path.write_text("\n" + FOLD)
    table = tree / TABLE
    table.write_text(ROW)
    assert not run(tree, ok=True)
    path.write_text(FOLD.replace("return ", "system_uuid.lower()\n    return "))
    assert f"{SITE}:3:" in run(tree)
    table.write_text(ROW + ROW.replace("\t1\t", "\t2\t"))
    assert not run(tree, ok=True)
    path.write_text(FOLD.replace("system_uuid", "peer_uuid"))
    errors = run(tree)
    assert f"{SITE}:2:" in errors and f"{TABLE}:1:" in errors and "stale" in errors
    path.unlink()
    assert "stale" in run(tree)


@pytest.mark.parametrize(
    "row",
    ["bad", ROW + ROW, ROW.replace("#2369", "#1"), ROW + ROW.replace("#2369", "#2370")],
)
def test_reject_invalid_inventory(tree, row):
    (tree / SITE).write_text(FOLD)
    (tree / TABLE).write_text(row)
    assert TABLE in run(tree)


def test_protocol(tree):
    (tree / SITE).write_text(FOLD)
    test = tree / "tests/test_binding.py"
    test.parent.mkdir()
    test.write_text("def test_binding():\n    assert binding()\n")
    row = ROW.replace(
        "#2369",
        "tests/test_binding.py::test_binding\tProtocol preserves recorded spelling",
    )
    table = tree / TABLE
    table.write_text(row)
    assert not run(tree, ok=True)
    for invalid in (
        row.replace("Protocol preserves recorded spelling", " "),
        row.replace("::test_binding", "::test_missing"),
        row.replace("tests/", "../tests/"),
    ):
        table.write_text(invalid)
        assert TABLE in run(tree)
    table.write_text(row)
    test.unlink()
    assert TABLE in run(tree)


def test_inputs(tree):
    (tree / SITE).write_text("invalid syntax")
    assert SITE in run(tree)
    (tree / SITE).write_bytes(b"\xff")
    assert SITE in run(tree)
    (tree / SITE).unlink()
    (tree / TABLE).unlink()
    assert TABLE in run(tree)
