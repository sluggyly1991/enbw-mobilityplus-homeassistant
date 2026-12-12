import importlib.util
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

spec = importlib.util.spec_from_file_location(
    "analytics", Path(__file__).parents[1] / "custom_components/enbw_mobilityplus/analytics.py"
)
a = importlib.util.module_from_spec(spec)
spec.loader.exec_module(a)


def row(start, evse="DE*TEST*1", address="Teststraße 1", energy=10, cost=4):
    return {
        "started_at": start,
        "evse_id": evse,
        "address": address,
        "operator": "EnBW",
        "location": {"latitude": 51.0, "longitude": 7.0},
        "energy_in_kwh": energy,
        "total_costs_in_eur": cost,
        "duration_in_seconds": 1800,
        "blocking_fee_costs_in_eur": 0,
        "total_discount_in_eur": 0,
    }


class AnalyticsTest(unittest.TestCase):
    def run_summary(self, rows, date="2026-11-06T12:00:00"):
        return a.summarize(
            {"sessions": rows},
            datetime.fromisoformat(date).replace(tzinfo=ZoneInfo("Europe/Berlin")),
        )

    def test_local_month_boundary(self):
        s = self.run_summary([row("2026-10-31T23:30:00Z"), row("2026-10-31T22:30:00Z")])
        self.assertEqual(s["month"]["count"], 1)
        self.assertEqual(s["previous_month"]["count"], 1)
        self.assertEqual(s["year"]["count"], 2)

    def test_multiple_evses_same_station(self):
        rows = [row("2026-11-06T10:00:00Z", "A"), row("2026-11-05T10:00:00Z", "B")]
        s = self.run_summary(rows)
        self.assertEqual(s["station_count"], 1)
        self.assertEqual(s["stations"][0]["evse_ids"], ["A", "B"])
        self.assertEqual(s["stations"][0]["cost"], 8)
        self.assertEqual(a.station_key(rows[0]), a.station_key(rows[1]))

    def test_empty(self):
        s = self.run_summary([])
        self.assertEqual(s["month"]["energy"], 0)
        self.assertIsNone(s["month"]["price"])
        self.assertIsNone(s["average_power"])

    def test_weighted_price(self):
        s = self.run_summary(
            [
                row("2026-11-06T10:00:00Z", energy=10, cost=5),
                row("2026-11-05T10:00:00Z", energy=30, cost=9),
            ]
        )
        self.assertEqual(s["month"]["price"], 0.35)
        self.assertEqual(s["average_power"], 20)

    def test_previous_month_january(self):
        s = self.run_summary([row("2025-12-20T12:00:00Z")], date="2026-01-10T12:00:00")
        self.assertEqual(s["previous_month"]["count"], 1)
        self.assertEqual(s["year"]["count"], 0)

    def test_decimal_money(self):
        s = self.run_summary(
            [row("2026-11-06T10:00:00Z", cost=0.1), row("2026-11-05T10:00:00Z", cost=0.2)]
        )
        self.assertEqual(s["total"]["cost"], 0.3)


def auth_row(
    start, auth=None, plug="CCS", operator="EnBW", energy=10, cost=4, address="Teststraße 1"
):
    base = row(start, address=address, energy=energy, cost=cost)
    base["operator"] = operator
    base["charge_plug_type"] = plug
    base["auth_identifier"] = {"charge_auth_type": auth, "charging_card_nr": None, "profile_id": 1}
    return base


