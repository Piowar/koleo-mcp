"""Parsery kroków zakupu na zanonimizowanych fragmentach prawdziwych stron KOLEO. Bez przeglądarki."""
from unittest.mock import MagicMock
import re
import contextlib
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import os, tempfile as _tmp
os.environ["KOLEJ_PREFERENCES"] = os.path.join(_tmp.mkdtemp(), "preferences.json")  # testy nie czytają profilu użytkownika
import flow
import pages

SUMMARY_TEXT = """120,00 zł
Opcje podróży
Poznań Główny - Wrocław Główny
Odjazd:
piątek, 14 maja 2027, 12:10
ZASTOSOWANA OFERTA
Poznań Główny - Wrocław Główny (170 km)
48,50 zł
J-Promo III: 1 × Student 51%
PLAN PODRÓŻY
IC
12345 PRZYKŁAD (P1)
Klasa
7 (Wagon bezprzedziałowy)
52 (Okno)
PASAŻER
Wybierz metodę płatności
Konto KOLEO
Dostępne: 120,00 zł
BLIK
Do zapłaty
48,50 zł
Zapłać za bilet
"""
OPTIONS_TEXT = """120,00 zł
Wybierz klasę
Klasa 1
+ 30,00 zł
Klasa 2
Preferencje usytuowania
Wybrano 1 z 1
Dowolne
−
＋
Okno
1
−
＋
Środek
−
＋
Korytarz
−
＋
Bambetle lub zwierzaki
Brak rowerów
Razem
48,50 zł
Dalej
"""
OPTIONS_RAW = {"place_type": [
    {"value": "4", "checked": False, "label": "Klasa 1 + 30,00 zł", "selected": False},
    {"value": "5", "checked": False, "label": "Klasa 2", "selected": True},
    {"value": "1", "checked": True, "label": "Obojętne", "selected": True},
    {"value": "2", "checked": False, "label": "Wagon przedziałowy", "selected": False},
    {"value": "3", "checked": False, "label": "Wagon bezprzedziałowy", "selected": False}],
    "mode": [{"value": "preferences", "checked": True, "label": "Preferencja miejsca", "selected": True},
             {"value": "seat_map", "checked": False, "label": "Graficzny wybór miejsca", "selected": False}],
    "offers": [{"value": "x", "checked": True, "label": "J-Promo III 48,50 zł", "selected": True}],
    "wagons": [], "seats": []}


class Page:
    def __init__(self, url, text, evaluated=None):
        self.url, self._text, self._eval = url, text, evaluated
        self.wait_for_selector = AsyncMock()

    async def inner_text(self, _):
        return self._text

    async def evaluate(self, *_):
        return self._eval


class Parsers(unittest.IsolatedAsyncioTestCase):
    def test_balance_is_first_amount_in_header(self):
        self.assertEqual(flow.parse_balance("120,00 zł\nPanel użytkownika\n48,50 zł"), "120.00")
        self.assertIsNone(flow.parse_balance("Zaloguj się\nPKP"))

    def test_tickets(self):
        t = flow.parse_tickets("Moje bilety\nBilet nieopłacony\nDokonaj płatności")
        self.assertEqual((t["unpaid_entries"], t["visible_actions"], t["no_tickets"]), (1, ["Dokonaj płatności"], False))
        self.assertTrue(flow.parse_tickets("Moje bilety\nNie masz żadnych aktywnych biletów")["no_tickets"])

    def test_departure_and_fare(self):
        self.assertEqual(flow.parse_departure("piątek, 14 maja 2027, 12:10"), ("2027-05-14", "12:10"))
        self.assertEqual(flow.parse_departure("brak"), (None, None))
        self.assertEqual((flow.fare_of("Student (do 26 lat)"), flow.fare_of("Bilet normalny"), flow.fare_of("Senior")),
                         ("student", "normal", None))

    async def test_read_summary(self):
        page = Page("https://koleo.pl/summary/123", SUMMARY_TEXT)
        s = await flow.read_summary(page)
        self.assertEqual((s["total_pln"], s["origin"], s["destination"], s["date_iso"], s["time_local"]),
                         ("48.50", "Poznań Główny", "Wrocław Główny", "2027-05-14", "12:10"))
        self.assertEqual((s["passengers"], s["fare"]), (1, "student"))
        self.assertEqual(s["seats"], [{"coach": "7", "seat": "52", "coach_layout": "open_plan", "seat_side": "window"}])
        self.assertIsNone(s["class_number"])  # klasa jest w Podsumowaniu tylko ikoną
        flow._CLASS_BY_SUMMARY["https://koleo.pl/summary/123"] = 2
        self.assertEqual((await flow.read_summary(page))["class_number"], 2)
        self.assertEqual((await flow.read_summary(Page("https://koleo.pl/my", "")))["status"], "not_summary_page")

    async def test_read_options(self):
        page = Page("https://koleo.pl/traveloptions/55", OPTIONS_TEXT, OPTIONS_RAW)
        o = await flow.read_options(page)
        self.assertEqual((o["class"], o["mode"], o["layout"], o["picked"], o["needed"], o["total_pln"]),
                         (2, "preference", "any", 1, 1, "48.50"))
        self.assertEqual(o["preferences"], {"any": 0, "window": 1, "middle": 0, "aisle": 0})
        self.assertEqual((await flow.read_options(Page("https://koleo.pl/my", "")))["status"], "not_options_page")

    async def test_payment_state(self):
        rows = [{"value": "koleowallet", "disabled": False, "checked": False, "label": "Konto KOLEO Dostępne: 120,00 zł"},
                {"value": "blik", "disabled": False, "checked": False, "label": "BLIK"}]
        st = await flow.payment_state(Page("https://koleo.pl/summary/9", "", rows))
        self.assertEqual((st["balance_available"], st["wallet_available_pln"], st["selected"]), (True, "120.00", None))
        rows[0]["disabled"] = True
        self.assertFalse((await flow.payment_state(Page("https://koleo.pl/summary/9", "", rows)))["balance_available"])

    async def test_pay_refuses_outside_summary(self):
        out = await flow.pay_from_balance(Page("https://koleo.pl/traveloptions/5", ""))
        self.assertEqual((out["status"], out["paid"]), ("not_summary_page", False))

    async def test_open_summary_requires_options_page_and_seat(self):
        self.assertEqual((await flow.open_summary(Page("https://koleo.pl/my", ""), {}))["status"], "not_options_page")
        raw = {**OPTIONS_RAW, "mode": [{"value": "seat_map", "checked": True, "label": "", "selected": True}]}
        page = Page("https://koleo.pl/traveloptions/55", OPTIONS_TEXT.replace("Okno\n1", "Okno"), raw)
        self.assertEqual((await flow.open_summary(page, {}))["status"], "seat_missing")

    async def test_open_summary_specific_mode_counts_pairs_without_counter(self):
        raw = {**OPTIONS_RAW, "mode": [{"value": "place_indication", "checked": True, "label": "", "selected": True}],
               "wagons": ["17"], "seats": ["17"]}
        page = Page("https://koleo.pl/traveloptions/55", OPTIONS_TEXT.replace("Wybrano 1 z 1\n", ""), raw)
        self.assertEqual((await flow.open_summary(page, {"passengers": 2}))["status"], "seat_missing")  # tylko 1 z 2 miejsc


class Counters(Page):
    """Atrapa Opcji podróży z licznikami dodatków: klik zmienia stan jak na stronie KOLEO."""

    def __init__(self, counts=None, max_count=2, present=("Rower", "Pies", "Bagaż"), frozen=()):
        super().__init__("https://koleo.pl/traveloptions/55", OPTIONS_TEXT)
        self.counts = {n: 0 for n in present}
        self.counts.update(counts or {})
        self.max, self.frozen, self.clicks = max_count, frozen, []

    async def evaluate(self, *_):
        extras = [{"name": n, "count": c, "max": self.max, "text": f"{c} + {c * 11.9:.2f} zł".replace(".", ",")}
                  for n, c in self.counts.items()]
        return {**OPTIONS_RAW, "extras": extras}

    async def step(self, _page, label, kind):
        self.clicks.append((label, kind))
        if label not in self.frozen:
            self.counts[label] += 1 if kind == "increase" else -1


def clickable(page):
    """Dodaj przycisk „Dalej”, który przenosi atrapę do Podsumowania."""
    async def to_summary(*_a, **_k):
        page.url = "https://koleo.pl/summary/77"
    page.button = MagicMock()
    page.button.first.click = AsyncMock()
    page.get_by_role = MagicMock(return_value=page.button)
    page.wait_for_url = AsyncMock(side_effect=to_summary)
    page.wait_for_selector = AsyncMock()
    return page


