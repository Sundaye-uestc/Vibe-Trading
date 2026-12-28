"""Run a prompt in a pinned project using the same runtime as ordinary CLI chat."""
from __future__ import annotations

from cli.commands import common
from cli._legacy import _print_json_result, _print_result, _result_exit_code


def _ensure_session_id(title: str, *, session_id: common.Optional[str] = None) -> str:
    """Return a host-owned session id, registering the session record if new."""
    from src.session.models import Session, SessionStatus
    from src.session.store import SessionStore

    session = Session(
        title=title.strip()[:60] or "untitled",
        config={"attach_policy": "auto"},
        status=SessionStatus.ACTIVE,
    )
    if session_id:
        session.session_id = session_id
    try:
        SessionStore(base_dir=common.SESSIONS_DIR).create_session(session)
    except Exception:  # noqa: BLE001 — an existing or unwritable session must not block the run
        return session.session_id

    # Index for FTS5 cross-session search, mirroring the interactive REPL.
    try:
        from src.session.search import get_shared_index

        get_shared_index().index_session(session.session_id, session.title)
    except Exception:  # noqa: BLE001 — search index is optional
        pass
    return session.session_id


def _pin_project(session_id: str, project: common.Optional[str], *, json_mode: bool, no_rich: bool) -> common.Optional[int]:
    """Attach ``--project`` to the run's session, pinned; return an exit code when it fails.

    Args:
        session_id: The run's session.
        project: ``prj_`` id from ``--project``, or None.
        json_mode: Whether to report a failure as JSON.
        no_rich: Whether to use plain text.

    Returns:
        None when attached (or nothing asked), else the usage-error exit code.
    """
    if not project:
        return None
    from src.projects import ProjectRefused
    from src.projects.session import pin_offline

    try:
        pin_offline(session_id, project, common.SESSIONS_DIR)
    except (ValueError, ProjectRefused) as exc:
        if json_mode:
            _print_json_result({"status": "failed", "run_id": None, "run_dir": None, "reason": str(exc)})
        elif no_rich:
            print(str(exc))
        else:
            common.console.print(f"[red]{exc}[/red]")
        return common.EXIT_USAGE_ERROR
    return None


def _execute_prompt(
    prompt: str,
    max_iter: int,
    *,
    session_id: str,
    json_mode: bool,
    no_rich: bool,
    run_id: str | None = None,
    run_dir: str | None = None,
) -> dict | None:
    """Run a prompt with the output and interrupt handling for its mode."""
    from cli._legacy import _run_agent, _RunDashboard

    run_options = {"run_dir_override": run_dir} if run_dir is not None else {}
    try:
        if json_mode or no_rich:
            result = _run_agent(
                prompt,
                **run_options,
                max_iter=max_iter,
                no_rich=no_rich,
                stream_output=not json_mode,
                session_id=session_id,
            )
        else:
            dashboard = _RunDashboard(prompt, max_iter)
            with common.Live(dashboard.render(), console=common.console, refresh_per_second=6, transient=True) as live:
                dashboard.live = live
                result = _run_agent(
                    prompt, max_iter=max_iter, dashboard=dashboard, session_id=session_id, **run_options
                )
                dashboard.finish(result, 0.0)
    except KeyboardInterrupt:
        if json_mode:
            _print_json_result({
                "status": "cancelled", "run_id": run_id, "run_dir": run_dir, "reason": "Interrupted",
            })
        elif no_rich:
            print("\nInterrupted")
        else:
            common.console.print("\n[yellow]Interrupted[/yellow]")
        return None
    return result


def cmd_run(prompt: str, max_iter: int, *, json_mode: bool = False, no_rich: bool = False,
            project: common.Optional[str] = None) -> int:
    """Run a single prompt and print the result.

    Args:
        prompt: Prompt supplied to the agent.
        max_iter: Maximum agent iterations.
        json_mode: Whether to emit machine-readable JSON.
        no_rich: Whether to use plain text for human-readable output.
        project: Research project the run's session works in, pinned (``--project``).

    Returns:
        Run result exit code, or a failure code if preflight or execution fails.
    """
    if not json_mode:
        from src.preflight import run_preflight
        results = run_preflight(common.console)
        if any(r.critical and r.status != "ready" for r in results):
            return common.EXIT_RUN_FAILED

    if not json_mode:
        preview = prompt[:120]
        suffix = "..." if len(prompt) > 120 else ""
        if no_rich:
            print(f"Prompt: {preview}{suffix}\n")
        else:
            common.console.print(f"[dim]Prompt:[/dim] {preview}{suffix}\n")
    start = common.time.perf_counter()
    session_id = _ensure_session_id(prompt)
    failed = _pin_project(session_id, project, json_mode=json_mode, no_rich=no_rich)
    if failed is not None:
        return failed
    result = _execute_prompt(
        prompt, max_iter, session_id=session_id, json_mode=json_mode, no_rich=no_rich,
    )
    if result is None:
        return common.EXIT_RUN_FAILED
    if json_mode:
        _print_json_result(result)
        return _result_exit_code(result)
    _print_result(result, common.time.perf_counter() - start, no_rich=no_rich)
    return _result_exit_code(result)


def _handle_prompt_command(
    prompt: common.Optional[str],
    prompt_file: common.Optional[common.Path],
    *,
    max_iter: int,
    json_mode: bool,
    no_rich: bool,
    project: common.Optional[str] = None,
) -> int:
    """Resolve a prompt and execute it.

    Args:
        prompt: Prompt text, or None.
        prompt_file: File holding the prompt, or None.
        max_iter: Maximum agent iterations.
        json_mode: Whether to emit machine-readable JSON.
        no_rich: Whether to use plain text.
        project: Research project to work in (``--project``), or None.

    Returns:
        The run's exit code, or a usage error for a missing prompt.
    """
    from cli._legacy import _read_prompt_source

    resolved_prompt, error_message = _read_prompt_source(prompt, prompt_file, no_rich=no_rich)
    if error_message:
        if json_mode:
            _print_json_result({"status": "failed", "run_id": None, "run_dir": None, "reason": error_message})
        else:
            message = error_message if no_rich else f"[red]{error_message}[/red]"
            print(error_message) if no_rich else common.console.print(message)
        return common.EXIT_USAGE_ERROR
    if not resolved_prompt:
        if json_mode:
            _print_json_result({"status": "failed", "run_id": None, "run_dir": None, "reason": "Prompt cannot be empty"})
        else:
            print("Prompt cannot be empty") if no_rich else common.console.print("[red]Prompt cannot be empty[/red]")
        return common.EXIT_USAGE_ERROR
    return cmd_run(resolved_prompt, max_iter, json_mode=json_mode, no_rich=no_rich, project=project)
