"""Decision-log store: append-only SQLite at ``<fork home>/decisions.db``.

The single source the dashboard reads. See ``api`` for the typed functions, ``db`` for
connections and migrations, ``models`` for the row types.
"""

from .api import (
    add_decision,
    add_digest,
    add_health_snapshot,
    add_retail_payload,
    add_role_calls,
    add_scan,
    add_settlement,
    add_x_payload,
    claim_next_job,
    enqueue_job,
    finish_run,
    get_job,
    jobs,
    latest_decision_per_ticker,
    latest_digest,
    latest_health,
    latest_scan,
    list_jobs,
    recent_runs,
    run_detail,
    start_run,
    ticker_history,
    unsettled_decisions,
    update_job,
    usage_by_day_provider,
)
from .db import DB_ENV, connect, db_path, migrate, now_iso, schema_version, transaction
from .models import (
    Decision,
    Digest,
    HealthSnapshot,
    Job,
    RetailPayload,
    RoleCall,
    Run,
    RunDetail,
    Scan,
    Settlement,
    UsageDay,
    XPayload,
)

__all__ = [name for name in dir() if not name.startswith("_")]
