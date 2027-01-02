"""`source.toml`: pydantic-validated, unknown keys refused, hosts mapped onto HostPolicy."""

import re
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from lawc.collectors.eu_cellar.classify import CLASSES
from lawc.collectors.nl_op.collections import IN_SCOPE
from lawc.collectors.registry import Registry
from lawc.collectors.source_config import (
    MAX_FIRST_BATCH,
    WITHOUT_FIRST_BATCH,
    SourceConfig,
    SourceConfigError,
    load_source_config,
)
from lawc.fetch import HostPolicy

VALID = """
key = "nl_demo"
name = "Demo source"
jurisdiction = "NL"
schema_versions = ["demo-1"]
first_batch = 200

[about]
name = "Demo laws"
country = "Netherlands"
holds = "Demo acts"
description = "Laws for a demo."
publisher = "Demo"
languages = ["Dutch"]
website = "https://www.demo.example.test/laws"

[about.types]
wet = "Act of parliament"

[classes]
wet = "legislation"

[endpoints]
changes = "https://api.example.test/changes"

[hosts."api.example.test"]
accept = "application/xml"
rate_per_second = 2
accept_statuses = [203]

[hosts."api.example.test".retry]
max_attempts = 5

[schedule]
cron = "15 3 * * *"
timezone = "Europe/Amsterdam"

[health]
volume_min = 10
volume_max = 500
required_fields = ["expression.title", "provisions", "provisions.text"]
change_threshold = 0.25

[licence]
name = "CC0 1.0"
url = "https://creativecommons.org/publicdomain/zero/1.0/"
attribution = "Source: Demo"
takedown = "Withdrawn items become tombstones in the next run."
"""


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "source.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_a_valid_file_loads(tmp_path: Path) -> None:
    config = load_source_config(write(tmp_path, VALID))
    assert config.key == "nl_demo"
    assert config.enabled is True
    assert config.schedule.cron == "15 3 * * *"
    assert config.health.change_threshold == 0.25
    assert config.schema_versions == ("demo-1",)
    assert config.endpoint("changes") == "https://api.example.test/changes"


def test_hosts_map_onto_the_fetch_layers_host_policy(tmp_path: Path) -> None:
    config = load_source_config(write(tmp_path, VALID))
    policies = config.host_policies()
    assert set(policies) == {"api.example.test"}
    policy = policies["api.example.test"]
    assert isinstance(policy, HostPolicy)
    assert policy.accept == "application/xml"
    assert policy.rate_per_second == 2
    assert policy.accept_statuses == frozenset({203})
    assert policy.retry.max_attempts == 5


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ('key = "nl_demo"', 'key = "nl_demo"\nsurprise = 1', "surprise"),
        ("rate_per_second = 2", "rate_per_second = 2\nspeed = 3", "speed"),
        ("max_attempts = 5", "max_attempts = 5\nforever = true", "forever"),
        ("change_threshold = 0.25", "change_threshold = 0.25\nextra = 1", "extra"),
        ('takedown = "Withdrawn', 'mystery = 1\ntakedown = "Withdrawn', "mystery"),
    ],
)
def test_unknown_keys_are_an_error_at_every_level(
    tmp_path: Path, old: str, new: str, message: str
) -> None:
    with pytest.raises(SourceConfigError, match=message):
        load_source_config(write(tmp_path, VALID.replace(old, new)))


