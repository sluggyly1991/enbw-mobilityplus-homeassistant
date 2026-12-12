"""Charging analytics without Home Assistant dependencies."""

import hashlib
import re
from datetime import datetime
from decimal import Decimal


def total(rows):
    def add(key):
        return float(sum((Decimal(str(r.get(key) or 0)) for r in rows), Decimal(0)))

    energy, cost = add("energy_in_kwh"), add("total_costs_in_eur")
    return {
        "count": len(rows),
        "energy": round(energy, 3),
        "cost": round(cost, 2),
        "blocking": round(add("blocking_fee_costs_in_eur"), 2),
        "discount": round(add("total_discount_in_eur"), 2),
        "price": round(cost / energy, 4) if energy else None,
    }


def station_key(row):
    # A station may contain several EVSEs; group by the provider's address/operator.
    identity = (
        row["operator"].strip().casefold() + "|" + " ".join(row["address"].casefold().split())
    )
    return hashlib.sha256(identity.encode()).hexdigest()[:16]


PERIODS = ("day", "month", "year", "all")
GROUPS = ("auth_type", "plug_type", "operator", "station")


def started_at(row):
    """Parse a session start; a timezone is required for local period grouping."""
    started = datetime.fromisoformat(row["started_at"].replace("Z", "+00:00"))
    if started.tzinfo is None:
        raise ValueError("Charging timestamp must include a timezone")
    return started


def auth_type(row):
    """Authentication used for a session: APP, RFID, AUTOCHARGE or UNKNOWN."""
    identifier = row.get("auth_identifier") or {}
    value = identifier.get("charge_auth_type") if isinstance(identifier, dict) else None
    return str(value).upper() if value else "UNKNOWN"


def period_key(local, period):
    """Bucket label for a local timestamp."""
    if period == "day":
        return local.strftime("%Y-%m-%d")
    if period == "month":
        return local.strftime("%Y-%m")
    if period == "year":
        return local.strftime("%Y")
    if period == "all":
        return "all"
    raise ValueError(f"Unknown period: {period}")


def group_value(row, group_by):
    """Group label for one session."""
    if group_by == "auth_type":
        return auth_type(row)
    if group_by == "plug_type":
        return str(row.get("charge_plug_type") or "UNKNOWN")
    if group_by == "operator":
        return row.get("operator") or "UNKNOWN"
    if group_by == "station":
        return row.get("address") or "UNKNOWN"
    raise ValueError(f"Unknown group_by: {group_by}")


def group_identity(group):
    """Collision-resistant entity key for a group label: readable slug plus digest.

    Slugs alone collide for distinct labels ("A-B" vs "A B", case-only
    differences, non-ASCII labels), and Home Assistant rejects duplicate unique
    IDs, so the exact label is hashed as well.
    """
    text = str(group)
    slug = re.sub(r"[^a-z0-9]+", "_", text.casefold()).strip("_")[:24].strip("_")
    digest = hashlib.sha256(text.encode()).hexdigest()[:8]
    return f"{slug}_{digest}" if slug else digest


def by_auth_type(rows):
    """All-time totals per authentication type, largest energy first."""
    buckets = {}
    for row in rows:
        buckets.setdefault(auth_type(row), []).append(row)
    entries = [{"auth_type": key, **total(value)} for key, value in buckets.items()]
    entries.sort(key=lambda entry: (-entry["energy"], entry["auth_type"]))
    return entries


def auth_type_periods(rows, now, period):
    """Totals per period and authentication type, newest period first."""
    buckets = {}
    for row in rows:
        stamp = period_key(started_at(row).astimezone(now.tzinfo), period)
        buckets.setdefault((stamp, auth_type(row)), []).append(row)
    entries = [
        {"period": stamp, "auth_type": kind, **total(value)}
        for (stamp, kind), value in buckets.items()
    ]
    entries.sort(key=lambda entry: (entry["period"], entry["auth_type"]), reverse=True)
    return entries


def grouped_stats(rows, now, period, group_by):
    """Bounded grouped totals for the `get_stats` service."""
    if period not in PERIODS:
        raise ValueError(f"Unknown period: {period}")
    if group_by not in GROUPS:
        raise ValueError(f"Unknown group_by: {group_by}")
    buckets, per_key = {}, {}
    for row in rows:
        key = group_value(row, group_by)
        stamp = period_key(started_at(row).astimezone(now.tzinfo), period)
        buckets.setdefault((stamp, key), []).append(row)
        per_key.setdefault(key, []).append(row)
    grouped = [
        {"period": stamp, "key": key, **total(value)} for (stamp, key), value in buckets.items()
    ]
    grouped.sort(key=lambda entry: (entry["period"], entry["energy"]), reverse=True)
    keys = [{"key": key, **total(value)} for key, value in per_key.items()]
    keys.sort(key=lambda entry: (-entry["energy"], entry["key"]))
    return {
        "period": period,
        "group_by": group_by,
        "sessions": len(rows),
        "totals": total(rows),
        "buckets": grouped,
        "by_key": keys,
    }


def summarize(history, now):
    rows = history["sessions"]
    months, years, stations = {}, {}, {}
    for row in rows:
        started = datetime.fromisoformat(row["started_at"].replace("Z", "+00:00"))
        if started.tzinfo is None:
            raise ValueError("Charging timestamp must include a timezone")
        local = started.astimezone(now.tzinfo)
        months.setdefault(local.strftime("%Y-%m"), []).append(row)
        years.setdefault(local.strftime("%Y"), []).append(row)
        key = station_key(row)
        if key not in stations:
            stations[key] = {
                "id": key,
                "address": row["address"],
                "operator": row["operator"],
                "latitude": row["location"]["latitude"],
                "longitude": row["location"]["longitude"],
                "evse_ids": set(),
                "rows": [],
            }
        stations[key]["evse_ids"].add(row["evse_id"])
        stations[key]["rows"].append(row)
    result_stations = []
    for station in stations.values():
        station_rows = station.pop("rows")
        station["evse_ids"] = sorted(station["evse_ids"])
        station.update(total(station_rows))
        station["last_visit"] = max(r["started_at"] for r in station_rows)
        result_stations.append(station)
    result_stations.sort(key=lambda s: (-s["count"], s["address"]))
    previous = now.replace(day=1)
    from datetime import timedelta

    previous -= timedelta(days=1)
    latest = rows[0] if rows else None
    return {
        "total": total(rows),
        "month": total(months.get(now.strftime("%Y-%m"), [])),
        "previous_month": total(months.get(previous.strftime("%Y-%m"), [])),
        "year": total(years.get(now.strftime("%Y"), [])),
        "months": [{"month": k, **total(v)} for k, v in sorted(months.items(), reverse=True)],
        "auth_types": by_auth_type(rows),
        "auth_type_months": auth_type_periods(rows, now, "month"),
        "auth_type_years": auth_type_periods(rows, now, "year"),
        "stations": result_stations,
        "station_count": len(result_stations),
        "average_power": round(latest["energy_in_kwh"] * 3600 / latest["duration_in_seconds"], 2)
        if latest and latest["duration_in_seconds"] > 0
        else None,
        "oldest": rows[-1]["started_at"] if rows else None,
    }


def current_period(now, period):
    """Bucket label of the running period (now must be timezone-aware local time)."""
    return period_key(now, period)
