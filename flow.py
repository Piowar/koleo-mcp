"""Kroki zakupu i widoki konta w KOLEO sterowane w przeglądarce w tle.

Etapy: Twoje połączenie (/connection/ID) -> Opcje podróży (/traveloptions/N) -> Podsumowanie (/summary/N).
Pierwsze „Dalej” nic nie tworzy. Drugie („Dalej” w Opcjach) tworzy nieopłacony wpis w Moich biletach.
Płatność jest wyłącznie z Konta KOLEO (radio „koleowallet”).
"""
from __future__ import annotations

import base64
import hashlib
import json
from decimal import Decimal
import re
from datetime import date

import pages
from browser import KoleoError
from urls import BASE

OPTIONS_URL = re.compile(r"^https://koleo\.pl/traveloptions/\d+/?$")
SUMMARY_URL = re.compile(r"^https://koleo\.pl/summary/\d+/?$")
SIDE_LABEL = {"any": "Dowolne", "window": "Okno", "middle": "Środek", "aisle": "Korytarz"}
# Sekcja „Bambetle lub zwierzaki”: nazwa parametru zakupu -> nazwa licznika w KOLEO. „Bagaż” to ponadwymiarowy (płatny).
EXTRAS = {"bikes": "Rower", "dogs": "Pies", "luggage": "Bagaż"}
LAYOUT_LABEL = {"any": "Obojętne", "compartment": "Wagon przedziałowy", "open_plan": "Wagon bezprzedziałowy",
                "quiet": "Strefa ciszy", "table": "Miejsce przy stoliku", "family": "Dla podróżnych z dzieckiem",
                "disabled": "Miejsce dla ozn", "wheelchair": "Miejsce dla osoby na wózku"}
MODE_LABEL = {"map": "Graficzny wybór miejsca", "preference": "Preferencja miejsca",
              "adjacent": "Miejsce sąsiadujące", "specific": "Wskazane miejsce"}
MODE_VALUE = {"seat_map": "map", "preferences": "preference", "adjacent_place_indication": "adjacent",
              "place_indication": "specific"}


# --- widoki publiczne ----------------------------------------------------------------------
async def expand_trip(page) -> None:
    """Rozwiń listę przystanków („+1” przy pociągu), jeśli jest zwinięta."""
    if "Szczegóły pociągu" in await page.inner_text("body"):
        return
    toggle = page.get_by_text(re.compile(r"^\+\d+$")).first
    if await toggle.count():
        try:
            await toggle.click(timeout=5_000)
            await page.wait_for_selector("text=Szczegóły pociągu", timeout=6_000)
        except Exception:
            pass


async def find_station(session, query: str, limit: int = 10) -> dict:
    """Podpowiedzi nazw stacji ze strony głównej KOLEO."""
    if not 1 <= limit <= 50:
        raise ValueError("Limit musi mieścić się w zakresie 1–50.")
    if not re.fullmatch(r"[\w .()'-]{2,60}", query):
        raise ValueError("Podaj fragment nazwy stacji (2–60 znaków).")
    names: list[str] = []
    async with session.use() as page:
        await session.open(page, BASE + "/", "input[placeholder='Stacja odjazdu']")
        await page.wait_for_timeout(1200)  # aplikacja musi się „obudzić”, inaczej pierwsze znaki giną
        box = page.get_by_placeholder("Stacja odjazdu").first
        for attempt in (1, 2, 3):
            await box.click()
            await box.fill("")
            await box.type(query, delay=60)
            for _ in range(10):
                await page.wait_for_timeout(500)
                names = await page.eval_on_selector_all(
                    "[role=option], ul li", "els => els.map(e => e.innerText.replace(/\\s+/g, ' ').trim()).filter(Boolean)")
                if any(n != "Magazyn KOLEO" for n in names[:1]):
                    break
            if names and names[0] != "Magazyn KOLEO":
                break
    out: list[str] = []
    for name in names:
        if name == "Magazyn KOLEO":
            break
        if name not in out:
            out.append(name)
    return {"query": query, "suggestions": out[:limit], "recognized": len(out), "source": BASE}


# --- konto -----------------------------------------------------------------------------------
def parse_balance(text: str) -> str | None:
    """Saldo Konta KOLEO to pierwsza kwota w nagłówku każdej strony zalogowanej sesji."""
    for line in pages.lines_of(text)[:3]:
        m = re.fullmatch(pages.PRICE, line)
        if m:
            return pages.pln(m)
    return None


def parse_finances(text: str) -> dict:
    return {"balance_pln": parse_balance(text), "account": "Konto KOLEO"}


def parse_tickets(text: str) -> dict:
    lines = pages.lines_of(text)
    unpaid = sum(1 for l in lines if l == "Bilet nieopłacony")
    actions = []
    for l in lines:
        if l in ("Dokonaj płatności", "Opcje", "Wymień", "Wymień bilet", "Zwróć bilet", "Pokaż bilet") and l not in actions:
            actions.append(l)
    empty = any("Nie masz żadnych aktywnych biletów" in l or "Nie masz żadnych archiwalnych" in l for l in lines)
    return {"unpaid_entries": unpaid, "no_tickets": empty and not unpaid and not actions,
            "visible_actions": actions,
            "scope": "Akcje dotyczą całej listy. Sprawdź, do którego biletu należą.",
            "note": "Brak etykiety nie potwierdza zapłaty ani anulowania. Sprawdź wpis przed powtórzeniem zakupu."}


async def read_balance(session) -> str | None:
    """Saldo z osobnej karty, żeby nie ruszać zakupu w głównej."""
    async with session.use():
        side = await session.context.new_page()
        try:
            await session.open(side, BASE + "/my/finances")
            await side.wait_for_timeout(1200)
            return parse_balance(await side.inner_text("body"))
        finally:
            await side.close()


# --- krok 1: Twoje połączenie ------------------------------------------------------------------
PASSENGERS_JS = """() => [...document.querySelectorAll('input.tile-passenger__checkbox')].map((i, idx) => {
  const lines = (i.closest('label')?.innerText || '').split('\\n').map(s => s.trim()).filter(Boolean);
  return {idx, name: lines[0] || '', fare: lines[1] || '', selected: i.value === 'true'};
})"""


def short_name(name: str) -> str:
    """Imię i inicjał nazwiska: tyle wystarcza do rozróżnienia osób, a nie ujawnia reszty."""
    parts = name.split()
    return f"{parts[0]} {parts[-1][0]}." if len(parts) > 1 else name


def match_passengers(people: list[dict], wanted: list[str]) -> tuple[list[int], dict | None]:
    """Dopasuj podane imiona (pełne imię i nazwisko, samo imię lub początek) do pasażerów konta."""
    picked: list[int] = []
    for w in wanted:
        key = " ".join(w.casefold().split())
        exact = [p for p in people if p["name"].casefold() == key]
        first = [p for p in people if p["name"].casefold().split()[0] == key] if not exact else []
        prefix = [p for p in people if p["name"].casefold().startswith(key)] if not exact and not first else []
        found = exact or first or prefix
        if not found:
            return [], {"status": "passenger_unknown", "name": w,
                        "available": [{"name": short_name(p["name"]), "fare": p["fare"]} for p in people]}
        if len(found) > 1:
            return [], {"status": "passenger_ambiguous", "name": w,
                        "candidates": [short_name(p["name"]) for p in found]}
        if found[0]["idx"] in picked:
            return [], {"status": "passenger_duplicate", "name": w}
        picked.append(found[0]["idx"])
    return picked, None


async def select_passengers(page, wanted: list[str]) -> dict:
    """Zaznacz dokładnie wskazanych pasażerów (po imieniu) i sprawdź, że zaznaczenie się zgadza."""
    people = await page.evaluate(PASSENGERS_JS)
    target, problem = match_passengers(people, wanted)
    if problem:
        return problem
    tiles = page.locator("label:has(input.tile-passenger__checkbox)")
    for _ in range(4):
        people = await page.evaluate(PASSENGERS_JS)
        now = {p["idx"] for p in people if p["selected"]}
        diff = sorted(now ^ set(target))
        if not diff:
            return {"status": "ok", "selected": [{"name": short_name(p["name"]), "fare": p["fare"]}
                                                  for p in people if p["selected"]]}
        await tiles.nth(diff[0]).click(position={"x": 22, "y": 18})  # lewy górny róg, z dala od „EDYTUJ”
        await page.wait_for_timeout(900)
    return {"status": "passenger_selection_failed", "note": "Nie udało się ustawić zaznaczenia pasażerów."}


def fare_of(label: str) -> str | None:
    low = label.lower()
    if low.startswith("student"):
        return "student"
    if low.startswith("uczeń"):
        return "pupil"
    return "normal" if "normaln" in low else None


def parse_departure(text: str | None) -> tuple[str | None, str | None]:
    m = re.search(r"(\d{1,2}) (" + "|".join(pages.MONTHS) + r") (\d{4}), (" + pages.HOUR + ")", text or "")
    if not m:
        return None, None
    return date(int(m[3]), pages.MONTHS.index(m[2]) + 1, int(m[1])).isoformat(), m[4]


async def start(session, page, r: dict) -> dict:
    """Krok 1 i 2: kurs, osoba, ulga, Dalej do Opcji podróży, klasa i sposób wyboru miejsca."""
    url = f"{BASE}/connection/{r['connection_id']}"
    _PENDING_ORDER.clear()
    exchange = None
    if r.get("exchange_ticket_id"):
        exchange = await enter_exchange(session, page, r["exchange_ticket_id"])
        if exchange["status"] != "ok":
            return exchange
        if pages.slug(exchange["origin"]) != pages.slug(r["origin"]):
            await leave_exchange(page)
            return {"status": "exchange_origin_mismatch", "required_origin": exchange["origin"],
                    "note": "Nowy bilet musi być ważny od tej samej stacji wyjazdu."}
    await session.open(page, url, "text=Plan podróży")
    if "/login" in page.url:
        return {"status": "login_required", "next_step": "Sesja wygasła. Wywołaj koleo_login(start)."}
    for attempt in (1, 2):  # KOLEO bywa wolne: jedno odświeżenie zanim uznamy stronę za niegotową
        try:
            await page.wait_for_selector("text=Razem", timeout=20_000)
            break
        except Exception:
            if attempt == 2:
                return {"status": "not_ready", "note": "Strona kursu nie załadowała się. Nie ponawiaj zakupu automatycznie."}
            await session.open(page, url, "text=Plan podróży")
    await page.wait_for_timeout(800)
    if exchange is None and await leave_exchange(page):
        await session.open(page, url, "text=Plan podróży")
        await page.wait_for_selector("text=Razem", timeout=20_000)
    text = await page.inner_text("body")
    if exchange is None and "Wymieniasz bilet" in text:
        return {"status": "exchange_mode_active",
                "note": "KOLEO jest nadal w trybie wymiany. Anuluj wymianę w KOLEO i ponów. Nie przeszedłem dalej."}
    if exchange and "Wymieniasz bilet" not in text:
        return {"status": "exchange_mode_lost", "note": "KOLEO wyszło z trybu wymiany. Nie przeszedłem dalej."}
    conn = pages.connection_page(text)
    day, hhmm = parse_departure(conn.get("departure_text"))
    route = (conn.get("route") or "").split(" - ")
    origin, dest = (route[0], route[-1]) if len(route) >= 2 else (None, None)
    if r.get("passenger_names"):
        picked = await select_passengers(page, r["passenger_names"])
        if picked["status"] != "ok":
            return {**picked, "note": "Nie przeszedłem dalej. Podaj imiona pasażerów z konta KOLEO."}
        await page.wait_for_timeout(500)
        text = await page.inner_text("body")
        conn = pages.connection_page(text)
    people = await page.evaluate(PASSENGERS_JS)
    chosen = [p for p in people if p["selected"]]
    problems = []
    if origin is None or pages.slug(origin) != pages.slug(r["origin"]) or pages.slug(dest) != pages.slug(r["destination"]):
        problems.append("route")
    if day != r["date_iso"]:
        problems.append("date")
    if hhmm != r["time_local"]:
        problems.append("time_local")
    if len(chosen) != r["passengers"]:
        problems.append("passengers")
    elif r["fare"] != "any" and any(fare_of(p["fare"]) != r["fare"] for p in chosen):
        problems.append("fare")
    total = conn.get("total_pln")
    if total is None:
        problems.append("total_pln_missing")
    elif pages.money(total) > pages.money(r["max_total_pln"]):
        problems.append("total_over_limit")
    info = {"route": conn.get("route"), "departure": conn.get("departure_text"), "total_pln": total,
            "fare_label": conn.get("fare_label"), "passengers": [{"name": short_name(p["name"]), "fare": p["fare"],
                                                                 "selected": p["selected"]} for p in people]}
    if problems:
        return {"status": "mismatch", "differences": problems, "connection": info,
                "note": "Nie przeszedłem dalej. Zmień wybór pasażerów lub taryfę w KOLEO albo popraw request."}
    await page.get_by_role("button", name="Dalej").first.click()
    try:
        await page.wait_for_url(OPTIONS_URL, timeout=25_000)
        await page.wait_for_function(
            "() => document.querySelector('input[name=reservation_mode]') || document.body.innerText.includes('Brak możliwości wyboru miejsca')",
            timeout=15_000)
    except Exception:
        return {"status": "not_ready", "connection": info, "note": "Nie udało się przejść do Opcji podróży."}
    await page.wait_for_timeout(700)
    out = await options_step(page, r, info)
    if exchange and out.get("status") == "options":
        _EXCHANGE_BY_OPTIONS[page.url] = {"ticket_id": exchange["ticket_id"], "price_pln": exchange["price_pln"]}
    return out