@pytest.mark.parametrize(
    ("old", "new", "message"),
    [
        ('key = "nl_demo"', 'key = "NL-Demo"', "key"),
        ('cron = "15 3 * * *"', 'cron = "every day"', "cron"),
        ('timezone = "Europe/Amsterdam"', 'timezone = "Mars/Olympus"', "timezone"),
        ("volume_min = 10", "volume_min = 900", "volume_min"),
        ("change_threshold = 0.25", "change_threshold = 0", "change_threshold"),
        ("change_threshold = 0.25", "change_threshold = 1.5", "change_threshold"),
        ('"provisions.text"]', '"provisions.colour"]', "provisions.colour"),
        ('"expression.title",', '"expression.nonsense",', "expression.nonsense"),
        ('schema_versions = ["demo-1"]', "schema_versions = []", "schema_versions"),
        ('accept = "application/xml"', 'accept = ""', "accept"),
        (
            'changes = "https://api.example.test/changes"',
            'changes = "https://elsewhere.example.test/changes"',
            "elsewhere.example.test",
        ),
        ('changes = "https://api.example.test/changes"', 'changes = "ftp://x/y"', "http"),
        ('[hosts."api.example.test"]', '[hosts."API.Example.test"]', "lowercase"),
    ],
)
def test_invalid_values_are_refused_with_the_field_named(
    tmp_path: Path, old: str, new: str, message: str
) -> None:
    text = VALID.replace(old, new)
    if "API.Example" in new:
        text = text.replace('[hosts."api.example.test".retry]', '[hosts."API.Example.test".retry]')
    with pytest.raises(SourceConfigError, match=message):
        load_source_config(write(tmp_path, text))


def test_the_file_path_is_in_the_error(tmp_path: Path) -> None:
    path = write(tmp_path, VALID.replace("volume_min = 10", "volume_min = -1"))
    with pytest.raises(SourceConfigError, match=str(path)):
        load_source_config(path)


def test_broken_toml_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(SourceConfigError, match="TOML"):
        load_source_config(write(tmp_path, "key = [unclosed"))


def test_a_missing_file_is_a_config_error(tmp_path: Path) -> None:
    with pytest.raises(SourceConfigError, match="not found"):
        load_source_config(tmp_path / "nope.toml")


def test_unknown_endpoint_names_are_refused(tmp_path: Path) -> None:
    config = load_source_config(write(tmp_path, VALID))
    with pytest.raises(KeyError, match="no endpoint 'feed'"):
        config.endpoint("feed")


def test_defaults(tmp_path: Path) -> None:
    text = VALID.replace('timezone = "Europe/Amsterdam"\n', "")
    config = load_source_config(write(tmp_path, text))
    assert config.schedule.timezone == "UTC"
    assert config.schedule.overlap_hours == 48
    assert config.schedule.initial_lookback_days == 2


def test_the_model_validates_dicts_too() -> None:
    data: dict[str, Any] = {
        "key": "eu_demo",
        "name": "EU demo",
        "jurisdiction": "EU",
        "enabled": False,
        "first_batch": 200,
        "schema_versions": ["x"],
        "about": {
            "name": "EU demo laws",
            "country": "European Union",
            "holds": "Demo acts",
            "description": "Laws for a demo.",
            "publisher": "Demo",
            "languages": ["Dutch"],
            "website": "https://example.test",
            "types": {"act": "Act"},
        },
        "classes": {"act": "legislation"},
        "endpoints": {},
        "hosts": {"a.example.test": {"accept": "*/*"}},
        "schedule": {"cron": "0 4 * * *"},
        "health": {"volume_min": 0, "volume_max": 1, "required_fields": []},
        "licence": {
            "name": "n",
            "url": "https://example.test/licence",
            "attribution": "a",
            "takedown": "t",
        },
    }
    config = SourceConfig.model_validate(data)
    assert config.enabled is False
    assert config.health.change_threshold == 0.2


# --- refused schema versions (W43) ------------------------------------------------------ #


def test_a_source_publishes_unless_it_says_that_it_only_keeps_copies(tmp_path: Path) -> None:
    assert load_source_config(write(tmp_path, VALID)).collect_only is False
    only = VALID.replace('name = "Demo source"', 'name = "Demo source"\ncollect_only = true')
    assert load_source_config(write(tmp_path, only)).collect_only is True


def test_only_a_source_without_a_reader_may_name_no_schema_version(tmp_path: Path) -> None:
    empty = VALID.replace('schema_versions = ["demo-1"]', "schema_versions = []")
    with pytest.raises(SourceConfigError, match=r"schema_versions is empty.*collect_only = true"):
        load_source_config(write(tmp_path, empty))
    config = load_source_config(write(tmp_path, "collect_only = true\n" + empty))
    assert config.schema_versions == ()


