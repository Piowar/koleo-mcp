"""Testy narzędzi MCP KOLEO. Nie otwierają przeglądarki i nie tworzą zamówień: przeglądarka jest atrapą."""
from unittest.mock import MagicMock
import contextlib
import asyncio
import sys
import tempfile
import unittest
from contextlib import asynccontextmanager
from decimal import Decimal
from pathlib import Path
from unittest.mock import AsyncMock, patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import os, tempfile as _tmp
os.environ["KOLEJ_PREFERENCES"] = os.path.join(_tmp.mkdtemp(), "preferences.json")  # testy nie czytają profilu użytkownika
import server

CID = "11111111-2222-5333-9444-555555555555"
REQUEST = dict(connection_id=CID, origin="Poznań Główny", destination="Wrocław Główny",
               date_iso="2027-05-14", time_local="12:10", max_total_pln="48,50",
               seat_side="window", coach_layout="open_plan", fare="student", seat_mode="preference")
SUMMARY = {"status": "read", "total_pln": "48.50", "origin": "Poznań Główny", "destination": "Wrocław Główny",
           "date_iso": "2027-05-14", "time_local": "12:10", "passengers": 1, "fare": "student", "class_number": 2,
           "seats": [{"coach": "7", "seat": "52", "coach_layout": "open_plan", "seat_side": "window"}]}
ROWS = [{"href": f"/connection/{CID}", "day": [2027, 5, 14], "text": "12:10\n14:55\n2h 44min\nBezpośrednie\nIC\nKup bilet\n48,50 zł"},
        {"href": "/connection/55555555-4444-5333-9222-111111111111", "day": [2027, 5, 14],
         "text": "19:12\n22:23\n3h 10min\n1 przesiadka\nIC\nIC\nKup bilet\n47,20 zł"}]


class FakePage:
    url = "about:blank"

    async def evaluate(self, script, *a):
        return ROWS

    async def inner_text(self, selector):
        return "120,00 zł\nPKP Poznań"

    async def wait_for_function(self, *a, **k):
        return None


def fake_use(page):
    @asynccontextmanager
    async def use():
        yield page
    return use


class Tools(unittest.IsolatedAsyncioTestCase):
    async def test_search_runs_in_background_and_filters(self):
        with patch.object(server.SESSION, "use", fake_use(FakePage())), patch.object(server.SESSION, "open", AsyncMock()) as op:
            r = await server.koleo_search("Poznań Główny", "Wrocław Główny", "2027-05-14", "12:00", sort="price")
            self.assertEqual(r["status"], "read")
            self.assertEqual([c["price_pln"] for c in r["connections"]], ["47.20", "48.50"])
            self.assertEqual(r["session"], "logged_in")
            self.assertTrue(op.call_args.args[1].endswith("/rozklad-pkp/poznan-glowny/wroclaw-glowny/14-05-2027_12:00"))
            r = await server.koleo_search("Poznań Główny", "Wrocław Główny", "2027-05-14", "12:00", max_total_pln="48,00")
            self.assertEqual(len(r["connections"]), 1)
            with self.assertRaises(ValueError):
                await server.koleo_search("Poznań Główny", "Wrocław Główny", "2027-05-14", "12:00", limit=0)

    def test_links_and_validation(self):
        r = server.koleo_link("Sopot", "Poznań Główny", "2026-12-21", "17:00")
        self.assertEqual(r["url"], "https://koleo.pl/rozklad-pkp/sopot/poznan-glowny/21-12-2026_17:00")
        for args in [("../profil", "Sopot", "2026-12-21", "17:00"), ("Łódź", "Sopot", "2026-02-31", "17:00"),
                     ("Łódź", "lodz", "2026-12-21", "17:00"), ("Łódź", "Sopot", "2026-12-21", "24:00")]:
            with self.assertRaises(ValueError):
                server.koleo_link(*args)
        self.assertEqual(server.trip_url(CID), f"https://koleo.pl/connection/{CID}")
        with self.assertRaises(ValueError):
            server.trip_url("https://example.com")

    def test_help_and_rail_dispatch(self):
        self.assertEqual(server.koleo_help()["saldo"], "https://koleo.pl/my/finances")

        async def fake(name, args):
            return {"wynik": "ok"}
        with patch.object(server, "upstream", fake):
            self.assertEqual(asyncio.run(server.rail_read("find_stops", {"query": "Sopot"}))["wynik"], "ok")
            for bad in (("purchase", {}), ("find_stops", {"email": "jan@example.com"})):
                with self.assertRaises(ValueError):
                    asyncio.run(server.rail_read(*bad))


