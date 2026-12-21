"""Odczyt widoków KOLEO z tekstu i DOM strony otwartej w przeglądarce w tle. Bez sieci."""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from urls import BASE

LOCAL = ZoneInfo("Europe/Warsaw")
MONTHS = "stycznia lutego marca kwietnia maja czerwca lipca sierpnia września października listopada grudnia".split()
HOUR = r"(?:[01]\d|2[0-3]):[0-5]\d"
PRICE = r"(\d{1,6})\s*,\s*(\d{2})\s*zł"
CONNECTION_ID = r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}|[1-9][0-9]{0,17}"

# Skrypt wykonywany w karcie: kolejność w DOM daje przypisanie wierszy do nagłówków dni.
RESULT_ROWS_JS = r"""() => {
  const months = %s;
  const out = []; let day = null, pending = null;
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT | NodeFilter.SHOW_ELEMENT);
  for (let n = walker.nextNode(); n; n = walker.nextNode()) {
    if (n.nodeType === 3) {
      const s = n.nodeValue.replace(/\s+/g, ' ').trim();
      let m = s.match(new RegExp('^(\\d{1,2}) (' + months.join('|') + ')$'));
      if (m) { pending = [parseInt(m[1], 10), months.indexOf(m[2]) + 1]; continue; }
      if (pending && /^\d{4}$/.test(s)) { day = [parseInt(s, 10), pending[1], pending[0]]; pending = null; }
    } else if (n.tagName === 'A' && /\/connection\//.test(n.getAttribute('href') || '')) {
      out.push({href: n.getAttribute('href'), text: n.innerText, day});
    }
  }
  return out;
}""" % repr(MONTHS)


def money(value: str) -> Decimal:
    if not re.fullmatch(r"[0-9]{1,6}(?:[.,][0-9]{1,2})?", value):
        raise ValueError("Kwota PLN musi być podana z dokładnością do grosza.")
    return Decimal(value.replace(",", "."))


def lines_of(text: str) -> list[str]:
    """Niepuste, oczyszczone wiersze tekstu strony. Ikony z prywatnego zakresu Unicode są pomijane."""
    text = re.sub(r"[\ue000-\uf8ff]", " ", text)
    return [" ".join(l.split()) for l in text.splitlines() if l.strip()]


def pln(match: re.Match | None) -> str | None:
    return f"{match[1]}.{match[2]}" if match else None


def result_rows(rows: list[dict]) -> list[dict]:
    """Wiersze z RESULT_ROWS_JS -> kursy. Każdy wiersz to jeden link /connection/."""
    items: dict[str, dict] = {}
    for row in rows:
        href = re.match(r"^(?:https://koleo\.pl)?/connection/(" + CONNECTION_ID + r")$", row.get("href") or "")
        text = " ".join((row.get("text") or "").split())
        times = re.findall(HOUR, text.split("min ")[0] if "min " in text else text)[:2]
        if not href or len(times) != 2:
            continue
        duration = re.search(r"\b(?:(\d+)h)?\s*(?:(\d+)min)?\b(?= (?:Bezpośrednie|\d+ przesiad))", text)
        minutes = int(duration[1] or 0) * 60 + int(duration[2] or 0) if duration else 0
        change = re.search(r"(\d+) przesiad", text)
        transfers = 0 if "Bezpośrednie" in text else int(change[1]) if change else None
        brands = re.search(r"(?:Bezpośrednie|\d+ przesiad\w*) ((?:[A-Z0-9]{1,10}(?= |$) ?)+)", text)
        brand_list = brands[1].split() if brands else []
        day = row.get("day")
        depart = date(*day).isoformat() if day else None
        arrive = None
        if day and minutes:
            start = datetime(*day, int(times[0][:2]), int(times[0][3:]))
            arrive = (start + timedelta(minutes=minutes)).date().isoformat()
        code = href[1]
        items[code] = {"date": depart, "departure": times[0], "arrival": times[1], "arrival_date": arrive,
                       "duration_minutes": minutes or None, "transfers": transfers, "brands": brand_list,
                       "price_pln": pln(re.search(PRICE, text)), "buy_button": "Kup bilet" in text,
                       "status": "delay_indicated" if "Opóźnienie" in text else
                                 "on_time" if "PUNKTUALNIE" in text else "unknown",
                       "connection_id": code, "url": BASE + "/connection/" + code}
    return list(items.values())


