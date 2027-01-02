"""Removed and new words in one publication (W87). Pure.

A Dutch publication can change a law by showing it with the old words crossed out and the
new words underlined. Both are what the act says, so the text keeps both, between the signs of
`lawc.marked_text`: `Richtlijn [-79-]{+2009+}` (the owner's choice, 2 January 2027).

`stop` puts a tag, a character that no XML text should hold, before every piece of text of
such a publication: what follows is removed, new or neither. So the parser moves text around
as it does anywhere else, and `written` turns a finished text with tags into one with signs.
One pair goes around all words of one kind that follow each other, also over lines and over
the cells of a row. No pair starts or ends with a space or a cell's separator.
"""

import re

from lawc.collectors.base import ParseError
from lawc.marked_text import NEW_SIGNS, REMOVED_SIGNS, runs
from lawc.pipeline.normalize import normalize_text

REMOVED, NEW, PLAIN = "\ufdd0", "\ufdd1", "\ufdd2"
"""The tags: noncharacters. A marked file that holds one itself is refused (`refuse_tags`)."""
_SIGNS = {REMOVED: REMOVED_SIGNS, NEW: NEW_SIGNS, PLAIN: ("", "")}
_TAGS = f"{REMOVED}{NEW}{PLAIN}"
_PIECE = re.compile(rf"[{_TAGS}]|\s+|[^\s{_TAGS}]+")
_OWN_SIGN = re.compile("|".join(re.escape(sign) for sign in (*REMOVED_SIGNS, *NEW_SIGNS)))
_KINDS = {"removed": REMOVED, "new": NEW, "plain": PLAIN}


def refuse_tags(text: str) -> None:
    """ParseError when the publisher's own text holds one of the tags."""
    if (found := re.search(f"[{_TAGS}]", text)) is not None:
        raise _own_sign(text, found.start())


def _own_sign(text: str, at: int) -> ParseError:
    around = re.sub(f"[{_TAGS}]", "?", text[max(0, at - 30) : at + 30])
    return ParseError(
        "the publication marks removed or new text, and its own text has a sign that we use for "
        f"that: {' '.join(around.split())!r}"
    )


def tagged(text: str | None, kind: str) -> str | None:
    """`text` with its tag in front. Blank text gets none: it stays blank for the parser."""
    return kind + text if text and text.strip() else text


def current(text: str) -> str:
    """The words that hold after the change: without tags and without the removed words."""
    return " ".join("".join(piece for kind, piece in _pieces(text) if kind != REMOVED).split())


def written(text: str) -> str:
    """A text with tags as the text that we publish, with signs. ParseError when the publisher's
    own characters look like a sign there, so that a reader could not tell them apart. This asks
    the finished text: a sign can also form when an invisible character between its two goes."""
    out: list[str] = []
    open_kind, between = PLAIN, ""
    pieces = _pieces(normalize_text(text))
    for kind, piece in pieces:
        if kind is None:
            between += piece
            continue
        if kind != open_kind:
            out += [_SIGNS[open_kind][1], between, _SIGNS[kind][0]]
            open_kind = kind
        else:
            out.append(between)
        out.append(piece)
        between = ""
    out += [_SIGNS[open_kind][1], between]
    result = "\n".join(" ".join(line.split()) for line in "".join(out).split("\n"))
    _check(result, pieces)
    return result


def _check(result: str, pieces: list[tuple[str | None, str]]) -> None:
    """No piece of one kind holds a sign, and `result` gives the same pieces back."""
    parts: list[tuple[str, list[str]]] = []  # with the spaces and separators behind each piece
    for kind, piece in pieces:
        if parts and kind in (None, parts[-1][0]):
            parts[-1][1].append(piece)
        else:
            parts.append((kind or PLAIN, [piece]))
    meant = [(kind, "".join(run)) for kind, run in parts]
    for _, run in meant:
        if (own := _OWN_SIGN.search(run)) is not None:
            raise _own_sign(run, own.start())
    found = [(_KINDS[kind], _bare(run)) for kind, run in runs(result)]
    if [run for run in found if run[1]] != [(k, _bare(r)) for k, r in meant if _bare(r)]:
        raise _own_sign(result, 0)


def _bare(text: str) -> str:
    """Without spaces and `|`: a formula can have that one too, beside a cell's separator."""
    return re.sub(r"[\s|]+", "", text)


def _pieces(text: str) -> list[tuple[str | None, str]]:
    """The words, each with its kind, and what stands between them (None): spaces, line ends
    and the ` | ` between cells. A tag holds up to the next one or the end of its line; words
    that the parser adds at the start of a line (`noot`) have none and are plain."""
    pieces: list[tuple[str | None, str]] = []
    kind = PLAIN
    for piece in _PIECE.findall(text):
        if piece in _SIGNS:
            kind = piece
        elif piece == "|" or piece.isspace():
            pieces.append((None, piece))
            if "\n" in piece:
                kind = PLAIN
        else:
            pieces.append((kind, piece))
    return pieces