class Summary(unittest.TestCase):
    def setUp(self):
        self.r = server.checkout_plan(REQUEST)[1]

    def test_matches(self):
        out = server.compare_summary(self.r, SUMMARY)
        self.assertTrue(out["matches_checked_fields"], out)

    def test_detects_differences(self):
        for change, expected in [({"total_pln": "48.51"}, "total_pln"), ({"fare": "normal"}, "fare"),
                                 ({"time_local": "19:12"}, "time_local"), ({"destination": "Gdynia"}, "destination"),
                                 ({"seats": [{**SUMMARY["seats"][0], "seat_side": "aisle"}]}, "seat_side"),
                                 ({"seats": [{**SUMMARY["seats"][0], "coach_layout": "compartment"}]}, "coach_layout"),
                                 ({"class_number": 1}, "class_number")]:
            out = server.compare_summary(self.r, {**SUMMARY, **change})
            self.assertIn(expected, out["differences"], (change, out))
            self.assertFalse(out["matches_checked_fields"])

    def test_missing_class_is_not_guessed(self):
        out = server.compare_summary(self.r, {**SUMMARY, "class_number": None})
        self.assertIn("class_number", out["unverified"])
        self.assertTrue(server.compare_summary(self.r, {**SUMMARY, "class_number": None}, observed_class=2)["matches_checked_fields"])
        self.assertIn("class_conflict", server.compare_summary(self.r, SUMMARY, observed_class=1)["differences"])

    def test_two_seats_and_adjacent(self):
        two = {**SUMMARY, "passengers": 2, "seats": [SUMMARY["seats"][0], {**SUMMARY["seats"][0], "seat": "36"}]}
        r2 = server.checkout_plan({**REQUEST, "passengers": 2, "max_total_pln": "60"})[1]
        self.assertTrue(server.compare_summary(r2, {**two, "total_pln": "51.88"})["matches_checked_fields"])
        self.assertIn("seats", server.compare_summary(r2, {**two, "seats": [two["seats"][0], two["seats"][0]]})["differences"])
        adj = server.checkout_plan({**REQUEST, "passengers": 2, "seat_mode": "adjacent", "coach": "7", "seat": "52",
                                    "max_total_pln": "60"})[1]
        self.assertIn("verify_adjacency_on_map", server.compare_summary(adj, {**two, "total_pln": "51.88"})["unverified"])


