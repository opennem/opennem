"""
Facilities API Router

Handles facility and unit data queries and responses.
"""

import logging
from typing import Annotated

from fastapi import APIRouter, HTTPException, Query
from fastapi_versionizer import api_version
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from opennem.api.cache_keys import tiered_key_builder
from opennem.api.facilities.schema import APIV4FacilityResponseSchema, FacilityResponseSchema, UnitResponseSchema
from opennem.api.facilities.utils import unit_specificity_from_string
from opennem.api.response_cache import cached_json
from opennem.api.schema import std_error_responses
from opennem.api.security import authenticated_user
from opennem.db import get_read_session
from opennem.db.models.opennem import Facility, FuelTech, Unit
from opennem.schema.unit import UnitDispatchType, UnitFueltechGroupType, UnitFueltechType, UnitStatusType

router = APIRouter()
logger = logging.getLogger("opennem.api.facilities")

# a unit is considered commissioning while its maximum observed generation is at or
# below this proportion of its capacity. Mirrors the OpenElectricity website rule.
_COMMISSIONING_CAPACITY_THRESHOLD = 0.9


def _unit_effective_status(unit: Unit) -> str:
    """The unit status as served by the API.

    `commissioning` is a derived status: a unit that is operating but has not yet
    demonstrated near-full output (max observed generation <= 90% of capacity).
    It is never stored in the database or CMS. Units with no observed generation
    yet remain `operating` — no data is not evidence of commissioning.
    """
    if unit.status_id != UnitStatusType.operating.value:
        return str(unit.status_id)

    capacity = unit.capacity_maximum or unit.capacity_registered

    if unit.max_generation and capacity:
        if float(unit.max_generation) / float(capacity) <= _COMMISSIONING_CAPACITY_THRESHOLD:
            return UnitStatusType.commissioning.value

    return str(unit.status_id)


