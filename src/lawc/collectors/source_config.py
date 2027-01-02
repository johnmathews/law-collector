"""`source.toml`: one source's settings, validated with pydantic. Unknown keys are errors.

Each collector package holds a `source.toml` next to its code. It says where the source
is (`endpoints`), how politely to talk to each host (`hosts`, mapped one to one onto the
fetch layer's `HostPolicy`), what it holds, in plain words (`about`), when to run
(`schedule`), what a normal run looks like (`health`), the licence and takedown duties
(`licence`), and the file-format versions
the collector understands (`schema_versions`, F15) and those it names but deliberately
refuses (`refused_schema_versions`). docs/collectors.md has an annotated example.
"""

import tomllib
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Annotated, Self
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    field_validator,
    model_validator,
)

from lawc.collectors.base import REQUIRED_FIELD_PATHS, NormalizedDocument, ParseError
from lawc.fetch import HostPolicy
from lawc.vocabulary import DocumentClass, ProvisionKind

# The outermost model decides whether an error repeats what the file says: it does not
# (`lawc.fetch.policy`).
_STRICT = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)
SOURCE_KEY_PATTERN = r"^[a-z][a-z0-9_]*$"
OTHER_TYPE = "other"
"""What the dashboards call every work type that `about.types` does not name."""
MAX_FIRST_BATCH = 200
"""The most documents that a new source may publish before the owner has released its first batch
(`lawc.pipeline.batch`). No `source.toml` can ask for more."""
WITHOUT_FIRST_BATCH = frozenset({"nl_bwb", "nl_op", "eu_cellar"})
"""The sources of milestone 1, which were published before there was a first batch. A test pins the
three: a new source never comes on this list."""
_Text = Annotated[str, StringConstraints(min_length=1, strip_whitespace=True)]


class SourceConfigError(ValueError):
    """A `source.toml` that cannot be read or does not validate. The message names the file."""


class Schedule(BaseModel):
    """When the source's periodic run starts, and how far back discovery looks.

    - `cron`: a five-field cron expression, read in `timezone` (default UTC).
    - `overlap_hours`: a scheduled run discovers from the start of the last published run
      on the primary route minus this overlap, so a late-published change is not missed
      (the NL event files are read for D-1 and D-2).
    - `initial_lookback_days`: how far back the very first run looks.
    - `look_back_days`: after its normal documents, a run also reads the works changed in
      these last days, and collects each document that is not stored yet
      (`lawc.runs.look_back`). 0, the default: it does not.
    """

    model_config = _STRICT

    cron: str
    timezone: str = "UTC"
    overlap_hours: float = Field(default=48.0, ge=0)
    initial_lookback_days: int = Field(default=2, ge=1)
    look_back_days: int = Field(default=0, ge=0, le=60)

    @field_validator("cron")
    @classmethod
    def _valid_cron(cls, value: str) -> str:
        if len(value.split()) != 5 or not croniter.is_valid(value):
            msg = f"cron must be a five-field cron expression, got {value!r}"
            raise ValueError(msg)
        return value

    @field_validator("timezone")
    @classmethod
    def _valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as error:
            msg = f"unknown timezone {value!r}"
            raise ValueError(msg) from error
        return value


class Health(BaseModel):
    """What a normal run looks like, before the 28-day baseline exists (W10).

    - `volume_min`/`volume_max`: the expected band of documents per daily run.
    - `required_fields`: document fields that must not go blank, as paths such as
      `expression.title` or `provisions.text` (`lawc.collectors.base.REQUIRED_FIELD_PATHS`).
    - `change_threshold`: the share of the source's published works that one run may
      change or withdraw before W6 holds the run for review.
    """

    model_config = _STRICT

    volume_min: int = Field(ge=0)
    volume_max: int = Field(ge=1)
    required_fields: tuple[str, ...]
    change_threshold: float = Field(default=0.2, gt=0, le=1)

    @field_validator("required_fields")
    @classmethod
    def _known_paths(cls, fields: tuple[str, ...]) -> tuple[str, ...]:
        unknown = [name for name in fields if name not in REQUIRED_FIELD_PATHS]
        if unknown:
            msg = f"unknown document fields in required_fields: {', '.join(unknown)}"
            raise ValueError(msg)
        return fields

    @model_validator(mode="after")
    def _band(self) -> Self:
        if self.volume_min > self.volume_max:
            msg = f"volume_min ({self.volume_min}) is above volume_max ({self.volume_max})"
            raise ValueError(msg)
        return self