# --- krok 2: Opcje podróży ---------------------------------------------------------------------
OPTIONS_JS = """() => {
  const txt = s => (s || '').replace(/\\s+/g, ' ').trim();
  const lab = i => i.closest('label') || i.parentElement;
  const radios = name => [...document.querySelectorAll(`input[type=radio][name="${name}"]`)].map(i => ({
    value: i.value, checked: i.checked, label: txt(lab(i).innerText), selected: i.checked || /is-selected/.test(lab(i).className)}));
  const nr = ph => [...document.querySelectorAll(`input[placeholder="${ph}"]`)].map(i => i.value);
  const offers = [...document.querySelectorAll('input[type=radio][name="offer"]')].map(i => {
    const l = lab(i), part = c => txt((l.querySelector(c) || {}).textContent);
    return {label: txt(l.innerText || l.textContent), name: part('.offer-radio__names'), validity: part('.offer-radio__validity'),
            selected: i.checked};
  });
  return {place_type: radios('place_type'), mode: radios('reservation_mode'), offers,
          wagons: nr('Nr wagonu'), seats: nr('Nr miejsca'),
          extras: [...document.querySelectorAll('.travel-options-spinbutton [role=spinbutton]')].map(e => ({
            name: e.getAttribute('aria-label'), count: Number(e.getAttribute('aria-valuenow')),
            max: Number(e.getAttribute('aria-valuemax')), text: txt(e.getAttribute('aria-valuetext'))}))};
}"""


def parse_extras(raw: list[dict]) -> dict:
    """Liczniki dodatków (bez liczników położenia miejsca). Cena to dopłata za wybraną liczbę sztuk."""
    out = {}
    for counter in raw:
        key = next((k for k, name in EXTRAS.items() if name == counter.get("name")), None)
        if key:
            out[key] = {"count": counter["count"], "max": counter["max"],
                        "price_pln": pages.pln(re.search(pages.PRICE, counter.get("text") or ""))}
    return out


def parse_offers(raw: list[dict]) -> list[dict]:
    out = []
    for o in raw:
        price = re.search(pages.PRICE, o["label"])
        fare = re.search(r"(Normalny|(?:Uczeń|Student) ?\d{1,3} ?%|[A-ZŁŚŻ]{2,}(?:/[A-ZŁŚŻ]+)* ?\d{1,3} ?%)\s*$", o["label"])
        out.append({"fare_label": fare[1] if fare else None, "name": o.get("name") or re.split(r"\s+\d{1,6}\s*,\s*\d{2}\s*zł", o["label"])[0].strip(),
                    "validity": o.get("validity") or None, "price_pln": pages.pln(price), "selected": o["selected"]})
    return out


def _same_offer(a: str | None, b: str | None) -> bool:
    return " ".join((a or "").split()).casefold() == " ".join((b or "").split()).casefold()


async def expand_offers(page) -> None:
    """Pokaż oferty schowane pod „Pokaż więcej” (m.in. miesięczne ze zniżką)."""
    more = page.get_by_text("Pokaż więcej", exact=True)
    for i in range(await more.count()):
        if await more.nth(i).is_visible():
            await more.nth(i).click(timeout=4_000)
            await page.wait_for_timeout(600)


async def select_offer(page, name: str) -> dict:
    """Wybierz ofertę o dokładnie tej nazwie. Oferty wymagającej kursu powrotnego serwer nie obsługuje."""
    await expand_offers(page)
    offers = parse_offers((await page.evaluate(OPTIONS_JS))["offers"])
    found = [i for i, o in enumerate(offers) if _same_offer(o["name"], name)]
    if len(found) != 1:
        return {"status": "offer_ambiguous" if found else "offer_unavailable",
                "offers": [{k: o[k] for k in ("name", "validity", "price_pln", "fare_label")} for o in offers]}
    if not offers[found[0]]["selected"]:
        await page.locator('label:has(input[name="offer"])').nth(found[0]).click(timeout=4_000)
        await page.wait_for_timeout(1500)
        back = page.get_by_text("Data powrotu")
        if await back.count() and await back.first.is_visible():
            await page.keyboard.press("Escape")
            return {"status": "offer_needs_return"}
    now = parse_offers((await page.evaluate(OPTIONS_JS))["offers"])
    ok = len(now) == len(offers) and now[found[0]]["selected"]
    return {"status": "ok" if ok else "offer_failed"}


async def read_options(page) -> dict:
    if not OPTIONS_URL.match(page.url):
        return {"status": "not_options_page"}
    raw = await page.evaluate(OPTIONS_JS)
    lines = pages.lines_of(await page.inner_text("body"))
    cls = next((int(re.match(r"Klasa (\d)", p["label"])[1]) for p in raw["place_type"]
                if re.match(r"Klasa \d", p["label"]) and p["selected"]), None)
    layout = next((k for k, v in LAYOUT_LABEL.items()
                   if any(p["label"].startswith(v) and p["selected"] for p in raw["place_type"])), None)
    available_layouts = [k for k, v in LAYOUT_LABEL.items() if any(p["label"].startswith(v) for p in raw["place_type"])]
    mode = next((MODE_VALUE.get(m["value"]) for m in raw["mode"] if m["checked"]), None)
    prefs = {k: 0 for k in SIDE_LABEL}
    if "Preferencje usytuowania" in lines:
        start = lines.index("Preferencje usytuowania")
        end = lines.index("Bambetle lub zwierzaki") if "Bambetle lub zwierzaki" in lines else len(lines)
        block = lines[start:end]
        for i, line in enumerate(block):
            key = next((k for k, v in SIDE_LABEL.items() if v == line), None)
            if key:
                nxt = block[i + 1] if i + 1 < len(block) else ""
                prefs[key] = int(nxt) if re.fullmatch(r"\d{1,2}", nxt) else 0
        sides = [k for k, v in SIDE_LABEL.items() if v in block]
    else:
        sides = []
    picked = next((l for l in lines if re.fullmatch(r"Wybrano \d+ z \d+", l)), None)
    counts = [int(x) for x in re.findall(r"\d+", picked)] if picked else [None, None]
    coaches = [{"coach": m[1], "free_count": int(lines[i + 1]) if i + 1 < len(lines) and lines[i + 1].isdigit() else None}
               for i, l in enumerate(lines) if (m := re.fullmatch(r"Wagon (\d{1,4})", l))]
    total = next((pages.pln(re.fullmatch(pages.PRICE, lines[i + 1])) for i, l in enumerate(lines)
                  if l == "Razem" and i + 1 < len(lines)), None)
    offers = parse_offers(raw["offers"])
    offer = next((o["name"] for o in offers if o["selected"]), None) or next(
        (lines[i + 1] for i, l in enumerate(lines) if l == "Wybrana oferta" and i + 1 < len(lines)), None)
    return {"status": "read", "class": cls, "mode": mode, "layout": layout, "available_layouts": available_layouts,
            "available_sides": sides, "preferences": prefs, "picked": counts[0], "needed": counts[1], "offer": offer,
            "offers": offers, "seat_selection": bool(raw["mode"]) or "Brak możliwości wyboru miejsca" not in lines,
            "selected": [{"coach": c, "seat": s} for c, s in zip(raw["wagons"], raw["seats"]) if c and s],
            "coaches": coaches, "total_pln": total,
            "extras": parse_extras(raw.get("extras", []))}


async def _step_extra(page, label: str, kind: str) -> None:
    """Jedno kliknięcie „＋” (increase) lub „−” (decrease) przy liczniku dodatku."""
    counter = page.locator(".travel-options-spinbutton", has=page.locator(f'[role=spinbutton][aria-label="{label}"]'))
    button = counter.locator(f".travel-options-spinbutton__{kind}")
    try:
        await button.click(timeout=2_500)
    except Exception:  # przyklejony nagłówek bywa nad przyciskiem w małym oknie
        await button.evaluate("e => e.click()")
    await page.wait_for_timeout(600)


async def set_extras(page, r: dict) -> dict:
    """Ustaw dokładnie tyle rowerów, psów i bagaży, ile w request (także zero), i sprawdź liczniki."""
    problems: dict[str, str] = {}
    for key, label in EXTRAS.items():
        want = r.get(key) or 0
        counter = (await read_options(page)).get("extras", {}).get(key)
        if counter is None:
            if want:
                problems[key] = "unavailable"
            continue
        if want > counter["max"]:
            problems[key] = "limit"
            continue
        for _ in range(abs(want - counter["count"])):
            await _step_extra(page, label, "increase" if want > counter["count"] else "decrease")
        now = (await read_options(page)).get("extras", {}).get(key, {}).get("count")
        if now != want:
            problems[key] = "not_applied"
    return {"ok": not problems, "problems": problems}


def options_block(options: dict, r: dict) -> dict | None:
    """Powód, dla którego nie wolno iść dalej: dodatki inne niż w request albo kwota ponad limit."""
    if r.get("offer") and not _same_offer(options.get("offer"), r["offer"]):
        return {"status": "offer_mismatch", "offer_requested": r["offer"], "offer_on_page": options.get("offer"),
                "note": "Zaznaczona jest inna oferta niż w request. Powtórz koleo_start_checkout z tym samym request."}
    if r.get("fare") not in (None, "any"):
        label = next((o.get("fare_label") for o in options.get("offers", []) if o.get("selected")), None)
        kind = (None if not label else "normal" if label == "Normalny" else "student" if label.upper().startswith("STU")
                else "pupil" if label.upper().startswith("UCZ") else "other")
        if kind and kind != r["fare"]:
            return {"status": "offer_fare_mismatch", "offer_fare": label, "fare_requested": r["fare"],
                    "note": "Taryfa oferty jest inna niż w request, więc nie tworzę zamówienia."}
    wanted = {k: r.get(k) or 0 for k in EXTRAS}
    shown = {k: options.get("extras", {}).get(k, {}).get("count", 0) for k in EXTRAS}
    if shown != wanted:
        return {"status": "extras_mismatch", "extras_requested": wanted, "extras_on_page": shown,
                "note": "Dodatki na stronie są inne niż w request. Powtórz koleo_start_checkout z tym samym request."}
    total, limit = options.get("total_pln"), r.get("max_total_pln")
    if limit and total is not None and pages.money(total) > pages.money(limit):
        return {"status": "over_limit", "total_pln": total, "max_total_pln": limit,
                "note": "Kwota w Opcjach podróży przekracza limit. Usuń dodatek albo podnieś max_total_pln."}
    if total is None and (any(wanted.values()) or r.get("offer")):
        return {"status": "total_unknown", "note": "Nie odczytano kwoty po zmianie oferty lub dodatków, więc nie idę dalej."}
    return None


