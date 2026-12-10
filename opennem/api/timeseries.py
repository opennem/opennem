"""
Time series schemas and response formatting for OpenNEM API.

This module contains unified schemas and response formatting logic for
time series data across both market and data endpoints.
"""

import logging
from collections.abc import Sequence
from datetime import datetime, timedelta
from operator import itemgetter
from typing import Any

from pydantic import ConfigDict, Field, computed_field, model_validator

from opennem.api.utils import get_api_network_from_code
from opennem.core.grouping import PrimaryGrouping, SecondaryGrouping
from opennem.core.metric import Metric, get_metric_metadata
from opennem.core.time_interval import Interval
from opennem.schema.core import BaseConfig
from opennem.utils.dates import get_today_opennem
from opennem.utils.version import get_version

logger = logging.getLogger("opennem.api.timeseries")


# ---------------------------------------------------------------------------
# Pydantic models — kept for backward compat (used by pollution router).
# The hot-path data/market endpoints bypass these via format_timeseries_response().
# ---------------------------------------------------------------------------


class TimeSeriesResult(BaseConfig):
    """A single time series result (Pydantic model for non-hot-path endpoints)."""

    name: str = Field(
        description="Series identifier — typically `<metric>_<grouping_value>` (e.g. `energy_NSW1`, `price_total`).",
        examples=["energy_NSW1"],
    )
    date_start: datetime = Field(
        description="Inclusive start of the series window (network-local time).",
        examples=["2024-09-01T00:00:00+10:00"],
    )
    date_end: datetime = Field(
        description="Inclusive end of the series window (network-local time).",
        examples=["2024-09-02T00:00:00+10:00"],
    )
    columns: dict[str, str | bool | int | list[float] | list[int]] = Field(
        default_factory=dict,
        description=(
            "Labels describing this series — region, fueltech, renewable flag, etc. Keys depend on the requested groupings."
        ),
        examples=[{"region": "NSW1", "fueltech_group": "renewable"}],
    )
    data: list[tuple[datetime, float | None]] = Field(
        description="Ordered list of `[timestamp, value]` pairs. `value` is `null` for intervals with no data.",
        examples=[[["2024-09-01T00:00:00+10:00", 1234.56], ["2024-09-01T01:00:00+10:00", None]]],
    )

    model_config = ConfigDict(arbitrary_types_allowed=True)

    @model_validator(mode="before")
    def cast_columns_to_booleans(cls, values):
        if "columns" in values and isinstance(values["columns"], dict):
            columns = values["columns"]
            for key, value in columns.items():
                if isinstance(value, str):
                    lower_value = value.lower()
                    if lower_value in ("true", "false"):
                        columns[key] = lower_value == "true"
        return values


class TimeSeries(BaseConfig):
    """Time series data container (Pydantic model for non-hot-path endpoints)."""

    network_code: str = Field(
        description="Network identifier — see `/networks` for valid codes.",
        examples=["NEM"],
    )
    metric: Metric = Field(
        description="The metric this series carries (`energy`, `power`, `price`, etc.).",
        examples=["energy"],
    )
    unit: str = Field(
        default="",
        description="Unit of measurement for the metric (`MW`, `MWh`, `AUD/MWh`, …). Auto-derived from `metric` when omitted.",
        examples=["MWh"],
    )
    interval: Interval = Field(
        description="Bucket size used to aggregate the underlying samples.",
        examples=["1h"],
    )
    date_start: datetime = Field(
        description="Inclusive start of the requested window (network-local time).",
        examples=["2024-09-01T00:00:00+10:00"],
    )
    date_end: datetime = Field(
        description="Inclusive end of the requested window (network-local time).",
        examples=["2024-09-02T00:00:00+10:00"],
    )
    groupings: list[str] = Field(
        default_factory=list,
        description=(
            "Ordered list of grouping dimensions applied "
            "(e.g. `['network_region', 'fueltech_group']`). Empty when no grouping was requested."
        ),
        examples=[["network_region", "fueltech_group"]],
    )
    results: list[TimeSeriesResult] = Field(
        description="One entry per unique grouping combination — each carries its own labels and data points.",
    )
    forecast_run_time: datetime | None = Field(
        default=None,
        description=(
            "Forecast metrics only: when the newest forecast run behind these values was issued "
            "(network-local time). Absent for actual metrics."
        ),
        examples=["2026-10-06T10:30:00+10:00"],
    )

    @computed_field(  # type: ignore[prop-decorator]
        description="Network's fixed UTC offset as an ISO-8601 string (e.g. `+10:00` for NEM, `+08:00` for WEM).",
        examples=["+10:00"],
    )
    @property
    def network_timezone_offset(self) -> str:
        return get_api_network_from_code(self.network_code).get_offset_string()

    @model_validator(mode="after")
    def set_unit_from_metric(self) -> "TimeSeries":
        if not self.unit:
            self.unit = get_metric_metadata(self.metric).unit
        return self