class Groups(unittest.TestCase):
    """Zakup dla kilku osób, ulgi i rodzaje wagonów."""

    def test_names_set_passenger_count(self):
        r = server.checkout_plan({**REQUEST, "passenger_names": ["Anna", "Jan"], "max_total_pln": "60"})[1]
        self.assertEqual((r["passengers"], r["passenger_names"]), (2, ["Anna", "Jan"]))
        with self.assertRaises(ValueError):
            server.checkout_plan({**REQUEST, "passengers": 3, "passenger_names": ["Anna", "Jan"]})
        with self.assertRaises(ValueError):
            server.checkout_plan({**REQUEST, "passenger_names": ["Anna; DROP"]})

    def test_seat_lists(self):
        two = {**REQUEST, "passengers": 2, "max_total_pln": "60", "seat_mode": "specific"}
        r = server.checkout_plan({**two, "seats": [{"coach": "7", "seat": "52"}, {"coach": "7", "seat": "53"}]})[1]
        self.assertEqual([(x["coach"], x["seat"]) for x in r["seats"]], [("7", "52"), ("7", "53")])
        for bad in ({"seats": [{"coach": "7", "seat": "52"}]},                      # za mało miejsc
                    {"seats": [{"coach": "7", "seat": "52"}, {"coach": "7", "seat": "52"}]},  # powtórzone
                    {"seat_mode": "preference", "seats": [{"coach": "7", "seat": "52"}, {"coach": "7", "seat": "53"}]},
                    {}):                                                              # tryb specific bez numerów
            with self.assertRaises(ValueError, msg=bad):
                server.checkout_plan({**two, **bad})
        self.assertEqual(server.checkout_plan({**REQUEST, "seat_mode": "specific", "coach": "7", "seat": "52"})[1]["seats"],
                         [{"coach": "7", "seat": "52"}])

    def test_group_summary_with_range_seats(self):
        r = server.checkout_plan({**REQUEST, "passengers": 2, "max_total_pln": "90"})[1]
        data = {**SUMMARY, "passengers": 2, "total_pln": "88.00", "fares": [{"count": 2, "label": "Student 51%", "fare": "student"}],
                "seats": [{"coach": "7", "seat": "85", "coach_layout": "open_plan", "seat_side": "window"},
                          {"coach": "7", "seat": "86", "coach_layout": "open_plan", "seat_side": "window"}]}
        self.assertTrue(server.compare_summary(r, data)["matches_checked_fields"])
        mixed = {**data, "fare": "mixed"}
        self.assertIn("fare", server.compare_summary(r, mixed)["differences"])
        self.assertTrue(server.compare_summary({**r, "fare": "any"}, mixed)["matches_checked_fields"])

    def test_special_coach_cannot_be_verified_from_summary(self):
        r = server.checkout_plan({**REQUEST, "coach_layout": "quiet"})[1]
        out = server.compare_summary(r, SUMMARY)
        self.assertIn("coach_layout_quiet", out["unverified"])
        self.assertFalse(out["matches_checked_fields"])
        self.assertIn("coach_layout", server.compare_summary(r, {**SUMMARY, "seats": [{**SUMMARY["seats"][0], "coach_layout": "compartment"}]})["differences"])

    def test_side_and_layout_are_warnings_when_seats_were_picked(self):
        r = server.checkout_plan({**REQUEST, "seat_mode": "map"})[1]
        out = server.compare_summary(r, {**SUMMARY, "seats": [{**SUMMARY["seats"][0], "seat_side": "aisle"}]})
        self.assertEqual((out["differences"], out["warnings"]), ([], ["seat_side"]))
        self.assertTrue(out["matches_checked_fields"])

    def test_train_without_reservation_needs_no_seat_or_class(self):
        r = server.checkout_plan({**REQUEST, "fare": "any", "max_total_pln": "10", "coach_layout": "any", "seat_side": "any"})[1]
        data = {"status": "read", "total_pln": "7.74", "origin": "Poznań Główny", "destination": "Wrocław Główny",
                "date_iso": "2027-05-14", "time_local": "12:10", "passengers": 1, "fare": None, "seats": [],
                "seat_selection": False, "class_number": None}
        out = server.compare_summary(r, data)
        self.assertTrue(out["matches_checked_fields"], out)
        asked = server.checkout_plan({**REQUEST, "fare": "any", "max_total_pln": "10", "seat_mode": "specific", "coach": "3", "seat": "4"})[1]
        self.assertIn("seats_requested_but_train_has_no_reservation", server.compare_summary(asked, data)["differences"])

    def test_icon_hint_never_confirms_class(self):
        r = server.checkout_plan(REQUEST)[1]
        out = server.compare_summary(r, {**SUMMARY, "class_number": None, "class_icon_hint": 2})
        self.assertIn("class_number", out["unverified"])
        self.assertFalse(out["matches_checked_fields"])
        out = server.compare_summary(r, {**SUMMARY, "class_number": None, "class_icon_hint": 1})
        self.assertEqual((out["warnings"], "class_number" in out["unverified"]), (["class_icon_differs"], True))

    def test_first_class_fare_difference_comes_with_a_note(self):
        r = server.checkout_plan({**REQUEST, "class_number": 1, "max_total_pln": "300"})[1]
        out = server.compare_summary(r, {**SUMMARY, "class_number": 1, "total_pln": "204.61", "fare": "normal"})
        self.assertIn("fare", out["differences"])
        self.assertTrue(out["notes"])
        self.assertFalse(out["matches_checked_fields"])
        same = server.compare_summary(r, {**SUMMARY, "class_number": 1})
        self.assertEqual(same["notes"], [])

    def test_class_conflict_between_steps_is_a_difference(self):
        r = server.checkout_plan(REQUEST)[1]
        self.assertIn("class_conflict", server.compare_summary(r, {**SUMMARY, "class_conflict": True})["differences"])


class Extras(unittest.TestCase):
    """Rower, pies i bagaż ponadwymiarowy."""

    def check(self, request_extra, data_extra):
        r = server.checkout_plan({**REQUEST, **request_extra})[1]
        return server.compare_summary(r, {**SUMMARY, **data_extra})

    def test_counts_default_to_zero_and_cannot_exceed_passengers(self):
        r = server.checkout_plan(REQUEST)[1]
        self.assertEqual((r.get("bikes"), r.get("dogs"), r.get("luggage")), (0, 0, 0))
        self.assertEqual(server.checkout_plan({**REQUEST, "bikes": 1})[1]["bikes"], 1)
        with self.assertRaises(ValueError):
            server.checkout_plan({**REQUEST, "bikes": 2})
        two = {**REQUEST, "passenger_names": ["Anna", "Jan"], "dogs": 2, "max_total_pln": "90"}
        self.assertEqual(server.checkout_plan(two)[1]["dogs"], 2)

    def test_summary_without_confirmation_leaves_extras_unverified(self):
        out = self.check({"bikes": 1}, {})
        self.assertIn("extras", out["unverified"])
        self.assertFalse(out["matches_checked_fields"])

    def test_confirmed_extras_match_or_differ(self):
        shown = {"extras": {"bikes": 1, "dogs": 0, "luggage": 0}}
        self.assertTrue(self.check({"bikes": 1}, shown)["matches_checked_fields"])
        self.assertIn("extras", self.check({}, shown)["differences"])
        self.assertIn("extras", self.check({"bikes": 1}, {"extras_conflict": True})["differences"])