async def options_step(page, r: dict, info: dict) -> dict:
    """Ustawienia w Opcjach podróży: klasa i miejsce, potem dodatki (także w pociągach bez wyboru miejsca) i limit."""
    _OFFER_BY_OPTIONS.pop(page.url, None)  # dopiero udany start pozwala przejść dalej
    try:
        if (await read_options(page))["offers"]:
            await expand_offers(page)
    except Exception:  # lista bez ukrytych pozycji też jest użyteczna
        pass
    chosen = {"status": "ok"}
    if r.get("offer"):
        current = (await read_options(page))
        if current["offers"] or not _same_offer(current["offer"], r["offer"]):
            try:
                chosen = await select_offer(page, r["offer"])
            except Exception as err:
                chosen = {"status": "offer_failed", "error": type(err).__name__}
    if chosen["status"] != "ok":
        return {**chosen, "connection": info, "note": "Nie wybrałem żądanej oferty. Nie idź do Podsumowania."}
    applied = await apply_controls(page, r)
    try:
        extras = await set_extras(page, r)
    except Exception as err:
        extras = {"ok": False, "problems": {"error": type(err).__name__}}
    options = await read_options(page)
    out = {"status": "options", "connection": info, "applied": {**applied, "extras": extras["ok"]}, "options": options,
           "next_step": "Wybierz miejsce: koleo_choose_seat (auto lub manual). Potem koleo_open_summary."}
    block = ({"status": "extras_unavailable", "extras_problems": extras["problems"],
              "note": "Nie udało się ustawić dodatków (brak w tym pociągu lub za niski limit). Nie idź do Podsumowania."}
             if not extras["ok"] else options_block(options, r))
    if block:
        out.pop("next_step")
        out.update(block)
    else:
        _OFFER_BY_OPTIONS[page.url] = {"request": {k: r.get(k) for k in STARTED_FIELDS}, "shown": options.get("offer")}
    return out


async def _click_label(page, text: str, exact: bool = True) -> bool:
    loc = page.locator("label", has_text=re.compile(rf"^\s*{re.escape(text)}\s*(?:\+.*)?$" if exact else rf"^\s*{re.escape(text)}")).first
    if not await loc.count():
        return False
    try:
        await loc.click(timeout=2_500)
    except Exception:  # przyklejony nagłówek bywa nad etykietą w małym oknie
        await loc.evaluate("e => e.click()")
    await page.wait_for_timeout(500)
    return True


async def set_sides(page, side: str, n: int) -> bool:
    """Ustaw preferencję położenia dla n osób (okno/środek/korytarz/dowolne)."""
    want = {k: 0 for k in SIDE_LABEL}
    want[side] = n
    for _ in range(12):
        have = (await read_options(page))["preferences"]
        if have == want:
            return True
        extra = next((k for k in SIDE_LABEL if have[k] > want[k]), None)
        try:
            if extra:
                await page.get_by_role("button", name=f"Usuń usytuowanie: {SIDE_LABEL[extra]}").click(timeout=4_000)
            else:
                lack = next(k for k in SIDE_LABEL if have[k] < want[k])
                await page.get_by_role("button", name="Wybierz usytuowanie: " + SIDE_LABEL[lack]).click(timeout=4_000)
        except Exception:  # np. Pendolino nie ma położenia „Korytarz”
            return False
        await page.wait_for_timeout(350)
    return (await read_options(page))["preferences"] == want


async def apply_controls(page, r: dict) -> dict:
    """Zastosuj klasę, sposób wyboru miejsca, rodzaj wagonu i położenie z request. Zwraca, co się udało.
    Pociągi bez wyboru miejsca (np. Polregio) nie mają tych kontrolek: wtedy raportujemy seat_selection=false."""
    done: dict = {}
    try:
        has_modes = await page.locator("input[name=reservation_mode]").count() > 0
        has_class = await page.locator("label", has_text=re.compile(r"^\s*Klasa \d")).count() > 0
        done["seat_selection"] = has_modes
        done["class"] = await _click_label(page, f"Klasa {r['class_number']}", exact=False) if has_class else None
        if has_class:
            await page.wait_for_timeout(800)  # po zmianie klasy lista rodzajów miejsc się przeładowuje
        if not has_modes:
            return done
        done["mode"] = await _click_label(page, MODE_LABEL[r["seat_mode"]])
        if r["seat_mode"] == "preference":
            done["layout"] = await _click_label(page, LAYOUT_LABEL[r["coach_layout"]], exact=False)
            done["side"] = await set_sides(page, r["seat_side"], r["passengers"])
        elif r["seat_mode"] in ("specific", "adjacent") and r.get("seats"):
            done["specific"] = await fill_specific(page, [(x["coach"], x["seat"]) for x in r["seats"]],
                                                    adjacent=r["seat_mode"] == "adjacent")
    except Exception as err:
        done["error"] = type(err).__name__
    return done


async def apply_preferences(page, side: str, layout: str, passengers: int = 1) -> dict:
    """„Wybierz za mnie”: tryb Preferencja miejsca KOLEO. Miejsce przydzieli KOLEO przy Podsumowaniu."""
    done = {"mode": await _click_label(page, MODE_LABEL["preference"])}
    done["layout"] = await _click_label(page, LAYOUT_LABEL[layout], exact=False)
    done["side"] = await set_sides(page, side, passengers)
    if not (done["layout"] and done["side"]):
        opts = await read_options(page)
        done["available_layouts"], done["available_sides"] = opts["available_layouts"], opts["available_sides"]
    return done


async def fill_specific(page, pairs: list[tuple[str, str]], adjacent: bool = False) -> bool:
    """Tryb „Wskazane miejsce” (po jednej parze pól na osobę) albo „Miejsce sąsiadujące” (jedna para, resztę dobiera KOLEO)."""
    if not await _click_label(page, MODE_LABEL["adjacent" if adjacent else "specific"]):
        return False
    for i, (coach, seat) in enumerate(pairs[:1] if adjacent else pairs):
        await page.get_by_placeholder("Nr wagonu").nth(i).fill(coach)
        await page.get_by_placeholder("Nr miejsca").nth(i).fill(seat)
    await page.wait_for_timeout(600)
    got = await read_options(page)
    return got["mode"] == ("adjacent" if adjacent else "specific")


async def pick_seat(page, coach: str, seat: str) -> dict:
    """Zaznacz konkretne miejsce na mapie KOLEO. Wagon wskazuje kafelek „Wagon N”, miejsce to element w tym wagonie.
    Klikamy element w DOM (skład bywa przesunięty poza ekran), a wynik weryfikujemy polami Nr wagonu i Nr miejsca."""
    if not OPTIONS_URL.match(page.url):
        raise KoleoError("To nie jest strona Opcji podróży.")
    await _click_label(page, MODE_LABEL["map"])
    await page.wait_for_selector("[class*='_seat_']", timeout=15_000)
    await page.wait_for_timeout(800)
    tiles = page.locator("[class*='_sideCarriage_']")
    names = [" ".join((await tiles.nth(i).inner_text()).split()) for i in range(await tiles.count())]
    index = next((i for i, n in enumerate(names) if re.match(rf"Wagon {re.escape(coach)}\b", n)), None)
    if index is None:
        return {"applied": False, "note": f"Brak wagonu {coach} na mapie.", "coaches": [n.split(" ")[1] for n in names if n.startswith("Wagon ")]}
    before = await read_options(page)
    if {"coach": coach, "seat": seat} in before["selected"]:
        return {"applied": True, "selected": before["selected"], "picked": before["picked"], "needed": before["needed"]}
    label = page.locator("[class*='carriageTextAnnotations']").filter(has_text=re.compile(rf"Wagon\s*{re.escape(coach)}\b")).first
    target = label if await label.count() else tiles.nth(index)
    try:
        await target.click(timeout=3_000)
    except Exception:  # obraz wagonu potrafi przechwycić kliknięcie
        await target.evaluate("e => e.click()")
    await page.wait_for_timeout(1000)
    found = await page.evaluate("""([idx, n]) => {
      const train = document.querySelector('[class*="_train_"]');
      const car = train && train.children[idx];
      if (!car) return {state: 'no_carriage'};
      const cand = [...car.querySelectorAll('[class*="_seat_"]')].filter(e => e.textContent.trim() === n);
      if (!cand.length) return {state: 'no_seat'};
      const e = cand.find(x => /_free_/.test(x.className));
      if (!e) return {state: 'not_free'};
      // Aplikacja reaguje na pełną sekwencję zdarzeń myszy; samo click() nie wystarcza.
      const r = e.getBoundingClientRect();
      const o = {bubbles: true, cancelable: true, clientX: r.x + 5, clientY: r.y + 5, view: window};
      for (const t of ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click'])
        e.dispatchEvent(new (t.startsWith('pointer') ? PointerEvent : MouseEvent)(t, o));
      return {state: 'clicked'};
    }""", [index, seat])
    await page.wait_for_timeout(1200)
    got = await read_options(page)
    ok = {"coach": coach, "seat": seat} in got["selected"]
    out = {"applied": ok, "selected": got["selected"], "picked": got["picked"], "needed": got["needed"], "seat_state": found["state"]}
    if not ok and found["state"] == "clicked" and got["selected"]:
        out["note"] = "Zaznaczyło się inne miejsce niż żądane. Sprawdź wybór."
    elif not ok:
        out["note"] = {"no_carriage": "Nie znaleziono wagonu na mapie.", "no_seat": "Nie ma takiego miejsca w tym wagonie.",
                       "not_free": "Miejsce jest zajęte."}.get(found["state"], "Nie udało się zaznaczyć miejsca.")
    return out


# --- krok 3: Podsumowanie ------------------------------------------------------------------------
async def open_summary(page, r: dict) -> dict:
    """Drugie Dalej: tworzy nieopłacony wpis. Wymaga kompletnego wyboru miejsca w Opcjach podróży."""
    if not OPTIONS_URL.match(page.url):
        return {"status": "not_options_page", "note": "Najpierw koleo_start_checkout i wybór miejsca."}
    opts = await read_options(page)
    if opts["mode"] == "adjacent" and not opts["selected"]:
        return {"status": "seat_missing", "options": opts, "note": "Podaj miejsce, obok którego KOLEO ma dobrać drugie."}
    # Tryb „Wskazane miejsce” nie pokazuje licznika „Wybrano k z n”, więc liczbę osób bierzemy z request.
    needed = opts["needed"] if opts["needed"] is not None else r.get("passengers", 1)
    if opts["mode"] in ("map", "specific") and (len(opts["selected"]) != needed or opts["picked"] not in (None, needed)):
        return {"status": "seat_missing", "options": opts, "note": "Wybierz miejsce przed przejściem do Podsumowania."}
    block = options_block(opts, r)  # ostatnia kontrola przed utworzeniem wpisu
    if block:
        return {**block, "options": opts}
    started = _OFFER_BY_OPTIONS.get(page.url)
    if (not started or started["request"] != {k: r.get(k) for k in STARTED_FIELDS}
            or not _same_offer(started["shown"], opts.get("offer"))):
        return {"status": "offer_unconfirmed", "offer_on_page": opts.get("offer"),
                "note": "Strona nie pochodzi z udanego startu dla tego request. Powtórz koleo_start_checkout."}
    button = page.get_by_role("button", name="Dalej").first
    await button.click(trial=True)  # poczekaj, aż da się kliknąć, a potem sprawdź stronę jeszcze raz
    last = await read_options(page)
    if (last.get("offer"), last.get("total_pln")) != (opts.get("offer"), opts.get("total_pln")):
        return {"status": "offer_unconfirmed", "offer_on_page": last.get("offer"),
                "note": "Oferta lub kwota zmieniła się tuż przed przejściem dalej. Powtórz koleo_start_checkout."}
    if await in_exchange_mode(page) != bool(r.get("exchange_ticket_id")):
        return {"status": "exchange_mode_mismatch",
                "note": "Tryb wymiany w KOLEO nie zgadza się z request. Nie utworzyłem rezerwacji. Powtórz koleo_start_checkout."}
    order = {"offer": opts.get("offer"), "requested": r.get("offer"), "fare": r.get("fare"), "total_pln": opts["total_pln"],
             "names": r.get("passenger_names"), "connection_id": r.get("connection_id"),
             "exchange": _EXCHANGE_BY_OPTIONS.get(page.url) if r.get("exchange_ticket_id") else None}
    _PENDING_ORDER.clear()
    _PENDING_ORDER.update({**order, "exchange": None})  # wymiany nie przypisujemy nieznanemu Podsumowaniu
    await button.click()
    try:
        await page.wait_for_url(SUMMARY_URL, timeout=25_000)
        await page.wait_for_selector("text=Do zapłaty", timeout=15_000)
    except Exception:
        return {"status": "not_ready", "note": "Nie potwierdzono przejścia do Podsumowania. Sprawdź Moje bilety przed ponowieniem."}
    if opts.get("class"):
        _CLASS_BY_SUMMARY[page.url] = opts["class"]
    _EXTRAS_BY_SUMMARY.pop(page.url, None)
    counts = {k: r.get(k) or 0 for k in EXTRAS}
    if any(counts.values()):
        _EXTRAS_BY_SUMMARY[page.url] = {"counts": counts, "total_pln": opts["total_pln"]}
    _OFFER_BY_SUMMARY[page.url] = order
    _PENDING_ORDER.clear()
    return {"status": "summary", "summary": await read_summary(page)}


