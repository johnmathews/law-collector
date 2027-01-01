"""No disclaimers in what a visitor or customer reads (the owner's rule, 2027-01-01).

Constanto sells reliable access to official documents. The public text says what it
delivers, and says once, in the provenance guide, that a text can in exceptional cases be
wrong or late. The rule and its examples are in `brand/design-system/project/voice.md`,
"Limits and disclaimers". The design system's gate checks its previews for the same words
(`brand/design-system/checks.json`).
"""

import json
import re
from pathlib import Path

import pytest

from lawc.api.app import create_app
from lawc.api.landing.copy import COPY
from lawc.config import Settings

ROOT = Path(__file__).resolve().parents[2]
GUIDES = ROOT / "docs-site" / "docs"
CHECKS = ROOT / "brand" / "design-system" / "checks.json"

DISCLAIMER = re.compile(
    r"(?:never|not) the (?:authentic|official)|not an? (?:official|authentic)|"
    r"is (?:only )?a copy|exclude[sd]? liability|no[- ]warranty|at your own risk|"
    r"before (?:you|anyone) rel(?:y|ies) on|"
    r"(?:nooit|niet) de (?:authentieke|officiële)|geen (?:authentieke|officiële)|"
    r"op eigen risico",
    re.IGNORECASE,
)
ERROR_NOTE = "In exceptional cases a text or an update can be wrong or late."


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


def test_only_the_provenance_guide_says_a_text_can_be_wrong_and_once() -> None:
    counts = {name: t.count(ERROR_NOTE) for name, t in _public_texts().items()}
    assert {name: n for name, n in counts.items() if n} == {"docs-site/docs/provenance.md": 1}


@pytest.mark.parametrize(
    "text",
    [
        "Our copy of a text is never the authentic version.",
        "Onze kopie van een tekst is nooit de authentieke versie.",
        "why Constanto is not an official source",
        "both publishers exclude liability for their accuracy",
        "Before anyone relies on a text for a legal decision",
    ],
)
def test_the_wording_that_was_removed_is_caught(text: str) -> None:
    assert DISCLAIMER.search(text)


def test_the_design_systems_gate_refuses_disclaimers_too() -> None:
    words = json.loads(CHECKS.read_text("utf-8"))["forbidden_words"]
    assert {"never the authentic", "nooit de authentieke"} <= set(words)
