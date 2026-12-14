"""I/O for extracting replay data from a detached SQLite backup."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from research_system.market_data.repository import MarketDataRepository


class ExecutionPlan(BaseModel):
    model_config = ConfigDict(extra="allow")
    schema_version: Literal["1"]
    subject_code: str
    source_report_set_id: str


def offline_path(path: Path) -> Path:
    if any(part.casefold() == "workspace" for part in path.parts):
        raise ValueError("Use detached files outside workspace")
    resolved = path.resolve()
    if any(part.casefold() == "workspace" for part in resolved.parts):
        raise ValueError("Path resolves inside workspace")
    return resolved


def open_snapshot(backup: Path) -> sqlite3.Connection:
    uri = f"{offline_path(backup).as_uri()}?mode=ro&immutable=1"
    db = sqlite3.connect(uri, uri=True)
    db.row_factory = sqlite3.Row
    return db


def write_fixture(output: Path, payload: bytes) -> None:
    target = offline_path(output)
    with target.open("xb") as stream:
        stream.write(payload)
    target.chmod(0o400)


@contextmanager
def market_repository(backup: Path) -> Iterator[MarketDataRepository]:
    engine = create_engine(
        "sqlite://", creator=partial(open_snapshot, backup), poolclass=NullPool
    )
    with Session(engine, autoflush=False) as session:
        yield MarketDataRepository(session)