_CLASS_BY_SUMMARY: dict[str, int] = {}
# Jak klasa: dodatki potwierdza krok Opcje podróży, o ile kwota w Podsumowaniu jest taka sama.
_EXTRAS_BY_SUMMARY: dict[str, dict] = {}
# Oferta tak samo: zna ją tylko krok Opcje podróży.
_OFFER_BY_OPTIONS: dict[str, dict] = {}
# Pola, które muszą być takie same przy starcie i przed Podsumowaniem (miejsca może zmienić koleo_choose_seat).
STARTED_FIELDS = ("connection_id", "origin", "destination", "date_iso", "time_local", "passengers", "passenger_names",
                  "fare", "class_number", "offer", "exchange_ticket_id")
_OFFER_BY_SUMMARY: dict[str, dict] = {}
_PENDING_ORDER: dict = {}
_EXCHANGE_BY_OPTIONS: dict[str, dict] = {}
# Wagon: numer i opis w nawiasie. Przy rowerze KOLEO opisuje go „Miejsce dla podróżnego z rowerem” (układ nieznany).
COACH_RE = re.compile(r"^(\d{1,4}) \((Wagon (?:bezprzedziałowy|przedziałowy)|Miejsce dla [^)]+)\)$")
COACH_LAYOUT = {"Wagon bezprzedziałowy": "open_plan", "Wagon przedziałowy": "compartment"}
SEATS_RE = re.compile(r"^(\d{1,4}(?:\s*(?:[–-]|,|i)\s*\d{1,4})*) \(([^)]+)\)$")
SIDE_NAME = {"Okno": "window", "Korytarz": "aisle", "Środek": "middle"}
# Klasa w Podsumowaniu jest tylko ikoną koleoicon-attribute_N. Z dwóch obserwacji: 1. klasa = 2, 2. klasa = 3.
CLASS_BY_ICON = {2: 1, 3: 2}


def parse_seat_numbers(text: str) -> list[str]:
    """„85–86” -> 85, 86 (zakres włącznie). „12, 14” i „12 i 14” -> oddzielne numery."""
    out: list[str] = []
    for part in re.split(r"\s*(?:,|i)\s*", text):
        m = re.fullmatch(r"(\d{1,4})\s*[–-]\s*(\d{1,4})", part.strip())
        if m and 0 < int(m[2]) - int(m[1]) < 10:
            out += [str(n) for n in range(int(m[1]), int(m[2]) + 1)]
        else:
            out += re.findall(r"\d{1,4}", part)
    return out


def parse_summary_lines(lines: list[str]) -> dict:
    """Czysty parser tekstu Podsumowania (bez przeglądarki)."""
    out: dict = {"status": "read", "total_pln": None, "seats": [], "fares": []}
    to_pay: set = set()
    coach = layout = None
    extra_keys = {label: key for key, label in EXTRAS.items()}
    bought: dict[str, int] = {}
    for i, l in enumerate(lines):
        if re.fullmatch(r".+ - .+", l) and i + 2 < len(lines) and lines[i + 1] == "Odjazd:" and "origin" not in out:
            parts = l.split(" - ")
            out["origin"], out["destination"] = parts[0], parts[-1]
            out["date_iso"], out["time_local"] = parse_departure(lines[i + 2])
        m = re.fullmatch(r"(?:.*: )?(\d+) × (.+)", l)
        if m and m[2] in extra_keys:  # „1 × Rower” to dodatek, nie kolejny pasażer
            bought[extra_keys[m[2]]] = bought.get(extra_keys[m[2]], 0) + int(m[1])
        elif m:
            out["fares"].append({"count": int(m[1]), "label": m[2], "fare": fare_of(m[2])})
        if l == "Do zapłaty" and i + 1 < len(lines):
            amount = pages.pln(re.fullmatch(pages.PRICE, lines[i + 1]))
            to_pay.add(amount)
            out["total_pln"] = amount if len(to_pay) == 1 else None  # sprzeczne kwoty = brak kwoty
        c = COACH_RE.match(l)
        # opis „Miejsce dla …” oznacza wagon tylko wtedy, gdy pod nim stoi wiersz miejsc; inaczej opisuje miejsce
        following = SEATS_RE.match(lines[i + 1]) if c and i + 1 < len(lines) else None
        if c and (c[2] in COACH_LAYOUT or (following and re.split(r"\s+i\s+|,\s*", following[2])[0] in SIDE_NAME)):
            coach, layout = c[1], COACH_LAYOUT.get(c[2])
            continue
        sm = SEATS_RE.match(l)
        if sm and coach:
            numbers = parse_seat_numbers(sm[1])
            sides = [SIDE_NAME.get(x.strip()) for x in re.split(r"\s+i\s+|,\s*", sm[2])]
            if len(sides) == 1 and len(numbers) > 1:
                sides = sides * len(numbers)
            if len(sides) != len(numbers):
                sides = [None] * len(numbers)
            for n, side in zip(numbers, sides):
                out["seats"].append({"coach": coach, "seat": n, "coach_layout": layout, "seat_side": side})
    if bought:
        out["extras"], out["extras_source"] = {key: bought.get(key, 0) for key in EXTRAS}, "summary"
    out["seat_selection"] = "Pociąg bez rezerwacji miejsc." not in lines
    # Pasażerowie: wiersze między nagłówkiem PASAŻER(OWIE) a metodami płatności (zwracamy tylko liczbę, bez imion).
    people = 0
    for i, l in enumerate(lines):
        if l in ("PASAŻER", "PASAŻEROWIE"):
            end = next((k for k in range(i + 1, len(lines)) if lines[k] == "Wybierz metodę płatności"), len(lines))
            people = len([x for x in lines[i + 1:end] if x != "Pokaż zniżki"])
            break
    out["passenger_count"] = people or None
    out["passengers"] = sum(f["count"] for f in out["fares"]) or people or None
    kinds = {f["fare"] for f in out["fares"]}
    out["fare"] = next(iter(kinds)) if len(kinds) == 1 and None not in kinds else ("mixed" if kinds else None)
    return out


async def read_summary(page) -> dict:
    """Podsumowanie zamówienia: trasa, taryfy, miejsca (także dla grup), kwota, klasa."""
    if not SUMMARY_URL.match(page.url):
        return {"status": "not_summary_page"}
    await page.wait_for_selector("text=Do zapłaty", timeout=10_000)
    body = await page.inner_text("body")
    out = parse_summary_lines(pages.lines_of(body))
    icon = await _summary_class_icon(page)
    known = _CLASS_BY_SUMMARY.get(page.url)
    # Klasę potwierdza tylko krok Opcje podróży tego samego zakupu. Ikona to wskazówka (oparta na dwóch obserwacjach
    # z różnych pociągów), więc nigdy nie zastępuje potwierdzenia.
    out["class_number"], out["class_source"] = (known, "options_step") if known else (None, "unknown")
    out["class_icon_hint"] = icon
    if known and icon and known != icon:
        out["class_conflict"] = True
    if page.url not in _OFFER_BY_SUMMARY and _PENDING_ORDER:
        _OFFER_BY_SUMMARY[page.url] = dict(_PENDING_ORDER)
        _PENDING_ORDER.clear()
    offer = _OFFER_BY_SUMMARY.get(page.url)
    old = (offer or {}).get("exchange") or {}
    price = out.get("total_pln")
    if "Wymieniasz bilet" in body:
        out["exchange"] = parse_exchange(body, price, old.get("price_pln"))
        price = out["exchange"]["new_price_pln"]
        # odcisk treści zamówienia (pociąg, miejsca, osoby) bez wypisywania danych osób
        start = body.find("Odjazd:")
        out["content_digest"] = hashlib.sha256(" ".join(body[max(start, 0):].split()).encode()).hexdigest()
    out["train"] = next((l for l in pages.lines_of(body) if TRAIN_RE.match(l)), None)
    if out["train"] is None:  # w Podsumowaniu przewoźnik i numer bywają w osobnych wierszach
        m = re.search(r"\b(\d{3,6} [A-ZĄĆĘŁŃÓŚŹŻ][^\n]*)", body)
        out["train"] = m[1].strip() if m else None
    if offer:
        out["offer_requested"] = offer.get("requested")
        out["fare_requested"] = offer.get("fare")
        out["names_requested"] = offer.get("names")
        out["connection_requested"] = offer.get("connection_id")
        folded = " ".join(body.split()).casefold()
        out["names_on_page"] = all(n.split()[0].casefold() in folded for n in offer.get("names") or [])
    if offer:
        out["exchange_requested"] = old.get("ticket_id")
    if offer and offer["offer"]:
        if price == offer["total_pln"]:
            out["offer"] = offer["offer"]
        else:
            out["offer_conflict"] = True
    extras = _EXTRAS_BY_SUMMARY.get(page.url)
    if extras:
        if price == extras["total_pln"] and out.get("extras", extras["counts"]) == extras["counts"]:
            if "extras" not in out:
                out["extras"], out["extras_source"] = extras["counts"], "options_step"
        else:
            out["extras_conflict"] = True
    return out


async def _summary_class_icon(page) -> int | None:
    try:
        n = await page.evaluate("""() => { const e = [...document.querySelectorAll('[class*="reservation-detail"]')].find(x => /Klasa/.test(x.textContent));
          const m = e && (e.querySelector('i')?.className || '').match(/attribute_(\\d+)/); return m ? parseInt(m[1], 10) : null; }""")
        return CLASS_BY_ICON.get(n)
    except Exception:
        return None


async def payment_state(page) -> dict:
    """Dostępne metody płatności i saldo Konta KOLEO z kasy. Niczego nie wybiera."""
    if not SUMMARY_URL.match(page.url):
        return {"status": "not_summary_page", "balance_available": False}
    rows = await page.evaluate("""() => [...document.querySelectorAll('input[name="payment-method"]')].map(i => ({
      value: i.value, disabled: i.disabled, checked: i.checked, label: (i.closest('label')?.innerText || '').replace(/\\s+/g, ' ').trim()}))""")
    wallet = next((x for x in rows if x["value"] == "koleowallet"), None)
    avail = re.search(r"Dostępne: " + pages.PRICE, wallet["label"]) if wallet else None
    return {"status": "read", "methods": [x["value"] for x in rows],
            "balance_available": bool(wallet and not wallet["disabled"]),
            "wallet_available_pln": pages.pln(avail), "selected": next((x["value"] for x in rows if x["checked"]), None)}


async def pay_from_balance(page, dry_run: bool = False, verify=None) -> dict:
    """Wybierz wyłącznie „Konto KOLEO” i zapłać. dry_run=True zatrzymuje się tuż przed ostatnim kliknięciem."""
    if not SUMMARY_URL.match(page.url):
        return {"status": "not_summary_page", "paid": False}
    radio = page.locator('input[name="payment-method"][value="koleowallet"]')
    if not await radio.count() or await radio.is_disabled():
        return {"status": "balance_method_missing", "paid": False}
    await radio.locator("xpath=ancestor::label[1]").click(timeout=6_000)
    await page.wait_for_timeout(500)
    state = await payment_state(page)
    if state.get("selected") != "koleowallet":
        return {"status": "method_not_selected", "paid": False, "payment": state}
    if dry_run:
        return {"status": "dry_run_ready", "paid": False, "payment": state}
    if verify and not await verify():
        return {"status": "changed", "paid": False, "note": "Podsumowanie zmieniło się po wyborze płatności. Nie zapłacono."}
    before = page.url
    await page.get_by_role("button", name="Zapłać za bilet").click(timeout=6_000)
    try:
        await page.wait_for_function("(u) => location.href !== u", arg=before, timeout=30_000)
    except Exception:
        return {"status": "unconfirmed", "paid": None,
                "note": "Nie potwierdzono wyniku płatności. Nie ponawiaj. Sprawdź Moje bilety i saldo."}
    await page.wait_for_timeout(2500)
    text = await page.inner_text("body")
    paid = None if "nieopłacony" in text.lower() else (True if "/summary/" not in page.url else None)
    return {"status": "paid" if paid else "unconfirmed", "paid": paid,
            "note": "Sprawdź bilet w Moich biletach." if paid else "Nie potwierdzono. Nie ponawiaj. Sprawdź Moje bilety i saldo."}


