"""Dobór miejsca (czysta logika) i informacje o wymianie i zwrocie."""
import unittest
from unittest.mock import patch

import os, tempfile as _tmp
os.environ["KOLEJ_PREFERENCES"] = os.path.join(_tmp.mkdtemp(), "preferences.json")  # testy nie czytają profilu użytkownika
import server
from test_server import REQUEST

SEATS = [
    dict(coach="17", seat="35", available=True, tags=["window", "open_plan"]),
    dict(coach="17", seat="36", available=False, tags=["window", "open_plan", "table"]),
    dict(coach="17", seat="41", available=True, tags=["window", "open_plan", "table"]),
    dict(coach="16", seat="94", available=True, tags=["aisle", "open_plan"]),
    dict(coach="17", seat="43", available=None, tags=["window", "open_plan"]),
]


class Picker(unittest.TestCase):
    def setUp(self):
        p = patch.object(server, "profile", return_value=server.Preferences(seat_side="window", coach_layout="open_plan"))
        p.start()
        self.addCleanup(p.stop)

    def test_suggests_from_confirmed_map_only(self):
        r = server.choose_plan("auto", SEATS)
        self.assertEqual(r["selected"]["seat"], "35")
        self.assertFalse(r["reserved"] or r["paid"] or r["applied"])
        self.assertEqual(server.choose_plan("auto", [SEATS[1], SEATS[4]])["status"], "no_match")
        self.assertEqual(server.choose_plan("auto", SEATS, required=["table"])["selected"]["seat"], "41")
        self.assertEqual(server.choose_plan("auto", SEATS, required=["quiet"])["status"], "no_match")
        self.assertEqual(server.choose_plan("auto", SEATS, prefer=["table"])["selected"]["seat"], "41")
        self.assertEqual(server.choose_plan("auto", SEATS, seat_side="aisle")["selected"]["coach"], "16")
        self.assertEqual(server.choose_plan("auto", SEATS, coach_position="front")["status"], "no_match")

    def test_no_guessing(self):
        self.assertIsNone(server.choose_plan("auto")["selected"])
        self.assertEqual(server.choose_plan("auto")["status"], "preferences_only")
        self.assertEqual(server.choose_plan("auto")["controls"]["side"], "Okno")
        self.assertEqual(server.choose_plan("auto", required=["table"])["status"], "needs_map")
        request = {**REQUEST, "seat_mode": "specific", "coach": "17", "seat": "35"}
        self.assertEqual(server.choose_plan("auto", request=request)["status"], "needs_map")
        self.assertEqual(server.choose_plan("auto", SEATS, request=request, prefer=["table"])["selected"]["seat"], "35")
        self.assertEqual(server.choose_plan("auto", SEATS[1:], request=request)["status"], "no_match")
        self.assertEqual(server.choose_plan("auto", SEATS, request=request)["request"]["seat_mode"], "specific")

    def test_groups_need_the_map(self):
        two = {**REQUEST, "passengers": 2, "max_total_pln": "60"}
        self.assertEqual(server.choose_plan("auto", SEATS, request=two)["status"], "needs_map")


class TicketOptions(unittest.TestCase):
    def test_refund(self):
        r = server.koleo_ticket_options("refund", "PKP IC", "2099-01-06T12:10", "48,50")
        self.assertFalse(r["executed"])
        self.assertEqual((r["estimated_fee_pln"], r["estimated_refund_pln"], r["fee_percent"]), ("7.28", "41.22", 15))
        self.assertTrue(r["deadline"].startswith("2099-01-06T12:05"))

    def test_exchange(self):
        r = server.koleo_ticket_options("exchange", "PKP IC", price_pln="48,50", new_price_pln="60")
        self.assertEqual(r["price_difference_pln"], "11.50")
        for carrier in ["LEO", "REGIOJET"]:
            self.assertEqual(server.koleo_ticket_options("exchange", carrier)["status"], "exchange_unavailable")
        self.assertEqual(server.koleo_ticket_options("refund", "LEO", price_pln="4")["estimated_refund_pln"], "0.00")

    def test_invalid_and_past(self):
        for action in ["refund", "exchange"]:
            self.assertEqual(server.koleo_ticket_options(action, "PKP IC", "2020-03-01T10:00")["status"], "deadline_reached")
        for value in ["2027-03-28T02:25", "2027-10-31T02:15", "2027-02-31T12:00", "wrong", ""]:
            with self.assertRaises(ValueError):
                server.koleo_ticket_options("refund", "PKP IC", value)
        with self.assertRaises(ValueError):
            server.koleo_ticket_options("refund", "PKP IC", new_price_pln="4")


if __name__ == "__main__":
    unittest.main()
