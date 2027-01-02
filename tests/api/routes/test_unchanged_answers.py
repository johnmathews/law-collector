"""What a client reads today stays as it is when fields are added.

`recorded_answers.json` holds answers of the release before `class`, `kind`, `extent` and
`state`. Each of their fields must still be there, with the same value. New fields beside them
are no change. Never record them again to make this test pass.
"""

import json
from pathlib import Path
from typing import TYPE_CHECKING, Any

from fastapi.testclient import TestClient

if TYPE_CHECKING:
    from tests.api.routes.conftest import Seeder

RECORDED = Path(__file__).with_name("recorded_answers.json")
TWO = (("1", "Vorm", "De huurovereenkomst is schriftelijk."), ("2", None, "De boete is € 100."))
AFTER = (("1", "Vorm", "De huurovereenkomst is mondeling."), ("3", None, "De boete is € 100."))
PATHS = (
    "/v1/sources",
    "/v1/resolve?id=A",
    "/v1/works",
    "/v1/works?in_force_on=2026-03-01&lang=nl&q=wet",
    "/v1/works/{A}",
    "/v1/works/{A}/versions",
    "/v1/works/{A}/provisions/art1",
    "/v1/works/{A}/diff?from=2026-03-01&to=2026-08-01",
    "/v1/changes",
    "/v1/publications?date=2026-12-11",
    "/v1/search?q=huurovereenkomst",
)


async def _answers(
    client: TestClient, headers: dict[str, str], seed: "Seeder"
) -> dict[str, dict[str, Any]]:
    await seed.toy({"native_id": "A", "articles": TWO}, {"native_id": "GONE"})
    await seed.toy(
        {"native_id": "A", "version": "A@2", "valid_from": "2026-07-01", "articles": AFTER},
        seed.withdrawal("GONE"),
    )
    await seed.golden("nl_op", "kst_motion")
    work = await seed.work_id("A")
    answers = {}
    for path in PATHS:
        response = client.get(path.replace("{A}", str(work)), headers=headers)
        assert response.status_code == 200, (path, response.text)
        body = response.json()
        for event in body["data"] if path == "/v1/changes" else ():
            del event["recorded_at"]  # the moment of the test
        answers[path] = body
    return answers


def _as_before(new: Any, old: Any) -> Any:
    """`new` with only the fields that `old` has."""
    if isinstance(old, dict) and isinstance(new, dict):
        return {key: _as_before(new[key], value) for key, value in old.items() if key in new}
    if isinstance(old, list) and isinstance(new, list) and len(old) == len(new):
        return [_as_before(*pair) for pair in zip(new, old, strict=True)]
    return new


async def test_every_field_of_before_is_unchanged(
    client: TestClient, headers: dict[str, str], seed: "Seeder"
) -> None:
    answers = await _answers(client, headers, seed)
    recorded = json.loads(RECORDED.read_text("utf-8"))
    assert recorded.keys() == answers.keys()
    for path, old in recorded.items():
        assert _as_before(answers[path], old) == old, path
