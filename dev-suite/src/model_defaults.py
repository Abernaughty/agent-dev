"""Default model IDs for every agent, in one place.

Each agent's model can be overridden with an environment variable
(ARCHITECT_MODEL, DEVELOPER_MODEL, QA_MODEL, PLANNER_MODEL). When the
variable is unset or empty, the default below is used.

Issue #238: the previous Claude defaults (claude-sonnet-4-20250514) were
retired on June 15, 2026 and now return API errors. Keep these IDs current
with https://platform.claude.com/docs/en/about-claude/model-deprecations.
"""

import os

DEFAULT_ARCHITECT_MODEL = "gemini-3-flash-preview"  # moves to Claude in #237
DEFAULT_DEVELOPER_MODEL = "claude-sonnet-5-5"
DEFAULT_QA_MODEL = "claude-sonnet-5-5"
DEFAULT_PLANNER_MODEL = "claude-haiku-5-5"

_DEFAULTS = {
    "ARCHITECT_MODEL": DEFAULT_ARCHITECT_MODEL,
    "DEVELOPER_MODEL": DEFAULT_DEVELOPER_MODEL,
    "QA_MODEL": DEFAULT_QA_MODEL,
    "PLANNER_MODEL": DEFAULT_PLANNER_MODEL,
}


def resolve_model(env_var: str) -> str:
    """Return the model for an agent: the env var if set and non-empty, else the default."""
    if env_var not in _DEFAULTS:
        raise KeyError(f"Unknown model env var: {env_var}")
    return os.getenv(env_var) or _DEFAULTS[env_var]


def architect_model() -> str:
    return resolve_model("ARCHITECT_MODEL")


def developer_model() -> str:
    return resolve_model("DEVELOPER_MODEL")


def qa_model() -> str:
    return resolve_model("QA_MODEL")


def planner_model() -> str:
    return resolve_model("PLANNER_MODEL")