def board(text: str, kind: str) -> dict:
    """Tablica odjazdów lub przyjazdów: wiersze pogrupowane pod nagłówkami kierunku."""
    lines = lines_of(text)
    rows, group, used = [], None, set()
    for i, line in enumerate(lines):
        if i in used:
            continue
        if re.fullmatch(HOUR, line):
            brand = lines[i + 1] if i + 1 < len(lines) else ""
            number = lines[i + 2] if i + 2 < len(lines) else ""
            if not re.fullmatch(r"[A-Z0-9]{1,10}", brand) or not re.fullmatch(r"\d{2,8}(?:/\d+)?(?: .*)?", number):
                continue
            platform = re.fullmatch(r"Peron ([IVX0-9]+)", lines[i + 3]) if i + 3 < len(lines) else None
            used.update({i + 1, i + 2, i + 3} if platform else {i + 1, i + 2})
            rows.append({"time": line, "brand": brand, "number": number, "group": group,
                         "platform": platform[1] if platform else None})
        elif i + 1 < len(lines) and re.fullmatch(HOUR, lines[i + 1]):
            group = line
    return {"board": kind, "services": rows}


def trip(text: str) -> dict:
    """Rozwinięty plan podróży: przystanki z godzinami i peronami oraz pociągi."""
    lines = lines_of(text)
    try:
        start = lines.index("Plan podróży") + 1
    except ValueError:
        return {"stops": [], "trains": []}
    end = next((i for i in range(start, len(lines)) if lines[i] in ("Szczegóły pociągu", "Cena połączenia")), len(lines))
    block = lines[start:end]
    trains = [l for l in block if re.fullmatch(r"\d{3,8}(?:/\d+)? .+", l)]
    first_train = next((i for i, l in enumerate(block) if l in trains), -1)
    # Zwinięty nagłówek (odjazd i przyjazd) poprzedza wiersz pociągu. Lista przystanków następuje po nim.
    scope = block[first_train + 1:] if first_train >= 0 else block
    stops = []
    for i, line in enumerate(scope):
        if re.fullmatch(HOUR, line) and i + 1 < len(scope) and not re.fullmatch(HOUR, scope[i + 1]):
            platform = re.fullmatch(r"Peron ([IVX0-9]+)", scope[i + 2]) if i + 2 < len(scope) else None
            stops.append({"time": line, "station": scope[i + 1], "platform": platform[1] if platform else None})
    return {"stops": stops, "trains": trains}


def connection_page(text: str) -> dict:
    """Krok „Twoje połączenie": trasa, godzina odjazdu, cena i etykieta taryfy."""
    lines = lines_of(text)
    data: dict = {"route": None, "departure_text": None, "total_pln": None, "fare_label": None}
    for i, line in enumerate(lines):
        if re.fullmatch(r".+ - .+", line) and i + 1 < len(lines) and lines[i + 1] == "Odjazd:":
            data["route"] = line
            data["departure_text"] = lines[i + 2] if i + 2 < len(lines) else None
        if line == "Cena połączenia" and i + 1 < len(lines):
            data["fare_label"] = lines[i + 1]
        if line == "Razem" and i + 1 < len(lines):
            data["total_pln"] = pln(re.fullmatch(PRICE, lines[i + 1]))
    return data


# Czekanie na dane doładowywane po załadowaniu strony (ceny w wynikach, kwota w połączeniu).
WAIT_PRICES_JS = """() => {
  const rows = [...document.querySelectorAll("a[href*='/connection/']")];
  return rows.length > 0 && rows.some(a => /zł/.test(a.innerText));
}"""


def slug(name: str) -> str:
    """Nazwa stacji do porównań: małe litery, bez polskich znaków i interpunkcji."""
    import unicodedata
    name = name.strip().lower().replace("ł", "l")
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", ascii_name).strip("-")


PRICED_JS = """() => {
  const rows = [...document.querySelectorAll("a[href*='/connection/']")];
  return [rows.length, rows.filter(a => /zł/.test(a.innerText)).length];
}"""


async def wait_results(page, max_seconds: float = 25.0) -> None:
    """Czekaj, aż ceny w wynikach przestaną się doładowywać (liczba kursów z ceną stabilna przez ~1,5 s).
    Jeśli przez 12 s nie ma żadnych cen, odśwież stronę raz."""
    import time
    deadline = time.monotonic() + max_seconds
    started, last, stable, reloaded = time.monotonic(), -1, 0, False
    while time.monotonic() < deadline:
        total, priced = await page.evaluate(PRICED_JS)
        if priced > 0 and priced == last:
            stable += 1
            if stable >= 2:
                return
        else:
            stable = 0
        last = priced
        if priced == 0 and not reloaded and time.monotonic() - started > 12:
            reloaded = True
            await page.reload(wait_until="domcontentloaded")
        await page.wait_for_timeout(750)