class GroupedStatsTest(unittest.TestCase):
    def now(self, date="2026-11-06T12:00:00"):
        return datetime.fromisoformat(date).replace(tzinfo=ZoneInfo("Europe/Berlin"))

    def test_by_auth_type_sorted_by_energy(self):
        rows = [
            auth_row("2026-11-01T10:00:00Z", "APP", energy=5),
            auth_row("2026-11-02T10:00:00Z", "AUTOCHARGE", energy=30),
            auth_row("2026-11-03T10:00:00Z", "RFID", energy=12),
        ]
        self.assertEqual(
            [(e["auth_type"], e["energy"]) for e in a.by_auth_type(rows)],
            [("AUTOCHARGE", 30), ("RFID", 12), ("APP", 5)],
        )

    def test_unknown_and_missing_auth(self):
        rows = [auth_row("2026-11-01T10:00:00Z", None), row("2026-11-02T10:00:00Z")]
        self.assertEqual([e["auth_type"] for e in a.by_auth_type(rows)], ["UNKNOWN"])
        self.assertEqual(a.by_auth_type(rows)[0]["count"], 2)

    def test_auth_type_is_uppercased(self):
        rows = [auth_row("2026-11-01T10:00:00Z", "rfid")]
        self.assertEqual(a.by_auth_type(rows)[0]["auth_type"], "RFID")

    def test_no_double_counting_in_summary(self):
        rows = [
            auth_row("2026-10-31T23:30:00Z", "RFID", energy=10, cost=4),
            auth_row("2026-11-05T10:00:00Z", "APP", energy=20, cost=8),
        ]
        s = a.summarize({"sessions": rows}, self.now())
        self.assertEqual(s["total"]["energy"], 30)
        self.assertEqual(sum(e["energy"] for e in s["auth_types"]), 30)
        self.assertEqual(sum(e["energy"] for e in s["auth_type_months"]), 30)
        self.assertEqual(sum(e["energy"] for e in s["auth_type_years"]), 30)

    def test_period_uses_local_timezone(self):
        rows = [auth_row("2026-10-31T23:30:00Z", "RFID")]
        self.assertEqual(a.auth_type_periods(rows, self.now(), "month")[0]["period"], "2026-11")
        self.assertEqual(a.auth_type_periods(rows, self.now(), "day")[0]["period"], "2026-11-01")

    def test_current_period_labels(self):
        now = self.now()
        self.assertEqual(a.current_period(now, "day"), "2026-11-06")
        self.assertEqual(a.current_period(now, "month"), "2026-11")
        self.assertEqual(a.current_period(now, "year"), "2026")
        self.assertEqual(a.current_period(now, "all"), "all")

    def test_grouped_stats_reconciles_for_every_period(self):
        rows = [
            auth_row("2026-09-20T10:00:00Z", "RFID", energy=10, cost=4),
            auth_row("2026-10-02T10:00:00Z", "APP", plug="TYPE_2", energy=5, cost=3),
            auth_row("2026-11-05T10:00:00Z", "AUTOCHARGE", energy=15, cost=6),
        ]
        for period in a.PERIODS:
            for group_by in a.GROUPS:
                result = a.grouped_stats(rows, self.now(), period, group_by)
                self.assertEqual(result["sessions"], 3)
                self.assertEqual(result["totals"]["energy"], 30)
                self.assertEqual(sum(b["energy"] for b in result["buckets"]), 30)
                self.assertEqual(sum(k["energy"] for k in result["by_key"]), 30)
        month = a.grouped_stats(rows, self.now(), "month", "auth_type")
        self.assertEqual(
            [(b["period"], b["key"]) for b in month["buckets"]],
            [("2026-11", "AUTOCHARGE"), ("2026-10", "APP"), ("2026-09", "RFID")],
        )
        plugs = a.grouped_stats(rows, self.now(), "all", "plug_type")
        self.assertEqual([k["key"] for k in plugs["by_key"]], ["CCS", "TYPE_2"])

    def test_grouped_stats_empty_and_invalid(self):
        empty = a.grouped_stats([], self.now(), "month", "auth_type")
        self.assertEqual((empty["sessions"], empty["buckets"]), (0, []))
        self.assertIsNone(empty["totals"]["price"])
        with self.assertRaises(ValueError):
            a.grouped_stats([], self.now(), "week", "auth_type")
        with self.assertRaises(ValueError):
            a.grouped_stats([], self.now(), "month", "card")

    def test_group_identity_is_distinct_for_similar_labels(self):
        # Slugs alone collapse these pairs; the digest keeps them apart.
        labels = [
            "A-B",
            "A B",
            "a_b",
            "AB",
            "Ladesäule Nord",
            "Ladesaule Nord",
            "Ladesäule-Nord",
            "",
            "UNKNOWN",
            "unknown",
        ]
        identities = [a.group_identity(label) for label in labels]
        self.assertEqual(len(set(identities)), len(labels))
        self.assertEqual(a.group_identity("A-B"), a.group_identity("A-B"))
        self.assertNotEqual(a.group_identity("A-B"), a.group_identity("A B"))

    def test_group_identity_stays_readable_and_bounded(self):
        identity = a.group_identity("A-B Operator")
        self.assertTrue(identity.startswith("a_b_operator_"))
        long_identity = a.group_identity("Operator " * 40)
        self.assertLessEqual(len(long_identity), 24 + 1 + 8)
        self.assertEqual(len(long_identity.rsplit("_", 1)[1]), 8)
