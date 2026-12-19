from __future__ import annotations

import logging
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from app.config import get_settings

logger = logging.getLogger(__name__)


class AuthTokenStore:
    """
    Process-wide and SQLite-backed auth used by RabbitMQ workers.
    SQLite backing ensures multi-process deployments (uvicorn/gunicorn --workers N)
    share the latest Angular Authorization / AppId / Apikey across processes.
    """

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self._lock = threading.RLock()
        self._authorization: Optional[str] = None
        self._app_id: Optional[str] = None
        self._api_key: Optional[str] = None
        self._db_path = db_path
        self._db_initialized = False

    def _resolve_db_path(self) -> Path:
        if self._db_path is not None:
            return self._db_path
        settings = get_settings()
        return Path(settings.temp_path) / "auth_state.db"

    def _ensure_db(self) -> Optional[Path]:
        try:
            path = self._resolve_db_path()
            if not self._db_initialized:
                path.parent.mkdir(parents=True, exist_ok=True)
                con = sqlite3.connect(str(path), timeout=5.0)
                try:
                    con.execute(
                        """
                        CREATE TABLE IF NOT EXISTS auth_state (
                            id INTEGER PRIMARY KEY CHECK (id = 1),
                            authorization TEXT,
                            app_id TEXT,
                            api_key TEXT,
                            updated_at TEXT
                        )
                        """
                    )
                    con.commit()
                finally:
                    con.close()
                self._db_initialized = True
            return path
        except Exception as exc:  # noqa: BLE001
            logger.debug("AuthTokenStore SQLite init skipped: %s", exc)
            return None

    def _persist(self) -> None:
        path = self._ensure_db()
        if path is None:
            return
        try:
            con = sqlite3.connect(str(path), timeout=5.0)
            try:
                con.execute(
                    """
                    INSERT INTO auth_state (id, authorization, app_id, api_key, updated_at)
                    VALUES (1, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        authorization = excluded.authorization,
                        app_id = excluded.app_id,
                        api_key = excluded.api_key,
                        updated_at = excluded.updated_at
                    """,
                    (
                        self._authorization,
                        self._app_id,
                        self._api_key,
                        datetime.now(timezone.utc).isoformat(),
                    ),
                )
                con.commit()
            finally:
                con.close()
        except Exception as exc:  # noqa: BLE001
            logger.debug("AuthTokenStore persist failed: %s", exc)

    def _load_from_db(self) -> None:
        path = self._ensure_db()
        if path is None:
            return
        try:
            con = sqlite3.connect(str(path), timeout=5.0)
            try:
                row = con.execute(
                    "SELECT authorization, app_id, api_key FROM auth_state WHERE id = 1"
                ).fetchone()
                if row:
                    if row[0]:
                        self._authorization = row[0]
                    if row[1]:
                        self._app_id = row[1]
                    if row[2]:
                        self._api_key = row[2]
            finally:
                con.close()
        except Exception as exc:  # noqa: BLE001
            logger.debug("AuthTokenStore load failed: %s", exc)

    def update(
        self,
        authorization: Optional[str] = None,
        app_id: Optional[str] = None,
        api_key: Optional[str] = None,
    ) -> None:
        with self._lock:
            changed = False
            if authorization is not None:
                token = authorization.strip()
                if token and not token.lower().startswith("bearer "):
                    token = f"Bearer {token}"
                new_val = token or None
                if new_val != self._authorization:
                    self._authorization = new_val
                    changed = True
            if app_id is not None:
                new_val = app_id.strip() or None
                if new_val != self._app_id:
                    self._app_id = new_val
                    changed = True
            if api_key is not None:
                new_val = api_key.strip() or None
                if new_val != self._api_key:
                    self._api_key = new_val
                    changed = True
            if changed:
                self._persist()

    def set_authorization(self, authorization: Optional[str]) -> None:
        self.update(authorization=authorization)

    def get_authorization(self) -> Optional[str]:
        with self._lock:
            self._load_from_db()
            return self._authorization

    def get_app_id(self) -> Optional[str]:
        with self._lock:
            self._load_from_db()
            return self._app_id

    def get_api_key(self) -> Optional[str]:
        with self._lock:
            self._load_from_db()
            return self._api_key

    def snapshot(self) -> dict[str, Optional[str]]:
        with self._lock:
            self._load_from_db()
            return {
                "authorization": self._authorization,
                "app_id": self._app_id,
                "api_key": self._api_key,
            }


auth_token_store = AuthTokenStore()