# --- pasażerowie i ulgi ----------------------------------------------------------------------------
MONTH_NAMES = ["Styczeń", "Luty", "Marzec", "Kwiecień", "Maj", "Czerwiec", "Lipiec", "Sierpień", "Wrzesień",
               "Październik", "Listopad", "Grudzień"]
NAME_FIELD = re.compile(r"^[\w .'’-]{1,40}$")


def parse_passengers(text: str) -> list[dict]:
    """Lista pasażerów z /my/passengers: trójki (imię i nazwisko, taryfa, EDYTUJ). Zwracamy imię i inicjał nazwiska."""
    lines = pages.lines_of(text)
    out = []
    for i in range(len(lines) - 2):
        if lines[i + 2] == "EDYTUJ" and lines[i + 1] and lines[i] != "EDYTUJ":
            out.append({"name": short_name(lines[i]), "fare": lines[i + 1]})
    return out


async def list_passengers(session) -> dict:
    """Pasażerowie zapisani w koncie (imię, inicjał nazwiska, taryfa). Bez dat urodzenia i innych danych."""
    async with session.use() as page:
        await session.open(page, BASE + "/my/passengers")
        if not await session.on_account(page):
            return {"status": "login_required"}
        await page.wait_for_selector("text=Pasażerowie", timeout=15_000)
        await page.wait_for_timeout(1500)
        if "/login" in page.url:
            return {"status": "login_required"}
        people = parse_passengers(await page.inner_text("body"))
    return {"status": "read", "passengers": people, "count": len(people)}


def parse_discount_options(options: list[str]) -> list[dict]:
    """Opcje listy zniżek: „51%Student (do 26 lat)” -> procent i nazwa."""
    out, seen = [], set()
    for o in options:
        m = re.match(r"^(\d{1,3})%\s*(.+)$", o.strip())
        if m and (m[1], m[2]) not in seen:
            seen.add((m[1], m[2]))
            out.append({"percent": int(m[1]), "name": m[2].strip()})
    return out


COMBO_INDEX = {"Czy pasażer jest dzieckiem?": 2, "Zniżka": 3, "Karty zniżkowe": 4}


def _combo(page, label: str):
    """Pole rozwijane formularza pasażera. Pola typu search występują w stałej kolejności:
    zdjęcie, miesiąc, dziecko, zniżka, karta zniżkowa (zweryfikowane na stronie KOLEO)."""
    return page.locator("input[type=search]").nth(COMBO_INDEX[label])


async def _options_of(page, combo) -> list[str]:
    await combo.click(timeout=5_000)
    await page.wait_for_timeout(600)
    texts = await page.eval_on_selector_all(
        "[role=option], [role=listbox] li, [class*=option], [class*=dropdown] li",
        "els => [...new Set(els.map(e => e.innerText.replace(/\\s+/g, ' ').trim()).filter(Boolean))]")
    await page.keyboard.press("Escape")
    return texts


async def list_discounts(session) -> dict:
    """Ulgi i karty zniżkowe z formularza nowego pasażera (na żywo z KOLEO). Niczego nie zapisuje."""
    async with session.use() as page:
        await session.open(page, BASE + "/my/passengers/new")
        if not await session.on_account(page):
            return {"status": "login_required"}
        await page.wait_for_selector("text=Nowy pasażer", timeout=15_000)
        await page.wait_for_timeout(1500)
        if "/login" in page.url:
            return {"status": "login_required"}
        discounts = parse_discount_options(await _options_of(page, _combo(page, "Zniżka")))
        cards = [o for o in await _options_of(page, _combo(page, "Karty zniżkowe"))
                 if o not in ("Nie ustawiono", "Wybierz kartę zniżkową") and not re.match(r"^\d{1,3}%", o)]
    return {"status": "read", "discounts": discounts, "discount_cards": cards, "source": BASE + "/my/passengers/new"}


def pick_option(options: list[str], wanted: str) -> tuple[str | None, list[str]]:
    """Wybierz jedną opcję: dokładną nazwę (z procentem lub bez), a przy braku jedyną zawierającą podany tekst."""
    key = " ".join(wanted.casefold().split())
    bare = lambda o: re.sub(r"^\d{1,3}%\s*", "", o).casefold().strip()
    exact = [o for o in options if o.casefold() == key or bare(o) == key]
    found = exact or [o for o in options if key in o.casefold()]
    return (found[0], found) if len(found) == 1 or exact else (None, found)


async def _choose(page, combo, wanted: str) -> tuple[bool, list[str]]:
    """Wybierz z listy rozwijanej jednoznacznie pasującą opcję. Zwraca (powodzenie, pasujące opcje)."""
    await combo.click(timeout=5_000)
    await page.wait_for_timeout(500)
    texts = await page.eval_on_selector_all(
        "[role=option]", "els => els.map(e => e.innerText.replace(/\\s+/g, ' ').trim()).filter(Boolean)")
    chosen, found = pick_option(texts, wanted)
    if chosen is None:
        await page.keyboard.press("Escape")
        return False, found
    await page.locator("[role=option]").nth(texts.index(chosen)).click(timeout=5_000)
    await page.wait_for_timeout(400)
    return True, found


FORM_JS = """() => {
  const q = s => document.querySelector(s), t = s => (q(s)?.textContent || '').trim();
  const field = name => { const l = [...document.querySelectorAll('main label')].find(x => x.textContent.trim() === name);
    return l ? (document.getElementById(l.getAttribute('for'))?.value ?? '') : ''; };
  return {first_name: field('Imię'), last_name: field('Nazwisko'), day: q('input[placeholder="Dzień"]')?.value || '',
    month: t('.form-date__month .vs__selected'), year: q('input[placeholder="Rok"]')?.value || '',
    is_child: t('[class*="_child_"] .vs__selected'), discount: t('.form-discount__name'),
    cards: [...document.querySelectorAll('.discount-card__name')].map(e => e.textContent.trim())};
}"""
EDIT_URL = re.compile(r"^https://koleo\.pl/my/passengers/edit/\d+$")


async def set_cards(page, wanted: list[str]) -> tuple[bool, list[str]]:
    """Ustaw na formularzu dokładnie te karty. Zwraca (powodzenie, nazwy niejednoznaczne lub nieznane)."""
    remove = page.locator(".discount-card__remove")
    for _ in range(20):
        if not await remove.count():
            break
        await remove.first.click(timeout=4_000)
        await page.wait_for_timeout(300)
    bad = []
    for name in wanted:
        ok, _found = await _choose(page, _combo(page, "Karty zniżkowe"), name)
        if not ok:
            bad.append(name)
    shown = (await page.evaluate(FORM_JS))["cards"]
    matched = {pick_option(shown, name)[0] for name in wanted}
    return not bad and None not in matched and len(matched) == len(shown) == len(wanted), bad


def _public_form(form: dict) -> dict:
    """Bez pełnego nazwiska i dnia urodzenia."""
    return {"name": short_name(f"{form['first_name']} {form['last_name']}"), "birth_year": form["year"],
            "discount": form["discount"], "is_child": form["is_child"], "cards": form["cards"]}


async def edit_passenger(session, name: str, changes: dict, submit: bool = False) -> dict:
    """Zmiana danych zapisanego pasażera. Bez submit=True tylko wypełnia formularz i pokazuje „było → będzie”."""
    changes = {k: v for k, v in changes.items() if v is not None}
    if not changes:
        raise ValueError("Nie podano żadnej zmiany.")
    for key in ("first_name", "last_name"):
        if key in changes and not NAME_FIELD.fullmatch(changes[key]):
            raise ValueError("Imię i nazwisko: litery, spacje, kropka, apostrof lub myślnik, do 40 znaków.")
    born = None
    if "birth_date" in changes:
        try:
            born = date.fromisoformat(changes["birth_date"])
        except ValueError:
            raise ValueError("Data urodzenia w formacie RRRR-MM-DD.") from None
        if not date(1900, 1, 1) <= born <= date.today():
            raise ValueError("Data urodzenia spoza dozwolonego zakresu.")
    async with session.use() as page:
        async with _maybe_read_only(session.context, not submit, leave=page):
            await session.open(page, BASE + "/my/passengers")
            if not await session.on_account(page):
                return {"status": "login_required", "saved": False}
            await page.wait_for_selector("[class*='tile-passenger__action']", timeout=15_000)
            lines = pages.lines_of(await page.inner_text("main"))
            names = [lines[i] for i in range(len(lines) - 2) if lines[i + 2] == "EDYTUJ" and lines[i] != "EDYTUJ"]
            picked, problem = match_passengers([{"idx": i, "name": n, "fare": ""} for i, n in enumerate(names)], [name])
            if problem:
                return {**problem, "saved": False, "available": [short_name(n) for n in names]}
            await page.locator("[class*='tile-passenger__action']").nth(picked[0]).click(timeout=6_000)
            await page.wait_for_url(re.compile(r"/my/(account|passengers/edit/\d+)$"), timeout=15_000)
            url = page.url
            if not EDIT_URL.match(url):  # właściciel: ta strona ma „Usuń konto” i hasło, więc jej nie obsługujemy
                return {"status": "owner_not_editable", "saved": False, "url": BASE + "/my/account",
                        "note": "Dane właściciela konta zmień samodzielnie w KOLEO."}
            await page.wait_for_function("() => [...document.querySelectorAll('main input[type=text]')].some(i => i.value)",
                                         timeout=15_000)
            await page.wait_for_timeout(500)
            before = await page.evaluate(FORM_JS)
            shown_name = " ".join(f"{before['first_name']} {before['last_name']}".split()).casefold()
            if shown_name != " ".join(names[picked[0]].split()).casefold():
                return {"status": "passenger_mismatch", "saved": False,
                        "note": "Otworzył się formularz innej osoby. Niczego nie zmieniłem."}
            report = {}
            for key, label in (("first_name", "Imię"), ("last_name", "Nazwisko")):
                if key in changes:
                    await page.get_by_label(label, exact=True).fill(changes[key])
            if born:
                await page.get_by_placeholder("Dzień").fill(str(born.day))
                await page.get_by_placeholder("Rok").fill(str(born.year))
                report["month"], _ = await _choose(page, page.locator(".form-date__month input[type=search]"), MONTH_NAMES[born.month - 1])
            if "is_child" in changes:
                report["child"], _ = await _choose(page, _combo(page, "Czy pasażer jest dzieckiem?"),
                                                   "Tak" if changes["is_child"] else "Nie")
            if "discount" in changes:
                report["discount"], _ = await _choose(page, _combo(page, "Zniżka"), changes["discount"])
            if "discount_cards" in changes:
                report["cards"], _ = await set_cards(page, changes["discount_cards"])
            after = await page.evaluate(FORM_JS)
            # formularz musi pokazywać to, o co prosiliśmy, a nie tylko przyjąć kliknięcia
            for key in ("first_name", "last_name"):
                if key in changes:
                    report[key] = after[key] == changes[key]
            if born:
                report["birth_date"] = (after["day"].lstrip("0"), after["month"], after["year"]) == (
                    str(born.day), MONTH_NAMES[born.month - 1], str(born.year))
            if "is_child" in changes:
                report["child_shown"] = after["is_child"] == ("Tak" if changes["is_child"] else "Nie")
            if "discount" in changes:
                report["discount_shown"] = pick_option([after["discount"]], changes["discount"])[0] is not None
            out = {"before": _public_form(before), "after": _public_form(after), "saved": False,
                   "birth_date_changed": any(before[k] != after[k] for k in ("day", "month", "year"))}
            if not all(report.values()):
                return {**out, "status": "form_incomplete", "filled": report,
                        "note": "Nie ustawiono wszystkich pól. Podaj dokładne nazwy z koleo_discounts."}
            if not submit:
                return {**out, "status": "preview"}
            await page.get_by_role("button", name="Zachowaj zmiany").click(timeout=6_000)
            await page.wait_for_timeout(2500)
            await session.open(page, url)
            await page.wait_for_function("() => [...document.querySelectorAll('main input[type=text]')].some(i => i.value)",
                                         timeout=15_000)
            await page.wait_for_timeout(500)
            saved = await page.evaluate(FORM_JS)
    ok = saved == after or {**saved, "cards": sorted(saved["cards"])} == {**after, "cards": sorted(after["cards"])}
    return {**out, "status": "updated" if ok else "unconfirmed", "saved": ok,
            **({} if ok else {"note": "Po zapisie formularz pokazuje coś innego. Sprawdź pasażera w KOLEO."})}