def test_copies_are_read_only_of_a_source_that_keeps_them_and_has_a_reader(tmp_path: Path) -> None:
    with pytest.raises(SourceConfigError, match=r"read_copies = true.*collect_only = true"):
        load_source_config(write(tmp_path, "read_copies = true\n" + VALID))
    both = "collect_only = true\nread_copies = true\n"
    assert load_source_config(write(tmp_path, both + VALID)).read_copies is True
    empty = VALID.replace('schema_versions = ["demo-1"]', "schema_versions = []")
    with pytest.raises(SourceConfigError, match="schema_versions is empty"):
        load_source_config(write(tmp_path, both + empty))


@pytest.mark.parametrize(
    ("collect_only", "read_copies", "public"),
    [(False, False, True), (True, False, False), (True, True, True)],
)
def test_clients_see_a_source_that_publishes_in_any_way(
    tmp_path: Path, collect_only: bool, read_copies: bool, public: bool
) -> None:
    config = load_source_config(write(tmp_path, VALID))
    changes = {"collect_only": collect_only, "read_copies": read_copies}
    assert config.model_copy(update=changes).is_public is public


MILESTONE_1 = {"nl_bwb", "nl_op", "eu_cellar"}
NO_BATCH = VALID.replace("first_batch = 200\n", "")


def test_a_source_that_publishes_says_how_large_its_first_batch_is(tmp_path: Path) -> None:
    assert load_source_config(write(tmp_path, VALID)).first_batch == 200
    smaller = VALID.replace("first_batch = 200", "first_batch = 1")
    assert load_source_config(write(tmp_path, smaller)).first_batch == 1
    with pytest.raises(SourceConfigError, match="first_batch is missing") as refused:
        load_source_config(write(tmp_path, NO_BATCH))
    assert "at most 200" in str(refused.value)


def test_no_source_can_ask_for_more_than_200(tmp_path: Path) -> None:
    """A higher number is a change of the code, which somebody reviews."""
    assert MAX_FIRST_BATCH == 200
    for wrong in ("201", "0", "-1", "200.0", "true", '"200"'):
        text = VALID.replace("first_batch = 200", f"first_batch = {wrong}")
        with pytest.raises(SourceConfigError, match="first_batch"):
            load_source_config(write(tmp_path, text))


def test_only_the_three_sources_of_milestone_1_may_leave_the_first_batch_out(
    tmp_path: Path,
) -> None:
    """They published before there was a first batch. No fourth source comes on this list."""
    assert set(WITHOUT_FIRST_BATCH) == MILESTONE_1
    for key in sorted(WITHOUT_FIRST_BATCH):
        config = load_source_config(write(tmp_path, NO_BATCH.replace('"nl_demo"', f'"{key}"')))
        assert config.first_batch is None
    for near in ("nl_bwb2", "nl", "eu_cellar_2"):
        with pytest.raises(SourceConfigError, match="first_batch is missing"):
            load_source_config(write(tmp_path, NO_BATCH.replace('"nl_demo"', f'"{near}"')))


def test_the_sources_that_are_live_have_no_first_batch() -> None:
    """With a number in its file, one of the three would hold every run from then on."""
    given = {source.key: source.config.first_batch for source in Registry.discover()}
    assert {key: given[key] for key in MILESTONE_1} == dict.fromkeys(MILESTONE_1)


def test_a_source_that_only_keeps_copies_needs_one_when_they_are_read(tmp_path: Path) -> None:
    copies = NO_BATCH.replace("[about]", "collect_only = true\n\n[about]", 1)
    assert load_source_config(write(tmp_path, copies)).first_batch is None
    read = copies.replace("collect_only = true", "collect_only = true\nread_copies = true")
    with pytest.raises(SourceConfigError, match="first_batch is missing"):
        load_source_config(write(tmp_path, read))
    with_batch = read.replace("read_copies = true", "read_copies = true\nfirst_batch = 200")
    assert load_source_config(write(tmp_path, with_batch)).first_batch == 200


