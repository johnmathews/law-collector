"""Errors the pipeline raises. Each message says what failed, why, and what to do next."""


class PipelineError(Exception):
    """Base class for the pipeline's errors."""


def one_line(text: str) -> str:
    """A source's words, safe to print beside a command to copy: no line break or escape code
    that would let them pose as one."""
    return "".join(char if char.isprintable() else " " for char in text)


class UnknownRunError(PipelineError, LookupError):
    """No `run` row has the id."""

    def __init__(self, run_id: int) -> None:
        self.run_id = run_id
        super().__init__(
            f"there is no run with id {run_id}; check the id (`lawc run` prints it as run_id)"
        )


class RunNotFinishedError(PipelineError):
    """The run is still running, so there is nothing complete to judge yet."""

    def __init__(self, run_id: int) -> None:
        self.run_id = run_id
        super().__init__(f"run {run_id} is still running; it is judged when it finishes")


class RunAlreadyJudgedError(PipelineError):
    """The run has a verdict already: a run is judged once (`lawc release` publishes a
    held one)."""

    def __init__(self, run_id: int, verdict: str) -> None:
        self.run_id = run_id
        self.verdict = verdict
        super().__init__(
            f"run {run_id} already has the verdict {verdict}, and a run is judged only once; "
            f"a held run is published with `lawc release {run_id}`"
        )


class ReleaseRefusedError(PipelineError):
    """`lawc release` cannot release the run: it is not a held run."""

    def __init__(self, run_id: int, why: str) -> None:
        self.run_id = run_id
        self.why = why
        super().__init__(f"can't release run {run_id}: {why}")


class PublishFailedError(PipelineError):
    """A release could not apply the run's staged items; nothing was published."""

    def __init__(self, run_id: int, why: str) -> None:
        self.run_id = run_id
        self.why = why
        super().__init__(
            f"run {run_id} stays held and nothing was published; fix the cause (see the staged "
            f"item named), then run `lawc release {run_id}` again. The cause: {one_line(why)}"
        )
