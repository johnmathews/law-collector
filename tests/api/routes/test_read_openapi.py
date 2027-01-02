"""The read endpoints in the OpenAPI description: response models and problem responses."""

import json

from lawc.api.app import create_app
from lawc.config import Settings
from lawc.vocabulary import DocumentClass, ProvisionKind, VersionState

WORK_PATHS = {
    "/v1/works/{id}",
    "/v1/works/{id}/versions",
    "/v1/works/{id}/provisions/{path}",
    "/v1/works/{id}/diff",
}
LISTS = {"/v1/works", "/v1/changes", "/v1/publications", "/v1/search"}


def test_every_read_endpoint_has_a_response_model_and_its_problems() -> None:
    spec = create_app(Settings(_env_file=None)).openapi()
    paths = spec["paths"]
    assert set(paths) >= WORK_PATHS | LISTS | {"/v1/resolve"}
    schemas = spec["components"]["schemas"]
    for path in WORK_PATHS | LISTS | {"/v1/resolve"}:
        operation = paths[path]["get"]
        ok = operation["responses"]["200"]["content"]["application/json"]["schema"]
        name = ok["$ref"].rsplit("/", 1)[-1]
        assert name in schemas, path
        assert operation["summary"] and operation["description"], path
        for status in ("401", "422", "429", "503"):
            content = operation["responses"][status]["content"]
            assert list(content) == ["application/problem+json"], (path, status)
        for parameter in operation.get("parameters", []):
            assert parameter.get("description"), (path, parameter["name"])
    for path in WORK_PATHS | {"/v1/resolve"}:
        responses = paths[path]["get"]["responses"]
        for status in ("404", "410"):
            assert "application/problem+json" in responses[status]["content"], (path, status)
            assert responses[status]["description"] != "Not Found", (path, status)


def test_the_shared_schemas_document_every_field() -> None:
    schemas = create_app(Settings(_env_file=None)).openapi()["components"]["schemas"]
    for name in (
        "Work",
        "Version",
        "Provision",
        "UnappliedEffect",
        "MissingVersion",
        "WorkDocument",
        "WorkDiff",
        "DiffChange",
        "ChangeEvent",
        "ChangePage",
        "SearchHit",
    ):
        for field, schema in schemas[name]["properties"].items():
            assert schema.get("description"), f"{name}.{field}"
    event = schemas["ChangeEvent"]["properties"]
    assert set(event) == {
        "id",
        "cursor",
        "kind",
        "scope",
        "recorded_at",
        "work",
        "version",
        "previous_version_id",
        "provision",
        "change_class",
        "correction",
        "state_change",
        "withdrawal",
        "provenance",
    }
    diff = schemas["WorkDiff"]["properties"]
    assert {"from", "to"} <= set(diff)


def test_the_reference_says_class_and_lists_the_values_of_each_filter() -> None:
    """`class` is a reserved word in Python: the reference shows the word that clients send and
    read."""
    spec = create_app(Settings(_env_file=None)).openapi()
    assert "class_" not in json.dumps(spec)
    for name in ("Work", "WorkRef", "Watch", "WatchCreate"):
        assert spec["components"]["schemas"][name]["properties"]["class"]["description"], name
    classes, kinds = [*DocumentClass], [*ProvisionKind]
    for path, filters in (
        ("/v1/works", {"class": classes, "kind": kinds, "state": [*VersionState]}),
        ("/v1/search", {"class": classes, "kind": kinds}),
        ("/v1/changes", {"class": classes}),
        ("/v1/publications", {"class": classes}),
    ):
        parameters = {item["name"]: item for item in spec["paths"][path]["get"]["parameters"]}
        for name, values in filters.items():
            [reference, _null] = parameters[name]["schema"]["anyOf"]
            schema = spec["components"]["schemas"][reference["$ref"].rsplit("/", 1)[-1]]
            # One value is a constant.
            assert schema.get("enum", [schema.get("const")]) == values, (path, name)


def test_the_diff_schema_states_the_limits_the_code_applies() -> None:
    """The reference states the redline limits in words; they must be the code's own."""
    from lawc.api.routes.works import DIFF_MAX_TOKENS, REDLINE_MAX_TOKENS

    schemas = create_app(Settings(_env_file=None)).openapi()["components"]["schemas"]
    change = schemas["DiffChange"]["properties"]["redline"]
    diff = schemas["WorkDiff"]["properties"]["redline"]
    assert change["enum"] == diff["enum"] == ["fine", "coarse"]
    assert f"{REDLINE_MAX_TOKENS:,} tokens" in change["description"]
    assert f"{REDLINE_MAX_TOKENS:,} tokens" in diff["description"]
    assert f"{DIFF_MAX_TOKENS:,} tokens" in diff["description"]