class About(BaseModel):
    """What the source is, in plain English, for the owner's dashboards (docs/health.md §7.2).

    `name` and `holds` are short because each has one line in a table with every source.
    `types` gives each work type an English name; the dashboards count any other type under
    `OTHER_TYPE`. The API does not return any of this.
    """

    model_config = _STRICT

    name: _Text = Field(max_length=45)
    country: _Text
    holds: _Text = Field(max_length=60)
    description: _Text
    publisher: _Text
    languages: tuple[_Text, ...] = Field(min_length=1)
    website: str
    types: dict[_Text, _Text] = Field(min_length=1)

    @field_validator("website")
    @classmethod
    def _website_is_a_url(cls, value: str) -> str:
        return _http_url(value)

    @field_validator("types")
    @classmethod
    def _other_is_not_a_type(cls, types: dict[str, str]) -> dict[str, str]:
        if OTHER_TYPE in types:
            msg = f"{OTHER_TYPE!r} stands for every type without a name"
            raise ValueError(msg)
        return types

    @property
    def site(self) -> str:
        """The website's host, as people write it."""
        return str(urlsplit(self.website).hostname).removeprefix("www.")


class Licence(BaseModel):
    """The reuse licence, the attribution text clients must show, and the takedown policy."""

    model_config = _STRICT

    name: str = Field(min_length=1)
    url: str = Field(min_length=1)
    attribution: str = Field(min_length=1)
    takedown: str = Field(min_length=1)


class ClassByLabel(BaseModel):
    """The class of a type that mixes two: the source's own label on each document decides.

    `label` is the label's place in the work's metadata. A document whose label begins with
    `starts_with` is of class `then`; every other one, also without the label, is `otherwise`."""

    model_config = _STRICT

    label: tuple[_Text, ...] = Field(min_length=1)
    starts_with: _Text
    then: DocumentClass
    otherwise: DocumentClass


class LeftOut(BaseModel):
    """A document that a collector does not ask for, as it fails every day and would keep each
    daily copy incomplete. A person adds it, and takes it away when the portal is mended.

    `address` is the one that is asked, as the run's `failed_documents` names it (`url`)."""

    model_config = _STRICT

    address: str
    reason: _Text
    since: date

    @field_validator("address")
    @classmethod
    def _is_a_url(cls, value: str) -> str:
        return _http_url(value)


def _http_url(value: str) -> str:
    parts = urlsplit(value)
    if parts.scheme not in {"http", "https"} or not parts.hostname:
        msg = f"must be an http(s) URL, got {value!r}"
        raise ValueError(msg)
    return value


