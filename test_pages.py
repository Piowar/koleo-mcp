"""Testy parserów widoków KOLEO na zanonimizowanych fragmentach prawdziwych stron."""
import unittest
from decimal import Decimal

import pages
from urls import allowed

ROWS = [
    {"href": "/connection/00000000-0000-5000-8000-000000000001", "day": [2027, 5, 14],
     "text": "12:10\n14:55\n2h 44min\nBezpośrednie\nIC\nKup bilet\n99,00 zł"},
    {"href": "/connection/00000000-0000-5000-8000-000000000002", "day": [2027, 5, 14],
     "text": "22:00\n03:35\n5h 34min\n1 przesiadka\nIC\nIC\nKup bilet\n77,00 zł"},
    {"href": "/connection/00000000-0000-5000-8000-000000000003", "day": [2027, 5, 15],
     "text": "02:32\n07:14\n4h 42min\n2 przesiadki\nIC\nPR\nKM\nKup bilet\n70,90 zł"},
    {"href": "https://evil.example/connection/00000000-0000-5000-8000-000000000001", "day": None, "text": "12:10 14:55"},
    {"href": "/connection/00000000-0000-5000-8000-000000000001", "day": None, "text": "brak godzin"},
]


class Results(unittest.TestCase):
    def setUp(self):
        self.rows = pages.result_rows(ROWS)

    def test_rows_and_filtering(self):
        self.assertEqual([r["departure"] for r in self.rows], ["12:10", "22:00", "02:32"])

    def test_direct_row(self):
        r = self.rows[0]
        self.assertEqual((r["transfers"], r["brands"], r["price_pln"], r["duration_minutes"], r["buy_button"]),
                         (0, ["IC"], "99.00", 164, True))

    def test_no_stray_buy_label_in_brands(self):
        self.assertEqual(self.rows[1]["brands"], ["IC", "IC"])
        self.assertEqual(self.rows[2]["brands"], ["IC", "PR", "KM"])

    def test_arrival_after_midnight(self):
        self.assertEqual((self.rows[1]["date"], self.rows[1]["arrival_date"]), ("2027-05-14", "2027-05-15"))
        self.assertEqual(self.rows[2]["transfers"], 2)

    def test_money(self):
        self.assertEqual(pages.money("48,50"), Decimal("48.50"))
        with self.assertRaises(ValueError):
            pages.money("48,504")


BOARD = """Odjazdy
Dziś ze stacji Poznań Główny odjeżdża 150 pociągów do:
Zakopane
Gniezno
Zakopane
11:56
IC
11111 WZÓR (P2)
Peron V
12:53
IC
22222 WZÓR (P3)
Peron III
Gniezno
04:53
AR
33333
10:33
AR
44444
"""

TRIP = """Plan podróży
12:10
Poznań Główny
Peron II
14:55
Wrocław Główny
Peron V
IC
12345 PRZYKŁAD (P1)
+1
15:22
Szczecin Główny
Peron I
12:10
Poznań Główny
Peron II
14:55
Wrocław Główny
Peron V
Szczegóły pociągu
Cena połączenia
Bilet normalny
Razem
99,00 zł
"""


class Other(unittest.TestCase):
    def test_board_groups(self):
        s = pages.board(BOARD, "odjazdy")["services"]
        self.assertEqual([(r["group"], r["time"], r["platform"]) for r in s],
                         [("Zakopane", "11:56", "V"), ("Zakopane", "12:53", "III"),
                          ("Gniezno", "04:53", None), ("Gniezno", "10:33", None)])

    def test_trip_skips_collapsed_header(self):
        t = pages.trip(TRIP)
        self.assertEqual([x["station"] for x in t["stops"]], ["Szczecin Główny", "Poznań Główny", "Wrocław Główny"])
        self.assertEqual(t["trains"], ["12345 PRZYKŁAD (P1)"])

    def test_connection_page(self):
        text = "Poznań Główny - Wrocław Główny\nOdjazd:\npiątek, 14 maja 2027, 12:10\n" + TRIP
        d = pages.connection_page(text)
        self.assertEqual((d["route"], d["total_pln"], d["fare_label"]),
                         ("Poznań Główny - Wrocław Główny", "99.00", "Bilet normalny"))


class Urls(unittest.TestCase):
    def test_allow_list(self):
        ok = ["https://koleo.pl/", "https://koleo.pl/my/finances", "https://koleo.pl/traveloptions/123456",
              "https://koleo.pl/connection/00000000-0000-5000-8000-000000000001",
              "https://koleo.pl/rozklad-pkp/poznan-glowny/wroclaw-glowny/14-05-2027_12:00?direct"]
        bad = ["http://koleo.pl/", "https://koleo.pl.evil.example/", "https://koleo.pl/my/../etc", "https://koleo.pl/login?next=//x",
               "https://koleo.pl/traveloptions/abc", "https://koleo.pl/%2e%2e/", "https://koleo.pl/ x"]
        self.assertTrue(all(allowed(u) for u in ok), [u for u in ok if not allowed(u)])
        self.assertFalse(any(allowed(u) for u in bad), [u for u in bad if allowed(u)])


if __name__ == "__main__":
    unittest.main()