async def add_passenger(session, first_name: str, last_name: str, birth_date: str, discount: str,
                        is_child: bool | None = None, discount_card: str | list[str] | None = None, submit: bool = False) -> dict:
    """Wypełnij formularz nowego pasażera. Bez submit=True niczego nie zapisuje (podgląd). Dane podaje użytkownik."""
    from datetime import date as _date
    for label, value in (("imię", first_name), ("nazwisko", last_name)):
        if not NAME_FIELD.fullmatch(value or ""):
            raise ValueError(f"Nieprawidłowe {label}: litery, spacje, kropka, apostrof lub myślnik, do 40 znaków.")
    try:
        born = _date.fromisoformat(birth_date)
    except ValueError:
        raise ValueError("Data urodzenia w formacie RRRR-MM-DD.") from None
    if not _date(1900, 1, 1) <= born <= _date.today():
        raise ValueError("Data urodzenia spoza dozwolonego zakresu.")
    async with session.use() as page:
        async with _maybe_read_only(session.context, not submit, leave=page):  # podgląd niczego nie może zapisać
            await session.open(page, BASE + "/my/passengers/new")
            if not await session.on_account(page):
                return {"status": "login_required"}
            await page.wait_for_selector("text=Nowy pasażer", timeout=15_000)
            await page.wait_for_timeout(1500)
            if "/login" in page.url:
                return {"status": "login_required"}
            await page.get_by_label("Imię", exact=True).fill(first_name)
            await page.get_by_label("Nazwisko", exact=True).fill(last_name)
            await page.get_by_placeholder("Dzień").fill(str(born.day))
            await page.get_by_placeholder("Rok").fill(str(born.year))
            month_ok, _ = await _choose(page, page.get_by_placeholder("Miesiąc"), MONTH_NAMES[born.month - 1])
            child_ok = True
            if is_child is not None:
                child_ok, _ = await _choose(page, _combo(page, "Czy pasażer jest dzieckiem?"), "Tak" if is_child else "Nie")
            discount_ok, discount_matches = await _choose(page, _combo(page, "Zniżka"), discount)
            card_ok = True
            cards = [discount_card] if isinstance(discount_card, str) else list(discount_card or [])
            if cards:
                card_ok, _ = await set_cards(page, cards)
            ok = month_ok and child_ok and discount_ok and card_ok
            report = {"month": month_ok, "child": child_ok, "discount": discount_ok, "card": card_ok}
            if not ok:
                return {"status": "form_incomplete", "filled": report, "discount_candidates": discount_matches[:8],
                        "note": "Nie znaleziono jednoznacznie podanej ulgi lub opcji. Podaj dokładną nazwę z koleo_discounts."}
            preview = {"name": short_name(f"{first_name} {last_name}"), "birth_year": born.year, "discount": discount,
                       "card": discount_card, "child": is_child}
            if not submit:
                return {"status": "preview", "filled": report, "preview": preview, "saved": False}
            await page.get_by_role("button", name="Dodaj pasażera").click(timeout=6_000)
            await page.wait_for_timeout(3000)
            await session.open(page, BASE + "/my/passengers")
            await page.wait_for_timeout(1500)
            people = parse_passengers(await page.inner_text("body"))
    created = any(p["name"] == short_name(f"{first_name} {last_name}") for p in people)
    return {"status": "created" if created else "unconfirmed", "saved": created, "preview": preview,
            "note": None if created else "Nie potwierdzono zapisu. Sprawdź listę pasażerów przed ponowieniem."}


# --- bilety: lista, szczegóły, zwrot, zmiana nazwisk, faktura -------------------------------------------
from contextlib import asynccontextmanager

TICKET_ACTIONS = ["Szczegóły biletu", "Wydrukuj", "Zmień nazwiska", "Wymień", "Zwróć", "Wystaw fakturę", "Dokonaj płatności"]
TICKET_ID = re.compile(r"^\d{1,12}$")
CARDS_JS = """() => {
  // „Odjazd:” stoi w jednym węźle tekstowym z datą, więc szukamy węzłów tekstowych, a nie osobnych elementów.
  const marks = root => { const out = [], w = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    for (let n = w.nextNode(); n; n = w.nextNode()) if (/^\\s*Odjazd:/.test(n.nodeValue)) out.push(n); return out; };
  return marks(document.body).map(node => {
    let el = node.parentElement;
    while (el.parentElement && marks(el.parentElement).length === 1) el = el.parentElement;
    const a = el.querySelector('a[href^="/ticket/"]'), s = el.querySelector('a[href^="/summary/"]');
    return {text: el.innerText, ticket_href: a ? a.getAttribute('href') : null, summary_href: s ? s.getAttribute('href') : null,
            actions: [...el.querySelectorAll('a, button')].map(b => (b.innerText || '').replace(/\\s+/g, ' ').trim()).filter(t => %s.includes(t))};
  });
}""" % json.dumps(TICKET_ACTIONS, ensure_ascii=False)
TRAIN_RE = re.compile(r"^(?:[A-ZĄĆĘŁŃÓŚŹŻČ]{1,5}(?:[- ][A-Z])?|specjalny) \d{1,6}\b.*$")


def _card_legs(rest: list[str]) -> list[dict]:
    """Odcinki z kafelka. Każdy zaczyna się od nazwy pociągu i ma własny wagon i miejsca."""
    starts = [k for k, l in enumerate(rest) if TRAIN_RE.match(l)]
    # Bez rozpoznanej nazwy pociągu cały kafelek jest jednym odcinkiem.
    parts = [rest[a:b] for a, b in zip(starts, starts[1:] + [len(rest)])] if starts else [rest]
    legs = []
    for part in parts:
        times = [m for l in part if (m := re.match(r"^(\d{2}:\d{2}) (.+)$", l))][:2]
        numbers = [l for l in part if re.fullmatch(r"\d{1,4}", l)]
        legs.append({"train": part[0] if starts else None,
                     "times": [{"time": m[1], "station": m[2]} for m in times],
                     "continues_to": next((part[k + 1] for k, l in enumerate(part) if l == "→" and k + 1 < len(part)), None),
                     "coach": numbers[0] if numbers else None, "seats": numbers[1:]})
    return legs


# --- wymiana ---------------------------------------------------------------------------------------
async def enter_exchange(session, page, ticket_id: str) -> dict:
    """Moje bilety -> Wymień: włącza w KOLEO tryb „Wymieniasz bilet”. Sam z siebie niczego nie wymienia."""
    tid = _ticket_id(ticket_id)
    card = card_of(await _orders(session, page, False), tid)
    modal = await _open_action_modal(page, tid, "Wymień")
    if modal["status"] != "modal":
        return modal
    if "Wymieniasz bilet" not in modal["lines"] or card is None:
        await _cancel_modal(page)
        return {"status": "unexpected_window", "note": "Okno wymiany nie wygląda jak oczekiwane, nic nie zrobiłem."}
    await _modal_button(page, "Wymień")
    await page.wait_for_selector("text=Anuluj wymianę", timeout=20_000)
    return {"status": "ok", "ticket_id": tid, "price_pln": _amounts(modal["lines"])["price_pln"], "origin": card["origin"]}


async def leave_exchange(page) -> bool:
    """Zakup nie może przypadkiem iść jako wymiana: tryb zostaje w karcie przeglądarki, więc go wyłączamy."""
    cancel = page.get_by_text("Anuluj wymianę", exact=True)
    if not await cancel.count() or not await cancel.first.is_visible():
        return False
    await cancel.first.click(timeout=6_000)
    await page.wait_for_timeout(1500)
    return True


async def in_exchange_mode(page) -> bool:
    return "Wymieniasz bilet" in str(await page.inner_text("body"))


async def pending_exchange(session, ticket_id: str) -> bool:
    """Czy KOLEO oznaczyło właśnie ten bilet (i tylko ten) jako „w trakcie wymiany”. Osobna karta, więc Podsumowanie zostaje."""
    context = await session.side_context()
    try:
        async with read_only(context):
            tickets = await _orders(session, await context.new_page(), False)
    finally:
        await context.close()
    return [t["ticket_id"] for t in tickets if t["status"] == "exchange_pending"] == [ticket_id]


def parse_exchange(text: str, pay_pln: str | None, old_price_pln: str | None) -> dict:
    m = re.search(r"Kwotę\s+(\d+,\d{2})\s*zł\s+zwrócimy", text.replace("\xa0", " "))
    back = m[1].replace(",", ".") if m else None
    # cenę nowego biletu czytamy ze strony i sprawdzamy z rozliczeniem; niezgodność lub nieznany komunikat = brak ceny
    prices = re.findall(r"\(\d+ km\)\s*\n\s*(\d+,\d{2})\s*zł", text.replace("\xa0", " "))
    new = f"{sum(Decimal(p.replace(',', '.')) for p in prices):.2f}" if prices else None
    if new and (not old_price_pln or pay_pln is None
                or Decimal(old_price_pln) - Decimal(back or "0") + Decimal(pay_pln) != Decimal(new)):
        new = None
    return {"return_pln": back, "pay_pln": pay_pln, "new_price_pln": new}


EXCHANGE_WAIT_MS = 30_000


async def confirm_exchange(page, verify) -> dict:
    """Jedno kliknięcie „Wymień bilet” po ostatnim sprawdzeniu. Nieodwracalne, więc bez ponawiania."""
    button = page.locator("button").filter(has_text=re.compile(r"^\s*Wymień bilet\s*$"))  # sam napis, bez ikon z CSS
    if not SUMMARY_URL.match(page.url) or await button.count() != 1:
        return {"status": "not_exchange_summary", "exchanged": False}
    element = await button.element_handle()  # klikamy dokładnie ten przycisk, który sprawdziliśmy
    await element.click(trial=True, timeout=6_000)
    if not await verify():
        return {"status": "changed", "exchanged": False, "note": "Podsumowanie zmieniło się. Nie wymieniono."}
    try:
        await element.click(timeout=1_500)
    except Exception:
        return {"status": "unconfirmed", "exchanged": None,
                "note": "Przycisk zmienił się w trakcie. Nie ponawiaj. Sprawdź Moje bilety i saldo."}
    try:
        await page.wait_for_url(re.compile(r"^https://koleo\.pl/payment/successful/\d+"), timeout=EXCHANGE_WAIT_MS)
    except Exception:
        return {"status": "unconfirmed", "exchanged": None,
                "note": "Nie potwierdzono wyniku. Nie ponawiaj. Sprawdź Moje bilety i saldo."}
    return {"status": "exchanged", "exchanged": True, "note": "Sprawdź nowy bilet w Moich biletach."}