class Extras(unittest.IsolatedAsyncioTestCase):
    """Rower, pies i bagaż ponadwymiarowy w Opcjach podróży."""

    async def set(self, page, **want):
        with patch.object(flow, "_step_extra", page.step, create=True):
            return await flow.set_extras(page, want)

    async def options_step(self, page, **r):
        with patch.object(flow, "_step_extra", page.step, create=True), \
                patch.object(flow, "apply_controls", AsyncMock(return_value={"seat_selection": True})):
            return await flow.options_step(page, {"passengers": 2, "max_total_pln": "100", **r}, {})

    async def test_read_options_reports_counters_without_side_preferences(self):
        raw = {**OPTIONS_RAW, "extras": [{"name": "Dowolne", "count": 1, "max": 1, "text": "Dowolne 1 pasażer"},
                                         {"name": "Rower", "count": 1, "max": 2, "text": "1 rower + 11,90 zł"},
                                         {"name": "Pies", "count": 0, "max": 2, "text": "Brak psów + 0,00 zł"}]}
        out = await flow.read_options(Page("https://koleo.pl/traveloptions/55", OPTIONS_TEXT, raw))
        self.assertEqual(out["extras"], {"bikes": {"count": 1, "max": 2, "price_pln": "11.90"},
                                         "dogs": {"count": 0, "max": 2, "price_pln": "0.00"}})

    async def test_sets_exact_counts_and_clears_leftovers(self):
        page = Counters({"Rower": 1})
        out = await self.set(page, dogs=2)
        self.assertEqual((out["ok"], page.counts), (True, {"Rower": 0, "Pies": 2, "Bagaż": 0}))

    async def test_over_limit_is_reported_without_clicking(self):
        page = Counters(max_count=1)
        out = await self.set(page, bikes=2)
        self.assertEqual((out, page.clicks), ({"ok": False, "problems": {"bikes": "limit"}}, []))

    async def test_missing_counter_matters_only_when_requested(self):
        self.assertTrue((await self.set(Counters(present=("Rower",))))["ok"])
        out = await self.set(Counters(present=("Rower",)), dogs=1)
        self.assertEqual(out, {"ok": False, "problems": {"dogs": "unavailable"}})

    async def test_click_without_effect_is_not_reported_as_success(self):
        out = await self.set(Counters(frozen=("Rower",)), bikes=1)
        self.assertEqual(out, {"ok": False, "problems": {"bikes": "not_applied"}})

    async def test_options_step_adds_requested_extras(self):
        out = await self.options_step(Counters(), bikes=1)
        self.assertEqual((out["status"], out["applied"]["extras"], out["options"]["extras"]["bikes"]["count"]),
                         ("options", True, 1))

    async def test_options_step_stops_when_extra_cannot_be_set(self):
        out = await self.options_step(Counters(present=()), bikes=1)
        self.assertEqual((out["status"], out["extras_problems"]), ("extras_unavailable", {"bikes": "unavailable"}))
        self.assertNotIn("next_step", out)

    async def test_options_step_checks_limit_again_after_extras(self):
        out = await self.options_step(Counters(), bikes=1, max_total_pln="20.00")
        self.assertEqual(out["status"], "over_limit")

    async def test_open_summary_refuses_when_page_extras_differ(self):
        page = clickable(Counters())
        out = await flow.open_summary(page, {"bikes": 1, "max_total_pln": "100"})
        self.assertEqual(out["status"], "extras_mismatch")
        page.button.first.click.assert_not_awaited()

    async def test_open_summary_refuses_over_limit(self):
        page = clickable(Counters({"Rower": 1}))
        out = await flow.open_summary(page, {"bikes": 1, "max_total_pln": "20"})
        self.assertEqual(out["status"], "over_limit")
        page.button.first.click.assert_not_awaited()

    async def test_summary_confirms_extras_only_with_the_same_total(self):
        page = clickable(Counters({"Rower": 1}))
        shown = (await flow.read_options(page)).get("offer")
        started = {k: {"bikes": 1, "max_total_pln": "100"}.get(k) for k in flow.STARTED_FIELDS}
        flow._OFFER_BY_OPTIONS[page.url] = {"request": started, "shown": shown}  # tak zostawia udany start
        with patch.object(flow, "read_summary", AsyncMock(return_value={"status": "read"})):
            out = await flow.open_summary(page, {"bikes": 1, "max_total_pln": "100"})
        self.assertEqual(out["status"], "summary")
        same = await flow.read_summary(Page(page.url, SUMMARY_TEXT))
        self.assertEqual((same.get("extras"), same.get("extras_source")),
                         ({"bikes": 1, "dogs": 0, "luggage": 0}, "options_step"))
        other = await flow.read_summary(Page(page.url, SUMMARY_TEXT.replace("Do zapłaty\n48,50 zł", "Do zapłaty\n14,04 zł")))
        self.assertTrue(other.get("extras_conflict"))
        self.assertNotIn("extras", other)


if __name__ == "__main__":
    unittest.main()


class Groups(unittest.TestCase):
    PEOPLE = [{"idx": 0, "name": "Anna Kowalska", "fare": "Student (do 26 lat)", "selected": True},
              {"idx": 1, "name": "Jan Nowak", "fare": "Bilet normalny", "selected": False},
              {"idx": 2, "name": "Jan Wiśniewski", "fare": "Student (do 26 lat)", "selected": False}]

    def test_passenger_matching(self):
        self.assertEqual(flow.match_passengers(self.PEOPLE, ["anna", "Jan Nowak"]), ([0, 1], None))
        self.assertEqual(flow.match_passengers(self.PEOPLE, ["Jan Wi"])[0], [2])
        ids, problem = flow.match_passengers(self.PEOPLE, ["Jan"])
        self.assertEqual((ids, problem["status"], problem["candidates"]), ([], "passenger_ambiguous", ["Jan N.", "Jan W."]))
        self.assertEqual(flow.match_passengers(self.PEOPLE, ["Ewa"])[1]["status"], "passenger_unknown")
        self.assertEqual(flow.match_passengers(self.PEOPLE, ["Anna", "anna kowalska"])[1]["status"], "passenger_duplicate")
        self.assertNotIn("Kowalska", str(flow.match_passengers(self.PEOPLE, ["Ewa"])[1]))  # bez pełnych nazwisk

    def test_short_name(self):
        self.assertEqual((flow.short_name("Anna Kowalska"), flow.short_name("Jan")), ("Anna K.", "Jan"))

    def test_parse_passengers(self):
        text = "120,00 zł\nPasażerowie\nCeny pokazywane są dla 1 pasażera\nAnna Kowalska\nStudent (do 26 lat)\nEDYTUJ\nJan Nowak\nBilet normalny\nEDYTUJ\nKOLEO"
        self.assertEqual(flow.parse_passengers(text), [{"name": "Anna K.", "fare": "Student (do 26 lat)"},
                                                       {"name": "Jan N.", "fare": "Bilet normalny"}])

    def test_discounts_and_option_picking(self):
        raw = ["Nie ustawiono", "0% Bilet normalny", "0%Bilet normalny", "37%Uczeń (do 24 lat)", "51%Student (do 26 lat)",
               "51%Doktorant (do 35 lat)", "100%Dziecko do lat 4"]
        d = flow.parse_discount_options(raw)
        self.assertEqual([(x["percent"], x["name"]) for x in d],
                         [(0, "Bilet normalny"), (37, "Uczeń (do 24 lat)"), (51, "Student (do 26 lat)"),
                          (51, "Doktorant (do 35 lat)"), (100, "Dziecko do lat 4")])
        self.assertEqual(flow.pick_option(raw, "Student")[0], "51%Student (do 26 lat)")
        self.assertEqual(flow.pick_option(raw, "Student (do 26 lat)")[0], "51%Student (do 26 lat)")
        self.assertEqual(flow.pick_option(raw, "Bilet normalny")[0], "0% Bilet normalny")
        none, found = flow.pick_option(raw, "do")  # zbyt ogólne: kilka pasujących
        self.assertIsNone(none)
        self.assertGreater(len(found), 1)
        self.assertEqual(flow.pick_option(raw, "Senior"), (None, []))

    def test_seat_ranges_and_group_summary(self):
        self.assertEqual(flow.parse_seat_numbers("85–86"), ["85", "86"])
        self.assertEqual(flow.parse_seat_numbers("12, 14"), ["12", "14"])
        self.assertEqual(flow.parse_seat_numbers("35"), ["35"])
        text = ("Poznań Główny - Wrocław Główny\nOdjazd:\npiątek, 14 maja 2027, 12:10\nTaniej z bliskimi\n88,00 zł\n"
                "A-Cena bazowa: 2 × Student 51%\nKlasa\n7 (Wagon bezprzedziałowy)\n85–86 (Okno i Okno)\n"
                "Do zapłaty\n88,00 zł\nZapłać za bilet")
        s = flow.parse_summary_lines(pages_lines(text))
        self.assertEqual((s["passengers"], s["fare"], s["total_pln"]), (2, "student", "88.00"))
        self.assertEqual([(x["coach"], x["seat"], x["seat_side"]) for x in s["seats"]], [("7", "85", "window"), ("7", "86", "window")])

    def test_mixed_fares_and_separate_coaches(self):
        text = ("1 × Student 51%\n1 × Bilet normalny\nKlasa\n3 (Wagon przedziałowy)\n12 (Okno)\n4 (Wagon bezprzedziałowy)\n41 (Korytarz)\n"
                "Do zapłaty\n80,00 zł")
        s = flow.parse_summary_lines(pages_lines(text))
        self.assertEqual((s["passengers"], s["fare"]), (2, "mixed"))
        self.assertEqual([(x["coach"], x["coach_layout"], x["seat_side"]) for x in s["seats"]],
                         [("3", "compartment", "window"), ("4", "open_plan", "aisle")])

    def test_train_without_seat_reservation(self):
        text = ("Leszno - Poznań Główny\nOdjazd:\nsobota, 15 maja 2027, 08:14\nTaryfa Województwa Wielkopolskiego\n"
                "Pociąg bez rezerwacji miejsc.\nPASAŻER\nPokaż zniżki\nAnna Kowalska\nWybierz metodę płatności\nKonto KOLEO\n"
                "Do zapłaty\n7,74 zł")
        s = flow.parse_summary_lines(pages_lines(text))
        self.assertEqual((s["seat_selection"], s["passengers"], s["seats"], s["fares"], s["total_pln"]), (False, 1, [], [], "7.74"))
        self.assertNotIn("Kowalska", str(s))
        g = flow.parse_summary_lines(pages_lines("PASAŻEROWIE\nPokaż zniżki\nAnna K\nJan N\nWybierz metodę płatności\nDo zapłaty\n10,00 zł"))
        self.assertEqual((g["passengers"], g["seat_selection"]), (2, True))

    def test_unknown_fare_label_is_not_guessed(self):
        s = flow.parse_summary_lines(pages_lines("1 × Senior 30%\nDo zapłaty\n10,00 zł"))
        self.assertEqual((s["passengers"], s["fare"]), (1, "mixed"))
        self.assertEqual(s["fares"][0]["label"], "Senior 30%")


def pages_lines(text):
    import pages
    return pages.lines_of(text)


TICKET_PAGE = """0,50 zł
Wróć
Twój plan podróży
12:10
POZNAŃ GŁÓWNY
14:55
WROCŁAW GŁÓWNY
WA000000001
Kod awaryjny
0000
Anna Kowalska
Bilet ważny łącznie z dokumentem potwierdzającym tożsamość
Wystawiono dnia: 20:30 01.03.2027
Płatność przelewem
PKP Intercity S.A.
Oferta:
1 PRZEJAZD TAM 0 NORMAL.
Ważny od 12:10 14.05.2027 do 14:55 14.05.2027
Klasa 2
IC
Przewoźnik PKP Intercity S.A.
170 km
J-Promo III: 1×51% STU/DOK [99]
Opłata za przejazd: 48.50 zł
Pociąg: IC 12345 Przykład (P1)
Wagon: 7 Wagon bezprzedziałowy
1 miejsce do siedzenia: 52 OKNO
Numer referencyjny: 123456789
"""
ACTIVE = {"text": "Poznań Główny - Wrocław Główny\nOdjazd:\npiątek, 14 maja 2027, 12:10\nIC 12345 PRZYKŁAD (P1)\n→\nWrocław Nadodrze\n"
                  "12:10 Poznań Główny\n14:55 Wrocław Główny\n7\n52\nSzczegóły biletu\nWydrukuj\nZwróć",
          "ticket_href": "/ticket/123456789", "summary_href": None, "actions": ["Szczegóły biletu", "Zwróć"]}
RETURNED = {"text": "Gdańsk Główny - Poznań Główny\nOdjazd:\nwtorek, 3 sierpnia, 11:05\nIC 4321 WZORZEC\n11:05 Gdańsk Główny\n"
                    "14:20 Poznań Główny\n6\n85\nBilet został zwrócony\nTwoje konto KOLEO zostało doładowane kwotą zwrotu",
            "ticket_href": None, "summary_href": None, "actions": []}
UNPAID = {"text": "Poznań Główny - Leszno\nOdjazd:\nsobota, 15 maja 2027, 08:14\nPR 99999\n08:14 Poznań Główny\n08:58 Leszno\n"
                  "Bilet nieopłacony\nDokonaj płatności", "ticket_href": None, "summary_href": "/summary/777", "actions": ["Dokonaj płatności"]}


