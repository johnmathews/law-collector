"""Every lawc table, on one `Base.metadata` that Alembic compares against.

Later units add a module here (`api.py`, `webhooks.py`) with their own models. Importing
this package imports every module in it, so a new model joins `Base.metadata`, and with
it Alembic autogenerate, without an edit to this file.
"""

import importlib
import pkgutil

from lawc.db.models.base import NAMING_CONVENTION, Base, text_enum
from lawc.db.models.core import (
    ChangeEvent,
    ChangeKind,
    EffectList,
    Expression,
    ExpressionProvision,
    FetchOutcome,
    FetchState,
    IdentifierAlias,
    Provision,
    ProvisionVersion,
    RawSnapshot,
    Run,
    RunKind,
    RunStatus,
    RunVerdict,
    Source,
    Tombstone,
    TombstoneReason,
    UnappliedEffect,
    Work,
)


def _import_model_modules() -> None:
    for module in pkgutil.iter_modules(__path__):
        importlib.import_module(f"{__name__}.{module.name}")


_import_model_modules()

__all__ = [
    "NAMING_CONVENTION",
    "Base",
    "ChangeEvent",
    "ChangeKind",
    "EffectList",
    "Expression",
    "ExpressionProvision",
    "FetchOutcome",
    "FetchState",
    "IdentifierAlias",
    "Provision",
    "ProvisionVersion",
    "RawSnapshot",
    "Run",
    "RunKind",
    "RunStatus",
    "RunVerdict",
    "Source",
    "Tombstone",
    "TombstoneReason",
    "UnappliedEffect",
    "Work",
    "text_enum",
]
