"""Async task runner bridging the FastAPI API to the LangGraph orchestrator.

Issue #48: StateManager <-> Orchestrator bridge
Issue #80: Tool binding -- tools_config initialization, TOOL_CALL SSE events
Issue #89: publish_code_node -- PR metadata on TaskSummary, SSE events for
           branch creation and PR opening.
Issue #92: Budget data in SSE events, flush_memory -> StateManager bridge
Issue #97: Langfuse tracing -- wires create_trace_config + callbacks +
           propagation_context into the astream loop, mirroring CLI parity.
Issue #105: Workspace-aware task execution -- workspace_root in GraphState,
            per-task init_tools_config scoping, WorkspaceManager validation.
Issue #107: Sandbox stdout/stderr in timeline -- output_summary, errors,
            exit_code included in sandbox_validated SSE event payload.

Uses LangGraph's astream() to iterate node completions and emit SSE events
in real time. Runs entirely on the async event loop -- no threading needed.

Usage:
    from src.api.runner import task_runner

    # In POST /tasks handler:
    task_id = await state_manager.create_task(description, workspace=ws)
    task_runner.submit(task_id, description, workspace=ws)

    # On shutdown:
    await task_runner.shutdown()
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from ..agents.architect import Blueprint
from ..orchestrator import (
    MAX_RETRIES,
    TOKEN_BUDGET,
    GraphState,
    WorkflowStatus,
    build_graph,
    init_tools_config,
)
from ..tracing import add_trace_event, create_trace_config
from .events import EventType, SSEEvent, event_bus
from .models import (
    AgentStatus,
    BlueprintResponse,
    TaskStatus,
    TimelineEvent,
)

logger = logging.getLogger(__name__)

# Map orchestrator node names to agent IDs and API statuses
NODE_TO_AGENT = {
    "architect": ("arch", AgentStatus.PLANNING),
    "developer": ("dev", AgentStatus.CODING),
    "qa": ("qa", AgentStatus.REVIEWING),
}

# Infrastructure nodes that get SSE events but aren't mapped to agents
INFRA_NODES = {"gather_context", "apply_code", "sandbox_validate", "publish_code", "flush_memory"}

# Map orchestrator WorkflowStatus to API TaskStatus
WORKFLOW_TO_TASK_STATUS = {
    WorkflowStatus.PLANNING: TaskStatus.PLANNING,
    WorkflowStatus.BUILDING: TaskStatus.BUILDING,
    WorkflowStatus.REVIEWING: TaskStatus.REVIEWING,
    WorkflowStatus.PASSED: TaskStatus.PASSED,
    WorkflowStatus.FAILED: TaskStatus.FAILED,
    WorkflowStatus.ESCALATED: TaskStatus.ESCALATED,
}

# Rough cost estimate per token (blended rate across models)
COST_PER_TOKEN = 0.000012


def _now_str() -> str:
    """Current time as HH:MM string for timeline events."""
    return datetime.now(timezone.utc).strftime("%H:%M")


def _blueprint_to_response(bp: Blueprint) -> BlueprintResponse:
    """Convert orchestrator Blueprint to API BlueprintResponse."""
    return BlueprintResponse(
        task_id=bp.task_id,
        target_files=bp.target_files,
        instructions=bp.instructions,
        constraints=bp.constraints,
        acceptance_criteria=bp.acceptance_criteria,
    )


DEFAULT_MAX_CONCURRENT_TASKS = 2


def _max_concurrent_from_env() -> int:
    """MAX_CONCURRENT_TASKS from the environment (default 2, minimum 1)."""
    try:
        return max(1, int(os.getenv("MAX_CONCURRENT_TASKS", DEFAULT_MAX_CONCURRENT_TASKS)))
    except ValueError:
        return DEFAULT_MAX_CONCURRENT_TASKS


class TaskRunner:
    """Manages background orchestrator runs, emitting SSE events per node.

    Uses LangGraph's astream() to iterate state diffs after each node.
    Each diff tells us which node just completed and what it produced,
    allowing us to emit granular SSE events to the dashboard.
    """

    def __init__(self, max_concurrent: int | None = None):
        self._tasks: dict[str, asyncio.Task] = {}
        self._dev_tool_baselines: dict[str, int] = {}
        # Issue #219: cap how many orchestrator runs execute at once. Extra
        # submissions wait (stay queued) until a slot frees up.
        self.max_concurrent = max_concurrent or _max_concurrent_from_env()
        self._slots = asyncio.Semaphore(self.max_concurrent)

    def submit(
        self,
        task_id: str,
        description: str,
        workspace: str = "",
        create_pr: bool | None = None,
        workspace_type: str = "local",
        github_repo: str | None = None,
        github_branch: str | None = None,
        github_feature_branch: str | None = None,
        prefetched_gathered_context: list[dict] | None = None,
    ) -> None:
        """Submit a task for background execution."""
        if task_id in self._tasks:
            logger.warning("Task %s already running, ignoring duplicate submit", task_id)
            return
        coro = self._run_task(
            task_id,
            description,
            workspace=workspace,
            create_pr=create_pr,
            workspace_type=workspace_type,
            github_repo=github_repo,
            github_branch=github_branch,
            github_feature_branch=github_feature_branch,
            prefetched_gathered_context=prefetched_gathered_context,
        )
        async_task = asyncio.create_task(coro, name=f"orchestrator-{task_id}")
        self._tasks[task_id] = async_task
        async_task.add_done_callback(lambda t: self._tasks.pop(task_id, None))
        logger.info("Task %s submitted for background execution (workspace=%s)", task_id, workspace or "default")

    async def cancel(self, task_id: str) -> bool:
        """Cancel a running task."""
        async_task = self._tasks.get(task_id)
        if not async_task:
            return False
        async_task.cancel()
        logger.info("Task %s cancellation requested", task_id)
        return True

    async def shutdown(self) -> None:
        """Cancel all running tasks. Called on API shutdown."""
        for task_id, async_task in list(self._tasks.items()):
            async_task.cancel()
            logger.info("Shutting down task %s", task_id)
        if self._tasks:
            await asyncio.gather(*self._tasks.values(), return_exceptions=True)
        self._tasks.clear()
        self._dev_tool_baselines.clear()
        logger.info("TaskRunner shutdown complete")

    @property
    def running_count(self) -> int:
        return len(self._tasks)

    async def _run_task(self, task_id: str, description: str, **kwargs) -> None:
        """Wait for a free slot (MAX_CONCURRENT_TASKS), then run the task."""
        async with self._slots:
            await self._run_task_inner(task_id, description, **kwargs)

    async def _run_task_inner(
        self,
        task_id: str,
        description: str,
        workspace: str = "",
        create_pr: bool | None = None,
        workspace_type: str = "local",
        github_repo: str | None = None,
        github_branch: str | None = None,
        github_feature_branch: str | None = None,
        prefetched_gathered_context: list[dict] | None = None,
    ) -> None:
        """Run the orchestrator via astream() and emit SSE events."""
        from .state import state_manager

        start_time = time.time()
        self._dev_tool_baselines[task_id] = 0

        # Issue #153: track whether we created a remote workspace for cleanup
        _remote_workspace_task_id: str | None = None
        _remote_workspace_path: Path | None = None

        if workspace_type == "github":
            from ..github_workspace import setup_remote_workspace

            try:
                task_workspace = await setup_remote_workspace(
                    repo=github_repo or "",
                    branch=github_branch or "main",
                    task_id=task_id,
                )
                _remote_workspace_task_id = task_id
                _remote_workspace_path = task_workspace
                # Register as ephemeral — don't persist to config
                state_manager.workspace_manager.add_directory(
                    task_workspace, ephemeral=True,
                )
            except (ValueError, Exception) as exc:
                logger.error("Task %s remote workspace setup failed: %s", task_id, exc)
                task = state_manager.get_task(task_id)
                if task:
                    task.status = TaskStatus.FAILED
                    task.error_message = f"GitHub clone failed: {exc}"
                    task.completed_at = datetime.now(timezone.utc)
                await self._emit_complete(task_id, "failed", str(exc))
                return
        else:
            try:
                task_workspace = (
                    state_manager.workspace_manager.resolve_workspace(workspace)
                    if workspace
                    else state_manager.workspace_manager.default_root
                )
            except ValueError as exc:
                logger.error("Task %s workspace rejected: %s", task_id, exc)
                task = state_manager.get_task(task_id)
                if task:
                    task.status = TaskStatus.FAILED
                    task.error_message = str(exc)
                    task.completed_at = datetime.now(timezone.utc)
                await self._emit_complete(task_id, "failed", str(exc))
                return

        trace_config = create_trace_config(
            enabled=True,
            task_description=description,
            session_id=task_id,
            tags=["orchestrator", "api-runner"],
            metadata={
                "source": "dashboard",
                "task_id": task_id,
                "workspace": str(task_workspace),
                "max_retries": str(MAX_RETRIES),
                "token_budget": str(TOKEN_BUDGET),
            },
        )

        try:
            await self._emit_progress(task_id, "task_started", None, f"Task started: {description[:100]}")
            await self._emit_log(f"[orchestrator] Task accepted: {task_id}")
            await self._emit_log(f"[orchestrator] Workspace: {task_workspace}")
            await self._emit_log("[orchestrator] Spinning up agent team...")

            graph = build_graph()
            workflow = graph.compile()

            tools_config = init_tools_config(workspace_root=task_workspace)
            n_tools = len(tools_config.get("configurable", {}).get("tools", []))
            if n_tools > 0:
                await self._emit_log(f"[orchestrator] {n_tools} tools loaded for agents")
            else:
                await self._emit_log("[orchestrator] No tools configured (single-shot mode)")

            # Issue #89/#153: create_pr defaults to True, API can override
            initial_state: GraphState = {
                "task_description": description,
                "blueprint": None,
                "generated_code": "",
                "failure_report": None,
                "status": WorkflowStatus.PLANNING,
                "retry_count": 0,
                "tokens_used": 0,
                "error_message": "",
                "memory_context": [],
                "trace": [],
                "parsed_files": [],
                "tool_calls_log": [],
                "workspace_root": str(task_workspace),
                "create_pr": True if create_pr is None else create_pr,
                "workspace_type": workspace_type,
                "github_repo": github_repo,
                "github_branch": github_branch,
                "github_feature_branch": github_feature_branch,
                "prefetched_gathered_context": prefetched_gathered_context or [],
            }

            stream_config = {
                "recursion_limit": 25,
                **tools_config,
            }

            if trace_config.callbacks:
                stream_config["callbacks"] = trace_config.callbacks

            prev_node = None
            prev_tool_count = 0

            with trace_config.propagation_context():
                add_trace_event(
                    trace_config, "orchestrator_start",
                    metadata={
                        "task_preview": description[:200],
                        "workspace": str(task_workspace),
                        "max_retries": str(MAX_RETRIES),
                        "token_budget": str(TOKEN_BUDGET),
                        "tools_available": str(n_tools),
                    },
                )

                async for event in workflow.astream(initial_state, config=stream_config):
                    for node_name, node_output in event.items():
                        if node_name.startswith("__"):
                            continue

                        tool_calls_log = node_output.get("tool_calls_log", [])
                        if len(tool_calls_log) > prev_tool_count:
                            new_calls = tool_calls_log[prev_tool_count:]
                            for tc in new_calls:
                                await self._emit_tool_call(
                                    task_id,
                                    tc.get("agent", "unknown"),
                                    tc.get("tool", "unknown"),
                                    tc.get("success", True),
                                    tc.get("result_preview", ""),
                                )
                            prev_tool_count = len(tool_calls_log)

                        await self._handle_node_completion(
                            task_id, node_name, node_output, state_manager, prev_node,
                        )
                        prev_node = node_name

            task = state_manager.get_task(task_id)
            if task:
                elapsed = time.time() - start_time
                final_status = task.status
                for agent_id in ("arch", "dev", "qa"):
                    await state_manager.update_agent_status(agent_id, AgentStatus.IDLE)

                # Include error_message in completion detail for failed tasks
                if final_status == TaskStatus.FAILED and task.error_message:
                    completion_detail = f"Task failed: {task.error_message}"
                else:
                    completion_detail = f"Task completed in {elapsed:.1f}s -- {final_status.value}"

                await self._emit_complete(task_id, final_status.value, completion_detail)
                await self._emit_log(f"[orchestrator] Task {task_id} finished: {final_status.value} ({elapsed:.1f}s, {task.budget.tokens_used} tokens, ${task.budget.cost_used:.2f})")

                add_trace_event(
                    trace_config, "orchestrator_complete",
                    metadata={
                        "status": final_status.value,
                        "tokens_used": str(task.budget.tokens_used),
                        "retries_used": str(task.budget.retries_used),
                        "cost_used": str(task.budget.cost_used),
                        "elapsed_seconds": f"{elapsed:.1f}",
                    },
                )

        except asyncio.CancelledError:
            logger.info("Task %s was cancelled", task_id)
            task = state_manager.get_task(task_id)
            if task:
                task.status = TaskStatus.CANCELLED
                task.completed_at = datetime.now(timezone.utc)
            await self._emit_complete(task_id, "cancelled", "Task was cancelled")

        except Exception as e:
            logger.error("Task %s failed with exception: %s", task_id, e, exc_info=True)
            task = state_manager.get_task(task_id)
            if task:
                task.status = TaskStatus.FAILED
                task.error_message = str(e)
                task.completed_at = datetime.now(timezone.utc)
            for agent_id in ("arch", "dev", "qa"):
                await state_manager.update_agent_status(agent_id, AgentStatus.IDLE)
            await self._emit_complete(task_id, "failed", f"Task failed: {e}")
            await self._emit_log(f"[orchestrator] ERROR: {e}")

        finally:
            self._dev_tool_baselines.pop(task_id, None)
            trace_config.flush()
            # Issue #153: clean up remote workspace
            if _remote_workspace_task_id:
                from ..github_workspace import cleanup_remote_workspace

                try:
                    if _remote_workspace_path:
                        state_manager.workspace_manager.remove_directory(
                            _remote_workspace_path,
                        )
                    cleanup_remote_workspace(_remote_workspace_task_id)
                except Exception:
                    logger.warning(
                        "Failed to cleanup remote workspace for %s",
                        _remote_workspace_task_id,
                    )

    async def _handle_node_completion(self, task_id, node_name, node_output, state_manager, prev_node):
        """Process a completed node and emit appropriate SSE events."""
        if prev_node and prev_node in NODE_TO_AGENT:
            prev_agent_id, _ = NODE_TO_AGENT[prev_node]
            await state_manager.update_agent_status(prev_agent_id, AgentStatus.IDLE)

        if node_name in INFRA_NODES:
            await self._handle_infra_node(task_id, node_name, node_output, state_manager)
            return

        if node_name not in NODE_TO_AGENT:
            return

        agent_id, agent_status = NODE_TO_AGENT[node_name]
        task = state_manager.get_task(task_id)
        if not task:
            return

        workflow_status = node_output.get("status")
        if workflow_status and isinstance(workflow_status, WorkflowStatus):
            new_task_status = WORKFLOW_TO_TASK_STATUS.get(workflow_status)
            if new_task_status:
                task.status = new_task_status
                if new_task_status in (TaskStatus.PASSED, TaskStatus.FAILED):
                    task.completed_at = datetime.now(timezone.utc)

        # Surface error_message from node output to the in-memory TaskDetail
        # so GET /api/tasks/{id} and SSE task_complete carry the real reason.
        error_message = node_output.get("error_message")
        if error_message:
            task.error_message = error_message

        tokens_used = node_output.get("tokens_used", task.budget.tokens_used)
        retry_count = node_output.get("retry_count", task.budget.retries_used)
        cost_used = round(tokens_used * COST_PER_TOKEN, 4)
        task.budget.tokens_used = tokens_used
        task.budget.retries_used = retry_count
        task.budget.cost_used = cost_used

        if node_name == "architect":
            await self._handle_architect(task_id, node_output, task, state_manager)
        elif node_name == "developer":
            await self._handle_developer(task_id, node_output, task, state_manager)
        elif node_name == "qa":
            await self._handle_qa(task_id, node_output, task, state_manager)

    async def _handle_infra_node(self, task_id, node_name, node_output, state_manager):
        """Handle infrastructure nodes that aren't tied to specific agents."""
        task = state_manager.get_task(task_id)
        if not task:
            return

        if node_name == "gather_context":
            gathered = node_output.get("gathered_context", [])
            if gathered:
                n_files = len(gathered)
                action = f"Gathered {n_files} source file{'s' if n_files != 1 else ''} for Architect context"
                task.timeline.append(TimelineEvent(
                    time=_now_str(), agent="arch", action=action, type="info",
                ))
                await self._emit_progress(task_id, "context_gathered", "arch", action)
                await self._emit_log(f"[gather_context] Reading {n_files} files from workspace...")
                for ctx in gathered:
                    suffix = " (truncated)" if ctx.get("truncated") else ""
                    await self._emit_log(f"[gather_context] + {ctx.get('path', '?')}{suffix}")
            else:
                await self._emit_log("[gather_context] No relevant files found in workspace")

        elif node_name == "apply_code":
            parsed_files = node_output.get("parsed_files", [])
            if parsed_files:
                n_files = len(parsed_files)
                total_chars = sum(len(f.get("content", "")) for f in parsed_files)
                action = f"Applied {n_files} file{'s' if n_files != 1 else ''} to workspace ({total_chars:,} chars)"
                task.timeline.append(TimelineEvent(
                    time=_now_str(), agent="dev", action=action, type="exec",
                ))
                await self._emit_progress(task_id, "code_applied", "dev", action)
                await self._emit_log(f"[apply_code] Writing {n_files} files to workspace...")
                for pf in parsed_files:
                    await self._emit_log(f"[apply_code] + {pf.get('path', '?')}")
            else:
                await self._emit_log("[apply_code] No files to apply (skipped)")

        elif node_name == "sandbox_validate":
            sandbox_result = node_output.get("sandbox_result")
            if sandbox_result is not None:
                passed = sandbox_result.tests_passed
                failed = sandbox_result.tests_failed
                exit_code = sandbox_result.exit_code
                if exit_code == 0 and (failed is None or failed == 0):
                    action = f"Sandbox validation passed (exit code {exit_code})"
                    if passed is not None:
                        action = f"Sandbox: {passed} tests passed"
                    await self._emit_log(f"[sandbox:locked] Validation passed (exit={exit_code})")
                else:
                    action = f"Sandbox: {failed or '?'} test(s) failed"
                    await self._emit_log(f"[sandbox:locked] Validation: {passed or '?'} passed, {failed or '?'} failed")
                task.timeline.append(TimelineEvent(
                    time=_now_str(),
                    agent="qa",
                    action=action,
                    type="exec",
                    output_summary=sandbox_result.output_summary or "",
                    errors=sandbox_result.errors or [],
                    exit_code=sandbox_result.exit_code,
                ))
                await self._emit_progress(task_id, "sandbox_validated", "qa", action, extra={
                    "output_summary": sandbox_result.output_summary or "",
                    "errors": sandbox_result.errors or [],
                    "exit_code": sandbox_result.exit_code,
                })
            else:
                await self._emit_log("[sandbox] Validation skipped (no E2B key or no code files)")

        elif node_name == "publish_code":
            # Issue #89: PR publication results
            pr_url = node_output.get("pr_url")
            pr_number = node_output.get("pr_number")
            working_branch = node_output.get("working_branch")

            # Update task with PR metadata
            if pr_url:
                task.pr_url = pr_url
            if pr_number:
                task.pr_number = pr_number
            if working_branch:
                task.working_branch = working_branch

            if pr_number and pr_url:
                action = f"PR #{pr_number} opened"
                task.timeline.append(TimelineEvent(
                    time=_now_str(), agent="dev", action=action, type="success",
                ))
                await self._emit_progress(task_id, "pr_opened", "dev", action, task=task)
                await self._emit_log(f"[github] PR #{pr_number} opened -> {pr_url}")
            elif working_branch:
                action = f"Files pushed to branch '{working_branch}' (PR creation failed)"
                task.timeline.append(TimelineEvent(
                    time=_now_str(), agent="dev", action=action, type="exec",
                ))
                await self._emit_log(f"[github] Branch '{working_branch}' created, PR creation failed")
            else:
                # Skipped (no token, opt-out, no files, etc.)
                trace = node_output.get("trace", [])
                skip_reason = trace[-1] if trace else "unknown reason"
                await self._emit_log(f"[github] PR publication skipped: {skip_reason}")

        elif node_name == "flush_memory":
            flushed = node_output.get("memory_writes_flushed", [])
            if flushed:
                n_entries = len(flushed)
                await self._emit_log(f"[memory] {n_entries} entries flushed to memory store")
                for entry_data in flushed:
                    await state_manager.add_memory_entry(
                        content=entry_data.get("content", ""),
                        tier=entry_data.get("tier", "l1"),
                        module=entry_data.get("module", "global"),
                        source_agent=entry_data.get("source_agent", "unknown"),
                        confidence=entry_data.get("confidence", 0.0),
                        sandbox_origin=entry_data.get("sandbox_origin", "locked-down"),
                        related_files=entry_data.get("related_files", ""),
                        task_id=task_id,
                        source_step=entry_data.get("source_step", ""),
                        source_output_ref=entry_data.get("source_output_ref", ""),
                    )
                await self._emit_log(f"[memory] {n_entries} entries pending approval")
            else:
                await self._emit_log("[memory] No memory entries to flush")

    async def _handle_architect(self, task_id, output, task, state_manager):
        blueprint = output.get("blueprint")
        if blueprint and isinstance(blueprint, Blueprint):
            task.blueprint = _blueprint_to_response(blueprint)
            n_files = len(blueprint.target_files)
            action = f"Blueprint created for {n_files} file{'s' if n_files != 1 else ''}"
            event_type = "plan"
            await state_manager.update_agent_status("arch", AgentStatus.IDLE, task_id)
            await self._emit_log(f"[orchestrator] Architect -> blueprint for {n_files} files")
        else:
            error = output.get("error_message", "Blueprint generation failed")
            action = f"Planning failed: {error[:80]}"
            event_type = "fail"
            await self._emit_log(f"[orchestrator] Architect FAILED: {error[:120]}")
        task.timeline.append(TimelineEvent(time=_now_str(), agent="arch", action=action, type=event_type))
        await self._emit_progress(task_id, "blueprint_created", "arch", action, task=task)

    async def _handle_developer(self, task_id, output, task, state_manager):
        code = output.get("generated_code", "")
        task.generated_code = code

        tool_calls_log = output.get("tool_calls_log", [])
        baseline = self._dev_tool_baselines.get(task_id, 0)
        dev_tool_calls = [tc for tc in tool_calls_log[baseline:] if tc.get("agent") == "developer"]
        self._dev_tool_baselines[task_id] = len(tool_calls_log)

        if code:
            action = f"Code generated ({len(code):,} chars)"
            if dev_tool_calls:
                action += f" using {len(dev_tool_calls)} tool call(s)"
            event_type = "code"
            retry = task.budget.retries_used
            if retry > 0:
                action = f"Retry {retry}/{task.budget.max_retries} -- code regenerated ({len(code):,} chars)"
                if dev_tool_calls:
                    action += f" using {len(dev_tool_calls)} tool call(s)"
                event_type = "retry"
            await self._emit_log("[sandbox:locked] E2B micro-VM started (dev-sandbox)")
        else:
            action = "Code generation failed"
            event_type = "fail"
        task.timeline.append(TimelineEvent(time=_now_str(), agent="dev", action=action, type=event_type))
        await self._emit_progress(task_id, "code_generated", "dev", action, task=task)
        await state_manager.update_agent_status("dev", AgentStatus.IDLE, task_id)

    async def _handle_qa(self, task_id, output, task, state_manager):
        failure_report = output.get("failure_report")
        if failure_report:
            passed = failure_report.tests_passed
            failed = failure_report.tests_failed
            verdict = failure_report.status
            if verdict == "pass":
                action = f"All {passed} tests passing"
                event_type = "success"
                await self._emit_log(f"[qa] {passed}/{passed} tests passing")
            elif failure_report.is_architectural:
                action = "Architectural issue detected -- escalating to Architect"
                event_type = "fail"
                await self._emit_log(f"[qa] ESCALATION: {', '.join(failure_report.errors[:2])}")
            else:
                errors_preview = ", ".join(failure_report.errors[:2])
                action = f"{failed} test{'s' if failed != 1 else ''} failed: {errors_preview}"
                event_type = "fail"
                await self._emit_log(f"[qa] {failed}/{passed + failed} tests failed: {errors_preview}")
        else:
            action = "QA review completed"
            event_type = "exec"
        task.timeline.append(TimelineEvent(time=_now_str(), agent="qa", action=action, type=event_type))
        await self._emit_progress(task_id, "qa_complete", "qa", action, task=task)
        await state_manager.update_agent_status("qa", AgentStatus.IDLE, task_id)

    async def _emit_progress(self, task_id, event, agent, detail, task=None, extra=None):
        try:
            payload = {
                "task_id": task_id,
                "event": event,
                "agent": agent,
                "detail": detail,
            }
            if extra:
                payload.update(extra)
            if task is not None:
                payload["tokens_used"] = task.budget.tokens_used
                payload["retries_used"] = task.budget.retries_used
                payload["cost_used"] = task.budget.cost_used
                payload["token_budget"] = task.budget.token_budget
                payload["max_retries"] = task.budget.max_retries
                payload["cost_budget"] = task.budget.cost_budget
            await event_bus.publish(SSEEvent(type=EventType.TASK_PROGRESS, data=payload))
        except Exception:
            logger.debug("Failed to emit task_progress", exc_info=True)

    async def _emit_complete(self, task_id, status, detail):
        try:
            await event_bus.publish(SSEEvent(type=EventType.TASK_COMPLETE, data={"task_id": task_id, "status": status, "detail": detail}))
        except Exception:
            logger.debug("Failed to emit task_complete", exc_info=True)

    async def _emit_log(self, message):
        try:
            await event_bus.publish(SSEEvent(type=EventType.LOG_LINE, data={"message": message, "level": "info"}))
        except Exception:
            logger.debug("Failed to emit log_line", exc_info=True)

    async def _emit_tool_call(self, task_id, agent, tool_name, success, result_preview):
        """Emit a TOOL_CALL SSE event for dashboard tool usage tracking (issue #80)."""
        try:
            await event_bus.publish(SSEEvent(
                type=EventType.TOOL_CALL,
                data={
                    "task_id": task_id,
                    "agent": agent,
                    "tool": tool_name,
                    "success": success,
                    "result_preview": result_preview[:100] if result_preview else "",
                },
            ))
        except Exception:
            logger.debug("Failed to emit tool_call", exc_info=True)


# -- Singleton --

task_runner = TaskRunner()
