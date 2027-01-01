"""Which text of a document stands for it, and what of it is sent.

The same choice as in the test (docs/research/law-topics.md): the newest version that has
started, else the first to come; in English where there is one, then Dutch, German, any other.
"""

import hashlib
from dataclasses import dataclass
from datetime import date

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from lawc.topics.jev import TEXT_CHARACTERS

_OPENING = text("""
    SELECT version.language, version.title, (
        SELECT string_agg(part.text, E'\\n' ORDER BY part.ordinal)
        FROM (
            SELECT left(piece.text, :characters) AS text, piece.ordinal,
                   coalesce(sum(length(piece.text) + 1) OVER (
                       ORDER BY piece.ordinal ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
                   ), 0) AS before
            FROM (
                SELECT pv.text, ep.ordinal
                FROM expression_provision AS ep
                JOIN provision_version AS pv ON pv.id = ep.provision_version_id
                WHERE ep.expression_id = version.id AND btrim(pv.text) <> ''
                ORDER BY ep.ordinal LIMIT :characters
            ) AS piece
        ) AS part
        WHERE part.before < :characters
    ) AS opening
    FROM expression AS version
    WHERE version.work_id = :work
      AND NOT EXISTS (
          SELECT 1 FROM tombstone AS gone
          WHERE gone.expression_id = version.id OR gone.work_id = version.work_id
      )
      AND EXISTS (SELECT 1 FROM expression_provision AS ep WHERE ep.expression_id = version.id)
    ORDER BY version.valid_from <= :today DESC,
             array_position(ARRAY['en', 'nl', 'de'], version.language) NULLS LAST,
             abs(version.valid_from - :today), version.id DESC
    LIMIT 1
""")


@dataclass(frozen=True, slots=True)
class Opening:
    """The title and the start of the text of one work."""

    language: str
    title: str
    text: str

    @property
    def sha256(self) -> str:
        """Names exactly what is sent, so that the same text is never paid for twice."""
        return hashlib.sha256(f"{self.title}\0{self.text}".encode()).hexdigest()


async def opening_of(session: AsyncSession, work_id: int, today: date) -> Opening | None:
    """What stands for the work, or None when it is withdrawn or has no text."""
    found = await session.execute(
        _OPENING, {"work": work_id, "today": today, "characters": TEXT_CHARACTERS}
    )
    row = found.one_or_none()
    if row is None or not row.opening:
        return None
    return Opening(row.language, row.title or "", row.opening[:TEXT_CHARACTERS])
