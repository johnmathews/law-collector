"""Nothing deletes a stored file (docs/collectors.md §6.6).

A daily copy is the only thing that shows what a portal said on that day, and a file is stored once
however many copies name it. So the blob store has no way to delete, and no code reaches around it.
The foreign keys keep the files' rows (`test_a_file_that_a_copy_names_keeps_its_row`).
"""

import ast
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

import lawc

ROOT = Path(lawc.__file__).resolve().parents[2]
CODE = [path for folder in ("src", "scripts", "deploy") for path in (ROOT / folder).rglob("*.py")]

INTERFACE = {"key_for", "put", "head", "get"}
MORE = {
    "S3BlobStore": {"from_settings"},
    "InMemoryBlobStore": {"content_type", "corrupt"},  # for tests
}
"""What a store offers on top of the interface. Nothing here may delete."""

DELETES = re.compile(r"^(delete|remove|purge|expire|evict|prune|drop|unlink)")
STORES = re.compile(r"blob|store|s3|client|bucket", re.IGNORECASE)
IN_TEXT = re.compile(
    r"delete_objects?\b|delete_bucket|lifecycle_configuration"
    r"|DELETE\s+FROM\s+(raw_snapshot|fetch_copy)|TRUNCATE\s+(raw_snapshot|fetch_copy)"
    r"|\bdelete\(\s*(RawSnapshot\w*|FetchCopy)\b",
    re.IGNORECASE,
)


def stores(tree: ast.AST) -> Iterator[tuple[str, set[str]]]:
    """Each class that stores and reads files, with its public methods."""
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            methods = {
                item.name
                for item in node.body
                if isinstance(item, ast.FunctionDef | ast.AsyncFunctionDef)
                and not item.name.startswith("_")
            }
            if {"put", "get"} <= methods:
                yield node.name, methods


def deletes(source: str) -> list[str]:
    """The places that delete a file or its row, as far as the text shows it."""
    found = [match.group() for match in IN_TEXT.finditer(source)]
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and DELETES.match(node.func.attr)
            and STORES.search(ast.unparse(node.func.value))
        ):
            found.append(ast.unparse(node))
    return found


def test_no_store_can_delete() -> None:
    found = [pair for path in CODE for pair in stores(ast.parse(path.read_text()))]
    assert {name for name, _ in found} >= {
        "BlobStore",
        "S3BlobStore",
        "InMemoryBlobStore",
        "ReadOnlyBlobStore",
    }
    for name, methods in found:
        assert methods - MORE.get(name, set()) <= INTERFACE, name


def test_no_code_deletes_a_file() -> None:
    assert len(CODE) > 100
    found = {str(path.relative_to(ROOT)): deletes(path.read_text()) for path in CODE}
    assert {path: calls for path, calls in found.items() if calls} == {}


@pytest.mark.parametrize(
    "code",
    [
        "await self.blobstore.delete(sha256)",
        "env.blobstore.remove(key)",
        "self._client.delete_object(Bucket=b, Key=k)",
        "await session.execute(delete(RawSnapshot).where(old))",
        "text('DELETE FROM fetch_copy WHERE source_id = 1')",
        "client.put_bucket_lifecycle_configuration(Bucket=b)",
    ],
)
def test_the_check_sees_a_delete(code: str) -> None:
    source = f"async def f(self): {code}"
    assert deletes(source)


def test_the_check_sees_a_store_that_can_delete() -> None:
    tree = ast.parse("class New:\n def put(self): ...\n def get(self): ...\n def delete(self): ...")
    assert list(stores(tree)) == [("New", {"put", "get", "delete"})]