class Payment(unittest.IsolatedAsyncioTestCase):
    """Płatność: tylko z Konta KOLEO, dwa kroki, jednorazowy token, kwota potwierdzona przez użytkownika."""

    def setUp(self):
        server.PENDING.clear()
        self.page = FakePage()
        self.stack = []
        patches = [patch.object(server.SESSION, "use", fake_use(self.page)),
                   patch.object(server, "profile", return_value=server.Preferences(pay_from_balance=True)),
                   patch.object(server.flow, "read_summary", AsyncMock(return_value=SUMMARY)),
                   patch.object(server.flow, "payment_state", AsyncMock(return_value={"balance_available": True, "methods": ["koleowallet"]})),
                   patch.object(server.flow, "read_balance", AsyncMock(return_value="120.00")),
                   patch.object(server.flow, "pay_from_balance", AsyncMock(return_value={"status": "paid", "paid": True}))]
        self.mocks = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)
        self.pay = self.mocks[-1]

    async def prepare(self, **extra):
        return await server.koleo_prepare_payment(REQUEST, **extra)

    async def test_disabled_by_default(self):
        with patch.object(server, "profile", return_value=server.Preferences()):
            self.assertEqual((await self.prepare())["status"], "pay_disabled")
            with self.assertRaises(ValueError):
                await server.koleo_pay_from_balance("x", "48.50")
        self.pay.assert_not_called()

    async def test_ready_then_pay_once(self):
        r = await self.prepare(observed_class=None)
        self.assertEqual(r["status"], "ready", r)
        self.assertEqual((r["preview"]["total_pln"], r["balance_pln"]), ("48.50", "120.00"))
        out = await server.koleo_pay_from_balance(r["token"], "48,50")
        self.assertTrue(out["paid"])
        self.pay.assert_awaited_once()
        with self.assertRaises(ValueError):  # token jednorazowy
            await server.koleo_pay_from_balance(r["token"], "48,50")
        self.pay.assert_awaited_once()

    async def test_preview_shows_extras(self):
        summary = {**SUMMARY, "extras": {"bikes": 1, "dogs": 0, "luggage": 0}}
        with patch.object(server.flow, "read_summary", AsyncMock(return_value=summary)):
            r = await server.koleo_prepare_payment({**REQUEST, "bikes": 1})
        self.assertEqual((r["status"], r["preview"]["extras"]), ("ready", summary["extras"]))

    async def test_extras_changed_after_preview_are_not_paid(self):
        dog = {**SUMMARY, "extras": {"bikes": 0, "dogs": 1, "luggage": 0}}
        luggage = {**dog, "extras": {"bikes": 0, "dogs": 0, "luggage": 1}}  # ta sama kwota, inny dodatek
        with patch.object(server.flow, "read_summary", AsyncMock(side_effect=[dog, luggage])):
            r = await server.koleo_prepare_payment({**REQUEST, "dogs": 1})
            out = await server.koleo_pay_from_balance(r["token"], r["preview"]["total_pln"])
        self.assertEqual((out["status"], out["paid"]), ("changed", False))
        self.pay.assert_not_awaited()

    async def test_trip_changed_after_preview_is_not_paid(self):
        other = {"origin": "Gniezno", "destination": "Legnica", "date_iso": "2027-03-03",
                 "time_local": "19:12", "class_number": 1}
        for field, value in other.items():  # ta sama kwota i miejsce, inny przejazd
            with self.subTest(field=field):
                with patch.object(server.flow, "read_summary",
                                  AsyncMock(side_effect=[SUMMARY, {**SUMMARY, field: value}])):
                    r = await self.prepare()
                    out = await server.koleo_pay_from_balance(r["token"], r["preview"]["total_pln"])
                self.assertEqual((out["status"], out["paid"]), ("changed", False))
        self.pay.assert_not_awaited()

    async def test_order_or_confirmation_changed_after_preview_is_not_paid(self):
        base = {**SUMMARY, "extras": {"bikes": 0, "dogs": 1, "luggage": 0}, "extras_source": "summary"}
        changes = {"class_conflict": {**base, "class_conflict": True},  # ikona klasy przestała się zgadzać
                   "extras_source": {**base, "extras_source": "options_step"},  # dodatki zniknęły z Podsumowania
                   "order": base}  # inne zamówienie, wszystko inne takie samo
        for name, fresh in changes.items():
            with self.subTest(name):
                self.page.url = "https://koleo.pl/summary/1"
                with patch.object(server.flow, "read_summary", AsyncMock(side_effect=[base, fresh])):
                    r = await server.koleo_prepare_payment({**REQUEST, "dogs": 1})
                    if name == "order":
                        self.page.url = "https://koleo.pl/summary/2"
                    out = await server.koleo_pay_from_balance(r["token"], r["preview"]["total_pln"])
                self.assertEqual((out["status"], out["paid"]), ("changed", False))
        self.pay.assert_not_awaited()

    async def test_wrong_amount_does_not_pay_and_burns_token(self):
        r = await self.prepare()
        with self.assertRaises(ValueError):
            await server.koleo_pay_from_balance(r["token"], "48.49")
        self.pay.assert_not_called()
        with self.assertRaises(ValueError):
            await server.koleo_pay_from_balance(r["token"], "48.50")

    async def test_balance_and_method_guards(self):
        self.mocks[4].return_value = "48.49"
        self.assertEqual((await self.prepare())["status"], "insufficient_balance")
        self.mocks[4].return_value = None
        self.assertEqual((await self.prepare())["status"], "insufficient_balance")
        self.mocks[4].return_value = "120.00"
        self.mocks[3].return_value = {"balance_available": False}
        self.assertEqual((await self.prepare())["status"], "balance_method_missing")
        self.assertEqual(server.PENDING, {})

    async def test_not_ready_when_summary_differs(self):
        self.mocks[2].return_value = {**SUMMARY, "total_pln": "60.00"}
        r = await self.prepare()
        self.assertEqual(r["status"], "not_ready")
        self.assertIn("total_pln", r["differences"])
        self.assertNotIn("token", r)

    async def test_summary_changes_after_prepare(self):
        r = await self.prepare()
        self.mocks[2].return_value = {**SUMMARY, "seats": [{**SUMMARY["seats"][0], "seat": "40"}]}
        out = await server.koleo_pay_from_balance(r["token"], "48.50")
        self.assertEqual((out["status"], out["paid"]), ("changed", False))
        self.pay.assert_not_called()

    async def test_expired_token(self):
        r = await self.prepare()
        server.PENDING[r["token"]]["expires"] = 0
        with self.assertRaises(ValueError):
            await server.koleo_pay_from_balance(r["token"], "48.50")
        self.pay.assert_not_called()

    async def test_open_summary_needs_explicit_confirmation(self):
        with self.assertRaises(ValueError):
            await server.koleo_open_summary(REQUEST)