# Type alias for metrics that can be either market or data metrics
type MetricType = Metric

# Grouping enum value → row dict key
_GROUPING_COL = {
    SecondaryGrouping.RENEWABLE: "renewable",
    SecondaryGrouping.FUELTECH: "fueltech",
    SecondaryGrouping.FUELTECH_GROUP: "fueltech_group",
    SecondaryGrouping.STATUS: "status",
}

# Grouping enum value → labels dict key (same for most, but explicit)
_GROUPING_LABEL = {
    SecondaryGrouping.RENEWABLE: "renewable",
    SecondaryGrouping.FUELTECH: "fueltech",
    SecondaryGrouping.FUELTECH_GROUP: "fueltech_group",
    SecondaryGrouping.STATUS: "status",
}


def _build_label_key_and_labels(
    row: dict[str, Any],
    primary_grouping: PrimaryGrouping,
    secondary_groupings: Sequence[SecondaryGrouping] | None,
    facility_code: str | list[str] | None,
) -> tuple[str, dict[str, Any]]:
    """Build the group key string and labels dict for a row."""
    if facility_code:
        key = str(row["unit_code"])
        return key, {"unit_code": key}

    parts: list[str] = []
    labels: dict[str, Any] = {}

    if primary_grouping == PrimaryGrouping.NETWORK_REGION:
        parts.append(row["network_region"])
        labels["region"] = row["network_region"]

    if secondary_groupings:
        for g in secondary_groupings:
            col = _GROUPING_COL[g]
            parts.append(str(row[col]))
            labels[_GROUPING_LABEL[g]] = row[col]

    return ("|".join(parts) if parts else "total"), labels


# Intervals with a constant width, where the next bucket is a pure offset from the last.
_FIXED_INTERVAL_STEP = {
    Interval.INTERVAL: timedelta(minutes=5),
    Interval.HALF_HOUR: timedelta(minutes=30),
    Interval.HOUR: timedelta(hours=1),
    Interval.DAY: timedelta(days=1),
    Interval.WEEK: timedelta(days=7),
}

# Calendar intervals have no constant width, but every bucket start is month-aligned, so the
# next one is a whole number of months on from the last.
_CALENDAR_INTERVAL_MONTHS = {
    Interval.MONTH: 1,
    Interval.QUARTER: 3,
    Interval.SEASON: 3,
    Interval.YEAR: 12,
    Interval.FINANCIAL_YEAR: 12,
}


