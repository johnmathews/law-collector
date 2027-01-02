"""`lawc new-source <name>`: copy `_template/` into a new source package.

The copy is renamed throughout: `template_source` becomes the source key and
`TemplateSource` its CamelCase class prefix, in the package's `.py`, `.toml` and `.md`
files. Fixtures are copied byte for byte, because their hashes are part of the expected
output. The new package is disabled (`enabled = false`) until its author enables it. It passes the
generic contract suite as generated, and fails it from the moment that its jurisdiction is a real
country until the author has filled in what the template left to do.
"""

import keyword
import re
import shutil
from pathlib import Path

from lawc.collectors.source_config import SOURCE_KEY_PATTERN

TEMPLATE_DIR = Path(__file__).resolve().parent / "_template"
COLLECTORS_DIR = TEMPLATE_DIR.parent
KEY_TOKEN = "template_source"  # noqa: S105 - a name to replace, not a secret
CLASS_TOKEN = "TemplateSource"  # noqa: S105 - a name to replace, not a secret
_RENAMED_SUFFIXES = frozenset({".py", ".toml", ".md"})
# Module names in lawc.collectors that a source package must not shadow.
RESERVED = frozenset(
    path.stem for path in COLLECTORS_DIR.glob("*.py") if not path.stem.startswith("_")
)


class ScaffoldError(ValueError):
    """The name is not a valid source key, or its package already exists."""


def class_prefix(key: str) -> str:
    """`nl_bwb` -> `NlBwb`."""
    return "".join(part.capitalize() for part in key.split("_"))


def scaffold_source(name: str, collectors_dir: Path | None = None) -> Path:
    """Create `<collectors_dir>/<name>/` from the template and return its path.

    `collectors_dir` defaults to the `lawc.collectors` package. Never overwrites.
    """
    if not re.fullmatch(SOURCE_KEY_PATTERN, name) or keyword.iskeyword(name):
        msg = (
            f"{name!r} is not a valid source key: use lowercase letters, digits and "
            "underscores, starting with a letter, such as nl_bwb"
        )
        raise ScaffoldError(msg)
    if name in RESERVED:
        msg = f"{name!r} is reserved: lawc.collectors.{name} is a framework module"
        raise ScaffoldError(msg)
    target = (collectors_dir or COLLECTORS_DIR) / name
    if target.exists():
        msg = f"{target} already exists; not overwriting it"
        raise ScaffoldError(msg)
    shutil.copytree(TEMPLATE_DIR, target, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    prefix = class_prefix(name)
    for path in target.rglob("*"):
        if path.is_file() and path.suffix in _RENAMED_SUFFIXES:
            text = path.read_text(encoding="utf-8")
            path.write_text(
                text.replace(KEY_TOKEN, name).replace(CLASS_TOKEN, prefix), encoding="utf-8"
            )
    return target