class TicketOperations(unittest.IsolatedAsyncioTestCase):
    """Zwrot i inne zmiany na biletach: potwierdzenia, jednorazowy token, brak zapisu bez zgody."""

    def setUp(self):
        server.REFUND_PENDING.clear()
        snap = {"status": "read", "ticket_id": "123456789", "price_pln": "48.50", "fee_pln": "7.28", "refund_pln": "41.22",
                "deadline": "14 maja, 12:05", "ticket": {"route": "A - B"}}
        patches = [patch.object(server.flow, "refund_snapshot", AsyncMock(return_value=snap)),
                   patch.object(server.flow, "refund_execute", AsyncMock(return_value={"status": "refunded", "refunded": True}))]
        self.snapshot, self.execute = [p.start() for p in patches]
        for p in patches:
            self.addCleanup(p.stop)

    async def test_preview_never_executes(self):
        out = await server.koleo_refund_preview("123456789")
        self.assertEqual((out["executed"], out["refund_pln"]), (False, "41.22"))
        self.execute.assert_not_called()

    async def test_refund_needs_exact_amount_and_token_is_single_use(self):
        token = (await server.koleo_refund_preview("123456789"))["token"]
        with self.assertRaises(ValueError):
            await server.koleo_refund_ticket(token, "48.50")  # cena zamiast kwoty zwrotu
        self.execute.assert_not_called()
        with self.assertRaises(ValueError):  # token spalony po błędnej kwocie
            await server.koleo_refund_ticket(token, "41.22")
        token = (await server.koleo_refund_preview("123456789"))["token"]
        out = await server.koleo_refund_ticket(token, "41,22")
        self.assertTrue(out["refunded"])
        self.execute.assert_awaited_once()
        self.assertEqual(self.execute.await_args.args[1], "123456789")
        with self.assertRaises(ValueError):
            await server.koleo_refund_ticket(token, "41.22")
        self.execute.assert_awaited_once()

    async def test_expired_and_unknown_tokens(self):
        token = (await server.koleo_refund_preview("123456789"))["token"]
        server.REFUND_PENDING[token]["expires"] = 0
        for bad in (token, "nieistnieje"):
            with self.assertRaises(ValueError):
                await server.koleo_refund_ticket(bad, "41.22")
        self.execute.assert_not_called()

    async def test_failed_preview_gives_no_token(self):
        self.snapshot.return_value = {"status": "action_unavailable"}
        out = await server.koleo_refund_preview("1")
        self.assertNotIn("token", out)
        self.assertEqual(server.REFUND_PENDING, {})

    async def test_names_and_invoice_default_to_preview(self):
        with patch.object(server, "STATE_FILE", Path(__file__)), \
             patch.object(server.flow, "change_names", AsyncMock(return_value={"status": "preview"})) as names, \
             patch.object(server.flow, "issue_invoice", AsyncMock(return_value={"status": "preview"})) as invoice:
            await server.koleo_change_ticket_names("1", [server.PersonName(first_name="Anna", last_name="Nowak")])
            self.assertFalse(names.await_args.args[3])
            await server.koleo_change_ticket_names("1", [server.PersonName(first_name="Anna", last_name="Nowak")], confirm_change=True)
            self.assertTrue(names.await_args.args[3])
            await server.koleo_ticket_invoice("1")
            self.assertFalse(invoice.await_args.args[2])
            await server.koleo_ticket_invoice("1", confirm_issue="tak")  # tylko dokładnie True
            self.assertFalse(invoice.await_args.args[2])
            await server.koleo_ticket_invoice("1", confirm_issue=True)
            self.assertTrue(invoice.await_args.args[2])


