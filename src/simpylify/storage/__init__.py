"""SQLite persistence for extraction sessions (see docs/DATABASE.md)."""

from .database import Database, Session, StorageError, open_database

__all__ = ["Database", "Session", "StorageError", "open_database"]
