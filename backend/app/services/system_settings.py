"""Read and write platform-wide runtime settings (table system_settings)."""

import time
from datetime import datetime
from typing import Any, Optional
from uuid import UUID

from sqlalchemy.orm import Session

from app.models.system_setting import SystemSetting

ACCEPT_UI_LOGS = "accept_ui_logs"

# Value used while a key has never been set.
DEFAULTS: dict[str, Any] = {
    ACCEPT_UI_LOGS: True,
}

# The events endpoint is hot: read the flag from the DB at most once per
# CACHE_TTL_SECONDS per process. A change made in the UI therefore reaches
# every pod (admin and ingest) within that many seconds.
CACHE_TTL_SECONDS = 5.0
_cache: dict[str, tuple[float, Any]] = {}


def get_setting(db: Session, key: str, *, use_cache: bool = True) -> Any:
    now = time.monotonic()
    if use_cache:
        hit = _cache.get(key)
        if hit and now - hit[0] < CACHE_TTL_SECONDS:
            return hit[1]
    row = db.get(SystemSetting, key)
    value = row.value if row is not None else DEFAULTS.get(key)
    _cache[key] = (now, value)
    return value


def get_setting_row(db: Session, key: str) -> Optional[SystemSetting]:
    return db.get(SystemSetting, key)


def set_setting(db: Session, key: str, value: Any, user_id: Optional[UUID]) -> SystemSetting:
    row = db.get(SystemSetting, key)
    if row is None:
        row = SystemSetting(key=key)
        db.add(row)
    row.value = value
    row.updated_at = datetime.utcnow()
    row.updated_by_id = user_id
    db.commit()
    db.refresh(row)
    # This pod sees the change at once; other pods within CACHE_TTL_SECONDS.
    _cache[key] = (time.monotonic(), value)
    return row


def clear_cache() -> None:
    _cache.clear()


def ui_logs_accepted(db: Session) -> bool:
    return bool(get_setting(db, ACCEPT_UI_LOGS))