class Preferences(unittest.TestCase):
    def test_editable_and_isolated(self):
        with tempfile.TemporaryDirectory() as td, patch.object(server, "prefs_path", return_value=Path(td) / "preferences.json"):
            self.assertEqual(server.get_preferences()["fare"], "normal")
            self.assertFalse(server.get_preferences()["pay_from_balance"])
            server.set_preferences(fare="normal", coach_position="rear", pay_from_balance=True)
            got = server.get_preferences()
            self.assertEqual((got["fare"], got["coach_position"], got["seat_side"], got["pay_from_balance"]),
                             ("normal", "rear", "any", True))
            server.set_preferences(reset=True)
            self.assertEqual((server.get_preferences()["fare"], server.get_preferences()["pay_from_balance"]), ("normal", False))

    def test_remember_wagon_per_segment(self):
        with tempfile.TemporaryDirectory() as td, patch.object(server, "prefs_path", return_value=Path(td) / "preferences.json"):
            self.assertIsNone(server.wagon_note()["saved"])
            r = server.wagon_note("save", "IC 12345 · 14.05 · Poznań–Wrocław", "9", ["9", "6", "2"], "verified")
            self.assertEqual(r["saved"]["position"], "front")
            self.assertFalse(server.wagon_note()["saved"]["reservation_verified"])


class PreferenceDefaults(unittest.TestCase):
    def plan(self, prefs, **request):
        with patch.object(server, "profile", return_value=server.Preferences(**prefs)):
            base = {k: v for k, v in REQUEST.items() if k not in server.Preferences.model_fields and k != "passengers"}
            return server.checkout_plan({**base, **request})[1]

    PREFS = dict(passenger_names=["Ala", "Ola"], class_number=1, seat_mode="preference", bikes=2, dogs=1, ticket_view="code")

    def test_omitted_fields_come_from_preferences(self):
        r = self.plan(self.PREFS)
        self.assertEqual((r["passenger_names"], r["passengers"], r["class_number"], r["seat_mode"], r["bikes"], r["dogs"], r["luggage"]),
                         (["Ala", "Ola"], 2, 1, "preference", 2, 1, 0))

    def test_explicit_request_wins(self):
        r = self.plan(self.PREFS, passenger_names=["Ela"], class_number=2, seat_mode="map", bikes=0, dogs=0)
        self.assertEqual((r["passenger_names"], r["passengers"], r["class_number"], r["seat_mode"], r["bikes"], r["dogs"]),
                         (["Ela"], 1, 2, "map", 0, 0))

    def test_defaults_never_break_a_request(self):
        r = self.plan(self.PREFS, passengers=1)  # inna liczba osób niż w preferencjach
        self.assertEqual((r["passenger_names"], r["passengers"], r["bikes"]), (None, 1, 1))
        r = self.plan(self.PREFS, seats=[{"coach": "7", "seat": "52"}, {"coach": "7", "seat": "53"}])
        self.assertEqual(r["seat_mode"], "map")

    def test_set_clear_and_validate(self):
        with tempfile.TemporaryDirectory() as td, patch.object(server, "prefs_path", return_value=Path(td) / "preferences.json"):
            got = server.set_preferences(passenger_names=["Ala"], class_number=1, seat_mode="preference", bikes=1,
                                         dogs=0, luggage=1, ticket_view="code")
            self.assertEqual((got["passenger_names"], got["class_number"], got["bikes"], got["ticket_view"]), (["Ala"], 1, 1, "code"))
            self.assertIsNone(server.set_preferences(passenger_names=[])["passenger_names"])
            for bad in ({"passenger_names": ["<x>"]}, {"bikes": 7}, {"seat_mode": "specific"}):
                with self.assertRaises(ValueError):
                    server.set_preferences(**bad)


class PreferredTicketView(unittest.IsolatedAsyncioTestCase):
    async def test_view_comes_from_preferences_unless_given(self):
        seen = AsyncMock(return_value={"status": "no_code"})
        with patch.object(server, "profile", return_value=server.Preferences(ticket_view="code")), \
             patch.object(server.flow, "ticket_codes", seen), patch.object(server, "STATE_FILE", Path(__file__)):
            await server.koleo_show_ticket("5")
            await server.koleo_show_ticket("5", "ticket")
        self.assertEqual([c.args[2] for c in seen.call_args_list], ["code", "ticket"])