def test_refused_schema_versions_default_to_none_and_load(tmp_path: Path) -> None:
    assert load_source_config(write(tmp_path, VALID)).refused_schema_versions == ()
    text = VALID.replace(
        'schema_versions = ["demo-1"]',
        'schema_versions = ["demo-1"]\nrefused_schema_versions = ["demo-export"]',
    )
    config = load_source_config(write(tmp_path, text))
    assert config.schema_versions == ("demo-1",)
    assert config.refused_schema_versions == ("demo-export",)


def test_a_version_both_declared_and_refused_is_refused_at_load(tmp_path: Path) -> None:
    """A name is either read or refused: in both lists it would need a fixture that parses
    and one that does not, and the drift check could not say which it is."""
    text = VALID.replace(
        'schema_versions = ["demo-1"]',
        'schema_versions = ["demo-1", "demo-2"]\nrefused_schema_versions = ["demo-2", "demo-x"]',
    )
    with pytest.raises(SourceConfigError, match="both declared and refused") as error:
        load_source_config(write(tmp_path, text))
    assert "demo-2" in str(error.value)
    assert "demo-x" not in str(error.value)


# --- W67: what the dashboards say about a source --------------------------------------- #


def test_the_about_table_loads_and_gives_the_websites_host(tmp_path: Path) -> None:
    about = load_source_config(write(tmp_path, VALID)).about
    assert about.name == "Demo laws"
    assert about.languages == ("Dutch",)
    assert about.site == "demo.example.test"
    assert about.types == {"wet": "Act of parliament"}


@pytest.mark.parametrize(
    ("line", "instead", "named"),
    [
        ('country = "Netherlands"\n', "", "about.country"),
        ('name = "Demo laws"', 'name = ""', "about.name"),
        ('name = "Demo laws"', f'name = "{"x" * 46}"', "about.name"),
        ('holds = "Demo acts"', f'holds = "{"x" * 61}"', "about.holds"),
        ('languages = ["Dutch"]', "languages = []", "about.languages"),
        ('website = "https://www.', 'website = "www.', "about.website"),
        ('wet = "Act of parliament"', 'wet = ""', "about.types"),
        ('wet = "Act of parliament"', "", "about.types"),
        ('wet = "Act of parliament"', 'other = "Anything"', "about.types"),
        ('publisher = "Demo"', 'publisher = "Demo"\npublished = "x"', "about.published"),
    ],
)
def test_a_wrong_about_table_is_refused_with_the_field_named(
    line: str, instead: str, named: str, tmp_path: Path
) -> None:
    assert VALID.count(line) == 1
    with pytest.raises(SourceConfigError, match=re.escape(named)):
        load_source_config(write(tmp_path, VALID.replace(line, instead)))


def test_a_source_without_an_about_table_does_not_load(tmp_path: Path) -> None:
    start, end = VALID.index("[about]"), VALID.index("[endpoints]")
    with pytest.raises(SourceConfigError, match="about"):
        load_source_config(write(tmp_path, VALID[:start] + VALID[end:]))


LEFT_OUT = """
[document_types]
act = 120
notice = 0

[[leave_out]]
address = "https://api.example.test/documents/7"
reason = "answers 500 every day"
since = 2027-01-03
"""


def test_the_types_to_ask_for_and_the_documents_to_leave_out(tmp_path: Path) -> None:
    config = load_source_config(write(tmp_path, VALID + LEFT_OUT))
    assert config.document_types == {"act": 120, "notice": 0}
    [one] = config.leave_out
    assert one.address == "https://api.example.test/documents/7"
    assert (one.reason, one.since) == ("answers 500 every day", date(2027, 1, 3))
    plain = load_source_config(write(tmp_path, VALID))
    assert (plain.document_types, plain.leave_out) == ({}, ())


