"""Architect agent - plans tasks, generates structured Blueprints.

Uses Gemini 2.0 Ultra for large-context reasoning.
Never writes code directly.

Implementation in Step 4.
"""

from pydantic import BaseModel, field_validator

from ..tools.paths import validate_agent_path


def _validate_target_files(files: list[str]) -> list[str]:
    """Reject unsafe agent-chosen paths (issue #207). See validate_agent_path."""
    return [validate_agent_path(f) for f in files]


class Blueprint(BaseModel):
    """Structured task specification passed from Architect to Lead Dev.

    This eliminates interpretation drift by using a schema
    instead of natural language instructions.
    """

    task_id: str
    target_files: list[str]
    instructions: str
    constraints: list[str]
    acceptance_criteria: list[str]
    summary: str = ""

    @field_validator("target_files")
    @classmethod
    def _check_target_files(cls, v: list[str]) -> list[str]:
        return _validate_target_files(v)


class SubTask(BaseModel):
    """A single sub-task within a multi-file task decomposition."""

    sub_task_id: str
    parent_task_id: str
    sequence: int
    depends_on: list[str] = []
    target_files: list[str]
    instructions: str
    description: str

    @field_validator("target_files")
    @classmethod
    def _check_target_files(cls, v: list[str]) -> list[str]:
        return _validate_target_files(v)


class TaskDecomposition(BaseModel):
    """Decomposition of a complex task into ordered sub-tasks."""

    parent_task_id: str
    sub_tasks: list[SubTask]
    rationale: str