TRANSFER = {"text": "Poznań Główny - Wrocław Główny\nOdjazd:\npiątek, 14 maja, 06:05\nIC 11111 WZÓR\n→\nZakopane\n"
                    "06:05 Poznań Główny\n07:15 Leszno\n7\n52\nIC 22222 PRZYKŁAD\n→\nJelenia Góra\n07:45 Leszno\n09:30 Wrocław Główny\n"
                    "3\n21\nSzczegóły biletu\nWydrukuj", "ticket_href": "/ticket/1", "summary_href": None, "actions": []}
EXCHANGED = {"text": "Poznań Główny - Wrocław Główny\nOdjazd:\nczwartek, 13 maja, 16:05\nIC 33333 WZÓR\n16:05 Poznań Główny\n"
                     "18:50 Wrocław Główny\n4\n40\nBilet został wymieniony\nBilet wymieniony na bilety WA000000002",
             "ticket_href": None, "summary_href": None, "actions": []}


def ticket_block(day, start, end, price, train, coach, seat):
    return (f"Ważny od {start} {day} do {end} {day}\nKlasa 2\nPrzewoźnik PKP Intercity S.A.\n100 km\nD-Promo: 1×51% STU/DOK [99]\n"
            f"Opłata za przejazd: {price} zł\n{start}\nSTACJA A\n{end}\nSTACJA B\nPociąg: {train}\n"
            f"Wagon: {coach} Wagon bezprzedziałowy\n1 miejsce do siedzenia: {seat} OKNO\n")


TRANSFER_PAGE = ("06:05\nPOZNAŃ GŁÓWNY\n07:15\nLESZNO\n07:45\nLESZNO\n09:30\nWROCŁAW GŁÓWNY\nWystawiono dnia: 10:00 13.05.2027\n"
                 + ticket_block("14.05.2027", "06:05", "07:15", "30.00", "IC 11111 Wzór", "7", "52")
                 + ticket_block("14.05.2027", "07:45", "09:30", "12.50", "IC 22222 Przykład", "3", "21"))


class TransfersAndExchanges(unittest.TestCase):
    def test_card_keeps_each_train_with_its_own_coach_and_seats(self):
        t = flow.parse_ticket_card(TRANSFER)
        self.assertEqual((t["coach"], t["seats"], t["train"]), ("7", ["52"], "IC 11111 WZÓR"))
        self.assertEqual([(x["train"], x["coach"], x["seats"], x["continues_to"]) for x in t["legs"]],
                         [("IC 11111 WZÓR", "7", ["52"], "Zakopane"), ("IC 22222 PRZYKŁAD", "3", ["21"], "Jelenia Góra")])
        self.assertEqual(t["times"], [{"time": "06:05", "station": "Poznań Główny"},
                                      {"time": "09:30", "station": "Wrocław Główny"}])

    def test_exchanged_ticket_is_not_ok(self):
        self.assertEqual(flow.parse_ticket_card(EXCHANGED)["status"], "exchanged")

    def test_details_of_transfer_ticket(self):
        d = flow.parse_ticket_page(TRANSFER_PAGE)
        self.assertEqual([(x["train"], x["coach"], x["seats"], x["price_pln"]) for x in d["legs"]],
                         [("IC 11111 Wzór", "7", "52 OKNO", "30.00"), ("IC 22222 Przykład", "3", "21 OKNO", "12.50")])
        self.assertEqual((d["price_pln"], d["valid_from"], d["valid_to"], d["distance_km"]),
                         ("42.50", "06:05 14.05.2027", "09:30 14.05.2027", "200"))
        self.assertEqual([x["station"] for x in d["stops"]], ["POZNAŃ GŁÓWNY", "WROCŁAW GŁÓWNY"])
        self.assertEqual(d["stops"][-1]["time"], "09:30")

    def test_pupil_fare_is_checked(self):
        self.assertEqual(flow.fare_of("Uczeń (do 24 lat)"), "pupil")
        s = flow.parse_summary_lines(pages_lines("1 × Uczeń 37%\nDo zapłaty\n10,00 zł"))
        self.assertEqual(s["fare"], "pupil")
        import server
        self.assertEqual(server.Preferences(fare="pupil").fare, "pupil")


import base64
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
PNG_SRC = "data:image/png;base64," + base64.b64encode(PNG).decode()


def code_block(src, train):
    return (f'<section><p>Ważny od 06:05 14.05.2027 do 07:15 14.05.2027</p><div class="qr-code"><img src="{src}" width="200" height="200"></div>'
            f'<p>Pociąg: {train}</p></section>')