def _add_months(ts: datetime, months: int) -> datetime:
    """Advance a month-aligned bucket start by whole months."""
    month_index = ts.month - 1 + months
    return ts.replace(year=ts.year + month_index // 12, month=month_index % 12 + 1)


def _expected_buckets(interval: Interval, first: datetime, last: datetime) -> list[datetime]:
    """Every bucket that should sit between `first` and `last` inclusive."""
    step = _FIXED_INTERVAL_STEP.get(interval)
    months = _CALENDAR_INTERVAL_MONTHS.get(interval)

    if step is None and months is None:
        return []

    buckets: list[datetime] = []
    ts = first

    while ts <= last:
        buckets.append(ts)
        ts = ts + step if step is not None else _add_months(ts, months)  # type: ignore[arg-type]

    return buckets


def _fill_interior_gaps(grouped: dict[str, dict[str, Any]], interval: Interval) -> None:
    """Insert explicit `(bucket, None)` points for interior buckets a series is missing.

    A series that carries no row for a bucket inside its own lifetime is reporting "no data",
    which is a different fact from "ran and generated nothing" (an explicit 0). Omitting the
    point leaves a consumer unable to tell the two apart, or to tell either from
    not-yet-commissioned. Only the interior is filled — nothing is invented before a unit's
    first reading or after its last, so commissioning and retirement edges stay untouched (#615).
    """
    for g in grouped.values():
        data = g["data"]

        if len(data) < 2:
            continue

        expected = _expected_buckets(interval, data[0][0], data[-1][0])

        if len(expected) == len(data):
            continue

        present = {ts for ts, _ in data}
        data.extend((ts, None) for ts in expected if ts not in present)
        data.sort(key=lambda x: x[0])


def format_timeseries_response(
    network: str,
    metrics: Sequence[MetricType],
    interval: Interval,
    primary_grouping: PrimaryGrouping,
    secondary_groupings: Sequence[SecondaryGrouping] | None,
    results: Sequence[dict[str, Any]],
    facility_code: str | list[str] | None = None,
) -> list[dict[str, Any]]:
    """
    Format time series query results into plain dicts ready for meteorjson serialization.

    Returns list of TimeSeries-shaped dicts, one per metric.
    """
    network_obj = get_api_network_from_code(network)
    tz_offset = network_obj.get_fixed_offset()
    tz_offset_str = network_obj.get_offset_string()

    # Pre-convert all interval values to tz-aware datetimes once
    for row in results:
        iv = row["interval"]
        if isinstance(iv, datetime):
            row["interval"] = iv.replace(tzinfo=tz_offset)
        else:
            row["interval"] = datetime.combine(iv, datetime.min.time(), tzinfo=tz_offset)

    timeseries_list: list[dict[str, Any]] = []

    for metric in metrics:
        metric_name = metric.value.lower()
        meta = get_metric_metadata(metric)

        # --- group rows ---
        grouped: dict[str, dict[str, Any]] = {}

        for row in results:
            label_key, labels = _build_label_key_and_labels(row, primary_grouping, secondary_groupings, facility_code)

            if label_key not in grouped:
                grouped[label_key] = {
                    "name": f"{metric_name}_{label_key}",
                    "columns": labels,
                    "data": [],
                }

            value = None
            if metric_name in row and row[metric_name] is not None:
                value = float(row[metric_name])
            elif metric_name not in row:
                logger.warning(f"Metric '{metric_name}' not in row. Keys: {list(row.keys())}")

            grouped[label_key]["data"].append((row["interval"], value))

        # sort + filter empty
        for g in grouped.values():
            g["data"].sort(key=lambda x: x[0])

        grouped = {k: v for k, v in grouped.items() if v["data"]}

        if not grouped:
            logger.warning(f"No grouped results for metric {metric_name}")
            continue

        _fill_interior_gaps(grouped, interval)

        # date range from actual data
        all_ts = [ts for g in grouped.values() for ts, _ in g["data"]]
        date_start = min(all_ts)
        date_end = max(all_ts)

        # build groupings list
        groupings: list[str] = []
        if secondary_groupings:
            groupings = [primary_grouping.value] + [g.value.lower() for g in secondary_groupings]

        # build result dicts (no Pydantic)
        result_dicts = []
        for g in grouped.values():
            # convert (datetime, value) tuples to [iso_string, value] for JSON
            data_out = [[ts.isoformat(), v] for ts, v in g["data"]]
            result_dicts.append(
                {
                    "name": g["name"],
                    "date_start": date_start.isoformat(),
                    "date_end": date_end.isoformat(),
                    "columns": g["columns"],
                    "data": data_out,
                }
            )

        timeseries_list.append(
            {
                "network_code": network,
                "metric": metric_name,
                "unit": meta.unit,
                "interval": interval.value,
                "date_start": date_start.isoformat(),
                "date_end": date_end.isoformat(),
                "groupings": groupings,
                "results": result_dicts,
                "network_timezone_offset": tz_offset_str,
            }
        )

    return timeseries_list


def build_timeseries_response(timeseries_list: list[dict[str, Any]]) -> dict[str, Any]:
    """
    Build a plain dict payload for the API response.
    Returned directly from FastAPI endpoints — avoids Pydantic
    serialization while remaining compatible with @cache.
    """
    return {
        "version": get_version(),
        "created_at": get_today_opennem().isoformat(),
        "success": True,
        "data": timeseries_list,
    }


def format_timeseries_rows(
    column_names: Sequence[str],
    rows: Sequence[Sequence[Any]],
    *,
    network: str,
    metrics: Sequence[MetricType],
    interval: Interval,
    primary_grouping: PrimaryGrouping,
    secondary_groupings: Sequence[SecondaryGrouping] | None,
    facility_code: str | list[str] | None = None,
) -> list[dict[str, Any]]:
    """Columnar fast path of `format_timeseries_response` (byte-identical output, #732).

    Reads row tuples by column position (no per-row dict), groups all metrics in one pass,
    resolves each distinct group key to its label once, and formats each distinct interval
    once. Pure and CPU-bound: safe to run via asyncio.to_thread.
    """
    network_obj = get_api_network_from_code(network)
    tz_offset = network_obj.get_fixed_offset()
    tz_offset_str = network_obj.get_offset_string()

    col_idx = {name: i for i, name in enumerate(column_names)}
    interval_idx = col_idx["interval"]

    key_cols: list[str] = []
    if facility_code:
        key_cols = ["unit_code"]
    else:
        if primary_grouping == PrimaryGrouping.NETWORK_REGION:
            key_cols.append("network_region")
        if secondary_groupings:
            key_cols.extend(_GROUPING_COL[g] for g in secondary_groupings)
    key_idx = [col_idx[c] for c in key_cols]

    metric_names = [m.value.lower() for m in metrics]
    metric_idx = [col_idx.get(n) for n in metric_names]
    if rows:
        for name, idx in zip(metric_names, metric_idx, strict=True):
            if idx is None:
                logger.warning(f"Metric '{name}' not in row. Keys: {list(column_names)}")

    # distinct raw interval -> aware datetime; aware datetime -> iso string
    ts_cache: dict[Any, datetime] = {}
    iso_cache: dict[datetime, str] = {}
    # raw key tuple -> label_key; label_key -> labels (first row wins, as before)
    label_key_cache: dict[tuple[Any, ...], str] = {}
    labels_by_key: dict[str, dict[str, Any]] = {}

    group_ts: dict[str, list[datetime]] = {}
    group_vals: list[dict[str, list[float | None]]] = [{} for _ in metrics]

    for row in rows:
        iv = row[interval_idx]
        ts = ts_cache.get(iv)
        if ts is None:
            if isinstance(iv, datetime):
                ts = iv.replace(tzinfo=tz_offset)
            else:
                ts = datetime.combine(iv, datetime.min.time(), tzinfo=tz_offset)
            ts_cache[iv] = ts
            iso_cache[ts] = ts.isoformat()

        raw_key = tuple([row[i] for i in key_idx])
        label_key = label_key_cache.get(raw_key)
        if label_key is None:
            row_map = dict(zip(key_cols, raw_key, strict=True))
            label_key, labels = _build_label_key_and_labels(row_map, primary_grouping, secondary_groupings, facility_code)
            label_key_cache[raw_key] = label_key
            if label_key not in labels_by_key:
                labels_by_key[label_key] = labels

        ts_list = group_ts.get(label_key)
        if ts_list is None:
            ts_list = group_ts[label_key] = []
            for gv in group_vals:
                gv[label_key] = []
        ts_list.append(ts)

        for gv, idx in zip(group_vals, metric_idx, strict=True):
            v = None if idx is None else row[idx]
            gv[label_key].append(None if v is None else float(v))

    timeseries_list: list[dict[str, Any]] = []
    first_ts = itemgetter(0)

    for metric, metric_name, gv in zip(metrics, metric_names, group_vals, strict=True):
        meta = get_metric_metadata(metric)

        grouped: dict[str, dict[str, Any]] = {}
        for label_key, ts_list in group_ts.items():
            data = list(zip(ts_list, gv[label_key], strict=True))
            data.sort(key=first_ts)
            grouped[label_key] = {
                "name": f"{metric_name}_{label_key}",
                "columns": dict(labels_by_key[label_key]),
                "data": data,
            }

        if not grouped:
            logger.warning(f"No grouped results for metric {metric_name}")
            continue

        _fill_interior_gaps(grouped, interval)

        date_start = min(g["data"][0][0] for g in grouped.values())
        date_end = max(g["data"][-1][0] for g in grouped.values())
        date_start_iso = date_start.isoformat()
        date_end_iso = date_end.isoformat()

        groupings: list[str] = []
        if secondary_groupings:
            groupings = [primary_grouping.value] + [g.value.lower() for g in secondary_groupings]

        result_dicts = [
            {
                "name": g["name"],
                "date_start": date_start_iso,
                "date_end": date_end_iso,
                "columns": g["columns"],
                "data": [[iso_cache.get(ts) or ts.isoformat(), v] for ts, v in g["data"]],
            }
            for g in grouped.values()
        ]

        timeseries_list.append(
            {
                "network_code": network,
                "metric": metric_name,
                "unit": meta.unit,
                "interval": interval.value,
                "date_start": date_start_iso,
                "date_end": date_end_iso,
                "groupings": groupings,
                "results": result_dicts,
                "network_timezone_offset": tz_offset_str,
            }
        )

    return timeseries_list


def _series_has_gap(interval: Interval, first: datetime, last: datetime, n: int) -> bool:
    """Same test as `_fill_interior_gaps`: does the series hold fewer points than its span?"""
    step = _FIXED_INTERVAL_STEP.get(interval)
    if step is not None:
        return (last - first) // step + 1 != n
    return len(_expected_buckets(interval, first, last)) != n


def format_timeseries_columnar(
    column_names: Sequence[str],
    rows: Sequence[Sequence[Any]],
    *,
    network: str,
    metrics: Sequence[MetricType],
    interval: Interval,
    primary_grouping: PrimaryGrouping,
    secondary_groupings: Sequence[SecondaryGrouping] | None,
) -> list[dict[str, Any]]:
    """Assemble the response from series rows built by `get_timeseries_query(columnar=True)` (#740).

    Each row is one series: its key column values, a sorted array of final ISO timestamp
    strings (`ts`), then one value array per metric, all in series order. Output is identical
    to `format_timeseries_rows` on the equivalent per-interval rows. Pure and CPU-bound.
    """
    tz_offset_str = get_api_network_from_code(network).get_offset_string()

    col_idx = {name: i for i, name in enumerate(column_names)}
    ts_idx = col_idx["ts"]
    key_cols = list(column_names[:ts_idx])
    key_idx = list(range(len(key_cols)))
    metric_names = [m.value.lower() for m in metrics]
    metric_idx = [col_idx[n] for n in metric_names]

    # series label per row; row order is the series order the row path produces
    labels_by_key: dict[str, dict[str, Any]] = {}
    series_keys: list[str] = []
    for row in rows:
        row_map = {key_cols[i]: row[i] for i in key_idx}
        label_key, labels = _build_label_key_and_labels(row_map, primary_grouping, secondary_groupings, None)
        if label_key in labels_by_key:
            raise ValueError(f"duplicate series key {label_key!r}")
        labels_by_key[label_key] = labels
        series_keys.append(label_key)

    # interior gaps: only series whose span holds fewer points than the grid are rewritten
    gap_fixes: dict[int, tuple[list[str], dict[int, list[float | None]]]] = {}
    for ri, row in enumerate(rows):
        ts_list = row[ts_idx]
        n = len(ts_list)
        if n < 2:
            continue
        if not _series_has_gap(interval, datetime.fromisoformat(ts_list[0]), datetime.fromisoformat(ts_list[-1]), n):
            continue
        parsed = [datetime.fromisoformat(t) for t in ts_list]
        # one shared grid for every metric: fill on the first, then align the rest to it
        base = {"k": {"data": [(t, i) for i, t in enumerate(parsed)]}}
        _fill_interior_gaps(base, interval)
        filled = base["k"]["data"]
        new_ts = [t.isoformat() for t, _ in filled]
        index = [i for _, i in filled]
        vals: dict[int, list[float | None]] = {}
        for mi in set(metric_idx):
            src = row[mi]
            vals[mi] = [None if i is None else src[i] for i in index]
        gap_fixes[ri] = (new_ts, vals)

    def _ts(ri: int) -> list[str]:
        return gap_fixes[ri][0] if ri in gap_fixes else rows[ri][ts_idx]

    if not rows:
        logger.warning("No grouped results for any metric")
        return []

    date_start_iso = min(_ts(ri)[0] for ri in range(len(rows)))
    date_end_iso = max(_ts(ri)[-1] for ri in range(len(rows)))

    groupings: list[str] = []
    if secondary_groupings:
        groupings = [primary_grouping.value] + [g.value.lower() for g in secondary_groupings]

    timeseries_list: list[dict[str, Any]] = []
    for metric, metric_name, mi in zip(metrics, metric_names, metric_idx, strict=True):
        meta = get_metric_metadata(metric)
        result_dicts = []
        for ri, row in enumerate(rows):
            if ri in gap_fixes:
                ts_list, series_vals = _ts(ri), gap_fixes[ri][1][mi]
            else:
                ts_list, series_vals = row[ts_idx], row[mi]
            label_key = series_keys[ri]
            result_dicts.append(
                {
                    "name": f"{metric_name}_{label_key}",
                    "date_start": date_start_iso,
                    "date_end": date_end_iso,
                    "columns": dict(labels_by_key[label_key]),
                    "data": list(zip(ts_list, series_vals, strict=True)),  # tuples encode as JSON arrays
                }
            )

        timeseries_list.append(
            {
                "network_code": network,
                "metric": metric_name,
                "unit": meta.unit,
                "interval": interval.value,
                "date_start": date_start_iso,
                "date_end": date_end_iso,
                "groupings": groupings,
                "results": result_dicts,
                "network_timezone_offset": tz_offset_str,
            }
        )

    return timeseries_list


def columnar_to_timeseries_response(
    column_names: Sequence[str],
    rows: Sequence[Sequence[Any]],
    *,
    network: str,
    metrics: Sequence[MetricType],
    interval: Interval,
    primary_grouping: PrimaryGrouping,
    secondary_groupings: Sequence[SecondaryGrouping] | None,
) -> dict[str, Any]:
    """Series rows to the full response payload. Pure and CPU-bound: run via asyncio.to_thread."""
    return build_timeseries_response(
        format_timeseries_columnar(
            column_names,
            rows,
            network=network,
            metrics=metrics,
            interval=interval,
            primary_grouping=primary_grouping,
            secondary_groupings=secondary_groupings,
        )
    )


def rows_to_timeseries_list(
    column_names: Sequence[str],
    rows: Sequence[Sequence[Any]],
    *,
    network: str,
    metrics: Sequence[MetricType],
    interval: Interval,
    primary_grouping: PrimaryGrouping,
    secondary_groupings: Sequence[SecondaryGrouping] | None,
    facility_code: str | list[str] | None = None,
) -> list[dict[str, Any]]:
    """Row tuples to formatted timeseries dicts. Pure and CPU-bound: run via asyncio.to_thread."""
    return format_timeseries_rows(
        column_names,
        rows,
        network=network,
        metrics=metrics,
        interval=interval,
        primary_grouping=primary_grouping,
        secondary_groupings=secondary_groupings,
        facility_code=facility_code,
    )


def rows_to_timeseries_response(
    column_names: Sequence[str],
    rows: Sequence[Sequence[Any]],
    *,
    network: str,
    metrics: Sequence[MetricType],
    interval: Interval,
    primary_grouping: PrimaryGrouping,
    secondary_groupings: Sequence[SecondaryGrouping] | None,
    facility_code: str | list[str] | None = None,
) -> dict[str, Any]:
    """Row tuples to the full response payload. Pure and CPU-bound: run via asyncio.to_thread."""
    return build_timeseries_response(
        rows_to_timeseries_list(
            column_names,
            rows,
            network=network,
            metrics=metrics,
            interval=interval,
            primary_grouping=primary_grouping,
            secondary_groupings=secondary_groupings,
            facility_code=facility_code,
        )
    )