class PreferenceReview(unittest.TestCase):
    base = {k: v for k, v in REQUEST.items() if k not in server.Preferences.model_fields and k != "passengers"}

    def plan(self, prefs, **request):
        with patch.object(server, "profile", return_value=server.Preferences(**prefs)):
            return server.checkout_plan({**self.base, **request})[1]

    def test_started_purchase_keeps_its_defaults(self):
        server.STARTED_PREFS.clear()
        with patch.object(server, "profile", return_value=server.Preferences(seat_mode="preference", passenger_names=["Ala"])):
            server.remember_prefs(self.base["connection_id"])
        later = self.plan(dict(passenger_names=["Ola"]))
        server.STARTED_PREFS.clear()
        self.assertEqual((later["seat_mode"], later["passenger_names"]), ("preference", ["Ala"]))

    def test_other_passengers_than_ordered_are_a_difference(self):
        r = self.plan({}, passenger_names=["Ola"])
        data = {**SUMMARY, "names_requested": ["Ala"]}
        self.assertIn("passengers", server.compare_summary(r, data)["differences"])

    def test_explicit_values_are_not_replaced(self):
        prefs = dict(passenger_names=["Ala", "Ola"])
        self.assertIsNone(self.plan(prefs, passenger_names=None)["passenger_names"])
        with self.assertRaises(ValueError):
            self.plan({}, passengers=1, passenger_names=["Ala", "Ola"])

    def test_returned_plan_can_be_sent_back(self):
        first = self.plan({})
        self.assertIsNone(first["seats"] or None)
        server.checkout_plan(first)


class PreferenceReviewTwo(unittest.IsolatedAsyncioTestCase):
    base = PreferenceReview.base

    def test_order_without_names_does_not_match_named_request(self):
        with patch.object(server, "profile", return_value=server.Preferences()):
            r = server.checkout_plan({**self.base, "passenger_names": ["Ala"]})[1]
        self.assertIn("passengers", server.compare_summary(r, {**SUMMARY, "names_requested": None})["differences"])

    async def test_failed_start_keeps_the_earlier_snapshot(self):
        cid = self.base["connection_id"]
        server.STARTED_PREFS.clear()
        server.STARTED_PREFS[cid] = server.Preferences(seat_mode="preference")
        with patch.object(server, "profile", return_value=server.Preferences()), \
             patch.object(server, "STATE_FILE", Path("/nie/ma")):
            await server.koleo_start_checkout(server.Purchase(**self.base))
            with self.assertRaises(ValueError):
                await server.koleo_start_checkout(server.Purchase(**self.base, passengers=1, passenger_names=["A", "B"]))
        kept = server.STARTED_PREFS.pop(cid)
        self.assertEqual(kept.seat_mode, "preference")

    def test_seat_plan_uses_the_position_from_the_start(self):
        server.STARTED_PREFS.clear()
        server.STARTED_PREFS[self.base["connection_id"]] = server.Preferences()
        with patch.object(server, "profile", return_value=server.Preferences(coach_position="front")):
            out = server.choose_plan("auto", request=server.Purchase(**self.base))
        server.STARTED_PREFS.clear()
        self.assertEqual(out["preferences"]["coach_position"], "any")

    def test_values_are_clean_and_pdf_is_not_a_default(self):
        self.assertEqual(server.Preferences(passenger_names=[" Ala "]).passenger_names, ["Ala"])
        for bad in ({"passenger_names": ["  "]}, {"ticket_view": "pdf"}):
            with self.assertRaises(ValueError):
                server.Preferences(**bad)
        for bad in (False, 0, "", {}):
            with self.assertRaises(ValueError):
                server.Purchase(**self.base, seats=bad)
        with patch.object(server, "profile", return_value=server.Preferences()):
            self.assertIsNone(server.checkout_plan(self.base)[1]["seats"])


