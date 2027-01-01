"""No disclaimers in what a visitor or customer reads (the owner's rule, 2027-01-01).

Constanto sells reliable access to official documents. The public text says what it
delivers, with no warning that a text can be wrong or late. The rule and its examples are in
`brand/design-system/project/voice.md`, "Limits and disclaimers". The design system's gate
checks its previews for the same words (`brand/design-system/checks.json`).
"""

import json
import re
from pathlib import Path

import pytest

from lawc.api.app import create_app
from lawc.api.landing.copy import COPY
from lawc.collectors.registry import Registry
from lawc.config import Settings

ROOT = Path(__file__).resolve().parents[2]
GUIDES = ROOT / "docs-site" / "docs"
CHECKS = ROOT / "brand" / "design-system" / "checks.json"

DISCLAIMER = re.compile(
    r"(?:never|not) the (?:authentic|official)|not an? (?:official|authentic)|"
    r"is (?:only )?a copy|exclude[sd]? liability|no[- ]warranty|at your own risk|"
    r"before (?:you|anyone) rel(?:y|ies) on|"
    r"(?:nooit|niet) de (?:authentieke|officiële)|geen (?:authentieke|officiële)|"
    r"op eigen risico|can be wrong or late",
    re.IGNORECASE,
)


def _public_texts() -> dict[str, str]:
    texts = {f"landing ({lang})": json.dumps(c, ensure_ascii=False) for lang, c in COPY.items()}
    texts |= {str(p.relative_to(ROOT)): p.read_text("utf-8") for p in GUIDES.rglob("*.md")}
    app = create_app(Settings(_env_file=None))
    texts["the API reference"] = json.dumps(app.openapi(), ensure_ascii=False)
    return {name: " ".join(text.split()) for name, text in texts.items()}


def test_no_public_text_carries_a_disclaimer() -> None:
    texts = _public_texts()
    assert {"landing (nl)", "docs-site/docs/provenance.md"} <= texts.keys()
    found = {name: hits for name, t in texts.items() if (hits := DISCLAIMER.findall(t))}
    assert found == {}, "see voice.md, Limits and disclaimers"


@pytest.mark.parametrize(
    "text",
    [
        "Our copy of a text is never the authentic version.",
        "Onze kopie van een tekst is nooit de authentieke versie.",
        "why Constanto is not an official source",
        "both publishers exclude liability for their accuracy",
        "Before anyone relies on a text for a legal decision",
        "In exceptional cases a text or an update can be wrong or late.",
    ],
)
def test_the_wording_that_was_removed_is_caught(text: str) -> None:
    assert DISCLAIMER.search(text)


def test_a_sources_public_names_carry_no_internal_note() -> None:
    """Every answer and the guides show these. An open question belongs in docs/sources/."""
    shown = {
        f"{source.key} {field}": getattr(holder, field)
        for source in Registry.discover()
        for holder, field in (
            (source.config, "name"),
            (source.config.licence, "name"),
            (source.config.licence, "attribution"),
        )
    }
    assert "eu_cellar name" in shown
    note = re.compile(r"\b[FWD]\d+\b|[Uu]nconfirmed|[Tt]o be confirmed|TODO|TBD")
    assert {name: text for name, text in shown.items() if note.search(text)} == {}


def test_the_design_systems_gate_refuses_disclaimers_too() -> None:
    words = json.loads(CHECKS.read_text("utf-8"))["forbidden_words"]
    assert {"never the authentic", "nooit de authentieke"} <= set(words)
