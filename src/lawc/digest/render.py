"""The daily email as HTML and as plain text, both from one `Email`.

Mail programs drop style sheets, so every style is on its element, the layout is tables, and
nothing is loaded from anywhere. Every text is escaped. The owner chose this layout from a mockup
on 2026-12-31, and the four answers for each problem on 2027-01-02 (docs/daily-email.md section 2).
"""

from html import escape

from lawc.digest.view import Email, Entry, Item, Line, State
from lawc.product import PRODUCT

INK, GREY, LINE = "#22211f", "#5d5a53", "#e8e4dc"
RED, GREEN, CODE = "#b3261e", "#1f7a43", "#f3f0e9"
WIDTH = 900
"""In pixels, at most. The owner found 600 too narrow on 2027-01-02. A phone uses all it has."""
DOT = {State.OK: "#17b26a", State.NONE: "#a39a8a", State.ACT: "#d92d20"}
FONT = "-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Helvetica,Arial,sans-serif"
FOOTER = f"Sent by {PRODUCT}'s daily summary."
MARK = {State.OK: "ok", State.NONE: "--", State.ACT: "!!"}


def _table(rows: list[str]) -> str:
    return (
        '<table role="presentation" cellpadding="0" cellspacing="0" '
        f'style="width:100%;border-collapse:collapse;margin:0 0 20px;">{"".join(rows)}</table>'
    )


def _board(lines: tuple[Line, ...]) -> str:
    rows = []
    for number, line in enumerate(lines):
        top = f"border-top:1px solid {LINE};" if number else ""
        colour = RED if line.state is State.ACT else INK
        rows.append(
            f'<tr><td style="{top}width:18px;padding:7px 0;"><span style="display:inline-block;'
            f"width:10px;height:10px;border-radius:5px;background:{DOT[line.state]};"
            '"></span></td>'
            f'<td style="{top}padding:7px 10px 7px 0;font-size:14px;font-weight:600;width:140px;">'
            f"{escape(line.name)}</td>"
            f'<td style="{top}padding:7px 0;font-size:14px;color:{colour};">'
            f"{escape(line.text)}</td></tr>"
        )
    return _table(rows)


WRONG, FAULT, NOW, YOU = "What is wrong", "Whose fault", "What happens now", "Needed from you"
WAS_WRONG, SOLVED = "What was wrong", "How it was solved"


def _name(entry: Entry) -> str:
    name = escape(entry.name)
    if entry.url:
        name = f'<a href="{escape(entry.url)}" style="color:{INK};font-weight:600;">{name}</a>'
    return f"{name}{escape(entry.text)}"


def _list(parts: list[str]) -> str:
    """Of parts that are HTML already. One alone needs no number."""
    if len(parts) < 2:
        return "".join(f'<div style="margin:2px 0 0;">{part}</div>' for part in parts)
    lines = "".join(f'<li style="margin:2px 0 0;">{part}</li>' for part in parts)
    return f'<ol style="margin:2px 0 0;padding:0 0 0 22px;">{lines}</ol>'


def _wrong(item: Item) -> str:
    """A sentence, its parts as a numbered list, and how many more there are."""
    first, *parts = item.wrong or ("",)
    listed = [escape(part) for part in parts] + [_name(entry) for entry in item.entries]
    more = f'<div style="margin:2px 0 0;">{escape(item.more)}</div>' if item.more else ""
    return escape(first) + _list(listed) + more


def _commands(commands: tuple[str, ...]) -> str:
    return "".join(
        f'<div style="margin:4px 0 0;"><code style="font-size:13px;color:{INK};background:{CODE};'
        "padding:2px 6px;border-radius:3px;overflow-wrap:anywhere;word-break:break-word;"
        f'">{escape(command)}</code></div>'
        for command in commands
    )


def _answers(item: Item) -> list[tuple[str, str, str]]:
    """Each answer of a problem: its question, the HTML of it, and its colour."""
    fault = f"<b>{escape(item.fault)}</b> {escape(item.because)}".strip()
    if item.solved:
        return [(WAS_WRONG, _wrong(item), INK), (SOLVED, escape(item.solved), INK)]
    you = escape(item.you) + _commands(item.commands)
    if item.others:
        you += f'<div style="margin:6px 0 0;">{escape(item.other_text)}</div>'
        you += _commands(item.others)
    return [
        (WRONG, _wrong(item), INK),
        (FAULT, fault, INK),
        (NOW, escape(item.now), INK),
        (YOU, you, RED if item.red else GREEN),
    ]


