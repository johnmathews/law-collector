"""The marks of an invented gazette with web pages for files, and a second reading of them. It makes
no tree: it goes through the tags of a page one by one."""

import html
import re
from collections import Counter
from collections.abc import Collection, Iterable, Iterator, Mapping
from datetime import date

from lawc.collectors.marks import Decision, Example, FileChecks, HardCase, Reading, ShownText

_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
_TAG = re.compile(r"<(/?)([a-z][\w-]*)([^>]*)>(?=(<a\b)?)")
_CLASS = re.compile(r'\bclass="[^"]*"')
_DAY = re.compile(r'\bdata-day="([^"]*)"')
_CHARSET = re.compile(r'<meta charset="([\w-]+)"')
FOOTNOTE = "sup><a"
_EMPTY = {"br", "meta"}
_NEXT_TO_NOTHING = {"section", "h2", "p", "table", "tr", "td", "br"}


def _open(body: bytes) -> dict[str, bytes]:
    """The page in UTF-8, in which the contract suite looks for our words."""
    found = _CHARSET.search(body.decode("latin-1"))
    return {"": body.decode(found[1] if found else "utf-8").encode()}


def _close(files: Mapping[str, bytes]) -> bytes:
    """The page in its own character set again."""
    text = files[""].decode()
    found = _CHARSET.search(text)
    return text.encode(found[1] if found else "utf-8")


def _tags(text: str) -> Iterator[tuple[re.Match[str], list[str]]]:
    """Each tag with the names of its marks: the element, and beside it what gives it another
    meaning. A tag that closes an element has none."""
    for tag in _TAG.finditer(text):
        element, kind = tag[2], _CLASS.search(tag[3])
        names = [element]
        if kind:
            names.append(kind[0])
        if element == "sup" and tag[4]:
            names.append(FOOTNOTE)
        yield tag, [] if tag[1] else names


def count_marks(body: bytes) -> dict[str, int]:
    text = _COMMENT.sub("", _open(body)[""].decode())
    return dict(Counter(name for _, names in _tags(text) for name in names))


def _is_hidden(tag: re.Match[str], names: list[str], on: date) -> bool:
    if any(CHECKS.marks.get(name) is Decision.LEAVE_OUT for name in names):
        return True
    said = _DAY.search(tag[3])
    if said is None:
        return False
    is_old = said[1] == "undecided" or on.isoformat() < said[1]
    return is_old == ('class="from"' in names)


def compare(
    body: bytes, shown: Iterable[ShownText], deleted: Collection[str], *, on: date
) -> Reading:
    """The words inside the sections of the page beside ours."""
    text = _COMMENT.sub("", _open(body)[""].decode())
    in_file, at = "", 0
    inside: list[tuple[str, bool]] = []
    for tag, names in _tags(text):
        if "section" in dict(inside) and not any(hidden for _, hidden in inside):
            in_file += text[at : tag.start()]
            in_file += "^" * (names == ["sup"]) + " " * (tag[2] in _NEXT_TO_NOTHING)
        at = tag.end()
        if tag[1]:
            while inside and inside.pop()[0] != tag[2]:
                pass
        elif tag[2] not in _EMPTY:
            inside.append((tag[2], _is_hidden(tag, names, on)))
    there = html.unescape(in_file).split()
    ours = [w for u in shown for t in (u.number, u.heading, u.text) for w in (t or "").split()]
    missing, extra = Counter(there) - Counter(ours), Counter(ours) - Counter(there)
    kinds = {"missing": missing.total(), "extra": extra.total()}
    kinds["order"] = int(not missing and not extra and there != ours)
    sample = {"missing": " ".join(missing)[:200], "extra": " ".join(extra)[:200]}
    return Reading({kind: count for kind, count in kinds.items() if count}, sample)


SHOW, LEAVE_OUT = Decision.SHOW, Decision.LEAVE_OUT
CHECKS = FileChecks(
    marks={
        # what stands around the act in each page
        "html": SHOW,
        "head": LEAVE_OUT,
        "title": LEAVE_OUT,
        "meta": SHOW,  # without text
        "body": SHOW,
        "nav": LEAVE_OUT,
        "footer": LEAVE_OUT,
        # the act
        "h1": SHOW,
        "section": SHOW,
        'class="annex"': SHOW,
        "h2": SHOW,
        "p": SHOW,
        "br": SHOW,  # without text
        "a": SHOW,
        "span": SHOW,
        'class="deleted"': LEAVE_OUT,
        'class="until"': SHOW,  # before its day
        'class="from"': SHOW,  # from its day
        "sup": SHOW,  # a raised figure, as in m^2
        FOOTNOTE: LEAVE_OUT,  # the number of a footnote
        "aside": LEAVE_OUT,  # the footnote
        "table": SHOW,
        "tr": SHOW,
        "td": SHOW,
    },
    count_marks=count_marks,
    second_reading=compare,
    hard_cases={
        HardCase.DELETION: Example("harbours", 'class="deleted"'),
        HardCase.TABLE: Example("harbours", "table"),
        HardCase.FORMULA: "the gazette has raised figures and no formulas",
        HardCase.ANNEX: Example("harbours", 'class="annex"'),
        HardCase.WORDINGS: Example("ferries", 'class="until"'),
    },
    unknown_mark="<{name}>{passage}</{name}>",
    other_forms={
        'class="deleted"': '<span class="deleted">{passage}</span>',
        FOOTNOTE: '<sup><a href="#n1">{passage}</a></sup>',
    },
    open=_open,
    close=_close,
)
