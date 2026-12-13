"""Langfuse SDK API compatibility (issue #239).

tracing.py swallows SDK exceptions so tracing can never break a run. That
also hides API breaks after an SDK major upgrade. These tests call the same
SDK APIs directly, so a removed or renamed API fails CI. They don't send
data anywhere: the host points at a closed local port.
"""

import pytest

pytest.importorskip("langfuse")


@pytest.fixture(autouse=True)
def _dummy_langfuse(monkeypatch):
    monkeypatch.setenv("LANGFUSE_PUBLIC_KEY", "pk-lf-test")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "sk-lf-test")
    monkeypatch.setenv("LANGFUSE_HOST", "http://127.0.0.1:9")
    monkeypatch.setenv("LANGFUSE_BASE_URL", "http://127.0.0.1:9")
    yield
    # Drop the client singleton so later tests don't inherit it or wait on
    # its exporter retrying against the closed port.
    try:
        from langfuse import get_client

        get_client().shutdown()
    except Exception:
        pass


def test_sdk_apis_used_by_tracing_exist():
    from langfuse import get_client, propagate_attributes
    from langfuse.langchain import CallbackHandler

    client = get_client()
    with propagate_attributes(session_id="s1", tags=["test"], metadata={"k": "v"}):
        with client.start_as_current_observation(
            as_type="event", name="compat-check", metadata={"k": "v"}, level="DEFAULT",
        ):
            pass
    assert CallbackHandler() is not None


def test_tracing_module_paths_run_without_api_errors(caplog):
    from src import tracing

    caplog.set_level("DEBUG", logger="src.tracing")
    cfg = tracing.create_trace_config(enabled=True, task_description="t", session_id="s1", tags=["test"])
    assert cfg.enabled
    with cfg.propagation_context():
        tracing.add_trace_event(cfg, "compat-check", metadata={"k": "v"})
    failures = [r.getMessage() for r in caplog.records if "Failed" in r.getMessage() or "not available" in r.getMessage()]
    assert failures == []
