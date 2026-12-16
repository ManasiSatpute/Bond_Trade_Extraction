"""Backend selection for application database operations."""

import logging
import os
from typing import Any, Dict, Optional

from sqlalchemy.engine import make_url

from . import config, db, mysql_db

logger = logging.getLogger(__name__)


def _testing_mode() -> bool:
    return os.getenv("BOND_TRADE_EXTRACTOR_TESTING") == "1"


def _configured_url() -> str:
    url = (config.DATABASE_URL or "").strip()
    if not url:
        raise ValueError(
            "DATABASE_URL is required and must use mysql+pymysql://."
        )
    return url


def _backend(url: Optional[str] = None) -> str:
    target_url = (url if url is not None else _configured_url()).strip()
    if not target_url:
        raise ValueError(
            "DATABASE_URL is required and must use mysql+pymysql://."
        )
    driver = make_url(target_url).drivername
    if driver == "mysql+pymysql":
        return "mysql"
    if driver == "sqlite":
        if _testing_mode():
            return "sqlite"
        raise ValueError(
            "SQLite is only supported in isolated tests; configure a "
            "mysql+pymysql:// DATABASE_URL."
        )
    raise ValueError(
        "DATABASE_URL must use mysql+pymysql://."
    )


def _sqlite_path(url: Optional[str] = None) -> str:
    database = make_url(url or _configured_url()).database
    if not database:
        raise ValueError("SQLite DATABASE_URL must include a database path.")
    return database


def init_db() -> None:
    url = _configured_url()
    backend = _backend(url)
    logger.info("Initializing database backend=%s", backend)
    if backend == "sqlite":
        db.init_db(_sqlite_path(url))
    else:
        mysql_db.init_db(url)
    if backend == "sqlite":
        from .completed_trade_service import initialize_completed_trade_storage

        initialize_completed_trade_storage(url)


def persist_upload(
    chat_id: str,
    parsed_messages: list,
    validated_deals: list,
    context_message_maps: Optional[Dict[str, Dict[str, str]]] = None,
    prompt_version: Optional[str] = None,
    model_name: Optional[str] = None,
    source_hash: Optional[str] = None,
    update_existing: bool = False,
    defer_bond_creation: bool = False,
    identification_results: Optional[list] = None,
) -> Dict[str, Any]:
    url = _configured_url()
    backend = _backend(url)
    arguments = {
        "chat_id": chat_id,
        "parsed_messages": parsed_messages,
        "validated_deals": validated_deals,
        "context_message_maps": context_message_maps,
        "prompt_version": prompt_version,
        "model_name": model_name,
        "source_hash": source_hash,
        "update_existing": update_existing,
        "defer_bond_creation": defer_bond_creation,
        "identification_results": identification_results,
    }
    try:
        if backend == "sqlite":
            result = db.persist_upload(db_path=_sqlite_path(url), **arguments)
        else:
            result = mysql_db.persist_upload(database_url=url, **arguments)
    except Exception as error:
        logger.error(
            "Database persistence failed backend=%s error_type=%s",
            backend,
            type(error).__name__,
        )
        raise
    logger.info(
        "Database persistence committed backend=%s messages=%d bonds=%d "
        "transactions=%d audit_records=%d audits_by_status=%s",
        backend,
        result.get("messages_inserted", result.get("messages_stored", 0)),
        result.get("bonds_stored", 0),
        result.get("transactions_stored", 0),
        result.get("audit_records_inserted", 0),
        result.get("identification_by_status", {}),
    )
    return result


def fetch_database_data() -> Dict[str, Any]:
    url = _configured_url()
    if _backend(url) == "sqlite":
        return db.fetch_database_data(_sqlite_path(url))
    return mysql_db.fetch_database_data(url)


def health_db() -> Dict[str, Any]:
    url = _configured_url()
    backend = _backend(url)
    try:
        if backend == "sqlite":
            db.init_db(_sqlite_path(url))
            connection = db.get_db_connection(_sqlite_path(url))
            try:
                row = connection.execute(
                    "SELECT version FROM schema_version "
                    "ORDER BY rowid DESC LIMIT 1"
                ).fetchone()
                version = row["version"] if row is not None else None
            finally:
                connection.close()
        else:
            version = mysql_db.schema_version(url)
        return {
            "backend": backend,
            "ok": version is not None,
            "schema_version": version,
        }
    except Exception:
        return {
            "backend": backend,
            "ok": False,
            "schema_version": None,
        }
