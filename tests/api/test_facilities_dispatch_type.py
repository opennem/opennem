"""Dispatch type filtering on GET /v4/facilities/."""

from collections.abc import Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from fastapi_cache import FastAPICache

from opennem.api.facilities.router import router
from opennem.api.security import get_current_user
from opennem.db.models.opennem import Facility, Unit


@pytest.fixture
def facilities_client() -> Iterator[TestClient]:
    def unit(code: str, fueltech: str, dispatch: str, status: str = "operating") -> Unit:
        return Unit(code=code, fueltech_id=fueltech, dispatch_type=dispatch, status_id=status, approved=True)

    mixed = Facility(code="MIX", name="Mixed", network_id="NEM", network_region="NSW1")
    mixed.units = [
        unit("PUMP", "pumps", "LOAD"),
        unit("OLD", "pumps", "LOAD", "retired"),
        unit("BATT", "battery", "BIDIRECTIONAL"),
        unit("GEN", "hydro", "GENERATOR"),
    ]
    wind = Facility(code="WIND", name="Wind", network_id="NEM", network_region="NSW1")
    wind.units = [unit("W1", "wind", "GENERATOR")]

    result = MagicMock()
    result.scalars.return_value.all.return_value = [mixed, wind]
    app = FastAPI()
    app.include_router(router, prefix="/v4/facilities")
    app.dependency_overrides[get_current_user] = lambda: None
    with (
        patch("opennem.api.facilities.router.get_read_session") as session,
        patch.object(FastAPICache, "get_enable", return_value=False),
    ):
        session.return_value.__aenter__.return_value.execute = AsyncMock(return_value=result)
        with TestClient(app) as client:
            yield client


def test_omitted_dispatch_type_keeps_all_units(facilities_client: TestClient) -> None:
    response = facilities_client.get("/v4/facilities/")
    assert response.status_code == 200
    assert [u["code"] for f in response.json()["data"] for u in f["units"]] == ["BATT", "GEN", "OLD", "PUMP", "W1"]


def test_dispatch_type_filters_units_and_drops_empty_facilities(facilities_client: TestClient) -> None:
    response = facilities_client.get("/v4/facilities/?dispatch_type=LOAD")
    assert response.status_code == 200
    body = response.json()
    assert body["total_records"] == 1
    assert [f["code"] for f in body["data"]] == ["MIX"]
    assert [u["code"] for u in body["data"][0]["units"]] == ["OLD", "PUMP"]


def test_multiple_dispatch_types_combine_with_status(facilities_client: TestClient) -> None:
    response = facilities_client.get("/v4/facilities/?dispatch_type=LOAD&dispatch_type=BIDIRECTIONAL&status_id=operating")
    assert response.status_code == 200
    assert [u["code"] for f in response.json()["data"] for u in f["units"]] == ["BATT", "PUMP"]


def test_dispatch_type_no_matching_units(facilities_client: TestClient) -> None:
    response = facilities_client.get("/v4/facilities/?dispatch_type=GENERATOR&status_id=retired")
    assert response.status_code == 404
    assert "dispatch_type=[GENERATOR]" in response.json()["detail"]


def test_unknown_dispatch_type(facilities_client: TestClient) -> None:
    assert facilities_client.get("/v4/facilities/?dispatch_type=UNKNOWN").status_code == 422
