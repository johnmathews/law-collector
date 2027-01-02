"""The words for what a document is and for the state it is in, shared by the collectors, the
database and the API (docs/specs/270101-law-rules-and-guidance.md). It imports nothing of ours."""

from enum import StrEnum


class DocumentClass(StrEnum):
    """What a document is, whatever its source calls its type."""

    LEGISLATION = "legislation"  # acts, decrees, ministerial regulations, treaties
    REGULATOR_RULES = "regulator_rules"  # binding rules that a regulator or public body makes
    GUIDANCE = "guidance"  # how an authority reads or applies the law
    PUBLICATION = "publication"  # other official documents


class ProvisionKind(StrEnum):
    """What one provision is, where one document mixes them."""

    RULE = "rule"
    GUIDANCE = "guidance"
    EVIDENTIAL_PROVISION = "evidential_provision"
    OTHER = "other"


class VersionState(StrEnum):
    """A mark that the source puts on a version. Without one the version has no state."""

    NO_LONGER_CURRENT = "no_longer_current"


class ProvisionState(StrEnum):
    """A mark that the source puts on a provision."""

    NOT_IN_FORCE = "not_in_force"  # in the file, and not in force on that day
