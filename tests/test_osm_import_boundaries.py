"""Shared OSM targets should be visible without blocking legitimate co-location (#638)."""

import importlib.util
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import create_engine


@pytest.fixture
def importer(monkeypatch: pytest.MonkeyPatch) -> Iterator[ModuleType]:
    path = Path(__file__).parents[1] / "bin" / "osm-import-boundaries.py"
    spec = importlib.util.spec_from_file_location("osm_import_boundaries", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    # Exercise the actual selection query without PostGIS or an OSM connection.
    with create_engine("sqlite://").connect() as db:
        db.exec_driver_sql("CREATE TABLE facilities (code TEXT, name TEXT, osm_way_id TEXT, boundary TEXT)")
        db.exec_driver_sql(
            "INSERT INTO facilities VALUES (?, ?, ?, ?)",
            [
                ("WEST", "West", "-42", None),
                ("EAST", "East", "-42", "existing"),
                ("NORTH", "North", "-42", None),
                ("WAY", "Way", "42", None),
                ("OLD", "Old", "30", "existing"),
                ("OTHER", "Other", "30", "existing"),
            ],
        )
        read_session = MagicMock()
        read_session.return_value.__aenter__.return_value.execute = AsyncMock(side_effect=db.execute)
        monkeypatch.setattr(module, "get_read_session", read_session)
        monkeypatch.setattr(module, "get_write_session", MagicMock())
        monkeypatch.setattr(module, "get_osm_geom", AsyncMock(return_value="polygon"))
        monkeypatch.setattr(module, "time", MagicMock())
        yield module


@pytest.mark.asyncio
async def test_dry_run_warns_once_per_pending_target(importer: ModuleType, capsys: pytest.CaptureFixture[str]) -> None:
    await importer.import_osm_boundaries()

    output = capsys.readouterr().out
    assert output.count("WARNING") == 1
    assert "osm_way_id -42 is shared by EAST, NORTH, WEST." in output
    assert "Need to fetch: 3" in output
    importer.get_osm_geom.assert_not_awaited()
    importer.get_write_session.assert_not_called()


@pytest.mark.asyncio
async def test_single_facility_sees_all_holders_but_only_imports_itself(
    importer: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    await importer.import_osm_boundaries(dry_run=False, facility_code="WEST")

    output = capsys.readouterr().out
    assert "Need to fetch: 1" in output
    assert "osm_way_id -42 is shared by EAST, NORTH, WEST." in output
    importer.get_osm_geom.assert_awaited_once_with("-42")
    session = importer.get_write_session.return_value.__aenter__.return_value
    session.execute.assert_awaited_once()
    assert "WEST" in session.execute.await_args.args[0].compile().params.values()
    session.commit.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["WAY", "EAST", "MISSING"])
async def test_no_warning_for_distinct_way_or_nothing_to_fetch(
    importer: ModuleType, capsys: pytest.CaptureFixture[str], code: str
) -> None:
    await importer.import_osm_boundaries(facility_code=code)
    assert "WARNING" not in capsys.readouterr().out
