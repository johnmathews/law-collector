"""The pipeline (W6): stage a run, judge it, publish it, and record what changed.

- `normalize`: the normalised form of provision text and the hash that decides change;
- `align`: which provisions were added, removed, modified or renumbered;
- `staging`: `StagingSink`, the `DocumentSink` that keeps a run's finds in `staged_item`;
- `verdicts`: the `VerdictProvider` seam and the pipeline's own rules (completion, first batch,
  hold);
- `batch`: the limit of a new source until its first batch is released;
- `publish`: applying a run against the published state, change events, tombstones,
  `release_run` for held runs and `takedown`;
- `service`: `run_pipeline`, what scheduled jobs and the CLI call.

docs/pipeline.md describes the whole.
"""

from lawc.pipeline.align import (
    MAX_FUZZY_PAIRS,
    MAX_FUZZY_STEPS,
    SIMILARITY_THRESHOLD,
    AlignedProvision,
    ChangeOp,
    ProvisionItem,
    align,
    provision_items,
)
from lawc.pipeline.errors import (
    PipelineError,
    PublishFailedError,
    ReleaseRefusedError,
    RunAlreadyJudgedError,
    RunNotFinishedError,
    UnknownRunError,
)
from lawc.pipeline.normalize import content_hash, normalize_optional, normalize_text, provision_hash
from lawc.pipeline.publish import (
    PUBLISH_LOCK_CLASS,
    PublishOutcome,
    publish_run,
    release_run,
    takedown,
)
from lawc.pipeline.service import PipelineOutcome, published_since, run_pipeline
from lawc.pipeline.staging import (
    StagedDocument,
    StagedItemError,
    StagedWithdrawal,
    StagingSink,
    load_staged,
)
from lawc.pipeline.verdicts import (
    ChangeSummary,
    DefaultVerdictProvider,
    RulesVerdictProvider,
    RunFacts,
    RunReview,
    RunScreening,
    ScreeningProvider,
    Verdict,
    VerdictProvider,
    VerdictRule,
    completion_rule,
    default_verdict_provider,
    first_verdict,
    hold_rule,
)

__all__ = [
    "MAX_FUZZY_PAIRS",
    "MAX_FUZZY_STEPS",
    "PUBLISH_LOCK_CLASS",
    "SIMILARITY_THRESHOLD",
    "AlignedProvision",
    "ChangeOp",
    "ChangeSummary",
    "DefaultVerdictProvider",
    "PipelineError",
    "PipelineOutcome",
    "ProvisionItem",
    "PublishFailedError",
    "PublishOutcome",
    "ReleaseRefusedError",
    "RulesVerdictProvider",
    "RunAlreadyJudgedError",
    "RunFacts",
    "RunNotFinishedError",
    "RunReview",
    "RunScreening",
    "ScreeningProvider",
    "StagedDocument",
    "StagedItemError",
    "StagedWithdrawal",
    "StagingSink",
    "UnknownRunError",
    "Verdict",
    "VerdictProvider",
    "VerdictRule",
    "align",
    "completion_rule",
    "content_hash",
    "default_verdict_provider",
    "first_verdict",
    "hold_rule",
    "load_staged",
    "normalize_optional",
    "normalize_text",
    "provision_hash",
    "provision_items",
    "publish_run",
    "published_since",
    "release_run",
    "run_pipeline",
    "takedown",
]