@api_version(major=4)
@router.get(
    path="/",
    response_model=APIV4FacilityResponseSchema,
    response_model_exclude_none=True,
    response_model_exclude_unset=False,
    responses=std_error_responses(include_404=False),
    tags=["Facilities"],
    description="Get all facilities and their associated units",
)
@cached_json(
    expire=60 * 15, key_builder=tiered_key_builder, return_type=APIV4FacilityResponseSchema, exclude_none=True
)  # 15 minute cache on facility endpoints
async def get_facilities(
    user: authenticated_user,
    facility_code: Annotated[
        list[str] | None,
        Query(description="Filter to one or more facility codes (e.g. `BAYSW`).", examples=[["BAYSW"]]),
    ] = None,
    status_id: Annotated[
        list[UnitStatusType] | None,
        Query(
            description=(
                "Filter by unit operational status. Multi-value: `?status_id=operating&status_id=committed`. "
                "`commissioning` is derived: operating units whose maximum observed generation is <=90% of capacity. "
                "Such units report `status_id=commissioning` and are excluded from `operating` filters."
            ),
            examples=[["operating"]],
        ),
    ] = None,
    fueltech_id: Annotated[
        list[UnitFueltechType] | None,
        Query(
            description="Filter by unit fueltech (e.g. `coal_black`, `solar_utility`, `wind`).",
            examples=[["solar_utility", "wind"]],
        ),
    ] = None,
    fueltech_group_id: Annotated[
        list[UnitFueltechGroupType] | None,
        Query(
            description="Filter by fueltech group (e.g. `coal`, `renewable`).",
            examples=[["renewable"]],
        ),
    ] = None,
    network_id: Annotated[
        list[str] | None,
        Query(description="Filter to one or more network codes — see `/networks`.", examples=[["NEM"]]),
    ] = None,
    network_region: Annotated[
        str | None,
        Query(description="Filter to a network region (price zone).", examples=["NSW1"]),
    ] = None,
    dispatch_type: Annotated[
        list[UnitDispatchType] | None,
        Query(
            description=(
                "Filter units by dispatch type. Repeat the parameter to match any of the specified types, "
                "e.g. `?dispatch_type=LOAD&dispatch_type=BIDIRECTIONAL`."
            ),
            examples=[["LOAD"]],
        ),
    ] = None,
) -> APIV4FacilityResponseSchema:
    """
    Get all facilities and their associated units.

    Excludes:
    - Unapproved facilities and units
    - Units that are interconnectors
    - Units with fueltech_id of solar_rooftop, imports or exports

    Filters:
    - facility_code: Filter by one or more facility codes
    - status_id: Filter by one or more unit statuses (operating, commissioning, committed, retired).
      commissioning is derived at the API layer: operating units whose maximum observed
      generation is <=90% of capacity report status_id=commissioning
    - fueltech_id: Filter by one or more unit fuel technology types
    - network_id: Filter by one or more network codes
    - network_region: Filter by network region
    - dispatch_type: Filter by one or more unit dispatch types

    Returns:
        FacilitiesResponse: List of facilities and their units sorted by facility name
    """
    async with get_read_session() as session:
        # Build base query for facilities
        stmt = (
            select(Facility)
            .options(selectinload(Facility.units))
            .where(
                Facility.approved == True,  # noqa: E712
            )
        )

        # If fueltech_group_id is provided, we need to join through Unit and FuelTech tables
        if fueltech_group_id:
            fueltech_group_values = [f.value for f in fueltech_group_id]
            stmt = (
                stmt.join(Unit, Unit.station_id == Facility.id)
                .join(FuelTech, Unit.fueltech_id == FuelTech.code)
                .where(FuelTech.fueltech_group_id.in_(fueltech_group_values))
                .distinct()
            )

        # Add network filters if provided
        if network_id:
            stmt = stmt.where(Facility.network_id.in_(network_id))
        if network_region:
            stmt = stmt.where(Facility.network_region == network_region)
        if facility_code:
            stmt = stmt.where(Facility.code.in_(facility_code))

        stmt = stmt.order_by(Facility.code)
        result = await session.execute(stmt)
        facilities = result.scalars().all()

        # Convert enum lists to value lists for comparison
        status_values = [s.value for s in status_id] if status_id else None
        dispatch_values = {d.value for d in dispatch_type} if dispatch_type else None
        fueltech_values = [f.value for f in fueltech_id] if fueltech_id else None
        fueltech_group_values = [f.value for f in fueltech_group_id] if fueltech_group_id else None

        # Get fueltech to group mapping if we need to filter by group in memory
        fueltech_groups = {}
        if fueltech_group_values:
            ft_result = await session.execute(select(FuelTech))
            for ft in ft_result.scalars().all():
                if str(ft.fueltech_group_id):
                    fueltech_groups[ft.code] = ft.fueltech_group_id

        # Filter facilities and units based on criteria
        filtered_facilities = []
        for facility in facilities:
            # Filter units
            filtered_units = [
                unit
                for unit in sorted(facility.units, key=lambda u: str(u.code))
                if (
                    unit.approved
                    and not unit.interconnector
                    and unit.fueltech_id not in ["solar_rooftop", "imports", "exports"]
                    and (status_values is None or _unit_effective_status(unit) in status_values)
                    and (dispatch_values is None or unit.dispatch_type in dispatch_values)
                    and (fueltech_values is None or unit.fueltech_id in fueltech_values)
                    and (
                        fueltech_group_values is None
                        or (unit.fueltech_id and fueltech_groups.get(unit.fueltech_id) in fueltech_group_values)
                    )
                )
            ]

            # Only include facility if it has valid units after filtering
            if filtered_units:
                # Extract location coordinates if available
                location_dict = None
                if facility.location is not None:
                    try:
                        from geoalchemy2.shape import to_shape

                        point_shape = to_shape(facility.location)  # type: ignore
                        coords = list(point_shape.coords)[0]
                        location_dict = {"lat": coords[1], "lng": coords[0]}
                    except Exception as e:
                        logger.debug(f"Failed to parse location for {facility.code}: {e}")

                # Extract boundary polygon as GeoJSON if available
                boundary_dict = None
                if facility.boundary is not None:
                    try:
                        from geoalchemy2.shape import to_shape
                        from shapely.geometry import mapping

                        boundary_shape = to_shape(facility.boundary)  # type: ignore
                        boundary_dict = mapping(boundary_shape)
                    except Exception as e:
                        logger.debug(f"Failed to parse boundary for {facility.code}: {e}")

                # Create unit response objects from filtered units
                unit_responses = []

                for unit in filtered_units:
                    unit_response_schema = UnitResponseSchema(
                        code=str(unit.code),
                        code_display=unit.code_display,
                        fueltech_id=UnitFueltechType(unit.fueltech_id),
                        status_id=UnitStatusType(_unit_effective_status(unit)),
                    )

                    if unit.capacity_registered:
                        unit_response_schema.capacity_registered = unit.capacity_registered
                    if unit.capacity_maximum:
                        unit_response_schema.capacity_maximum = unit.capacity_maximum
                    if unit.capacity_storage:
                        unit_response_schema.capacity_storage = unit.capacity_storage
                    if unit.emissions_factor_co2:
                        unit_response_schema.emissions_factor_co2 = unit.emissions_factor_co2
                    if unit.data_first_seen:
                        unit_response_schema.data_first_seen = unit.data_first_seen
                    if unit.data_last_seen:
                        unit_response_schema.data_last_seen = unit.data_last_seen
                    if unit.dispatch_type:
                        unit_response_schema.dispatch_type = UnitDispatchType(unit.dispatch_type)
                    if unit.commencement_date:
                        unit_response_schema.commencement_date = unit.commencement_date
                    if unit.closure_date:
                        unit_response_schema.closure_date = unit.closure_date
                    if unit.expected_operation_date:
                        unit_response_schema.expected_operation_date = unit.expected_operation_date
                    if unit.expected_closure_date:
                        unit_response_schema.expected_closure_date = unit.expected_closure_date
                    if unit.construction_start_date:
                        unit_response_schema.construction_start_date = unit.construction_start_date
                    if unit.project_approval_date:
                        unit_response_schema.project_approval_date = unit.project_approval_date
                    if unit.project_approval_lodgement_date:
                        unit_response_schema.project_lodgement_date = unit.project_approval_lodgement_date
                    if unit.commencement_date_specificity:
                        unit_response_schema.commencement_date_specificity = unit_specificity_from_string(
                            unit.commencement_date_specificity
                        )
                    if unit.closure_date_specificity:
                        unit_response_schema.closure_date_specificity = unit_specificity_from_string(
                            unit.closure_date_specificity
                        )
                    if unit.expected_operation_date_specificity:
                        unit_response_schema.expected_operation_date_specificity = unit_specificity_from_string(
                            unit.expected_operation_date_specificity
                        )
                    if unit.expected_closure_date_specificity:
                        unit_response_schema.expected_closure_date_specificity = unit_specificity_from_string(
                            unit.expected_closure_date_specificity
                        )
                    if unit.construction_start_date_specificity:
                        unit_response_schema.construction_start_date_specificity = unit_specificity_from_string(
                            unit.construction_start_date_specificity
                        )
                    if unit.project_approval_date_specificity:
                        unit_response_schema.project_approval_date_specificity = unit_specificity_from_string(
                            unit.project_approval_date_specificity
                        )
                    if unit.cms_created_at:
                        unit_response_schema.created_at = unit.cms_created_at
                    if unit.cms_updated_at:
                        unit_response_schema.updated_at = unit.cms_updated_at

                    # max generation fields
                    if unit.max_generation:
                        unit_response_schema.max_generation = unit.max_generation
                    if unit.max_generation_interval:
                        unit_response_schema.max_generation_interval = unit.max_generation_interval

                    unit_responses.append(unit_response_schema)

                facility_response = FacilityResponseSchema(
                    code=facility.code,
                    code_display=facility.code_display,
                    name=facility.name,
                    network_id=facility.network_id,
                    network_region=facility.network_region,
                    description=facility.description,
                    npi_id=facility.npi_id,
                    osm_way_id=facility.osm_way_id,
                    location=location_dict,
                    boundary=boundary_dict,
                    units=unit_responses,
                    created_at=facility.cms_created_at,
                    updated_at=facility.cms_updated_at,
                )
                filtered_facilities.append(facility_response)

        # Return 404 if no facilities match the filters
        if not filtered_facilities:
            filter_desc = ", ".join(
                filter_str
                for filter_str in [
                    f"facility_codes=[{','.join(facility_code)}]" if facility_code else None,
                    f"network_ids=[{','.join(network_id)}]" if network_id else None,
                    f"network_region={network_region}" if network_region else None,
                    f"status_ids=[{','.join(str(s) for s in status_id)}]" if status_id else None,
                    f"dispatch_type=[{','.join(d.value for d in dispatch_type)}]" if dispatch_type else None,
                    f"fueltech_ids=[{','.join(str(f) for f in fueltech_id)}]" if fueltech_id else None,
                    f"fueltech_group_ids=[{','.join(str(g) for g in fueltech_group_id)}]" if fueltech_group_id else None,
                ]
                if filter_str is not None
            )
            raise HTTPException(
                status_code=404,
                detail=f"No facilities found matching filters: {filter_desc}",
            )

        # Sort facilities by name (code as tiebreak) before returning
        filtered_facilities.sort(key=lambda x: (x.name.lower(), x.code))

        return APIV4FacilityResponseSchema(success=True, data=filtered_facilities, total_records=len(filtered_facilities))