def parse_ticket_card(card: dict) -> dict | None:
    """Jeden kafelek z listy „Moje bilety”. Zwraca trasę, odjazd, pociąg, miejsca, status i dostępne akcje.
    Przy przesiadce train, coach, seats i continues_to opisują pierwszy odcinek, a wszystkie są w legs."""
    lines = pages.lines_of(card.get("text") or "")
    i = next((k for k in range(len(lines) - 2) if lines[k + 1] == "Odjazd:" and " - " in lines[k]), None)
    if i is None:
        return None
    rest = lines[i + 3:]
    legs = _card_legs(rest)
    first = legs[0]
    times = first["times"] if len(legs) == 1 else first["times"][:1] + legs[-1]["times"][-1:]
    status = ("unpaid" if "Bilet nieopłacony" in rest else "returned" if "Bilet został zwrócony" in rest
              else "exchanged" if "Bilet został wymieniony" in rest
              else "exchange_pending" if "Bilet w trakcie wymiany" in rest else "ok")
    ticket = re.search(r"/ticket/(\d+)", card.get("ticket_href") or "")
    summary = re.search(r"/summary/(\d+)", card.get("summary_href") or "")
    route = lines[i].split(" - ")
    date_iso, hhmm = parse_departure(lines[i + 2])
    return {"ticket_id": ticket[1] if ticket else None, "summary_id": summary[1] if summary else None,
            "route": lines[i], "origin": route[0], "destination": route[-1], "departure_text": lines[i + 2],
            "date_iso": date_iso, "departure": hhmm or (times[0]["time"] if times else None),
            "train": first["train"], "times": times, "continues_to": first["continues_to"],
            "coach": first["coach"], "seats": first["seats"], "legs": legs, "status": status,
            "actions": card.get("actions", [])}


def parse_ticket_cards(cards: list[dict]) -> list[dict]:
    out = [parse_ticket_card(c) for c in cards]
    return [c for c in out if c]


@asynccontextmanager
async def read_only(context):
    """Na czas operacji tylko do odczytu blokuje każde żądanie zapisu (poza analityką). Zabezpieczenie przed pomyłką."""
    blocked: list[str] = []

    async def guard(route):
        req = route.request
        if req.method in ("GET", "HEAD", "OPTIONS"):
            await route.fallback()  # dalej do sieci (lub wcześniejszej obsługi, np. w testach)
        else:
            if "/g/collect" not in req.url and "fine-allowlist" not in req.url:
                blocked.append(f"{req.method} {req.url.split('?')[0][-60:]}")
            await route.abort()
    await context.route("**/*", guard)
    try:
        yield blocked
    finally:
        await context.unroute("**/*", guard)


async def _orders(session, page, archive: bool) -> list[dict]:
    await session.open(page, BASE + ("/my/orders/archive" if archive else "/my/orders"))
    try:
        await page.wait_for_function("() => /Odjazd:|Nie masz żadnych/.test(document.body.innerText)", timeout=20_000)
    except Exception:
        pass
    await page.wait_for_timeout(900)
    if "/login" in page.url:
        raise KoleoError("Sesja wygasła. Wywołaj koleo_login(start).")
    return parse_ticket_cards(await page.evaluate(CARDS_JS))


async def list_tickets(session, archive: bool = False, limit: int = 30) -> dict:
    async with session.use() as page:
        async with read_only(session.context):
            tickets = await _orders(session, page, archive)
    return {"status": "read", "archive": archive, "count": len(tickets), "tickets": tickets[:limit]}


def _find(flat: str, pattern: str) -> str | None:
    m = re.search(pattern, flat)
    return m[1] if m else None


def _ticket_leg(flat: str) -> dict:
    """Pola jednego biletu (odcinka) ze strony szczegółów."""
    price = _find(flat, r"Opłata za przejazd: ([\d.,]+) zł")
    klass = _find(flat, r"Klasa ([12])")
    return {"valid_from": _find(flat, r"Ważny od (\d{2}:\d{2} \d{2}\.\d{2}\.\d{4})"),
            "valid_to": _find(flat, r"do (\d{2}:\d{2} \d{2}\.\d{2}\.\d{4})"),
            "carrier": _find(flat, r"Przewoźnik ([^\n]+)"), "class": int(klass) if klass else None,
            "distance_km": _find(flat, r"(\d{1,4}) km"), "offer": _find(flat, r"\n([^\n]*×[^\n]*\[\d+\])"),
            "price_pln": price.replace(",", ".") if price else None, "train": _find(flat, r"Pociąg: ([^\n]+)"),
            "coach": _find(flat, r"Wagon: (\d{1,4})"), "coach_type": _find(flat, r"Wagon: \d{1,4} ([^\n]+)"),
            "seats": _find(flat, r"miejsce do siedzenia: ([^\n]+)") or _find(flat, r"miejsca do siedzenia: ([^\n]+)")}


def parse_ticket_page(text: str) -> dict:
    """Szczegóły biletu BEZ kodów biletu, kodu awaryjnego, numeru referencyjnego i danych osoby.
    Przy przesiadce każdy odcinek ma na stronie własny blok „Ważny od”: price_pln i distance_km są wtedy sumą,
    valid_to pochodzi z ostatniego odcinka, a pociąg i miejsca wszystkich odcinków są w legs."""
    lines = pages.lines_of(text)
    flat = "\n".join(lines)
    starts = [m.start() for m in re.finditer(r"^Ważny od ", flat, re.M)]
    legs = [_ticket_leg("\n" + flat[a:b]) for a, b in zip(starts, starts[1:] + [len(flat)])] or [_ticket_leg(flat)]
    out = dict(legs[0])
    if len(legs) > 1:
        def total(key):
            values = [leg[key] for leg in legs]
            return str(sum(Decimal(v) for v in values)) if all(values) else None
        out.update(valid_to=legs[-1]["valid_to"], price_pln=total("price_pln"), distance_km=total("distance_km"))
    def pairs(rows):
        return [{"time": rows[k], "station": rows[k + 1]} for k in range(len(rows) - 1)
                if re.fullmatch(r"\d{2}:\d{2}", rows[k]) and rows[k + 1].isupper()]
    head = next((k for k, l in enumerate(lines) if l.startswith("Ważny od ")), len(lines))
    stops = pairs(lines[:head]) or pairs(lines)  # „Twój plan podróży” nad pierwszym biletem
    return {**out, "issued": _find(flat, r"Wystawiono dnia: (\d{2}:\d{2} \d{2}\.\d{2}\.\d{4})"),
            "stops": stops if len(stops) <= 2 else [stops[0], stops[-1]], "legs": legs}


def _ticket_id(ticket_id: str) -> str:
    if not TICKET_ID.fullmatch(str(ticket_id)):
        raise ValueError("ticket_id to liczba z koleo_my_tickets.")
    return str(ticket_id)


async def ticket_details(session, ticket_id: str) -> dict:
    tid = _ticket_id(ticket_id)
    async with session.use() as page:
        async with read_only(session.context):
            await session.open(page, f"{BASE}/ticket/{tid}")
            await page.wait_for_timeout(2500)
            if "/login" in page.url:
                return {"status": "login_required"}
            text = await page.inner_text("body")
    return {"status": "read", "ticket_id": tid, **parse_ticket_page(text),
            "note": "Kodów biletu, kodu awaryjnego i danych osoby nie zwracam. Bilet pokażesz w KOLEO lub aplikacji."}


CODE_SELECTOR = ".qr-code img"
PNG_PREFIX = "data:image/png;base64,"
# Najbliższy przodek kodu, który ma i ważność, i pociąg: sam bilet, bez nagłówka i stopki strony. Otoczki o zerowej
# wysokości (KOLEO układa bilet opływająco) pomijamy.
TICKET_BLOCK = 'xpath=ancestor::*[contains(., "Ważny od") and contains(., "Pociąg:")]'
MIN_TICKET_HEIGHT = 200  # nie mniej niż sam kod


async def collect_codes(page, view: str) -> list[bytes]:
    """Kody z otwartej strony biletu, po jednym na odcinek. view="code": oryginalne PNG ze strony,
    view="ticket": zrzut całego bloku biletu (kod, dane przejazdu i osoby)."""
    images = page.locator(CODE_SELECTOR)
    out = []
    for i in range(await images.count()):
        if not await images.nth(i).is_visible():
            continue
        src = await images.nth(i).get_attribute("src") or ""
        if not src.startswith(PNG_PREFIX):
            return []
        if view == "code":
            out.append(base64.b64decode(src[len(PNG_PREFIX):]))
            continue
        blocks = images.nth(i).locator(TICKET_BLOCK)  # od korzenia strony do kodu
        for k in reversed(range(await blocks.count())):
            if await blocks.nth(k).locator(CODE_SELECTOR).count() != 1:
                return []  # dalej w górę są już dwa bilety naraz
            box = await blocks.nth(k).bounding_box()
            if box and box["height"] >= MIN_TICKET_HEIGHT:
                out.append(await blocks.nth(k).screenshot(type="png"))
                break
        else:
            return []
    return out


async def print_pdf(page, ticket_id: str) -> bytes | None:
    """Oficjalny PDF spod „Wydrukuj” przy tym konkretnym bilecie (strona „Moje bilety” musi być otwarta)."""
    button = page.locator(_card_xpath(ticket_id, "Wydrukuj")).first
    if not await button.count():
        return None
    async with page.expect_response(lambda r: "orders/mobile/" in r.url, timeout=20_000) as info:
        await button.click(timeout=6_000)
    response = await info.value
    data = await response.body() if response.status == 200 else b""
    return data if data.startswith(b"%PDF") else None


async def ticket_pdf(session, ticket_id: str) -> dict:
    tid = _ticket_id(ticket_id)
    async with session.use() as page:
        async with read_only(session.context):
            for archive in (False, True):
                tickets = await _orders(session, page, archive)
                if card_of(tickets, tid):
                    data = await print_pdf(page, tid)
                    break
            else:
                data = None
    if not data:
        return {"status": "no_pdf", "ticket_id": tid,
                "note": "Przy tym bilecie nie udało się pobrać PDF. Użyj view=\"ticket\" albo aplikacji KOLEO."}
    return {"status": "read", "ticket_id": tid, "view": "pdf", "images": [data]}


async def ticket_codes(session, ticket_id: str, view: str) -> dict:
    """Kod lub cały bilet. Osobna karta w większej skali, więc rozpoczęty zakup w głównej zostaje bez zmian."""
    tid = _ticket_id(ticket_id)
    async with session.use():
        context = await session.side_context(device_scale_factor=2)
        try:
            async with read_only(context):
                page = await context.new_page()
                await session.open(page, f"{BASE}/ticket/{tid}")
                if not await session.on_account(page):
                    return {"status": "login_required", "next_step": "Sesja wygasła. Wywołaj koleo_login(start)."}
                wrong = {"status": "wrong_ticket", "ticket_id": tid,
                         "note": "KOLEO otworzyło inną stronę niż ten bilet, więc niczego nie pokazuję."}
                try:
                    await page.wait_for_selector(CODE_SELECTOR, timeout=15_000)
                    # przy przesiadce kody doładowują się po kolei: czekamy na tyle kodów, ile biletów na stronie
                    await page.wait_for_function(
                        "s => document.querySelectorAll(s).length >= (document.body.innerText.match(/Ważny od /g) || []).length",
                        arg=CODE_SELECTOR, timeout=10_000)
                    await page.wait_for_timeout(700)  # logo
                except Exception:
                    pass
                if not re.search(rf"/ticket/{tid}(?:$|[?#])", page.url):
                    return wrong
                images = await collect_codes(page, view)
                legs = parse_ticket_page(await page.inner_text("body"))["legs"]
        finally:
            await context.close()
    if not images:
        return {"status": "no_code", "ticket_id": tid,
                "note": "Na stronie biletu nie ma kodu. Pokaż bilet w aplikacji lub na koleo.pl."}
    out = {"status": "read", "ticket_id": tid, "view": view, "images": images}
    if len(images) == len(legs):
        out["codes"] = [{k: leg[k] for k in ("train", "coach", "seats", "valid_from", "valid_to")} for leg in legs]
    else:
        out["warning"] = "Liczba kodów różni się od liczby odcinków, więc nie przypisuję ich do pociągów."
    return out


def _card_xpath(tid: str, action: str) -> str:
    return (f'xpath=//a[@href="/ticket/{tid}"]/ancestor::*[.//button[normalize-space()="{action}"]][1]'
            f'[not(.//a[starts-with(@href, "/ticket/") and @href != "/ticket/{tid}"])]'  # tylko kafelek tego biletu
            f'//button[normalize-space()="{action}"]')


