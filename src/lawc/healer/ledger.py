"""The agent gate's own count of the month's money (ADR-0021).

The worker counts in Postgres (`lawc.healer.budget`), and that is the count people see. This one
is the second lock: whoever controls the worker can change that database, but not this file.

Before a session its whole cap is written down as held. Afterwards what the proxy measured
takes its place, or the whole cap when that is not known. A file that cannot be read means
that no session starts.
"""

import json
import os
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any


class LedgerError(RuntimeError):
    """The count cannot be read or written, so no session may start."""


class MonthSpentError(RuntimeError):
    """A session could take the month past its cap."""


@dataclass
class _Count:
    spent: dict[str, Decimal] = field(default_factory=dict)  # a month to its money
    held: dict[str, tuple[str, Decimal]] = field(default_factory=dict)  # a session to its hold


def _utcnow() -> datetime:
    return datetime.now(UTC)


def _amount(value: Any) -> Decimal:
    amount = Decimal(value) if isinstance(value, str) else Decimal("NaN")
    if not amount.is_finite() or amount < 0:
        raise ValueError(value)
    return amount


class Ledger:
    """The count in one file, written whole and in one step each time."""

    def __init__(
        self,
        path: Path,
        *,
        monthly_cap_usd: Decimal,
        session_cap_usd: Decimal,
        clock: Callable[[], datetime] = _utcnow,
    ) -> None:
        self.path = path
        self.monthly_cap_usd = monthly_cap_usd
        self.session_cap_usd = session_cap_usd
        self._clock = clock

    def _month(self) -> str:
        return f"{self._clock().astimezone(UTC):%Y-%m}"

    def _read(self) -> _Count:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return _Count(
                spent={str(month): _amount(usd) for month, usd in data["spent"].items()},
                held={
                    str(key): (str(hold["month"]), _amount(hold["usd"]))
                    for key, hold in data["held"].items()
                },
            )
        except FileNotFoundError:
            return _Count()
        except (OSError, ValueError, InvalidOperation, LookupError, TypeError, AttributeError) as e:
            msg = f"the gate cannot read its count of the money ({self.path.name}): {e!r}"
            raise LedgerError(msg[:300]) from None

    def _write(self, count: _Count) -> None:
        data = {
            "spent": {month: str(usd) for month, usd in sorted(count.spent.items())},
            "held": {
                key: {"month": month, "usd": str(usd)} for key, (month, usd) in count.held.items()
            },
        }
        new = self.path.with_name(f"{self.path.name}.new")
        try:
            with new.open("w", encoding="utf-8") as file:
                json.dump(data, file, indent=2)
                file.flush()
                os.fsync(file.fileno())
            new.replace(self.path)
            folder = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(folder)
            finally:
                os.close(folder)
        except OSError as error:
            msg = f"the gate cannot write its count of the money: {error}"
            raise LedgerError(msg) from None

    def _total(self, count: _Count, month: str) -> Decimal:
        held = (usd for when, usd in count.held.values() if when == month)
        return count.spent.get(month, Decimal(0)) + sum(held, Decimal(0))

    def month_usd(self) -> Decimal:
        """This month's money, with what is held."""
        return self._total(self._read(), self._month())

    def check(self) -> None:
        """MonthSpentError when a session could pass the month's cap."""
        self._room(self._read())

    def _room(self, count: _Count) -> None:
        total = self._total(count, self._month())
        if total + self.session_cap_usd > self.monthly_cap_usd:
            msg = (
                f"the gate's own count says ${total} for this month; another session of up to "
                f"${self.session_cap_usd} could pass the cap of ${self.monthly_cap_usd}"
            )
            raise MonthSpentError(msg)

    def hold(self, key: str) -> None:
        """Set a session's whole cap aside, on the disk, before anything can be spent."""
        count = self._read()
        if key in count.held:
            msg = f"session {key} is counted already"
            raise LedgerError(msg)
        self._room(count)
        count.held[key] = (self._month(), self.session_cap_usd)
        self._write(count)

    def held(self) -> set[str]:
        return set(self._read().held)

    def settle(self, key: str, spent_usd: Decimal | None) -> None:
        """Count what the session cost in place of what it held; None counts the whole hold.
        It counts for the month in which the session began. No hold: nothing to do."""
        count = self._read()
        if key not in count.held:
            return
        month, usd = count.held.pop(key)
        cost = usd if spent_usd is None else spent_usd
        count.spent[month] = count.spent.get(month, Decimal(0)) + cost
        self._write(count)