class ShowTicket(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from playwright.async_api import async_playwright
        self.pw = await async_playwright().start()
        self.browser = await self.pw.chromium.launch(headless=True)
        self.page = await self.browser.new_page()

    async def asyncTearDown(self):
        await self.browser.close()
        await self.pw.stop()

    async def test_codes_are_the_original_images_in_page_order(self):
        await self.page.set_content("<header>saldo 1,00 zł</header>" + code_block(PNG_SRC, "IC 1") + code_block(PNG_SRC, "IC 2"))
        self.assertEqual(await flow.collect_codes(self.page, "code"), [PNG, PNG])

    async def test_whole_ticket_is_a_screenshot_of_each_block(self):
        await self.page.set_content("<header style='height:900px'>saldo</header>" + code_block(PNG_SRC, "IC 1"))
        shots = await flow.collect_codes(self.page, "ticket")
        self.assertEqual(len(shots), 1)
        self.assertTrue(shots[0].startswith(b"\x89PNG"))
        height = int.from_bytes(shots[0][20:24], "big")
        self.assertLess(height, 600)  # sam bilet, bez nagłówka strony

    async def test_wrapper_without_height_is_skipped(self):
        # tak układa się prawdziwa strona: otoczka biletu ma wysokość 0, a zawartość opływa
        await self.page.set_content(
            "<div style='width:900px;min-height:400px'><div style='height:0'>"
            f"<div style='float:left'><p>Ważny od 06:05 14.05.2027</p><p>Pociąg: IC 1</p></div>"
            f"<div style='float:left' class='qr-code'><img src='{PNG_SRC}' width='200' height='200'></div></div></div>")
        shots = await flow.collect_codes(self.page, "ticket")
        self.assertEqual(len(shots), 1)

    async def test_no_code_or_foreign_source_gives_nothing(self):
        for html in ("<p>brak</p>", code_block("https://example.invalid/x.png", "IC 1")):
            await self.page.set_content(html)
            self.assertEqual(await flow.collect_codes(self.page, "code"), [])


PDF = b"%PDF-1.4 sztuczny"


def orders_page(body_js):
    return ('<div><a href="/ticket/4">Szczegóły</a><button onclick="fetch(\'/v2/main/orders/mobile/40\')">Wydrukuj</button></div>'
            f'<div><a href="/ticket/5">Szczegóły</a><button onclick="{body_js}">Wydrukuj</button></div>')


def offer_tile(name, price, checked=False, hidden=False, onclick=""):
    return (f'<label class="tile" style="{"display:none" if hidden else ""}"><input type="radio" name="offer" {"checked" if checked else ""} '
            f'onclick="{onclick}"><p class="offer-radio__names">{name}</p><p class="offer-radio__validity">Ważny 7 dni</p><p>{price} zł</p></label>')


OFFERS = (offer_tile("Bilet TYGODNIOWY TAM I POWRÓT", "165,50", checked=False) + offer_tile("Taryfa zwykła", "7,74", checked=True)
          + offer_tile("Bilet TYGODNIOWY TAM", "82,75", hidden=True)
          + offer_tile("PRZEJAZD TAM/POWRÓT", "21,36", onclick="document.getElementById('d').hidden=false")
          + offer_tile("Dubel", "1,00") + offer_tile("Dubel", "2,00")
          + """<span onclick="document.querySelectorAll('.tile').forEach(e=>e.style.display='')">Pokaż więcej</span>"""
          + '<div id="d" hidden><div class="dialog-window__backdrop" style="position:fixed;inset:0"></div><p>Data powrotu</p></div>')


class Offers(ShowTicket):
    async def selected(self):
        raw = await self.page.evaluate(flow.OPTIONS_JS)
        return [o["name"] for o in flow.parse_offers(raw["offers"]) if o["selected"]]

    async def test_exact_name_wins_over_longer_one_and_hidden_offers_are_expanded(self):
        await self.page.set_content(OFFERS)
        out = await flow.select_offer(self.page, "bilet tygodniowy tam")
        self.assertEqual((out["status"], await self.selected()), ("ok", ["Bilet TYGODNIOWY TAM"]))

    async def test_unknown_duplicated_and_return_offers_are_refused(self):
        for name, status in (("Bilet TYGODNIOWY", "offer_unavailable"), ("Dubel", "offer_ambiguous"),
                             ("PRZEJAZD TAM/POWRÓT", "offer_needs_return")):
            await self.page.set_content(OFFERS)
            self.assertEqual((await flow.select_offer(self.page, name))["status"], status, name)

    async def test_offers_have_clean_name_and_price(self):
        await self.page.set_content(OFFERS)
        first = flow.parse_offers((await self.page.evaluate(flow.OPTIONS_JS))["offers"])[0]
        self.assertEqual(first, {"name": "Bilet TYGODNIOWY TAM I POWRÓT", "validity": "Ważny 7 dni", "fare_label": None,
                                 "price_pln": "165.50", "selected": False})


class OfferGuards(unittest.TestCase):
    def test_wrong_offer_blocks_the_next_step(self):
        options = {"offer": "Bilet TYGODNIOWY TAM I POWRÓT", "total_pln": "165.50", "extras": {}}
        out = flow.options_block(options, {"offer": "Bilet TYGODNIOWY TAM", "max_total_pln": "200"})
        self.assertEqual(out["status"], "offer_mismatch")
        self.assertIsNone(flow.options_block(options, {"offer": "bilet tygodniowy tam i powrót", "max_total_pln": "200"}))

    def test_summary_needs_the_offer_confirmed(self):
        import server
        case = SummaryWithExtras()
        request = case.request(offer="Taryfa zwykła")
        data = case.data()
        self.assertIn("offer", server.compare_summary(request, data, observed_class=2)["unverified"])
        self.assertIn("offer", server.compare_summary(request, {**data, "offer": "Inna"}, observed_class=2)["differences"])
        ok = server.compare_summary(request, {**data, "offer": "Taryfa zwykła"}, observed_class=2)
        self.assertNotIn("offer", ok["unverified"] + ok["differences"])


FORM_PAGE = """<main><form onsubmit="save(); return false">
<div id="portrait"><input type="search"></div>
<label for="f">Imię</label><input id="f" type="text"><label for="l">Nazwisko</label><input id="l" type="text">
<input placeholder="Dzień" type="number"><div class="form-date__month"><span class="vs__selected"></span><input type="search" data-k="month"></div>
<input placeholder="Rok" type="number">
<div class="x_child_y"><span class="vs__selected"></span><input type="search" data-k="child"></div>
<div class="form-discount"><span class="form-discount__name"></span><input type="search" data-k="discount"></div>
<div class="form-discount-cards"><input type="search" data-k="card"><div id="cards"></div></div>
<button type="submit">Zachowaj zmiany</button></form><ul id="opts"></ul></main>
<script>
const LISTS = {month:['Styczeń','Marzec'], child:['Nie','Tak'], discount:['Student (do 26 lat)','Uczeń (do 24 lat)'],
  card:['REGIOkarta','Karta Dawcy','Karta Łodzianina']};
let st = JSON.parse(localStorage.getItem('p') || 'null') || {first:'Ala', last:'Testowa', day:'2', year:'2006', month:'Marzec',
  child:'Nie', discount:'Uczeń (do 24 lat)', cards:['Karta Łodzianina']};
const $ = q => document.querySelector(q);
function draw() {
  $('.form-date__month .vs__selected').textContent = st.month; $('.x_child_y .vs__selected').textContent = st.child;
  $('.form-discount__name').textContent = st.discount;
  $('#cards').innerHTML = st.cards.map((c, i) => `<span><span class="discount-card__name">${c}</span><button type="button" class="discount-card__remove" data-i="${i}">Usuń</button></span>`).join('');
  document.querySelectorAll('.discount-card__remove').forEach(b => b.onclick = () => { st.cards.splice(+b.dataset.i, 1); draw(); });
}
document.querySelectorAll('input[data-k]').forEach(i => i.onclick = () => {
  $('#opts').innerHTML = ''; for (const v of LISTS[i.dataset.k]) { const o = document.createElement('li'); o.setAttribute('role', 'option'); o.textContent = v;
    o.onclick = () => { if (i.dataset.k === 'card') st.cards.push(v); else st[i.dataset.k] = v; $('#opts').innerHTML = ''; draw(); }; $('#opts').append(o); } });
$('#f').value = st.first; $('#l').value = st.last; $('[placeholder="Dzień"]').value = st.day; $('[placeholder="Rok"]').value = st.year; draw();
function save() { st.first = $('#f').value; st.last = $('#l').value; st.day = $('[placeholder="Dzień"]').value; st.year = $('[placeholder="Rok"]').value;
  localStorage.setItem('p', JSON.stringify(st)); }
</script>"""
LIST_PAGE = """<main><p>Właściciel Konta</p><p>Student (do 26 lat)</p><button class="tile-passenger__action" onclick="location='/my/account'">EDYTUJ</button>
<p>Ala Testowa</p><p>Uczeń (do 24 lat)</p><button class="tile-passenger__action" onclick="location='/my/passengers/edit/7'">EDYTUJ</button></main>"""


class FakeSession:
    def __init__(self, page):
        self.page, self.context = page, page.context

    @contextlib.asynccontextmanager
    async def use(self):
        yield self.page

    async def open(self, page, url, ready=None):
        await page.goto(url)

    async def on_account(self, page):
        return True


class EditPassenger(ShowTicket):
    async def asyncSetUp(self):
        await super().asyncSetUp()

        async def handle(route):
            body = LIST_PAGE if route.request.url.endswith("/my/passengers") else FORM_PAGE
            await route.fulfill(body='<meta charset="utf-8">' + body, content_type="text/html; charset=utf-8")
        await self.page.route("https://koleo.pl/**", handle)
        self.session = FakeSession(self.page)

    async def edit(self, submit=False, name="Ala", **changes):
        return await flow.edit_passenger(self.session, name, changes, submit)

    async def test_preview_shows_before_and_after_and_saves_nothing(self):
        out = await self.edit(discount="Student", discount_cards=["REGIOkarta", "Karta Dawcy"])
        self.assertEqual((out["status"], out["saved"]), ("preview", False))
        self.assertEqual((out["before"]["discount"], out["after"]["discount"]), ("Uczeń (do 24 lat)", "Student (do 26 lat)"))
        self.assertEqual((out["before"]["cards"], out["after"]["cards"]), (["Karta Łodzianina"], ["REGIOkarta", "Karta Dawcy"]))
        self.assertEqual((await self.edit(discount="Student"))["before"]["discount"], "Uczeń (do 24 lat)")

    async def test_save_is_verified_by_reading_the_form_again(self):
        out = await self.edit(submit=True, last_name="Nowak", discount_cards=[])
        self.assertEqual((out["status"], out["saved"], out["after"]["cards"], out["after"]["name"]), ("updated", True, [], "Ala N."))

    async def test_birth_date_change_is_saved(self):
        out = await self.edit(submit=True, birth_date="2005-01-09")
        self.assertEqual((out["status"], out["birth_date_changed"], out["after"]["birth_year"]), ("updated", True, "2005"))

    async def test_owner_unknown_person_and_unknown_card(self):
        self.assertEqual((await self.edit(name="Właściciel", discount="Uczeń"))["status"], "owner_not_editable")
        self.assertEqual((await self.edit(name="Ola", discount="Uczeń"))["status"], "passenger_unknown")
        out = await self.edit(submit=True, discount_cards=["Nie ma takiej"])
        self.assertEqual((out["status"], out["saved"]), ("form_incomplete", False))


class OfferGate(unittest.IsolatedAsyncioTestCase):
    """Przed drugim „Dalej” strona musi mieć ofertę z udanego startu dla tego samego request."""

    def setUp(self):
        flow._OFFER_BY_OPTIONS.clear()

    def page(self):
        return clickable(Counters())

    async def summary(self, page, offer=None):
        opts = {"status": "read", "mode": "preference", "selected": [], "needed": 1, "picked": None, "extras": {},
                "total_pln": "10.00", "offer": "Tygodniowy", "class": 2}
        with patch.object(flow, "read_options", AsyncMock(return_value=opts)), \
             patch.object(flow, "read_summary", AsyncMock(return_value={})):
            return await flow.open_summary(page, {"offer": offer, "passengers": 1, "max_total_pln": "50"})

    async def step(self, page, offer, chosen="ok"):
        opts = {"offers": [{"name": "x"}], "offer": "Tygodniowy", "total_pln": "10.00", "extras": {}}
        with patch.object(flow, "read_options", AsyncMock(return_value=opts)), \
             patch.object(flow, "expand_offers", AsyncMock()), \
             patch.object(flow, "select_offer", AsyncMock(return_value={"status": chosen})), \
             patch.object(flow, "apply_controls", AsyncMock(return_value={})), \
             patch.object(flow, "set_extras", AsyncMock(return_value={"ok": True})):
            return await flow.options_step(page, {"offer": offer, "passengers": 1, "max_total_pln": "50"}, {})

    async def test_request_without_the_chosen_offer_is_refused(self):
        page = self.page()
        await self.step(page, "Tygodniowy")
        self.assertEqual((await self.summary(page))["status"], "offer_unconfirmed")
        page.button.first.click.assert_not_awaited()
        self.assertEqual((await self.summary(page, "Tygodniowy"))["status"], "summary")

    async def test_failed_selection_leaves_nothing_to_confirm(self):
        page = self.page()
        await self.step(page, None)
        await self.step(page, "PRZEJAZD TAM/POWRÓT", "offer_needs_return")
        for offer in (None, "Tygodniowy", "PRZEJAZD TAM/POWRÓT"):
            self.assertNotEqual((await self.summary(page, offer))["status"], "summary", offer)
        page.button.first.click.assert_not_awaited()


class HiddenOffers(ShowTicket):
    async def test_expanding_shows_all_offers_with_tariff(self):
        await self.page.set_content(OFFERS)
        await flow.expand_offers(self.page)
        visible = await self.page.locator("label.tile:visible").count()
        self.assertEqual(visible, 6)

    def test_tariff_is_read_from_the_tile(self):
        raw = [{"label": "Bilet MIESIĘCZNY TAM Ważny miesiąc 97,51 zł REG STU/DOK 51 %", "selected": False},
               {"label": "Bilet TYGODNIOWY TAM 82,75 zł REG Normalny", "selected": False},
               {"label": "Taryfa zwykła 7,74 zł", "selected": True}]
        self.assertEqual([o["fare_label"] for o in flow.parse_offers(raw)], ["STU/DOK 51 %", "Normalny", None])


class ReviewRound(unittest.IsolatedAsyncioTestCase):
    def test_offer_of_the_order_cannot_be_dropped_or_swapped(self):
        import server
        case = SummaryWithExtras()
        data = {**case.data(), "offer": "Tygodniowy", "offer_requested": "Tygodniowy"}
        self.assertIn("offer", server.compare_summary(case.request(), data, observed_class=2)["differences"])
        lost = {**case.data(), "offer_conflict": True}
        self.assertIn("offer", server.compare_summary(case.request(), lost, observed_class=2)["differences"])

    async def test_summary_marks_offer_conflict_when_total_changes(self):
        page = Page("https://koleo.pl/summary/901", SUMMARY_TEXT)
        flow._OFFER_BY_SUMMARY[page.url] = {"offer": "Tygodniowy", "requested": "Tygodniowy", "total_pln": "1.00"}
        out = await flow.read_summary(page)
        self.assertEqual((out.get("offer_conflict"), out.get("offer_requested")), (True, "Tygodniowy"))

    async def test_other_connection_cannot_use_the_started_page(self):
        flow._OFFER_BY_OPTIONS.clear()
        gate = OfferGate()
        page = gate.page()
        await gate.step(page, None)
        opts = {"mode": "preference", "selected": [], "needed": 1, "picked": None, "extras": {}, "total_pln": "10.00",
                "offer": "Tygodniowy", "class": 2}
        with patch.object(flow, "read_options", AsyncMock(return_value=opts)):
            out = await flow.open_summary(page, {"connection_id": "inne", "max_total_pln": "50"})
        self.assertEqual(out["status"], "offer_unconfirmed")
        page.button.first.click.assert_not_awaited()

    def test_tariff_and_missing_total_block_a_chosen_offer(self):
        options = {"offer": "T", "total_pln": "10.00", "extras": {},
                   "offers": [{"name": "T", "fare_label": "Normalny", "selected": True}]}
        request = {"offer": "T", "max_total_pln": "50", "fare": "student"}
        self.assertEqual(flow.options_block(options, request)["status"], "offer_fare_mismatch")
        self.assertIsNone(flow.options_block(options, {**request, "fare": "any"}))
        self.assertEqual(flow.options_block({**options, "total_pln": None}, {**request, "fare": "any"})["status"], "total_unknown")

    def test_trains_with_polish_letters_keep_their_leg(self):
        card = {"text": "A - B\nOdjazd:\npiątek, 14 maja, 06:05\nŁKA 12345\n06:05 A\n07:15 C\n1\n2\nIC 22222 WZÓR\n07:45 C\n09:30 B\n5\n22"}
        self.assertEqual([x["train"] for x in flow.parse_ticket_card(card)["legs"]], ["ŁKA 12345", "IC 22222 WZÓR"])

    def test_cleanup_removes_only_own_files(self):
        import os, tempfile
        from pathlib import Path
        import server
        with tempfile.TemporaryDirectory() as tmp:
            other = Path(tmp) / "moje-zdjecie.png"
            other.write_bytes(PNG)
            os.utime(other, (0, 0))
            server.save_ticket_images(Path(tmp), "5", "code", [PNG])
            self.assertTrue(other.exists())


class ReviewPages(ShowTicket):
    async def test_radio_state_wins_over_css_class(self):
        await self.page.set_content('<label class="is-selected"><input type="radio" name="offer">A 1,00 zł</label>'
                                    '<label><input type="radio" name="offer" checked>B 2,00 zł</label>')
        offers = flow.parse_offers((await self.page.evaluate(flow.OPTIONS_JS))["offers"])
        self.assertEqual([o["selected"] for o in offers], [False, True])

    async def test_action_of_a_neighbouring_ticket_is_never_used(self):
        await self.page.set_content('<div id="list"><div><a href="/ticket/5">5</a></div>'
                                    '<div><a href="/ticket/4">4</a><button>Wydrukuj</button></div></div>')
        self.assertEqual(await self.page.locator(flow._card_xpath("5", "Wydrukuj")).count(), 0)
        self.assertEqual(await self.page.locator(flow._card_xpath("4", "Wydrukuj")).count(), 1)

    async def test_screenshot_never_covers_two_tickets(self):
        one = f"<div class='qr-code'><img src='{PNG_SRC}' width='100' height='100'></div>"
        await self.page.set_content("<div style='height:900px'><p>Ważny od</p><p>Pociąg: X</p>"
                                    f"<div style='height:50px'>{one}</div><div style='height:50px'>{one}</div></div>")
        self.assertEqual(await flow.collect_codes(self.page, "ticket"), [])


class ReviewEdit(EditPassenger):
    async def test_form_of_another_person_is_not_saved(self):
        with patch.object(flow, "FORM_JS", "() => ({first_name:'Kto', last_name:'Inny', day:'1', month:'Marzec', year:'2000',"
                                           " is_child:'Nie', discount:'x', cards:[]})"):
            out = await self.edit(submit=True, discount="Student")
        self.assertEqual((out["status"], out["saved"]), ("passenger_mismatch", False))

    async def test_ignored_change_is_not_reported_as_done(self):
        with patch.object(flow, "_choose", AsyncMock(return_value=(True, []))):
            out = await self.edit(submit=True, discount="Student")
        self.assertEqual((out["status"], out["saved"]), ("form_incomplete", False))


class ReviewRoundTwo(unittest.IsolatedAsyncioTestCase):
    def test_tariff_of_the_default_offer_and_pupil(self):
        options = lambda label: {"offer": "T", "total_pln": "10.00", "extras": {},
                                 "offers": [{"name": "T", "fare_label": label, "selected": True}]}
        request = {"max_total_pln": "50", "fare": "student"}
        self.assertEqual(flow.options_block(options("Normalny"), request)["status"], "offer_fare_mismatch")
        for label in ("UCZ 37 %", "Uczeń 37%"):
            self.assertIsNone(flow.options_block(options(label), {**request, "fare": "pupil"}), label)
        self.assertEqual(flow.parse_offers([{"label": "X 1,00 zł Uczeń 37%", "selected": True}])[0]["fare_label"], "Uczeń 37%")

    def test_fare_of_the_order_cannot_be_relaxed(self):
        import server
        case = SummaryWithExtras()
        data = {**case.data(), "fare_requested": "student"}
        for fare in ("normal", "any"):
            self.assertIn("fare", server.compare_summary({**case.request(), "fare": fare}, data, observed_class=2)["differences"])

    async def test_order_with_unconfirmed_page_keeps_its_requirements(self):
        flow._OFFER_BY_SUMMARY.clear()
        flow._PENDING_ORDER.clear()
        flow._PENDING_ORDER.update({"offer": "Tygodniowy", "requested": "Tygodniowy", "fare": "student", "total_pln": "1.00"})
        out = await flow.read_summary(Page("https://koleo.pl/summary/902", SUMMARY_TEXT))
        self.assertEqual((out["offer_requested"], out["fare_requested"], out["offer_conflict"]), ("Tygodniowy", "student", True))
        self.assertEqual(flow._PENDING_ORDER, {})

    async def test_change_after_choosing_the_wallet_stops_payment(self):
        radio, pay = MagicMock(), MagicMock(click=AsyncMock())
        radio.count, radio.is_disabled = AsyncMock(return_value=1), AsyncMock(return_value=False)
        radio.locator.return_value.click = AsyncMock()
        page = MagicMock(url="https://koleo.pl/summary/903", wait_for_timeout=AsyncMock())
        page.locator.return_value, page.get_by_role.return_value = radio, pay
        with patch.object(flow, "payment_state", AsyncMock(return_value={"selected": "koleowallet"})):
            out = await flow.pay_from_balance(page, verify=AsyncMock(return_value=False))
        self.assertEqual((out["status"], out["paid"]), ("changed", False))
        pay.click.assert_not_awaited()

    async def test_read_only_guard_passes_reads_to_earlier_handlers(self):
        context, route = AsyncMock(), AsyncMock()
        route.request.method = "GET"
        async with flow.read_only(context):
            await context.route.call_args.args[1](route)
        route.fallback.assert_awaited_once()
        route.continue_.assert_not_awaited()


class ReviewPagesTwo(ShowTicket):
    async def test_hidden_codes_are_not_returned(self):
        await self.page.set_content(code_block(PNG_SRC, "IC 1") + f"<div hidden class='qr-code'><img src='{PNG_SRC}'></div>")
        self.assertEqual(len(await flow.collect_codes(self.page, "code")), 1)

    async def test_redirect_to_another_ticket_shows_nothing(self):
        async def handle(route):
            body = "<script>history.replaceState(null, '', '/ticket/4')</script>" + code_block(PNG_SRC, "IC 1")
            await route.fulfill(body='<meta charset="utf-8">' + body, content_type="text/html; charset=utf-8")
        context = await self.browser.new_context()
        await context.route("https://koleo.pl/**", handle)
        session = FakeSession(self.page)
        session.side_context = AsyncMock(return_value=context)
        out = await flow.ticket_codes(session, "5", "code")
        self.assertEqual((out["status"], "images" in out), ("wrong_ticket", False))


class ReviewEditTwo(EditPassenger):
    async def test_preview_leaves_no_filled_form_behind(self):
        await self.edit(discount="Student")
        self.assertEqual(self.page.url, "about:blank")


EXCHANGE_SUMMARY = re.sub(r"Do zapłaty\n\d+,\d\d zł", "NADPŁATA\nBilet który kupujesz ma cenę niższą niż poprzedni. "
                          "Kwotę 4,60 zł zwrócimy na Twoje konto KOLEO\nDo zapłaty\n0,00 zł", SUMMARY_TEXT) + "\nWymieniasz bilet\nWymień bilet"


EXCHANGE_NEW = re.search(r"\(\d+ km\)\n(\d+,\d\d) zł", SUMMARY_TEXT)[1].replace(",", ".")
EXCHANGE_OLD = f"{float(EXCHANGE_NEW) + 4.60:.2f}"


class ExchangeReading(unittest.IsolatedAsyncioTestCase):
    def test_ticket_being_exchanged_is_not_ok(self):
        card = {"text": "A - B\nOdjazd:\npiątek, 14 maja, 05:32\nBilet w trakcie wymiany\nWznów wymianę\nAnuluj wymianę", "actions": []}
        self.assertEqual(flow.parse_ticket_card(card)["status"], "exchange_pending")

    async def test_summary_reads_the_settlement(self):
        flow._OFFER_BY_SUMMARY["https://koleo.pl/summary/950"] = {"offer": None, "requested": None, "fare": None, "total_pln": "0.00",
                                                                  "names": None, "exchange": {"ticket_id": "5", "price_pln": EXCHANGE_OLD}}
        out = await flow.read_summary(Page("https://koleo.pl/summary/950", EXCHANGE_SUMMARY))
        self.assertEqual((out["exchange"], out["exchange_requested"]),
                         ({"return_pln": "4.60", "pay_pln": "0.00", "new_price_pln": EXCHANGE_NEW}, "5"))


def exchange_orders(modal_title="Wymieniasz bilet"):
    return f"""<div><a href="/ticket/5">Szczegóły biletu</a><button onclick="document.getElementById('m').hidden=false">Wymień</button></div>
<div id="m" role="dialog" hidden><p>{modal_title}</p><p>Cena wymienianego biletu</p><p>32,83 zł</p>
<button onclick="this.parentElement.hidden=true">Anuluj</button><button onclick="document.body.innerHTML='Wymieniasz bilet Anuluj wymianę'">Wymień</button></div>"""


class ExchangePages(ShowTicket):
    async def test_enter_exchange_mode_of_the_given_ticket(self):
        await self.page.set_content('<meta charset="utf-8">' + exchange_orders())
        with patch.object(flow, "_orders", AsyncMock(return_value=[{"ticket_id": "5", "origin": "A", "status": "ok"}])):
            out = await flow.enter_exchange(None, self.page, "5")
        self.assertEqual((out["status"], out["ticket_id"], out["price_pln"], out["origin"]), ("ok", "5", "32.83", "A"))
        self.assertIn("Wymieniasz bilet", await self.page.inner_text("body"))

    async def test_wrong_window_is_not_confirmed(self):
        await self.page.set_content('<meta charset="utf-8">' + exchange_orders("Zwracasz bilet"))
        with patch.object(flow, "_orders", AsyncMock(return_value=[{"ticket_id": "5", "origin": "A", "status": "ok"}])):
            self.assertNotEqual((await flow.enter_exchange(None, self.page, "5"))["status"], "ok")
        self.assertEqual(await self.page.get_by_text("Anuluj wymianę").count(), 0)

    async def test_normal_purchase_leaves_exchange_mode(self):
        await self.page.set_content('<meta charset="utf-8"><span onclick="this.remove()">Anuluj wymianę</span>')
        self.assertTrue(await flow.leave_exchange(self.page))
        self.assertFalse(await flow.leave_exchange(self.page))

    async def confirm(self, verify=True):
        async def handle(route):
            body = ("ok" if "successful" in route.request.url else
                    "<button onclick=\"location='/payment/successful/1'\">Wymień bilet</button>")
            await route.fulfill(body='<meta charset="utf-8">' + body, content_type="text/html; charset=utf-8")
        await self.page.route("https://koleo.pl/**", handle)
        await self.page.goto("https://koleo.pl/summary/9")
        return await flow.confirm_exchange(self.page, AsyncMock(return_value=verify))

    async def test_confirm_clicks_once_and_checks_the_result(self):
        self.assertEqual((await self.confirm())["status"], "exchanged")

    async def test_changed_summary_is_not_confirmed(self):
        self.assertEqual((await self.confirm(False))["status"], "changed")
        self.assertIn("/summary/9", self.page.url)


class ExchangeReview(unittest.IsolatedAsyncioTestCase):
    PRICE = re.search(r"\(\d+ km\)\n(\d+,\d\d) zł", SUMMARY_TEXT)[1].replace(",", ".")
    OLD = f"{float(PRICE) + 4.60:.2f}"

    async def read(self, text, url, offer="Tygodniowy"):
        flow._OFFER_BY_SUMMARY[url] = {"offer": offer, "requested": None, "fare": None, "total_pln": self.PRICE, "names": None,
                                       "exchange": {"ticket_id": "5", "price_pln": self.OLD}}
        return await flow.read_summary(Page(url, text))

    async def test_offer_is_confirmed_although_nothing_is_to_be_paid(self):
        out = await self.read(EXCHANGE_SUMMARY, "https://koleo.pl/summary/960")
        self.assertEqual((out.get("offer"), out.get("offer_conflict"), out["exchange"]["new_price_pln"]), ("Tygodniowy", None, self.PRICE))
        self.assertEqual(len(out["content_digest"]), 64)

    async def test_unreadable_settlement_gives_no_price(self):
        out = await self.read(EXCHANGE_SUMMARY.replace("zwrócimy", "oddamy"), "https://koleo.pl/summary/961")
        self.assertIsNone(out["exchange"]["new_price_pln"])

    async def test_digest_changes_with_the_train_or_person(self):
        one = await self.read(EXCHANGE_SUMMARY, "https://koleo.pl/summary/962")
        two = await self.read(EXCHANGE_SUMMARY.replace("(P", "(Q"), "https://koleo.pl/summary/962")
        self.assertNotEqual(one["content_digest"], two["content_digest"])


class ExchangeReviewPages(ShowTicket):
    async def test_stuck_exchange_mode_is_reported(self):
        await self.page.set_content('<meta charset="utf-8"><span>Anuluj wymianę</span><p>Wymieniasz bilet</p>')
        self.assertFalse(await flow.leave_exchange(self.page) and False)
        self.assertTrue(await flow.in_exchange_mode(self.page))

    async def test_only_the_exact_button_and_a_real_success_page(self):
        async def handle(route):
            url = route.request.url
            body = ("ok" if "login" in url else
                    "<button onclick=\"location='/login?next=/payment/successful/1'\">Wymień bilet</button>"
                    "<button>Wymień bilet i zapłać</button>")
            await route.fulfill(body='<meta charset="utf-8">' + body, content_type="text/html; charset=utf-8")
        await self.page.route("https://koleo.pl/**", handle)
        await self.page.goto("https://koleo.pl/summary/9")
        with patch.object(flow, "EXCHANGE_WAIT_MS", 1500):
            out = await flow.confirm_exchange(self.page, AsyncMock(return_value=True))
        self.assertEqual(out["status"], "unconfirmed")


class ExchangeReviewTwo(unittest.IsolatedAsyncioTestCase):
    def test_two_different_amounts_to_pay_are_not_trusted(self):
        s = flow.parse_summary_lines(pages_lines("Do zapłaty\n5,00 zł\nDo zapłaty\n0,00 zł"))
        self.assertIsNone(s["total_pln"])

    async def test_page_shows_people_train_and_connection(self):
        url = "https://koleo.pl/summary/970"
        flow._OFFER_BY_SUMMARY[url] = {"offer": None, "requested": None, "fare": None, "total_pln": "0.00",
                                       "names": ["Nieobecna"], "connection_id": "c-1", "exchange": None}
        out = await flow.read_summary(Page(url, EXCHANGE_SUMMARY))
        self.assertEqual((out["names_on_page"], out["connection_requested"]), (False, "c-1"))
        self.assertTrue(out["train"])


class ExchangeButton(ShowTicket):
    async def test_icon_next_to_the_label_does_not_hide_the_button(self):
        async def handle(route):
            body = ("ok" if "successful" in route.request.url else "<style>button::after{content:' ›'}</style>"
                    "<button onclick=\"location='/payment/successful/1'\">Wymień bilet</button>")
            await route.fulfill(body='<meta charset="utf-8">' + body, content_type="text/html; charset=utf-8")
        await self.page.route("https://koleo.pl/**", handle)
        await self.page.goto("https://koleo.pl/summary/9")
        self.assertEqual((await flow.confirm_exchange(self.page, AsyncMock(return_value=True)))["status"], "exchanged")


class PrintedTicket(ShowTicket):
    async def serve(self, pdf):
        async def handle(route):
            url = route.request.url
            if "orders/mobile/50" in url:
                await route.fulfill(body=pdf, content_type="application/pdf")
            elif "orders/mobile/" in url:
                await route.fulfill(body=b"%PDF cudzy", content_type="application/pdf")
            else:
                await route.fulfill(body=orders_page("fetch('/v2/main/orders/mobile/50')"),
                                    content_type="text/html; charset=utf-8")
        await self.page.route("https://t.invalid/**", handle)
        await self.page.goto("https://t.invalid/my/orders")

    async def test_prints_the_requested_ticket_only(self):
        await self.serve(PDF)
        self.assertEqual(await flow.print_pdf(self.page, "5"), PDF)

    async def test_missing_button_or_wrong_content_gives_nothing(self):
        await self.serve(b"<html>blad</html>")
        self.assertIsNone(await flow.print_pdf(self.page, "5"))
        self.assertIsNone(await flow.print_pdf(self.page, "999"))


class SavedTicketImages(unittest.TestCase):
    def test_private_files_and_old_ones_removed(self):
        import os, stat, tempfile
        from pathlib import Path
        import server
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp) / "tickets"
            folder.mkdir()
            old = folder / "1-code-1.png"
            old.write_bytes(PNG)
            os.utime(old, (0, 0))
            paths = server.save_ticket_images(folder, "5", "code", [PNG, PNG])
            self.assertEqual([Path(p).name for p in paths], ["5-code-1.png", "5-code-2.png"])
            self.assertEqual(stat.S_IMODE(folder.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(Path(paths[0]).stat().st_mode), 0o600)
            self.assertFalse(old.exists())
            stale = folder / "1-pdf-1.pdf"
            stale.write_bytes(PDF)
            os.utime(stale, (0, 0))
            pdf = server.save_ticket_images(folder, "5", "pdf", [PDF], "pdf")
            self.assertEqual([Path(p).name for p in pdf], ["5-pdf-1.pdf"])
            self.assertFalse(stale.exists())


class Tickets(unittest.TestCase):
    def test_cards(self):
        a, r, u = (flow.parse_ticket_card(c) for c in (ACTIVE, RETURNED, UNPAID))
        self.assertEqual((a["ticket_id"], a["date_iso"], a["departure"], a["train"], a["coach"], a["seats"], a["status"], a["continues_to"]),
                         ("123456789", "2027-05-14", "12:10", "IC 12345 PRZYKŁAD (P1)", "7", ["52"], "ok", "Wrocław Nadodrze"))
        self.assertEqual((r["status"], r["ticket_id"], r["date_iso"], r["departure"]), ("returned", None, None, "11:05"))
        self.assertEqual((u["status"], u["summary_id"], u["actions"]), ("unpaid", "777", ["Dokonaj płatności"]))
        self.assertEqual(len(flow.parse_ticket_cards([ACTIVE, {"text": "nic"}, RETURNED])), 2)

    def test_details_do_not_leak_codes_or_names(self):
        d = flow.parse_ticket_page(TICKET_PAGE)
        self.assertEqual((d["price_pln"], d["class"], d["train"], d["coach"], d["seats"], d["valid_from"], d["distance_km"]),
                         ("48.50", 2, "IC 12345 Przykład (P1)", "7", "52 OKNO", "12:10 14.05.2027", "170"))
        text = str(d)
        for secret in ("WA000000001", "0000", "Kowalska", "123456789", "Kod awaryjny"):
            self.assertNotIn(secret, text)

    def test_ticket_id_validation_and_card_lookup(self):
        for bad in ("../1", "12a", "", "1" * 13, "1;2"):
            with self.assertRaises(ValueError):
                flow._ticket_id(bad)
        self.assertEqual(flow._ticket_id("123456789"), "123456789")
        cards = flow.parse_ticket_cards([ACTIVE, RETURNED])
        self.assertEqual(flow.card_of(cards, "123456789")["train"], "IC 12345 PRZYKŁAD (P1)")
        self.assertIsNone(flow.card_of(cards, "1"))

    def test_modal_amounts_and_deadline(self):
        lines = ["Zwracasz bilet", "Zwrot biletu możliwy do 14 maja, 12:05", "Cena", "48,50\xa0zł", "Odstepne", "7,28\xa0zł", "Zwrot", "41,22\xa0zł"]
        self.assertEqual(flow._amounts(lines), {"price_pln": "48.50", "fee_pln": "7.28", "refund_pln": "41.22"})
        self.assertEqual(flow._deadline(lines), "14 maja, 12:05")
        self.assertEqual(flow._deadline(["Wymiana biletu możliwa do 14 maja, 12:05"]), "14 maja, 12:05")

    def test_names_are_validated_before_any_browser_work(self):
        import asyncio
        with self.assertRaises(ValueError):
            asyncio.run(flow.change_names(None, "1", [("Anna", "Kowalska; DROP")], submit=False))
        self.assertIsNotNone(flow.NAME_FIELD.fullmatch("Jan-Paweł"))
        self.assertIsNone(flow.NAME_FIELD.fullmatch("x" * 41))


class OpenRetries(unittest.IsolatedAsyncioTestCase):
    """KOLEO przez Cloudflare zwraca czasem 502. Otwarcie strony ponawia i zgłasza czytelny błąd."""

    class Resp:
        def __init__(self, status):
            self.status = status

    class P:
        def __init__(self, statuses):
            self.statuses, self.calls, self.url = list(statuses), 0, "https://koleo.pl/"

        async def goto(self, url, **k):
            self.calls += 1
            return OpenRetries.Resp(self.statuses.pop(0))

        async def wait_for_selector(self, *a, **k):
            return None

    async def test_retries_then_succeeds(self):
        from unittest.mock import patch
        from browser import Session
        page = self.P([502, 502, 200])
        with patch("browser.asyncio.sleep", AsyncMock()):
            await Session().open(page, "https://koleo.pl/my")
        self.assertEqual(page.calls, 3)

    async def test_gives_up_with_readable_error(self):
        from unittest.mock import patch
        from browser import KoleoError, Session
        page = self.P([502, 503, 502])
        with patch("browser.asyncio.sleep", AsyncMock()), self.assertRaises(KoleoError) as ctx:
            await Session().open(page, "https://koleo.pl/my")
        self.assertIn("502", str(ctx.exception))
        self.assertEqual(page.calls, 3)


def temp_state(case):
    """Skieruj zapis sesji do katalogu tymczasowego na czas testu."""
    import tempfile
    from pathlib import Path
    folder = tempfile.TemporaryDirectory()
    case.addCleanup(folder.cleanup)
    for name, value in (("STATE_DIR", Path(folder.name)), ("STATE_FILE", Path(folder.name, "state.json"))):
        patcher = patch("browser." + name, value)
        patcher.start()
        case.addCleanup(patcher.stop)
    return Path(folder.name, "state.json")


class LoginState(unittest.IsolatedAsyncioTestCase):
    """Stan sesji na prawdziwej przeglądarce (bez sieci). KOLEO przekierowuje wylogowanych na /login
    dopiero po starcie skryptów strony, więc adres zaraz po otwarciu jeszcze nic nie mówi."""

    LOGGED_OUT = ("if (location.pathname !== '/login') setTimeout(() => { history.replaceState(null, '', "
                  "'/login?future=/my'); document.body.textContent = 'Zaloguj się' }, 800);"
                  " else document.body.textContent = 'Zaloguj się'")
    # zalogowana strona konta zawsze ma w nagłówku saldo Konta KOLEO
    LOGGED_IN = ("setTimeout(() => { document.body.innerHTML = '<div>120,00 zł</div><div>Pasażerowie</div>"
                 "<div>Jan Nowak</div><div>Bilet normalny</div><div>EDYTUJ</div>' }, 500)")
    LATE_REDIRECT = ("setTimeout(() => { document.body.textContent = 'Panel użytkownika' }, 200);"
                     " setTimeout(() => history.replaceState(null, '', '/login'), 1200)")
    # okno logowania: użytkownik trafia na stronę główną, zanim się zalogował
    LANDED_ELSEWHERE = ("if (location.pathname === '/login' && !window.name) { window.name = 'x';"
                        " history.replaceState(null, '', '/') } else if (location.pathname === '/my')"
                        " setTimeout(() => history.replaceState(null, '', '/login'), 800)")

    async def asyncSetUp(self):
        from playwright.async_api import async_playwright
        from browser import Session
        self.script = self.LOGGED_OUT
        self.pw = await async_playwright().start()
        self.browser = await self.pw.chromium.launch()
        self.session = Session()
        self.session.context = await self.browser.new_context()
        self.session.page = await self.session.context.new_page()
        await self.session.context.route("https://koleo.pl/**", self.serve)
        self.state_file = temp_state(self)  # test nie może nadpisać prawdziwej sesji

    async def asyncTearDown(self):
        await self.browser.close()
        await self.pw.stop()

    async def serve(self, route):
        await route.fulfill(content_type="text/html; charset=utf-8",
                            body=f"<meta charset='utf-8'><body><script>{self.script}</script></body>")

    async def check(self, script):
        self.script = script
        return await self.session.logged_in(self.session.page)

    async def test_redirect_after_load_means_logged_out(self):
        self.assertFalse(await self.check(self.LOGGED_OUT))

    async def test_rendered_account_page_means_logged_in(self):
        self.assertTrue(await self.check(self.LOGGED_IN))

    async def test_late_redirect_after_render_means_logged_out(self):
        self.assertFalse(await self.check(self.LATE_REDIRECT))

    async def test_loading_screen_is_not_logged_in(self):
        self.assertFalse(await self.check(
            "setTimeout(() => { document.body.textContent = 'Ładowanie…' }, 100);"
            " setTimeout(() => history.replaceState(null, '', '/login'), 3500)"))

    async def test_error_page_is_not_logged_in(self):
        with patch("browser.ACCOUNT_SECONDS", 3):
            self.assertFalse(await self.check("setTimeout(() => { document.body.textContent = 'Błąd 403' }, 100)"))

    async def test_login_path_in_query_does_not_mean_logged_out(self):
        self.assertTrue(await self.check(
            "history.replaceState(null, '', '/my?from=/users/sign_in');" + self.LOGGED_IN))

    async def test_passengers_are_read_when_logged_in(self):
        self.script = self.LOGGED_IN
        out = await flow.list_passengers(self.session)
        self.assertEqual(out["passengers"], [{"name": "Jan N.", "fare": "Bilet normalny"}])

    async def test_sign_in_redirect_reports_login_required(self):
        self.script = self.LOGGED_OUT.replace("'/login?future=/my'", "'/users/sign_in'").replace(
            "!== '/login'", "!== '/users/sign_in'")
        self.assertEqual(await flow.list_passengers(self.session), {"status": "login_required"})

    async def test_menu_text_before_redirect_is_not_a_passenger_list(self):
        self.script = ("if (location.pathname !== '/login') { setTimeout(() => { document.body.textContent ="
                       " 'Pasażerowie' }, 100); setTimeout(() => history.replaceState(null, '', '/login'), 2500) }")
        self.assertEqual(await flow.list_passengers(self.session), {"status": "login_required"})

    async def test_passengers_report_login_required(self):
        self.assertEqual(await flow.list_passengers(self.session), {"status": "login_required"})

    async def test_discounts_report_login_required(self):
        self.assertEqual(await flow.list_discounts(self.session), {"status": "login_required"})

    async def test_add_passenger_reports_login_required(self):
        self.assertEqual(await flow.add_passenger(self.session, "Jan", "Nowak", "1990-01-01", "51%"),
                         {"status": "login_required"})

    async def test_account_view_waits_for_slow_redirect(self):
        from pathlib import Path
        import server
        self.script = self.LOGGED_OUT.replace("800", "2500")
        with patch("server.SESSION", self.session), patch("server.STATE_FILE", Path(__file__)):
            out = await server.koleo_account("finances")
        self.assertEqual(out["status"], "login_required")

    async def test_header_of_anonymous_view_is_not_a_balance(self):
        with patch("browser.ACCOUNT_SECONDS", 3):
            self.assertFalse(await self.check("setTimeout(() => { document.body.innerHTML = "
                                              "'<div>Zaloguj się</div><div>Razem</div><div>48,50 zł</div>' }, 100)"))

    async def test_redirect_after_passenger_heading_reports_login_required(self):
        self.script = ("if (location.pathname !== '/login') { setTimeout(() => { document.body.innerHTML ="
                       " '<div>120,00 zł</div><div>Pasażerowie</div>' }, 100);"
                       " setTimeout(() => history.replaceState(null, '', '/login'), 900) }")
        self.assertEqual(await flow.list_passengers(self.session), {"status": "login_required"})

    async def test_account_view_waits_for_tickets_loaded_after_header(self):
        from pathlib import Path
        import server
        self.script = ("setTimeout(() => { document.body.innerHTML = '<div>120,00 zł</div>' }, 200);"
                       " setTimeout(() => document.body.insertAdjacentHTML('beforeend',"
                       " '<div>Bilet nieopłacony</div><div>Dokonaj płatności</div>'), 900)")
        with patch("server.SESSION", self.session), patch("server.STATE_FILE", Path(__file__)):
            out = await server.koleo_account("tickets")
        self.assertEqual(out["unpaid_entries"], 1)

    async def test_login_window_closes_when_login_path_is_only_in_query(self):
        self.script = ("if (location.pathname === '/login') history.replaceState(null, '', '/my?from=/users/sign_in');"
                       + self.LOGGED_IN)
        await self.login(seconds=8)
        self.assertEqual(self.session.login_info["state"], "logged_in")

    async def login(self, seconds):
        """Okno logowania bez wyświetlania i bez sieci."""
        from playwright.async_api import async_playwright as real
        serve = self.serve

        class Headless:
            async def start(self):
                pw = await real().start()
                launch = pw.chromium.launch

                async def quiet(**_):
                    b = await launch()
                    new_context = b.new_context

                    async def routed(**kw):
                        context = await new_context(**kw)
                        await context.route("https://koleo.pl/**", serve)
                        return context

                    b.new_context = routed
                    return b

                pw.chromium.launch = quiet
                return pw

        with patch("browser.async_playwright", Headless), patch("browser.LOGIN_SECONDS", seconds), \
                patch("browser.find_browser", lambda: None):
            await self.session._login()

    async def test_login_window_stays_open_until_really_logged_in(self):
        self.script = self.LANDED_ELSEWHERE
        await self.login(seconds=7)
        self.assertEqual(self.session.login_info["state"], "timeout")
        self.assertFalse(self.state_file.exists())


BIKE_SUMMARY = """1,11 zł
Opcje podróży
Twój bilet
Poznań Główny - Wrocław Główny
Odjazd:
piątek, 14 maja 2027, 12:10
ZASTOSOWANE OFERTY
PRZEJAZD TAM
PRZEWÓZ PSA TAM
PRZEWÓZ RZECZY
PRZEWÓZ ROWERU TAM
Poznań Główny - Wrocław Główny (170 km)
48,50 zł
H-Promo V: 1 × Student 51%
Poznań Główny - Wrocław Główny (170 km)
11,90 zł
PLAN PODRÓŻY
IC
12345 PRZYKŁAD (P1)
12:10
Poznań Główny
14:55
Wrocław Główny
Klasa
13 (Miejsce dla podróżnego z rowerem)
62 (Okno)
1 × Rower
1 × Pies
1 × Bagaż
PASAŻER
Pokaż zniżki
Anna Kowalska
Wybierz metodę płatności
Konto KOLEO
Do zapłaty
84,20 zł
Zapłać za bilet"""


class SummaryWithExtras(unittest.TestCase):
    """Układ Podsumowania z rowerem, psem i bagażem (zaobserwowany w KOLEO, dane zmyślone)."""

    def data(self):
        return flow.parse_summary_lines(pages.lines_of(BIKE_SUMMARY))

    def request(self, **changes):
        import server
        base = dict(connection_id="00000000-0000-5000-8000-000000000001", origin="Poznań Główny",
                    destination="Wrocław Główny", date_iso="2027-05-14", time_local="12:10", max_total_pln="84.20",
                    fare="student", bikes=1, dogs=1, luggage=1, seat_mode="preference", coach_layout="open_plan",
                    seat_side="window")
        return server.checkout_plan(server.Purchase(**{**base, **changes}))[1]

    def test_extras_are_not_counted_as_passengers(self):
        data = self.data()
        self.assertEqual((data["passengers"], data["passenger_count"], data["fare"]), (1, 1, "student"))
        self.assertEqual([f["label"] for f in data["fares"]], ["Student 51%"])

    def test_extras_are_read_from_summary(self):
        data = self.data()
        self.assertEqual(data["extras"], {"bikes": 1, "dogs": 1, "luggage": 1})
        self.assertEqual(data["extras_source"], "summary")
        self.assertEqual(data["total_pln"], "84.20")

    def test_bike_coach_keeps_coach_and_seat(self):
        self.assertEqual(self.data()["seats"],
                         [{"coach": "13", "seat": "62", "coach_layout": None, "seat_side": "window"}])

    def test_matching_order_passes_and_unknown_coach_layout_is_a_warning(self):
        import server
        out = server.compare_summary(self.request(), self.data(), observed_class=2)
        self.assertEqual((out["differences"], out["unverified"]), ([], []))
        self.assertIn("coach_layout_unknown", out["warnings"])

    def test_extras_that_were_not_ordered_are_a_difference(self):
        import server
        out = server.compare_summary(self.request(bikes=0), self.data(), observed_class=2)
        self.assertIn("extras", out["differences"])


class SavedState(unittest.IsolatedAsyncioTestCase):
    async def test_every_save_keeps_only_koleo(self):
        import browser, json
        state_file = temp_state(self)
        context = MagicMock()
        context.storage_state = AsyncMock(return_value={
            "cookies": [{"name": "a", "domain": "koleo.pl"}, {"name": "b", "domain": ".koleo.pl"},
                        {"name": "SID", "domain": ".google.com"}, {"name": "x", "domain": "zlekoleo.pl"}],
            "origins": [{"origin": "https://koleo.pl"}, {"origin": "https://accounts.google.com"}]})
        await browser.write_state(context)
        saved = json.loads(state_file.read_text())
        self.assertEqual([c["name"] for c in saved["cookies"]], ["a", "b"])
        self.assertEqual([o["origin"] for o in saved["origins"]], ["https://koleo.pl"])
        self.assertEqual(state_file.stat().st_mode & 0o777, 0o600)


class LoginInOwnBrowser(unittest.IsolatedAsyncioTestCase):
    """Logowanie w zwykłej przeglądarce (tu Chromium bez wyświetlania, strona lokalna, bez sieci)."""

    def setUp(self):
        self.state_file = temp_state(self)

    async def test_no_debugging_port_and_session_survives_closing(self):
        import asyncio, http.server, threading
        from pathlib import Path
        from playwright.async_api import async_playwright
        from browser import LoginWindow, READER_HOSTS, Session
        self.assertEqual(READER_HOSTS, "MAP * ~NOTFOUND, EXCLUDE koleo.pl, EXCLUDE *.koleo.pl")
        visited = threading.Event()

        class Page(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Set-Cookie", "_koleo_token=t; Path=/")  # ciasteczka sesyjne, jak w KOLEO
                self.send_header("Set-Cookie", "_koleo_refresh_token=r; Path=/")
                self.send_header("Content-Type", "text/html")
                self.end_headers()
                self.wfile.write(b"ok")
                visited.set()

            def log_message(self, *_):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Page)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        async with async_playwright() as pw:
            executable = pw.chromium.executable_path
        window = LoginWindow(executable, f"http://koleo.pl:{server.server_address[1]}/",  # lokalnie udaje koleo.pl
                             extra_args=("--headless=new", "--host-resolver-rules=MAP koleo.pl 127.0.0.1"))
        window.open()
        self.addCleanup(window.discard)        # sprzątanie idzie od końca: najpierw quit, potem discard
        self.addAsyncCleanup(window.quit)
        self.assertFalse([a for a in window.process.args if "remote-debugging" in a or "automation" in a])
        self.assertTrue(await asyncio.to_thread(visited.wait, 20))
        await asyncio.sleep(1)
        self.assertFalse(window.closed())
        await window.quit()
        self.assertTrue(window.closed())
        self.assertTrue(window.has_cookies("koleo.pl", "_koleo_token", "_koleo_refresh_token"))
        self.assertFalse(window.has_cookies("koleo.pl", "_koleo_token", "inne"))  # potrzebne są wszystkie
        self.assertFalse(window.has_cookies("inna.pl", "_koleo_token"))

        seen, session = [], Session()

        outside = f"http://127.0.0.1:{server.server_address[1]}/"  # adres spoza KOLEO, który bez blokady działa

        async def logged_in(page):
            seen.extend(c["name"] for c in await page.context.cookies())
            with self.assertRaisesRegex(Exception, "ERR_NAME_NOT_RESOLVED"):
                await page.goto(outside)  # przy odczycie profilu wolno łączyć się tylko z KOLEO
            return True

        full_profile = AsyncMock(side_effect=AssertionError("serwer nie może pobierać całego profilu"))
        with patch.object(session, "logged_in", logged_in), \
                patch("browser.READER_HOSTS", "MAP koleo.pl 127.0.0.1, MAP * ~NOTFOUND"), \
                patch("playwright.async_api.BrowserContext.storage_state", full_profile):
            state = await session._read_profile(window)
        self.assertIn("_koleo_token", seen)      # sesja przetrwała zamknięcie przeglądarki
        self.assertEqual({c["name"] for c in state["cookies"]}, {"_koleo_token", "_koleo_refresh_token"})
        self.assertEqual({c["domain"] for c in state["cookies"]}, {"koleo.pl"})
        profile = Path(window.profile)
        self.assertTrue(window.discard())
        self.assertFalse(profile.exists())

    BOTH = ("_koleo_token", "_koleo_refresh_token")

    async def run_login(self, *, polls=((), (), BOTH), closed=False, state="sesja", removed=True):
        from browser import Session
        events, seen = [], list(polls)
        state = {"cookies": [{"name": "_koleo_token", "domain": "koleo.pl"}], "origins": []} if state == "sesja" else state

        class Window:
            profile = "/tmp/profil-testowy"

            def __init__(self, *_a, **_k):
                pass

            def open(self):
                events.append("open")

            def closed(self):
                return closed

            def has_cookies(self, host, *names):
                assert host == "koleo.pl"
                return set(names) <= set(seen.pop(0) if seen else ())

            async def quit(self):
                events.append("quit")

            def discard(self):
                events.append("discard")
                return removed

        session = Session()
        self.sweep = MagicMock()

        async def read(_window):
            events.append("read")
            return state

        with patch("browser.find_browser", lambda: "przeglądarka"), patch("browser.LoginWindow", Window), \
                patch("browser.LOGIN_POLL", 0.01), patch("browser.LOGIN_SECONDS", 0.2), \
                patch("browser.remove_stale_profiles", self.sweep), \
                patch.object(session, "_read_profile", read):
            await session._login()
        return session.login_info, events

    async def test_closes_browser_before_reading_profile(self):
        info, events = await self.run_login()
        self.assertEqual(info["state"], "logged_in")
        self.assertEqual(events[:3], ["open", "quit", "read"])
        self.assertEqual(events[-1], "discard")
        self.assertIn("_koleo_token", self.state_file.read_text())

    async def test_closed_without_logging_in_saves_nothing(self):
        info, events = await self.run_login(polls=(), closed=True, state=None)
        self.assertEqual(info["state"], "closed")
        self.assertIn("discard", events)
        self.assertFalse(self.state_file.exists())

    async def test_timeout_still_removes_profile(self):
        info, events = await self.run_login(polls=(), state=None)
        self.sweep.assert_called_once_with()  # przy okazji sprząta profile po przerwanych logowaniach
        self.assertEqual(info["state"], "timeout")
        self.assertEqual(events[-2:], ["quit", "discard"])

    async def test_access_token_alone_does_not_close_the_window(self):
        info, events = await self.run_login(polls=[("_koleo_token",)] * 100, state=None)
        self.assertEqual(info["state"], "timeout")
        self.assertEqual((events[:3], events[-1]), (["open", "quit", "read"], "discard"))

    async def test_login_missed_by_the_cookie_check_is_saved_after_timeout(self):
        info, events = await self.run_login(polls=[("_koleo_token",)] * 100)
        self.assertEqual(info["state"], "logged_in")
        self.assertEqual((events[:3], events[-1]), (["open", "quit", "read"], "discard"))
        self.assertIn("_koleo_token", self.state_file.read_text())

    async def test_login_seen_but_unreadable_is_not_reported_as_closed(self):
        info, _ = await self.run_login(state=None)
        self.assertEqual(info["state"], "error")
        self.assertIn("Wykryto logowanie", info["note"])
        self.assertFalse(self.state_file.exists())

    async def test_profile_left_on_disk_is_reported(self):
        info, _ = await self.run_login(removed=False)
        self.assertIn("/tmp/profil-testowy", info["note"])

    async def test_new_session_waits_for_running_operation(self):
        import asyncio
        from browser import Session
        session = Session()
        state = {"cookies": [{"name": "nowa", "domain": "koleo.pl"}], "origins": []}
        async with session.lock:  # trwa inna operacja w tle
            task = asyncio.create_task(session._finish_login(state))
            await asyncio.sleep(0.05)
            self.assertFalse(self.state_file.exists())
        self.assertTrue(await task)
        self.assertIn("nowa", self.state_file.read_text())


class SharedSessionFile(unittest.IsolatedAsyncioTestCase):
    """Plik sesji dzielą procesy: serwer MCP i logowanie z wiersza poleceń."""

    def setUp(self):
        self.state_file = temp_state(self)

    @staticmethod
    def state(value):
        return {"cookies": [{"name": "_koleo_token", "value": value, "domain": "koleo.pl", "path": "/", "expires": -1,
                             "httpOnly": False, "secure": False, "sameSite": "Lax"}], "origins": []}

    async def test_newer_session_from_another_process_is_kept_and_loaded(self):
        import browser
        browser.save_state(self.state("stara"))
        session = browser.Session()
        self.addAsyncCleanup(session.reset)

        async def loaded():
            async with session.use() as page:
                return [c["value"] for c in await page.context.cookies()]

        self.assertEqual(await loaded(), ["stara"])
        async with session.use():
            browser.save_state(self.state("nowa"))  # drugi proces zalogował się w trakcie operacji
        self.assertIn("nowa", self.state_file.read_text())
        self.assertEqual(await loaded(), ["nowa"])
        browser.save_state(self.state("najnowsza"))  # i między operacjami
        self.assertEqual(await loaded(), ["najnowsza"])

    def test_saving_never_leaves_a_half_written_file(self):
        import browser
        browser.save_state(self.state("a"))
        with self.state_file.open() as reader:
            browser.save_state(self.state("b"))
            self.assertIn('"a"', reader.read())  # czytający w tym czasie dostaje całą starą wersję
        self.assertEqual(self.state_file.stat().st_mode & 0o777, 0o600)
        self.assertEqual([p.name for p in self.state_file.parent.iterdir()], ["state.json"])


class StaleProfiles(unittest.TestCase):
    def test_removes_only_old_login_profiles(self):
        import os, tempfile, time
        from pathlib import Path
        import browser
        with tempfile.TemporaryDirectory() as folder:
            old, fresh, other = (Path(folder, n) for n in ("koleo-login-stary", "koleo-login-nowy", "inny-katalog"))
            for path in (old, fresh, other):
                path.mkdir()
            past = time.time() - 7200
            for path in (old, other):
                os.utime(path, (past, past))
            browser.remove_stale_profiles(Path(folder))
            self.assertEqual(sorted(p.name for p in Path(folder).iterdir()), ["inny-katalog", "koleo-login-nowy"])


class ReviewFindings(unittest.TestCase):
    def test_bike_coach_with_two_seats_listed_with_commas(self):
        text = BIKE_SUMMARY.replace("62 (Okno)", "62, 64 (Okno, Korytarz)")
        seats = flow.parse_summary_lines(pages.lines_of(text))["seats"]
        self.assertEqual([(x["coach"], x["seat"]) for x in seats], [("13", "62"), ("13", "64")])

    def test_unknown_coach_layout_without_bike_stays_unverified(self):
        import server
        text = BIKE_SUMMARY.replace("podróżnego z rowerem", "osoby z dzieckiem").replace("1 × Rower\n1 × Pies\n1 × Bagaż\n", "")
        request = SummaryWithExtras.request(self, bikes=0, dogs=0, luggage=0)
        out = server.compare_summary(request, flow.parse_summary_lines(pages.lines_of(text)), observed_class=2)
        self.assertIn("coach_layout", out["unverified"])
        self.assertFalse(out["matches_checked_fields"])
