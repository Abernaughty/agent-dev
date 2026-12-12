"""Tests for src/model_defaults.py (issue #238)."""

import pytest

from src import model_defaults as md

RETIRED = {"claude-sonnet-4-20250514", "claude-opus-4-20250514", "claude-sonnet-4-5-20250929"}


@pytest.mark.parametrize("env_var", ["ARCHITECT_MODEL", "DEVELOPER_MODEL", "QA_MODEL", "PLANNER_MODEL"])
def test_unset_env_uses_default(monkeypatch, env_var):
    monkeypatch.delenv(env_var, raising=False)
    assert md.resolve_model(env_var) == md._DEFAULTS[env_var]


@pytest.mark.parametrize("env_var", ["ARCHITECT_MODEL", "DEVELOPER_MODEL", "QA_MODEL", "PLANNER_MODEL"])
def test_empty_env_uses_default(monkeypatch, env_var):
    monkeypatch.setenv(env_var, "")
    assert md.resolve_model(env_var) == md._DEFAULTS[env_var]


def test_env_override_wins(monkeypatch):
    monkeypatch.setenv("DEVELOPER_MODEL", "claude-opus-5-5")
    assert md.developer_model() == "claude-opus-5-5"


def test_unknown_env_var_raises():
    with pytest.raises(KeyError):
        md.resolve_model("NOT_A_MODEL_VAR")


def test_defaults_are_not_retired_models():
    assert not set(md._DEFAULTS.values()) & RETIRED


def test_planner_uses_shared_default(monkeypatch):
    from src.agents import planner

    monkeypatch.delenv("PLANNER_MODEL", raising=False)
    assert planner.DEFAULT_PLANNER_MODEL == md.DEFAULT_PLANNER_MODEL
