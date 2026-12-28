"""Assembly for interactive research, strategy, and automation endpoints."""
from fastapi import FastAPI

from src.api.security import require_auth, require_settings_write_auth


def register_research_routes(app: FastAPI) -> None:
    """Keep the V2 strategy ledger separate from the original ClickHouse accounts."""
    from src.api.desk_routes import register_desk_routes
    from src.api.desk_run_routes import register_desk_run_routes
    from src.api.paper_ledger_routes import register_paper_ledger_routes
    from src.api.project_routes import register_project_routes
    from src.api.research_lab_routes import register_research_lab_routes

    from src.data_gateway.api import register_gateway_routes
    from src.api.shannon_routes import register_shannon_routes

    register_gateway_routes(app, require_auth)
    register_shannon_routes(app, require_auth)
    register_desk_routes(app)
    register_desk_run_routes(app)
    register_paper_ledger_routes(app)
    register_project_routes(app, require_auth, require_settings_write_auth)
    register_research_lab_routes(app, require_auth, require_settings_write_auth)


def start_services() -> None:
    """Register the Desk catalog and only start opted-in local workers."""
    from src.desk.entry import migrate_presets_best_effort
    from src.scheduling import automation
    from src.notifications import service as notifications
    from src.api import state
    from src.api.scheduled_routes import _read_scheduled_briefing

    migrate_presets_best_effort()
    automation.start()
    notifications.start(lambda name: state._channel_manager.get_channel(name)
                        if state._channel_manager else None, _read_scheduled_briefing)


async def stop_services() -> None:
    from src.notifications import service as notifications
    from src.scheduling import automation

    try:
        await notifications.stop()
    finally:
        await automation.stop()
