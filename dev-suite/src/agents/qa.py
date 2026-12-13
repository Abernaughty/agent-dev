"""QA agent - runs tests, audits security, writes failure reports.

Produces structured failure reports for retry context.
Can escalate architectural failures back to Architect via
failure_type classification.

Issue #125: Added fix_complexity and exact_fix_hint fields
to help the Lead Dev make targeted fixes on retry instead
of regenerating code from scratch.
"""

import logging
from enum import Enum

from pydantic import BaseModel, field_validator, model_validator

from ..tools.paths import validate_agent_path

logger = logging.getLogger(__name__)


class FailureType(str, Enum):
    """Classification of QA failure for routing decisions.

    The orchestrator uses this to decide where to route after QA:
    - CODE: Bug, syntax error, test failure in the implementation.
      Action: retry with Lead Dev using the same Blueprint.
    - ARCHITECTURAL: Wrong target file, missing dependency, design flaw.
      Action: escalate to Architect for a new Blueprint.
    """

    CODE = "code"
    ARCHITECTURAL = "architectural"


class FixComplexity(str, Enum):
    """How complex the fix is, from QA's perspective.

    Used by the orchestrator to tailor the retry prompt:
    - TRIVIAL: One-line fix (spacing, typo, missing import, off-by-one).
    - MODERATE: Multi-line fix within the same function/block.
    - COMPLEX: Structural changes across multiple functions or files.
    """

    TRIVIAL = "trivial"
    MODERATE = "moderate"
    COMPLEX = "complex"


class FailureReport(BaseModel):
    """Structured report passed back on QA failure.

    Included in retry context so the orchestrator can route to the
    correct agent: Lead Dev for code fixes, Architect for re-planning.

    The failure_type field is the primary classifier. The is_architectural
    bool is kept for backward compatibility and stays in sync via the
    model validator.

    Issue #125 additions:
    - fix_complexity: How hard the fix is (trivial/moderate/complex).
    - exact_fix_hint: Specific instruction for what to change.

    Defensive defaults: LLMs may return null for fields that are
    irrelevant on passing reviews (recommendation, errors, failed_files,
    tests_passed, tests_failed). Defaults prevent Pydantic validation
    from crashing the workflow on a perfectly valid QA pass.
    """

    task_id: str
    status: str  # "pass" | "fail" | "escalate"
    tests_passed: int = 0
    tests_failed: int = 0
    errors: list[str] = []
    failed_files: list[str] = []
    is_architectural: bool = False  # If True, escalate to Architect
    recommendation: str = ""  # Empty on pass, populated on fail/escalate
    failure_type: FailureType | None = None
    # Issue #125: Retry guidance fields
    fix_complexity: FixComplexity | None = None
    exact_fix_hint: str | None = None

    @field_validator(
        "recommendation", mode="before"
    )
    @classmethod
    def _coerce_recommendation_none(cls, v: object) -> object:
        """Coerce None to "" so a passing QA review (recommendation=null)
        doesn't crash FailureReport validation."""
        return "" if v is None else v

    @field_validator("errors", "failed_files", mode="before")
    @classmethod
    def _coerce_list_none(cls, v: object) -> object:
        """Coerce None to [] for list fields.

        LLMs may emit `"errors": null` / `"failed_files": null` when
        there are no items; treat as the empty-list default rather
        than crashing.
        """
        return [] if v is None else v

    @field_validator("failed_files")
    @classmethod
    def _drop_unsafe_failed_files(cls, v: list[str]) -> list[str]:
        """Drop unsafe agent-chosen paths instead of failing the whole report (issue #207).

        A bad path in a QA verdict shouldn't throw away the verdict itself, so
        unsafe entries are removed and logged rather than raising.
        """
        safe: list[str] = []
        for f in v:
            try:
                safe.append(validate_agent_path(f))
            except ValueError as e:
                logger.warning("[QA] Dropping unsafe failed_files entry %r: %s", f, e)
        return safe

    @field_validator(
        "tests_passed", "tests_failed", mode="before"
    )
    @classmethod
    def _coerce_count_none(cls, v: object) -> object:
        """Coerce None to 0 for test-count fields (happens on reviews
        that have no test execution context)."""
        return 0 if v is None else v

    @field_validator("failure_type", mode="before")
    @classmethod
    def normalize_failure_type(cls, v: object) -> object:
        """Accept case-insensitive failure_type values from LLM output.

        LLMs may return "ARCHITECTURAL", "Code", or even typos like
        "design_flaw". Normalize known values to lowercase; coerce
        unknown strings to None so the model_validator can fall back
        to is_architectural/status instead of crashing the workflow.
        """
        if isinstance(v, str):
            normalized = v.strip().lower()
            if normalized in ("code", "architectural"):
                return normalized
            # Unknown value -- log and fall back to None
            if normalized:
                logger.warning(
                    "Unknown failure_type '%s' from LLM output, "
                    "falling back to is_architectural/status",
                    v,
                )
            return None
        return v

    @field_validator("fix_complexity", mode="before")
    @classmethod
    def normalize_fix_complexity(cls, v: object) -> object:
        """Accept case-insensitive fix_complexity values from LLM output.

        Coerce unknown values to None rather than crashing.
        """
        if isinstance(v, str):
            normalized = v.strip().lower()
            if normalized in ("trivial", "moderate", "complex"):
                return normalized
            if normalized:
                logger.warning(
                    "Unknown fix_complexity '%s' from LLM output, "
                    "defaulting to None",
                    v,
                )
            return None
        return v

    @model_validator(mode="after")
    def sync_failure_type(self) -> "FailureReport":
        """Keep failure_type and is_architectural in sync.

        If failure_type is provided, it takes precedence and syncs
        is_architectural. If only is_architectural is set (backward
        compat from older LLM output), failure_type is derived.
        status="escalate" also implies ARCHITECTURAL even when
        is_architectural was not explicitly set.
        """
        if self.failure_type is not None:
            # failure_type takes precedence
            self.is_architectural = (
                self.failure_type == FailureType.ARCHITECTURAL
            )
        elif self.is_architectural:
            self.failure_type = FailureType.ARCHITECTURAL
        elif self.status == "escalate":
            # status=escalate implies architectural failure
            self.failure_type = FailureType.ARCHITECTURAL
            self.is_architectural = True
        elif self.status == "fail":
            self.failure_type = FailureType.CODE
        # status == "pass" leaves failure_type as None (no failure)
        return self