@pytest.mark.parametrize(
    ("line", "instead", "message"),
    [
        ("act = 120", "act = -1", "document_types"),
        ("act = 120", '"" = 1', "document_types"),
        ('reason = "answers 500 every day"', 'reason = " "', "reason"),
        ("since = 2027-01-03", "", "since"),
        ("since = 2027-01-03", "since = 2027-01-03\nby = 1", "by"),
        # A path, or an address of another portal, would never match what is asked.
        ("https://api.example.test/documents/7", "/documents/7", "http"),
        ("https://api.example.test/documents/7", "https://example.test/7", r"hosts.*example\.test"),
    ],
)
def test_a_wrong_type_or_a_wrong_document_to_leave_out_does_not_load(
    tmp_path: Path, line: str, instead: str, message: str
) -> None:
    assert line in LEFT_OUT
    with pytest.raises(SourceConfigError, match=message):
        load_source_config(write(tmp_path, VALID + LEFT_OUT.replace(line, instead)))


FILES_OF = 'files_of = ["act"]\n' + VALID + LEFT_OUT


def test_the_types_whose_files_are_copied_too(tmp_path: Path) -> None:
    assert load_source_config(write(tmp_path, FILES_OF)).files_of == ("act",)
    assert load_source_config(write(tmp_path, VALID)).files_of == ()


@pytest.mark.parametrize(
    ("names", "message"),
    [
        ('["act", "acts"]', r"files_of names types that \[document_types\] does not: acts"),
        ('["act", "act"]', "files_of names a type twice: act"),
        ('[""]', "files_of"),
        ('"act"', "files_of"),
    ],
)
def test_a_wrong_type_in_files_of_does_not_load(tmp_path: Path, names: str, message: str) -> None:
    """A misspelt name would leave the files out without a word."""
    text = FILES_OF.replace('["act"]', names, 1)
    with pytest.raises(SourceConfigError, match=message):
        load_source_config(write(tmp_path, text))


def test_the_sources_have_the_owners_names() -> None:
    assert {source.key: source.config.about.name for source in Registry.discover()} == {
        "eu_cellar": "EU legislation and the Official Journal",
        "nl_bwb": "Dutch laws and regulations",
        "nl_op": "Dutch gazettes and parliamentary papers",
        "uk_fca_handbook": "FCA Handbook and technical standards",
        "uk_govuk": "GOV.UK guidance, manuals and consultations",
    }


def test_each_source_has_its_own_name_and_a_jurisdiction_has_one_country() -> None:
    sources = list(Registry.discover())
    assert len({source.config.about.name for source in sources}) == len(sources)
    pairs = {(source.config.jurisdiction, source.config.about.country) for source in sources}
    assert len(pairs) == len({where for where, _ in pairs}) == len({name for _, name in pairs})


def test_every_type_that_nl_op_and_eu_cellar_can_give_has_a_name() -> None:
    registry = Registry.discover()
    given = {
        "nl_op": {collection.work_type for collection in IN_SCOPE.values()},
        "eu_cellar": set(CLASSES),
    }
    for key, types in given.items():
        assert set(registry.get(key).config.about.types) == types, key


def test_a_host_names_the_setting_of_its_key_and_never_the_key(tmp_path: Path) -> None:
    keyed = VALID.replace(
        "accept_statuses = [203]",
        'accept_statuses = [203]\nbearer_setting = "uk_fca_handbook_api_key"',
    )
    policy = load_source_config(write(tmp_path, keyed)).host_policies()["api.example.test"]
    assert policy.bearer_setting == "uk_fca_handbook_api_key"
    for wrong in ("MADE-UP-KEY-0123456789", "s3_secret_access_key"):
        text = keyed.replace("uk_fca_handbook_api_key", wrong)
        with pytest.raises(SourceConfigError, match="bearer_setting") as caught:
            load_source_config(write(tmp_path, text))
        assert wrong not in str(caught.value)