class Exchange(unittest.IsolatedAsyncioTestCase):
    pending = True
    later = None

    def summary(self, **kw):
        return {**SUMMARY, "total_pln": "0.00", "exchange": {"return_pln": "4.60", "pay_pln": "0.00", "new_price_pln": "28.23"},
                "exchange_requested": "5", **kw}

    def plan(self, **kw):
        with patch.object(server, "profile", return_value=server.Preferences()):
            return server.checkout_plan({**REQUEST, "exchange_ticket_id": "5", **kw})[1]

    def test_nothing_to_pay_is_fine_only_for_an_exchange(self):
        self.assertNotIn("total_pln", server.compare_summary(self.plan(max_total_pln="30"), self.summary())["differences"])
        self.assertIn("total_pln", server.compare_summary(self.plan(max_total_pln="20"), self.summary())["differences"])
        self.assertIn("exchange", server.compare_summary(self.plan(exchange_ticket_id="6"), self.summary())["differences"])
        self.assertIn("exchange", server.compare_summary(self.plan(exchange_ticket_id=None), self.summary())["differences"])

    async def flow_with(self, summary, confirm=None, amount="4,60"):
        class S:
            def use(self):
                return contextlib.nullcontext_async(page)
        page = MagicMock(url="https://koleo.pl/summary/9")

        @contextlib.asynccontextmanager
        async def use():
            yield page
        async def confirmed(page, verify):
            return {"status": "exchanged" if await verify() else "changed"}
        done = AsyncMock(side_effect=confirmed)
        with patch.object(server.SESSION, "use", use), patch.object(server, "profile", return_value=server.Preferences()), \
             patch.object(server.flow, "read_summary", AsyncMock(side_effect=[summary, self.later or summary])), \
             patch.object(server.flow, "confirm_exchange", done), \
             patch.object(server.flow, "pending_exchange", AsyncMock(return_value=self.pending)):
            out = await server.koleo_prepare_exchange(server.Purchase(**{**REQUEST, "exchange_ticket_id": "5"}))
            if out.get("status") != "ready":
                return out, done
            return await server.koleo_confirm_exchange(out["token"], amount), done

    async def test_confirm_needs_the_same_amount(self):
        with patch.object(server, "compare_summary", return_value={"matches_checked_fields": True}):
            out, done = await self.flow_with(self.summary())
            self.assertEqual(out["status"], "exchanged")
            done.assert_awaited_once()
            with self.assertRaises(ValueError):
                await self.flow_with(self.summary(), amount="4,00")

    async def test_change_after_the_preview_stops_the_exchange(self):
        for change in ({"content_digest": "inny"}, {"class_icon_hint": 1}):
            self.later = self.summary(**change)
            with patch.object(server, "compare_summary", return_value={"matches_checked_fields": True}):
                self.assertEqual((await self.flow_with(self.summary()))[0]["status"], "changed", change)

    def test_other_connection_or_person_is_a_difference(self):
        for kw in ({"connection_requested": "inne"}, {"names_on_page": False}):
            out = server.compare_summary(self.plan(max_total_pln="30"), self.summary(**kw))
            self.assertTrue({"connection", "passengers"} & set(out["differences"]), kw)

    async def test_ticket_not_marked_in_koleo_is_refused(self):
        self.pending = False
        with patch.object(server, "compare_summary", return_value={"matches_checked_fields": True}):
            out, done = await self.flow_with(self.summary())
        self.assertEqual(out["status"], "other_ticket")
        done.assert_not_awaited()

    async def test_surcharge_and_mismatch_are_refused(self):
        surcharge = self.summary(exchange={"return_pln": None, "pay_pln": "5.00", "new_price_pln": "37.83"})
        with patch.object(server, "compare_summary", return_value={"matches_checked_fields": True}):
            self.assertEqual((await self.flow_with(surcharge))[0]["status"], "surcharge_not_supported")
        with patch.object(server, "compare_summary", return_value={"matches_checked_fields": False}):
            out, done = await self.flow_with(self.summary())
        self.assertEqual(out["status"], "not_ready")
        done.assert_not_awaited()


class Stdio(unittest.IsolatedAsyncioTestCase):
    async def test_roundtrip(self):
        params = StdioServerParameters(command=sys.executable, args=[str(Path(server.__file__))])
        async with stdio_client(params) as (r, w), ClientSession(r, w) as c:
            await c.initialize()
            names = {t.name for t in (await c.list_tools()).tools}
            self.assertEqual(names, {
                "koleo_login", "koleo_link", "koleo_trip", "koleo_help", "koleo_station", "rail_read", "rail_catalog",
                "rank_seats", "prepare_checkout", "get_preferences", "set_preferences", "seat_window", "wagon_note",
                "koleo_search", "koleo_open_station", "koleo_read_view", "koleo_account", "koleo_start_checkout",
                "koleo_open_summary", "koleo_check_summary", "koleo_choose_seat", "koleo_ticket_options",
                "koleo_prepare_payment", "koleo_pay_from_balance", "koleo_passengers", "koleo_discounts", "koleo_add_passenger", "koleo_my_tickets", "koleo_ticket_details", "koleo_show_ticket", "koleo_edit_passenger", "koleo_prepare_exchange", "koleo_confirm_exchange",
                "koleo_refund_preview", "koleo_refund_ticket", "koleo_exchange_preview", "koleo_change_ticket_names", "koleo_ticket_invoice"})
            o = await c.call_tool("koleo_station", {"station": "Łódź Fabryczna", "board": "odjazdy"})
            self.assertEqual(o.structuredContent["url"], "https://koleo.pl/dworzec-pkp/lodz-fabryczna/odjazdy")
            o = await c.call_tool("koleo_ticket_options", {"action": "refund", "carrier": "PKP IC", "price_pln": "48.50"})
            self.assertEqual(o.structuredContent["estimated_refund_pln"], "41.22")
            o = await c.call_tool("koleo_pay_from_balance", {"token": "nieistnieje", "confirm_total_pln": "1"})
            self.assertTrue(o.isError)


if __name__ == "__main__":
    unittest.main()