class SourceConfig(BaseModel):
    """One source's `source.toml`. `key` matches the package name (`nl_bwb`)."""

    model_config = _STRICT

    key: str = Field(pattern=SOURCE_KEY_PATTERN)
    name: str = Field(min_length=1)
    jurisdiction: str = Field(min_length=1)
    enabled: bool = True
    collect_only: bool = False
    """The source's runs keep each day's answers and publish nothing (`lawc.runs.collect_only`),
    so it may come without a reader. Clients do not see it (`is_public`)."""
    read_copies: bool = False
    """Only beside `collect_only`: its copies are being read and published (`lawc read-copies`), so
    clients see it. Its daily runs still only keep copies."""
    first_batch: int | None = Field(default=None, strict=True, ge=1, le=MAX_FIRST_BATCH)
    """How many documents clients can see of it until the owner has released its first batch
    (`lawc batch release`). Every source that publishes has it, except `WITHOUT_FIRST_BATCH`."""
    description: str | None = None
    schema_versions: tuple[str, ...]
    """What `parse` understands. Empty only for a source that is not read yet."""
    refused_schema_versions: tuple[str, ...] = ()
    """Versions the collector names but refuses on purpose: `parse` raises for them, so a
    file counts as a parse failure, not as drift. Each needs a `parse_error` fixture
    (`contract.check_fixtures`), and no name may be in both lists."""
    document_types: dict[_Text, Annotated[int, Field(ge=0)]] = Field(default_factory=dict)
    """The portal's own types to ask for, for a collector that chooses by type, each with the
    fewest documents that a whole list names."""
    files_of: tuple[_Text, ...] = ()
    """Those of `document_types` whose files (PDF, Word) are copied too. Only for a collector that
    reads it."""
    leave_out: tuple[LeftOut, ...] = ()
    """Only for a collector that reads it."""
    classes: dict[_Text, DocumentClass | ClassByLabel] = Field(default_factory=dict)
    """The class of each type in `about.types` (`lawc.collectors.classes`). Every source that
    publishes has it."""
    extents: dict[_Text, _Text] = Field(default_factory=dict)
    """The parts of the country that the source's texts can apply to: its codes, and their names.
    ISO 3166-2 codes where they exist. Empty: the source does not say where a text applies."""
    provision_kinds: tuple[ProvisionKind, ...] = ()
    """The kinds that its reader gives to provisions. Empty: the class of the document says it."""
    about: About
    endpoints: dict[str, str] = Field(default_factory=dict)
    hosts: dict[str, HostPolicy] = Field(min_length=1)
    schedule: Schedule
    health: Health
    licence: Licence

    @field_validator("endpoints")
    @classmethod
    def _endpoints_are_urls(cls, endpoints: dict[str, str]) -> dict[str, str]:
        for url in endpoints.values():
            _http_url(url)
        return endpoints

    @field_validator("hosts")
    @classmethod
    def _hosts_lowercase(cls, hosts: dict[str, HostPolicy]) -> dict[str, HostPolicy]:
        upper = [host for host in hosts if host != host.lower()]
        if upper:
            msg = f"host names must be lowercase: {', '.join(upper)}"
            raise ValueError(msg)
        return hosts

    @property
    def is_public(self) -> bool:
        """Whether documents of it are published, by its daily runs or by reading its copies: it
        has a reader and fixtures, and clients see it. `collect_only` says what a daily run does."""
        return not self.collect_only or self.read_copies

    @model_validator(mode="after")
    def _copies_are_kept_before_they_are_read(self) -> Self:
        if self.read_copies and not self.collect_only:
            msg = (
                "read_copies = true is only for a source with collect_only = true: one that "
                "publishes what it collects keeps no copies. Take both lines away together"
            )
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _a_source_that_publishes_is_read(self) -> Self:
        if not self.schema_versions and self.is_public:
            msg = (
                "schema_versions is empty: name each file format that the reader understands. Only "
                "a source with collect_only = true and without read_copies can come without"
            )
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _each_type_has_a_class(self) -> Self:
        types, classes = self.about.types.keys(), self.classes.keys()
        if unknown := sorted(classes - types):
            msg = f"[classes] names types that [about.types] does not: {', '.join(unknown)}"
            raise ValueError(msg)
        if self.is_public and (without := sorted(types - classes)):
            msg = f"[classes] has no class for {', '.join(without)}"
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _a_source_that_publishes_has_a_first_batch(self) -> Self:
        if self.is_public and self.first_batch is None and self.key not in WITHOUT_FIRST_BATCH:
            msg = (
                f"first_batch is missing: say how many documents (at most {MAX_FIRST_BATCH}) the "
                "source publishes before the owner has released its first batch "
                "(docs/operations.md section 2.5)"
            )
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _refused_versions_are_not_declared(self) -> Self:
        both = sorted(set(self.schema_versions) & set(self.refused_schema_versions))
        if both:
            msg = (
                "schema versions both declared and refused (schema_versions and "
                f"refused_schema_versions): {', '.join(both)}"
            )
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _files_are_of_types_that_are_asked_for(self) -> Self:
        twice = sorted(name for name, n in Counter(self.files_of).items() if n > 1)
        if twice:
            msg = f"files_of names a type twice: {', '.join(twice)}"
            raise ValueError(msg)
        if unknown := sorted(set(self.files_of) - self.document_types.keys()):
            msg = f"files_of names types that [document_types] does not: {', '.join(unknown)}"
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _endpoints_have_policies(self) -> Self:
        left_out = [one.address for one in self.leave_out]
        for name, urls in (("endpoints", self.endpoints.values()), ("leave_out", left_out)):
            hosts = {str(urlsplit(url).hostname) for url in urls}
            if missing := sorted(hosts - self.hosts.keys()):
                msg = f"{name} use hosts without a [hosts] policy: {', '.join(missing)}"
                raise ValueError(msg)
        return self

    def host_policies(self) -> dict[str, HostPolicy]:
        """The fetch layer's policies, one per host: pass them to `Fetcher`."""
        return dict(self.hosts)

    def endpoint(self, name: str) -> str:
        """The endpoint URL with this name."""
        try:
            return self.endpoints[name]
        except KeyError:
            known = ", ".join(sorted(self.endpoints)) or "none"
            msg = f"{self.key} has no endpoint {name!r} (endpoints: {known})"
            raise KeyError(msg) from None


def check_declared(config: SourceConfig, document: NormalizedDocument) -> None:
    """ParseError for a document that uses a code of `[extents]` or a kind of `provision_kinds`
    that `source.toml` does not declare: nobody could say what it means, or filter on it."""
    used = [document.expression.extent, *(item.extent for item in document.provisions)]
    codes = sorted({code for extent in used for code in extent or ()} - config.extents.keys())
    kinds = {item.kind for item in document.provisions if item.kind is not None}
    unknown = [f"extent {code}" for code in codes]
    unknown += [f"kind of provision {kind}" for kind in sorted(kinds - {*config.provision_kinds})]
    if unknown:
        msg = f"source.toml does not declare what the document has: {', '.join(unknown)}"
        raise ParseError(msg)


def load_source_config(path: Path) -> SourceConfig:
    """Read and validate a `source.toml`. Every failure is a SourceConfigError naming `path`."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        msg = f"{path}: source.toml not found"
        raise SourceConfigError(msg) from None
    except tomllib.TOMLDecodeError as error:
        msg = f"{path}: not valid TOML: {error}"
        raise SourceConfigError(msg) from error
    try:
        return SourceConfig.model_validate(data)
    except ValidationError as error:
        msg = f"{path}: invalid source.toml:\n{error}"
        raise SourceConfigError(msg) from error