def _item(item: Item, *, last: bool) -> str:
    rows = "".join(
        f'<tr><td style="vertical-align:top;width:112px;padding:3px 10px 3px 0;font-size:13px;'
        f'white-space:nowrap;line-height:21px;color:{GREY};">{question}</td>'
        f'<td style="vertical-align:top;padding:3px 0;font-size:14px;line-height:21px;'
        f'color:{colour};">{answer}</td></tr>'
        for question, answer, colour in _answers(item)
        if answer
    )
    return (
        f'<tr><td style="padding:0 0 {0 if last else 20}px;">'
        f'<div style="font-weight:600;">{escape(item.title)}</div>'
        f'<div style="font-size:13px;color:{GREY};">{escape(item.when)}</div>'
        '<table role="presentation" cellpadding="0" cellspacing="0" style="width:100%;'
        f'border-collapse:collapse;margin:4px 0 0;">{rows}</table></td></tr>'
    )


def _section(title: str, items: tuple[Item, ...], where: str = "") -> str:
    if not items:
        return ""
    rows = [_item(item, last=item is items[-1]) for item in items]
    head = f'<div style="font-size:17px;font-weight:700;margin:0 0 8px;">{escape(title)}</div>'
    if where:
        head += f'<div style="font-size:14px;margin:0 0 10px;">{escape(where)}</div>'
    return head + _table(rows)


def html(email: Email) -> str:
    """The whole document."""
    note = f'<div style="font-size:14px;">{escape(email.note)}</div>' if email.note else ""
    return (
        '<!DOCTYPE html>\n<html lang="en"><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width, initial-scale=1">'
        '<meta name="color-scheme" content="light">'
        f"<title>{escape(email.subject)}</title></head>"
        f'<body style="margin:0;padding:16px;background:#ffffff;font-family:{FONT};color:{INK};'
        f'font-size:15px;line-height:1.5;"><div style="max-width:{WIDTH}px;margin:0 auto;">'
        f'<div style="font-size:13px;color:{GREY};">{escape(email.covers)}</div>'
        f"{note}"
        f'<h1 style="font-size:22px;font-weight:700;margin:0 0 14px;">{escape(email.title)}</h1>'
        f"{_board(email.board)}{_section('For you to do', email.needs, email.where)}"
        f"{_section(email.others_title, email.others)}{_section('Solved', email.solved)}"
        f'<div style="border-top:1px solid {LINE};padding-top:10px;font-size:12px;color:{GREY};">'
        f"{escape(FOOTER)}</div></div></body></html>\n"
    )


def _text_wrong(item: Item) -> list[str]:
    first, *parts = item.wrong or ("",)
    listed = [[part] for part in parts]
    for entry in item.entries:
        url = [entry.url] if entry.url and entry.shown else []
        listed.append([f"{entry.name}{entry.text}", *url])
    lines = [first] if first else []
    for number, (line, *under) in enumerate(listed, 1):
        mark = f"{number}. " if len(listed) > 1 else ""
        lines += [f"{mark}{line}", *(f"{' ' * len(mark)}{more}" for more in under)]
    return [*lines, *([item.more] if item.more else [])]


def text_item(item: Item) -> str:
    """The questions stand before their answers, and each list below its question."""
    lines = [item.title, f"  {item.when}"]
    wrong = _text_wrong(item)
    question = WAS_WRONG if item.solved else WRONG
    if not any(item.wrong[:1]) and len(wrong) > 1:
        wrong = ["", *wrong]
    if wrong:
        lines.append(f"  {question}: {wrong[0]}".rstrip())
        lines += [f"    {line}" for line in wrong[1:]]
    if item.solved:
        return "\n".join([*lines, f"  {SOLVED}: {item.solved}"])
    lines.append(f"  {FAULT}: {item.fault} {item.because}".rstrip())
    lines += [f"  {NOW}: {item.now}", f"  {YOU}: {item.you}"]
    said = (*item.commands, item.other_text, *item.others)
    return "\n".join([*lines, *(f"    {line}" for line in said if line)])


def text(email: Email) -> str:
    """The same as plain text."""
    width = max(len(line.name) for line in email.board)
    board = [f"{MARK[line.state]}  {line.name:<{width}}  {line.text}" for line in email.board]
    head = [email.title, email.covers, *([email.note] if email.note else [])]
    parts = ["\n".join(head), "\n".join(board)]
    for title, items in (
        ("FOR YOU TO DO", email.needs),
        (email.others_title.upper(), email.others),
        ("SOLVED", email.solved),
    ):
        if items:
            first = [f"{title}\n{email.where}"] if items is email.needs and email.where else [title]
            parts.append("\n\n".join([*first, *(text_item(item) for item in items)]))
    parts.append(FOOTER)
    return "\n\n".join(parts) + "\n"