async def _open_action_modal(page, tid: str, action: str) -> dict:
    """Kliknij akcję przy bilecie i odczytaj okno potwierdzenia (tekst, pola, przyciski)."""
    button = page.locator(_card_xpath(tid, action)).first
    if not await button.count():
        return {"status": "action_unavailable", "note": f"Przy tym bilecie nie ma akcji „{action}” (np. minął termin)."}
    await button.click(timeout=6_000)
    await page.wait_for_timeout(2500)
    modal = await page.evaluate("""() => { document.querySelectorAll('[data-mcp-modal]').forEach(e => e.removeAttribute('data-mcp-modal'));
      const c = [...document.querySelectorAll('[role=dialog], [class*="modal"], [class*="Modal"], [class*="popup"], [class*="overlay"]')]
      .filter(e => e.getClientRects().length && (e.innerText || '').trim().length > 5).sort((a, b) => a.innerText.length - b.innerText.length)[0];
      if (c) c.setAttribute('data-mcp-modal', '1');
      return c ? {text: c.innerText, fields: c.querySelectorAll('input[type=text]').length, buttons: [...c.querySelectorAll('button')].map(b => b.innerText.trim())} : null; }""")
    if not modal:
        return {"status": "no_modal"}
    return {"status": "modal", "lines": pages.lines_of(modal["text"]), "fields": modal["fields"], "buttons": modal["buttons"]}


def _amounts(lines: list[str]) -> dict:
    def after(label):
        for i, l in enumerate(lines):
            if l == label and i + 1 < len(lines):
                return pages.pln(re.fullmatch(pages.PRICE, lines[i + 1].replace("\xa0", " ")))
        return None
    return {"price_pln": after("Cena") or after("Cena wymienianego biletu"), "fee_pln": after("Odstepne") or after("Odstępne"),
            "refund_pln": after("Zwrot")}


def _deadline(lines: list[str]) -> str | None:
    for l in lines:
        m = re.search(r"możliw[ay] do (\d{1,2} \w+), (\d{2}:\d{2})", l)
        if m:
            return f"{m[1]}, {m[2]}"
    return None


async def refund_preview(session, ticket_id: str) -> dict:
    """Okno zwrotu z kwotami. Z blokadą zapisu, a na końcu „Anuluj”. Niczego nie zwraca."""
    tid = _ticket_id(ticket_id)
    async with session.use() as page:
        async with read_only(session.context) as blocked:
            await _orders(session, page, False)
            modal = await _open_action_modal(page, tid, "Zwróć")
            if modal["status"] != "modal":
                return modal
            lines = modal["lines"]
            try:
                await page.locator("button", has_text=re.compile(r"^\s*Anuluj\s*$")).first.click(timeout=3_000)
            except Exception:
                pass
            amounts = _amounts(lines)
            return {"status": "read" if amounts["refund_pln"] else "unrecognized", "ticket_id": tid, **amounts,
                    "deadline": _deadline(lines), "to_account": "Środki wracają na Konto KOLEO.",
                    "note_carrier": next((l for l in lines if "odstępnego" in l), None), "writes_blocked": len(blocked)}


async def exchange_preview(session, ticket_id: str) -> dict:
    """Warunki wymiany z okna „Wymień” (termin, cena). Nie wchodzi w tryb wymiany."""
    tid = _ticket_id(ticket_id)
    async with session.use() as page:
        async with read_only(session.context):
            await _orders(session, page, False)
            modal = await _open_action_modal(page, tid, "Wymień")
            if modal["status"] != "modal":
                return modal
            lines = modal["lines"]
            try:
                await page.locator("button", has_text=re.compile(r"^\s*Anuluj\s*$")).first.click(timeout=3_000)
            except Exception:
                pass
            return {"status": "read", "ticket_id": tid, "price_pln": _amounts(lines)["price_pln"], "deadline": _deadline(lines),
                    "conditions": next((l for l in lines if l.startswith("Możesz wymienić")), None),
                    "executed": False, "note": "Ten podgląd nie rozpoczyna wymiany. Robi ją koleo_start_checkout z exchange_ticket_id."}


async def _modal_button(page, text: str, timeout: int = 6_000) -> None:
    await page.locator("[data-mcp-modal] button").filter(has_text=re.compile(rf"^\s*{re.escape(text)}\s*$")).first.click(timeout=timeout)


async def _cancel_modal(page) -> None:
    try:
        await _modal_button(page, "Anuluj", 3_000)
    except Exception:
        pass


@asynccontextmanager
async def _maybe_read_only(context, enabled: bool, leave=None):
    if enabled:
        async with read_only(context) as blocked:
            try:
                yield blocked
            finally:
                if leave:  # wypełniony formularz nie może przeżyć blokady zapisu
                    await leave.goto("about:blank")
    else:
        yield []


def card_of(tickets: list[dict], tid: str) -> dict | None:
    return next((t for t in tickets if t["ticket_id"] == tid), None)


async def refund_snapshot(session, ticket_id: str) -> dict:
    """Podgląd zwrotu plus znacznik kafelka biletu (do późniejszej weryfikacji, bo zwrócony bilet traci link)."""
    tid = _ticket_id(ticket_id)
    preview = await refund_preview(session, tid)
    if preview.get("status") != "read":
        return preview
    async with session.use() as page:
        async with read_only(session.context):
            card = card_of(await _orders(session, page, False), tid)
    preview["ticket"] = {k: card[k] for k in ("route", "departure_text", "train", "coach", "seats", "legs")} if card else None
    return preview


async def refund_execute(session, ticket_id: str, expected: dict) -> dict:
    """Wykonaj zwrot: ponownie otwórz okno, porównaj kwoty z podglądem (inne = przerwij), potwierdź i zweryfikuj
    (saldo wzrosło o kwotę zwrotu, bilet zniknął z aktywnych)."""
    tid = _ticket_id(ticket_id)
    async with session.use() as page:
        tickets = await _orders(session, page, False)
        before_balance = parse_balance(await page.inner_text("body"))
        if card_of(tickets, tid) is None:
            return {"status": "ticket_not_found", "refunded": False}
        modal = await _open_action_modal(page, tid, "Zwróć")
        if modal["status"] != "modal":
            return {**modal, "refunded": False}
        now = _amounts(modal["lines"])
        if any(now[k] != expected.get(k) for k in ("price_pln", "fee_pln", "refund_pln")):
            await _cancel_modal(page)
            return {"status": "changed", "refunded": False, "expected": {k: expected.get(k) for k in now}, "now": now,
                    "note": "Kwoty zwrotu zmieniły się po podglądzie. Nie zwrócono."}
        await _modal_button(page, "Zwróć")
        await page.wait_for_timeout(4_000)
        tickets_after = await _orders(session, page, False)
        after_balance = parse_balance(await page.inner_text("body"))
    gained = None
    if before_balance and after_balance:
        gained = f"{pages.money(after_balance) - pages.money(before_balance):.2f}"
    still_active = card_of(tickets_after, tid) is not None
    ok = (not still_active) and gained == expected["refund_pln"]
    return {"status": "refunded" if ok else "unconfirmed", "refunded": True if ok else None, "balance_before": before_balance,
            "balance_after": after_balance, "balance_change_pln": gained, "still_in_active_list": still_active,
            "note": None if ok else "Nie potwierdzono zwrotu. Nie ponawiaj. Sprawdź Moje bilety, archiwum i saldo."}


async def change_names(session, ticket_id: str, names: list[tuple[str, str]], submit: bool) -> dict:
    """Zmiana nazwisk na bilecie. Bez submit: podgląd (pola wypełniane, okno zamykane „Anuluj”, zapis zablokowany)."""
    tid = _ticket_id(ticket_id)
    for first, last in names:
        if not NAME_FIELD.fullmatch(first or "") or not NAME_FIELD.fullmatch(last or ""):
            raise ValueError("Imię i nazwisko: litery, spacje, kropka, apostrof lub myślnik, do 40 znaków.")
    async with session.use() as page:
        async with _maybe_read_only(session.context, not submit) as blocked:
            await _orders(session, page, False)
            modal = await _open_action_modal(page, tid, "Zmień nazwiska")
            if modal["status"] != "modal":
                return {**modal, "changed": False}
            if modal["fields"] != 2 * len(names):
                await _cancel_modal(page)
                return {"status": "names_count_mismatch", "changed": False, "fields": modal["fields"],
                        "note": f"Okno KOLEO ma {modal['fields'] // 2} par pól, a podano {len(names)} osób."}
            boxes = page.locator("[data-mcp-modal] input[type=text]")
            for i, (first, last) in enumerate(names):
                await boxes.nth(2 * i).fill(first)
                await boxes.nth(2 * i + 1).fill(last)
            warnings = [l for l in modal["lines"] if l.startswith("Nazwisko na bilecie") or l.startswith("Zmiana nazwisk")]
            if not submit:
                await _cancel_modal(page)
                return {"status": "preview", "changed": False, "ticket_id": tid, "people": len(names), "deadline": _deadline(modal["lines"]),
                        "warnings": warnings, "writes_blocked": len(blocked)}
            await _modal_button(page, "Zachowaj zmiany")
            await page.wait_for_timeout(3_500)
        await session.open(page, f"{BASE}/ticket/{tid}")
        await page.wait_for_timeout(2_000)
        text = (await page.inner_text("body")).casefold()
    seen = all(f"{first} {last}".casefold() in text for first, last in names)
    return {"status": "changed" if seen else "unconfirmed", "changed": True if seen else None, "ticket_id": tid,
            "note": None if seen else "Nie potwierdzono zmiany na stronie biletu. Nie ponawiaj, sprawdź bilet w KOLEO."}


async def invoice_state(session) -> dict:
    """Czy w koncie zapisano dane do faktury (bez ujawniania ich wartości)."""
    async with session.use() as page:
        async with read_only(session.context):
            await session.open(page, BASE + "/my/finances/invoice-details")
            await page.wait_for_timeout(2_500)
            filled = await page.evaluate("""() => { const v = [...document.querySelectorAll('input')].filter(i => i.getClientRects().length && ['text', 'search', 'tel'].includes(i.type));
              return {fields: v.length, filled: v.filter(i => (i.value || '').trim()).length}; }""")
    return {"fields": filled["fields"], "filled": filled["filled"], "saved": filled["filled"] >= 4}


async def issue_invoice(session, ticket_id: str, submit: bool) -> dict:
    """Wystaw fakturę do biletu. Kliknięcie „Wystaw fakturę” od razu wysyła zlecenie, więc bez submit tylko sprawdzamy dostępność."""
    tid = _ticket_id(ticket_id)
    state = await invoice_state(session)
    async with session.use() as page:
        async with read_only(session.context):
            card = card_of(await _orders(session, page, False), tid)
    if card is None:
        return {"status": "ticket_not_found", "issued": False}
    available = "Wystaw fakturę" in card["actions"]
    if not submit:
        return {"status": "preview", "issued": False, "ticket_id": tid, "invoice_action_available": available,
                "invoice_details_saved": state["saved"],
                "note": "Zlecenie wysyła się od razu po kliknięciu. Dane do faktury bierze KOLEO z konta (/my/finances/invoice-details)."}
    if not available:
        return {"status": "action_unavailable", "issued": False, "actions": card["actions"]}
    if not state["saved"]:
        return {"status": "invoice_details_missing", "issued": False,
                "note": "W koncie brak danych do faktury (NIP, nazwa, adres). Uzupełnij je w KOLEO."}
    async with session.use() as page:
        await _orders(session, page, False)
        button = page.locator(_card_xpath(tid, "Wystaw fakturę")).first
        await button.click(timeout=6_000)
        await page.wait_for_timeout(4_000)
        alerts = await page.evaluate("""() => [...document.querySelectorAll('[role=alert], [class*=toast], [class*=notification], [class*=Toast]')]
          .filter(e => e.getClientRects().length).map(e => (e.innerText || '').replace(/\\s+/g, ' ').trim()).filter(Boolean)""")
        after = card_of(await _orders(session, page, False), tid)
    failed = any("poszło nie tak" in a.casefold() for a in alerts)
    changed = after is not None and after["actions"] != card["actions"]
    status = "failed" if failed else ("issued" if changed else "requested")
    return {"status": status, "issued": True if status == "issued" else (False if failed else None), "ticket_id": tid,
            "actions_before": card["actions"], "actions_after": after["actions"] if after else None, "messages": alerts[:3],
            "note": {"failed": "KOLEO zgłosiło błąd. Nie ponawiaj bez sprawdzenia.",
                     "requested": "Zlecenie wysłano, ale KOLEO nie zmieniło listy akcji, więc wystawienia nie potwierdzam. Sprawdź fakturę w KOLEO.",
                     "issued": "Lista akcji przy bilecie zmieniła się po zleceniu."}[status]}
