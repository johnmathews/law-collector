"""The daily email as HTML and as plain text, both from one `Email`.

Mail programs drop style sheets, so every style is on its element, the layout is tables, and
nothing is loaded from anywhere. Every text is escaped. The owner chose this layout from a mockup
on 2026-12-31 (docs/daily-email.md section 2).
"""

from html import escape

from lawc.digest.view import Email, Entry, Item, Line, State
from lawc.product import PRODUCT

INK, GREY, LINE = "#22211f", "#5d5a53", "#e8e4dc"
RED, GREEN, CODE = "#b3261e", "#067647", "#f3f0e9"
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


def _entry(entry: Entry) -> str:
    name = escape(entry.name)
    if entry.url:
        name = f'<a href="{escape(entry.url)}" style="color:{INK};font-weight:600;">{name}</a>'
    return f'<div style="font-size:14px;margin:4px 0 0;">{name}{escape(entry.text)}</div>'


def _item(item: Item, *, last: bool) -> str:
    colour = GREEN if item.status == "Resolved" else RED if item.red else GREY
    parts = [
        f'<div style="font-weight:600;"><span style="margin-right:6px;">{escape(item.title)}'
        f'</span> <span style="color:{colour};font-weight:600;white-space:nowrap;">'
        f"{escape(item.status)}</span></div>",
        f'<div style="font-size:13px;color:{GREY};">{escape(item.when)}</div>',
        *(_entry(entry) for entry in item.entries),
    ]
    for words, commands, space in (
        (item.text, item.commands, 0),
        (item.other_text, item.others, 6),
    ):
        if words:
            parts.append(f'<div style="font-size:14px;margin:{space}px 0 0;">{escape(words)}</div>')
        parts += [
            f'<div style="margin:4px 0 0;"><code style="font-size:13px;background:{CODE};'
            "padding:2px 6px;border-radius:3px;overflow-wrap:anywhere;word-break:break-word;"
            f'">{escape(command)}</code></div>'
            for command in commands
        ]
    return f'<tr><td style="padding:0 0 {0 if last else 14}px;">{"".join(parts)}</td></tr>'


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
        'font-size:15px;line-height:1.5;"><div style="max-width:600px;margin:0 auto;">'
        f'<div style="font-size:13px;color:{GREY};">{escape(email.covers)}</div>'
        f"{note}"
        f'<h1 style="font-size:22px;font-weight:700;margin:0 0 14px;">{escape(email.title)}</h1>'
        f"{_board(email.board)}{_section('Needs you', email.needs, email.where)}"
        f"{_section(email.others_title, email.others)}"
        f'<div style="border-top:1px solid {LINE};padding-top:10px;font-size:12px;color:{GREY};">'
        f"{escape(FOOTER)}</div></div></body></html>\n"
    )


def _text_item(item: Item) -> str:
    lines = [f"{item.title} [{item.status}]", f"  {item.when}"]
    for entry in item.entries:
        lines.append(f"  {entry.name}{entry.text}")
        if entry.url and entry.shown:
            lines.append(f"  {entry.url}")
    said = (item.text, *item.commands, item.other_text, *item.others)
    lines += [f"  {line}" for line in said if line]
    return "\n".join(lines)


def text(email: Email) -> str:
    """The same as plain text."""
    width = max(len(line.name) for line in email.board)
    board = [f"{MARK[line.state]}  {line.name:<{width}}  {line.text}" for line in email.board]
    head = [email.title, email.covers, *([email.note] if email.note else [])]
    parts = ["\n".join(head), "\n".join(board)]
    for title, items in (("NEEDS YOU", email.needs), (email.others_title.upper(), email.others)):
        if items:
            first = [f"{title}\n{email.where}"] if items is email.needs and email.where else [title]
            parts.append("\n\n".join([*first, *(_text_item(item) for item in items)]))
    parts.append(FOOTER)
    return "\n\n".join(parts) + "\n"
