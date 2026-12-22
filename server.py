"""Lokalny MCP do pracy z KOLEO w tle (Playwright headless, sesja zapisana po jednorazowym logowaniu)."""
import asyncio
import json
import os
import re
import secrets
import tempfile
import time
import unicodedata
from datetime import date, datetime, timedelta
from decimal import Decimal
from itertools import combinations
from pathlib import Path
from typing import Any, Literal, get_args
from uuid import UUID

from mcp.server.fastmcp import FastMCP, Image
from mcp.types import ToolAnnotations
from pydantic import BaseModel, ConfigDict, Field, field_validator

import flow
import pages
from browser import SESSION, STATE_FILE, KoleoError
from pages import LOCAL as WARSAW, money
from urls import ACCOUNT, BASE

mcp = FastMCP("KOLEO", instructions=(
    "KOLEO działa w tle: okno Chrome nie jest widoczne. Używaj tylko KOLEO. Zaloguj raz przez koleo_login "
    "(otwiera okno do ręcznego logowania, hasła nie podawaj w czacie). Wyszukiwanie: koleo_search zwraca kursy. "
    "Zakup: koleo_start_checkout (kurs, ulga, Opcje podróży), potem koleo_choose_seat: auto dobiera miejsce z mapy "
    "bez okna, manual pokazuje okienko z oryginalną mapą KOLEO tylko na czas wyboru. koleo_open_summary tworzy "
    "nieopłacony wpis w Moich biletach, więc używaj go dopiero przy zakupie. Płatność wyłącznie z Konta KOLEO: "
    "koleo_prepare_payment pokazuje kurs, miejsce, kwotę i saldo. Przed koleo_pay_from_balance poproś użytkownika w czacie "
    "o wyraźne potwierdzenie tej konkretnej kwoty. Nie płać bez niego i nie ponawiaj po błędzie, sprawdź Moje bilety. "
    "Bilet z kodem pokazuj tylko na prośbę użytkownika: koleo_show_ticket, a plik z odpowiedzi pokaż mu w czacie. "
    "Nie wysyłaj danych konta, nazwisk, cookies ani nagłówków. ZASADA POTWIERDZEŃ użytkownika: domyślnie każdą operację zmieniającą "
    "stan (zakup, płatność, nieopłacony wpis, zwrot, wymiana, zmiana nazwisk, faktura, dodanie i edycja pasażera) wykonuj dopiero po jego "
    "wyraźnym „tak” na podgląd z kwotą i skutkami. Jeśli w jego zdaniu jest słowo „definitywnie”, wykonaj opisane operacje bez "
    "pytania, ale sam zweryfikuj każdą z nich przed (zgodność z poleceniem, limit, saldo) i po (bilet, saldo, status) oraz przerwij "
    "przy najmniejszym odstępstwie. Przy operacjach z pieniędzmi „definitywnie” działa tylko z jawną kwotą lub limitem w tym samym zdaniu."
))
LOCAL = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)
OPEN = ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True)
BROWSER_READ = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=True)
SPEND = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True)
RailTool = Literal["plan_journey","departures","trip_details","find_stops","data_sources"]
ALLOWED = frozenset(get_args(RailTool))
Mode = Literal["results", "trip", "board", "stops", "options", "summary", "tickets", "finances"]


def station_slug(name: str) -> str:
    name = name.strip().lower().replace("ł", "l")
    if len(name) > 100 or not re.fullmatch(r"[\w .()'-]+", name):
        raise ValueError("Podaj nazwę stacji bez ukośników ani adresu URL.")
    normalized = unicodedata.normalize("NFKD", name).encode("ascii","ignore").decode()
    slug = re.sub(r"[^a-z0-9]+","-",normalized).strip("-")
    if not slug:
        raise ValueError("Podaj nazwę stacji.")
    return slug

@mcp.tool(annotations=LOCAL)
def koleo_link(origin: str, destination: str, date_iso: str, time_local: str) -> dict[str, Any]:
    """Przygotuj link do wyszukania odjazdów o podanej dacie i godzinie (Europe/Warsaw).
    Podaj pełne nazwy stacji. Link nie gwarantuje ceny ani dostępności."""
    start, end = station_slug(origin), station_slug(destination)
    if start == end:
        raise ValueError("Stacje muszą być różne.")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}",date_iso):
        raise ValueError("Format daty: RRRR-MM-DD.")
    d = date.fromisoformat(date_iso)
    if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", time_local):
        raise ValueError("Format godziny: GG:MM.")
    return {"url":f"{BASE}/rozklad-pkp/{start}/{end}/{d:%d-%m-%Y}_{time_local}",
            "timezone":"Europe/Warsaw","reserved":False,"paid":False,
            "next_step":"Otwórz KOLEO i sprawdź kurs, cenę i dostępność przed zakupem."}

@mcp.tool(annotations=LOCAL)
def koleo_station(station: str, board: Literal["informacje","odjazdy","przyjazdy","uslugi"]="informacje") -> dict[str, Any]:
    """Zwróć link KOLEO do stacji albo jej tablicy odjazdów/przyjazdów."""
    if board not in {"informacje","odjazdy","przyjazdy","uslugi"}:
        raise ValueError("Nieznany rodzaj tablicy.")
    suffix = "" if board=="informacje" else "/"+board
    return {"url":f"{BASE}/dworzec-pkp/{station_slug(station)}{suffix}"}

def trip_url(connection_id: str) -> str:
    identifier = connection_id if re.fullmatch(r"[1-9][0-9]{0,17}",connection_id) else UUID(connection_id)
    return f"{BASE}/connection/{identifier}"

@mcp.tool(annotations=BROWSER_READ)
async def koleo_trip(connection_id: str) -> dict[str, Any]:
    """Otwórz w tle istniejący kurs (UUID lub liczbowe ID z KOLEO) i zwróć trasę z przystankami, godzinami i peronami."""
    url = trip_url(connection_id)
    async with SESSION.use() as page:
        await SESSION.open(page, url, "text=Plan podróży")
        await flow.expand_trip(page)
        text = await page.inner_text("body")
    return {"url":url, **pages.connection_page(text), **pages.trip(text), "reserved":False,"paid":False}

@mcp.tool(annotations=LOCAL)
def koleo_help() -> dict[str, Any]:
    """Oficjalne skróty do portfela, metod płatności, wymiany i zwrotu. Bez logowania z MCP."""
    help_url="https://pomoc.koleo.pl/pytanie/"
    return {"saldo":BASE+ACCOUNT["finances"],"bilety":BASE+ACCOUNT["tickets"],"doładowanie":help_url+"konto-koleo-jak-korzystac",
            "metody_płatności":help_url+"dostepne-metody-platnosci-w-koleo",
            "wymiana_lub_zwrot":help_url+"jak-wymienic-lub-zwrocic-bilet",
            "regulamin":BASE+"/terms-of-use"}


def logged_out(text: str) -> bool:
    return "Zaloguj się" in pages.lines_of(text)[:4]


async def read_results(page) -> list[dict]:
    try:
        await pages.wait_results(page)
    except Exception:
        pass
    return pages.result_rows(await page.evaluate(pages.RESULT_ROWS_JS))


def filter_rows(rows: list[dict], direct: bool, max_total_pln: str | None, sort: str, limit: int) -> list[dict]:
    if not 1<=limit<=300:
        raise ValueError("Limit musi mieścić się w zakresie 1–300.")
    if direct:
        rows = [r for r in rows if r["transfers"]==0]
    if max_total_pln is not None:
        cap = money(max_total_pln)
        rows = [r for r in rows if r["price_pln"] is not None and money(r["price_pln"])<=cap]
    if sort=="price":
        rows = sorted(rows,key=lambda r: money(r["price_pln"]) if r["price_pln"] else Decimal("Infinity"))
    if sort=="duration":
        rows = sorted(rows,key=lambda r: r["duration_minutes"] or 10**9)
    return rows[:limit]


@mcp.tool(annotations=BROWSER_READ)
async def koleo_search(origin: str, destination: str, date_iso: str, time_local: str,
                       direct: bool=False, brand: str | None=None, max_total_pln: str | None=None,
                       sort: Literal["page","price","duration"]="page", limit: int=30) -> dict[str, Any]:
    """Wyszukaj połączenia w KOLEO w tle, bez okna, i zwróć kursy z godzinami, cenami i connection_id.
    Podaj datę YYYY-MM-DD i wyjazd HH:MM (Warszawa), opcjonalnie kategorię np. IC. Dla zalogowanej sesji
    ceny uwzględniają ulgi z konta. Wynik jest bieżącym odczytem strony, bez rezerwacji."""
    data = koleo_link(origin,destination,date_iso,time_local)
    filters = []
    if brand is not None:
        if not re.fullmatch(r"[A-Za-z0-9]{1,10}",brand):
            raise ValueError("Podaj jeden symbol kategorii pociągu z KOLEO.")
        filters.append("brands="+brand.upper())
    if direct:
        filters.append("direct")
    url = data["url"] + ("?"+"&".join(filters) if filters else "")
    filter_rows([],direct,max_total_pln,sort,limit)  # walidacja parametrów przed otwarciem strony
    async with SESSION.use() as page:
        await SESSION.open(page,url,"a[href*='/connection/'], text=Nie znaleziono")
        rows = await read_results(page)
        anonymous = logged_out(await page.inner_text("body"))
    out = filter_rows(rows,False,max_total_pln,sort,limit)
    return {"status":"read" if rows else "no_recognized_rows","source":BASE,"url":url,
            "recognized":len(rows),"connections":out,
            "session":"anonymous" if anonymous else "logged_in",
            "note":("Niezalogowana sesja pokazuje ceny bez ulg konta. Użyj koleo_login." if anonymous else
                    "Ceny z ulgami konta. Końcową kwotę sprawdź w Opcjach podróży."),
            "read_at":datetime.now(WARSAW).isoformat(timespec="seconds"),
            "reserved":False,"paid":False}


@mcp.tool(annotations=BROWSER_READ)
async def koleo_open_station(station: str, board: Literal["informacje","odjazdy","przyjazdy","uslugi"]="odjazdy",
                             limit: int=60) -> dict[str, Any]:
    """Otwórz w tle stronę dworca. Dla odjazdów i przyjazdów zwraca wiersze tablicy (godzina, kategoria, numer, peron)."""
    if not 1<=limit<=300:
        raise ValueError("Limit musi mieścić się w zakresie 1–300.")
    link = koleo_station(station,board)
    out: dict[str, Any] = {**link,"source":BASE}
    if board not in ("odjazdy","przyjazdy"):
        return {**out,"note":"Dla tej zakładki zwracam tylko adres. Tablice: odjazdy lub przyjazdy."}
    async with SESSION.use() as page:
        await SESSION.open(page,link["url"],"text=pociągów")
        await page.wait_for_timeout(1500)
        data = pages.board(await page.inner_text("body"),board)
    return {**out,"recognized":len(data["services"]),"services":data["services"][:limit],"board":board,
            "read_at":datetime.now(WARSAW).isoformat(timespec="seconds")}


@mcp.tool(annotations=OPEN)
async def koleo_account(section: Literal["panel","tickets","archive","passengers","new_passenger",
                        "discounts","finances","transactions","invoice","cards","gift_card","topup_blik",
                        "topup_transfer","notifications","yearly"]="tickets") -> dict[str, Any]:
    """Zakładki konta KOLEO. Dla tickets i archive zwraca stan listy biletów i widoczne akcje, dla finances saldo Konta KOLEO.
    Pozostałe zwracają tylko adres (dane osobowe zostają w KOLEO). Samo otwarcie nie zmienia danych."""
    out: dict[str, Any] = {"url":BASE+ACCOUNT[section],"section":section}
    if section not in ("tickets","archive","finances"):
        return out
    if not STATE_FILE.is_file():
        return {**out,"status":"login_required","next_step":"Wywołaj koleo_login."}
    async with SESSION.use() as page:
        await SESSION.open(page,out["url"])
        if not await SESSION.on_account(page):
            return {**out,"status":"login_required","next_step":"Sesja wygasła. Wywołaj koleo_login."}
        await page.wait_for_timeout(1500)  # listy doładowują się po nagłówku
        text = await page.inner_text("body")
    if section=="finances":
        return {**out,"status":"read",**flow.parse_finances(text)}
    return {**out,"status":"read",**flow.parse_tickets(text)}


@mcp.tool(annotations=BROWSER_READ)
async def koleo_read_view(mode: Mode, direct: bool=False, max_total_pln: str | None=None,
                          sort: Literal["page","price","duration"]="page", limit: int=30) -> dict[str, Any]:
    """Odczytaj bieżącą kartę KOLEO w tle (po koleo_search, koleo_start_checkout itd.).
    results = lista kursów, trip = przystanki, board = tablica, options = Opcje podróży i wybrane miejsca,
    summary = podsumowanie, tickets = lista biletów i dostępne akcje, finances = saldo.
    Filtry i sortowanie dotyczą tylko wyników wyszukiwania."""
    if mode!="results" and (direct or max_total_pln is not None or sort!="page"):
        raise ValueError("Filtry połączeń działają tylko dla results.")
    if not 1<=limit<=300:
        raise ValueError("Limit musi mieścić się w zakresie 1–300.")
    async with SESSION.use() as page:
        if page.url in ("","about:blank"):
            return {"status":"no_page","next_step":"Najpierw otwórz widok, np. koleo_search."}
        if mode=="results":
            rows = await read_results(page)
            data: dict[str, Any] = {"connections":filter_rows(rows,direct,max_total_pln,sort,limit),"recognized":len(rows)}
            ready = bool(rows)
        elif mode=="trip":
            await flow.expand_trip(page)
            data = pages.trip(await page.inner_text("body")); ready = bool(data["stops"])
        elif mode=="board":
            kind = "przyjazdy" if page.url.rstrip("/").endswith("przyjazdy") else "odjazdy"
            data = pages.board(await page.inner_text("body"),kind); data["services"] = data["services"][:limit]
            ready = bool(data["services"])
        elif mode=="options":
            data = await flow.read_options(page); ready = bool(data.get("choices") or data.get("coaches"))
        elif mode=="summary":
            data = await flow.read_summary(page); ready = data.get("total_pln") is not None
        elif mode=="tickets":
            data = flow.parse_tickets(await page.inner_text("body")); ready = True
        elif mode=="finances":
            data = flow.parse_finances(await page.inner_text("body")); ready = data.get("balance_pln") is not None
        else:
            raise ValueError("Ten tryb wymaga koleo_find_station.")
    return {"status":"read" if ready else "no_recognized_rows","source":BASE,"mode":mode,
            "read_at":datetime.now(WARSAW).isoformat(timespec="seconds"),**data}


class Journey(BaseModel):
    model_config = ConfigDict(extra="forbid",populate_by_name=True)
    origin: str = Field(alias="from")
    to: str
    date: str = "today"
    time: str | None = None
    max_transfers: Literal[0] | None = None
    modes: list[Literal["train"]] = Field(default_factory=lambda:["train"],min_length=1,max_length=1)
    results: int = Field(default=10,ge=1,le=100)
    brand: str | None = None


class Board(BaseModel):
    model_config = ConfigDict(extra="forbid")
    station: str
    arrivals: bool = False


class Trip(BaseModel):
    model_config = ConfigDict(extra="forbid")
    ref: str


class Find(BaseModel):
    model_config = ConfigDict(extra="forbid")
    query: str
    modes: list[Literal["train"]] = Field(default_factory=lambda:["train"],min_length=1,max_length=1)
    limit: int = Field(default=10,ge=1,le=50)


class Sources(BaseModel):
    model_config = ConfigDict(extra="forbid")


MODELS = {"plan_journey":Journey,"departures":Board,"trip_details":Trip,"find_stops":Find,"data_sources":Sources}


@mcp.tool(annotations=LOCAL)
async def rail_catalog() -> dict[str, Any]:
    """Lokalne schematy parametrów dla rail_read (zgodność ze starszymi klientami)."""
    return {"source":BASE,"tools":[{"name":name,"schema":model.model_json_schema()} for name,model in MODELS.items()]}


async def upstream(name: str, args: dict) -> dict[str, Any]:
    # Zgodność z nazwą funkcji starszych klientów. Dane zawsze z KOLEO, bez zewnętrznych rozkładów.
    try:
        spec = MODELS[name].model_validate(args,strict=True)
    except ValueError:
        raise ValueError("Nieobsługiwane parametry KOLEO. Sprawdź rail_catalog.") from None
    if isinstance(spec,Journey):
        now = datetime.now(WARSAW)
        day = {"today":now.date().isoformat(),"tomorrow":(now.date()+timedelta(days=1)).isoformat()}.get(spec.date,spec.date)
        t = spec.time or (now.strftime("%H:%M") if day==now.date().isoformat() else "04:00")
        return await koleo_search(spec.origin,spec.to,day,t,spec.max_transfers==0,spec.brand,None,"page",spec.results)
    if isinstance(spec,Board):
        return await koleo_open_station(spec.station,"przyjazdy" if spec.arrivals else "odjazdy")
    if isinstance(spec,Trip):
        return await koleo_trip(spec.ref)
    if isinstance(spec,Find):
        return await flow.find_station(SESSION,spec.query,spec.limit)
    return {"sources":[BASE],"automatic_fallback":False}


@mcp.tool(annotations=BROWSER_READ)
async def rail_read(tool: RailTool, arguments: dict) -> dict[str, Any]:
    """Zgodność ze starszymi klientami: plan_journey, departures, trip_details i find_stops, zawsze z KOLEO w tle,
    bez zewnętrznych rozkładów. Nowe wywołania kieruj do koleo_search, koleo_open_station i koleo_trip."""
    if tool not in ALLOWED or len(str(arguments))>4000 or "@" in str(arguments):
        raise ValueError("Niedozwolona funkcja lub dane spoza zapytania kolejowego.")
    return {"source":BASE,**await upstream(tool,arguments)}


class Seat(BaseModel):
    coach: str = Field(min_length=1,max_length=8,pattern=r"^[a-zA-Z0-9-]+$")
    seat: str = Field(min_length=1,max_length=8,pattern=r"^[a-zA-Z0-9-]+$")
    available: bool | None = None
    tags: list[str] = Field(default_factory=list,max_length=20)
    beside: list[str] = Field(default_factory=list,max_length=8)

@mcp.tool(annotations=LOCAL)
def rank_seats(seats: list[Seat], preferences: list[str], required: list[str] | None = None,
               travelers: Literal[1,2]=1) -> dict[str, Any]:
    """Oceń miejsca z mapy wybranego odcinka pokazanej przez użytkownika.
    Używaj tylko odczytanych cech (np. window, aisle, forward, table, compartment,
    quiet, socket, near_luggage). Nie zgaduj wolności miejsc, kierunku ani pary
    z numeracji. Dla pary podaj przy którymś miejscu numer sąsiada z mapy."""
    if len(seats)>200 or len(preferences)>12 or len(required or [])>12 or travelers not in (1,2):
        raise ValueError("Przekroczono limit danych mapy lub nieobsługiwana liczba pasażerów.")
    normalized=[Seat.model_validate(x) for x in seats]
    ids=[(x.coach,x.seat) for x in normalized]
    if len(ids)!=len(set(ids)):
        raise ValueError("Powtarza się miejsce w tym samym wagonie.")
    pref=list(dict.fromkeys(x.strip().casefold() for x in preferences if x.strip()))
    req={x.strip().casefold() for x in (required or []) if x.strip()}
    tags=lambda x: {t.strip().casefold() for t in x.tags}
    pool=[s for s in normalized if s.available is True and req <= tags(s)]
    groups=combinations(pool,travelers)
    ranked=[]
    for group in groups:
        if travelers==2:
            a,b=group
            if a.coach!=b.coach or (a.seat not in b.beside and b.seat not in a.beside):
                continue
        key=tuple(sum(t in tags(x) for x in group) for t in pref)
        ranked.append((key,group))
    ranked.sort(key=lambda t:(tuple(-v for v in t[0]),tuple((s.coach,s.seat) for s in t[1])))
    return {"options":[{"seats":[{"coach":x.coach,"seat":x.seat,"matched":[t for t in pref if t in tags(x)]} for x in group]}
                       for _,group in ranked[:5]],
            "reserved":False,"note":"To ranking z dostarczonej mapy, nie bieżąca blokada miejsca. Sprawdź dostępność w KOLEO."}

Fare = Literal["student", "pupil", "normal", "any"]
Side = Literal["window", "aisle", "any"]
Coach = Literal["open_plan", "compartment", "quiet", "table", "family", "disabled", "wheelchair", "any"]
LAYOUT_PL = {"any":"Obojętne","compartment":"Wagon przedziałowy","open_plan":"Wagon bezprzedziałowy",
             "quiet":"Strefa ciszy (wagon bezprzedziałowy)","table":"Miejsce przy stoliku (wagon bezprzedziałowy)",
             "family":"Dla podróżnych z dzieckiem","disabled":"Miejsce dla ozn - nie na wózku",
             "wheelchair":"Miejsce dla osoby na wózku"}
SPECIAL_COACH = ("quiet", "table", "family", "disabled", "wheelchair")  # rodzaje, których Podsumowanie nie pokazuje wprost
Position = Literal["front", "middle", "rear", "any"]

NAME_RE = re.compile(r"[\w .'’-]{1,60}")


class Preferences(BaseModel):
    pay_from_balance: bool = False
    fare: Fare = "normal"
    seat_side: Side = "any"
    coach_layout: Coach = "any"
    coach_position: Position = "any"
    # Domyślne wartości dla zakupu i biletu; request i argumenty narzędzia zawsze mają pierwszeństwo.
    passenger_names: list[str] | None = Field(default=None,min_length=1,max_length=6)
    class_number: Literal[1,2] = 2
    seat_mode: Literal["map","preference"] = "map"
    bikes: int = Field(default=0,ge=0,le=6)
    dogs: int = Field(default=0,ge=0,le=6)
    luggage: int = Field(default=0,ge=0,le=6)
    ticket_view: Literal["ticket","code"] = "ticket"  # pdf otwiera listę biletów i gubi trwający zakup

    @field_validator("passenger_names")
    @classmethod
    def _names(cls, value):
        value = [n.strip() for n in value] if value else value
        if value and any(not n or not NAME_RE.fullmatch(n) for n in value):
            raise ValueError("Imiona pasażerów: litery, spacje, kropka, apostrof lub myślnik.")
        return value

def prefs_path() -> Path:
    return Path(os.environ.get("KOLEJ_PREFERENCES", "~/.config/kolej-mcp/preferences.json")).expanduser()

def profile() -> Preferences:
    try:
        return Preferences.model_validate_json(prefs_path().read_text(encoding="utf-8"))
    except FileNotFoundError:
        return Preferences()

@mcp.tool(annotations=LOCAL)
def get_preferences() -> dict[str, Any]:
    """Odczytaj lokalne domyślne preferencje. Bez danych logowania."""
    return profile().model_dump()

@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def set_preferences(fare: Fare | None = None, seat_side: Side | None = None,
                    coach_layout: Coach | None = None, coach_position: Position | None = None,
                    pay_from_balance: bool | None = None, reset: bool = False,
                    passenger_names: list[str] | None = None, class_number: Literal[1,2] | None = None,
                    seat_mode: Literal["map","preference"] | None = None, bikes: int | None = None,
                    dogs: int | None = None, luggage: int | None = None,
                    ticket_view: Literal["ticket","code"] | None = None) -> dict[str, Any]:
    """Zapisz domyślne preferencje tylko na wyraźne polecenie użytkownika. Jednorazowe wyjątki nie zmieniają profilu.
    pay_from_balance=true zezwala na płatność z Konta KOLEO (koleo_pay_from_balance) i wymaga wyraźnej prośby użytkownika.
    passenger_names (imiona z koleo_passengers; pusta lista usuwa), class_number, seat_mode, bikes, dogs, luggage
    (płatne dodatki!) i ticket_view to domyślne wartości, gdy zakup lub koleo_show_ticket ich nie podaje."""
    updates = {k:v for k,v in {"fare":fare,"seat_side":seat_side,"coach_layout":coach_layout,
               "coach_position":coach_position,"pay_from_balance":pay_from_balance,"class_number":class_number,
               "seat_mode":seat_mode,"bikes":bikes,"dogs":dogs,"luggage":luggage,
               "ticket_view":ticket_view}.items() if v is not None}
    if passenger_names is not None:
        updates["passenger_names"] = passenger_names or None
    p = Preferences.model_validate({**(Preferences() if reset else profile()).model_dump(),**updates})
    write_local(prefs_path(), p.model_dump())
    return p.model_dump()

def write_local(dest: Path, data: dict) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode="w",dir=dest.parent,encoding="utf-8",delete=False) as f:
        temp = Path(f.name)
        json.dump(data,f,ensure_ascii=False,indent=2)
    try:
        temp.replace(dest)
    finally:
        temp.unlink(missing_ok=True)

def coach_zones(order: list[str], verified: bool) -> dict[str,str]:
    if len(order)>60 or len(order)!=len(set(order)):
        raise ValueError("Nieprawidłowa kolejność wagonów.")
    if not (verified and order):
        return {}
    edge=max(1,len(order)//3)
    return {c:("middle" if len(order)==1 else "front" if i<edge else
              "rear" if i>=len(order)-edge else "middle") for i,c in enumerate(order)}

@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=True, openWorldHint=False))
def wagon_note(action: Literal["read","save"]="read", segment: str | None=None, coach: str | None=None,
               coach_order_from_front: list[str] | None=None,
               order_status: Literal["verified","unknown"]="unknown") -> dict[str,Any]:
    """Odczytaj lub na prośbę użytkownika zapisz ostatni wybrany wagon i jego pozycję dla daty i odcinka. Bez kodu biletu i danych pasażera. Zapis nie potwierdza rezerwacji."""
    path=prefs_path().with_name("last-wagon.json")
    if action=="read":
        try: return {"saved":json.loads(path.read_text(encoding="utf-8"))}
        except FileNotFoundError: return {"saved":None}
    if action!="save" or not segment or not 1<=len(segment)<=120 or "@" in segment or not coach or not re.fullmatch(r"[a-zA-Z0-9-]{1,8}",coach):
        raise ValueError("Podaj tylko datę i odcinek podróży oraz numer wagonu.")
    zones=coach_zones(coach_order_from_front or [],order_status=="verified")
    data={"segment":segment,"coach":coach,"position":zones.get(coach,"unknown"),"reservation_verified":False}
    write_local(path,data)
    return {"saved":data}

@mcp.tool(annotations=LOCAL)
def seat_window(seats: list[Seat], coach_order_from_front: list[str] | None = None,
                order_status: Literal["verified","unknown"]="unknown",
                seat_side: Side | None = None, coach_layout: Coach | None = None,
                coach_position: Position | None = None) -> dict[str, Any]:
    """Zwróć dane miejsc bez pokazywania własnego ekranu. Do obsługi wyboru służy koleo_choose_seat. Kolejność od czoła podaj wyłącznie, gdy potwierdza ją źródło dla odcinka. Nie wyprowadzaj jej z numerów wagonów. Nadpisania są jednorazowe."""
    if len(seats)>200:
        raise ValueError("Maksymalnie 200 pozycji z mapy.")
    zones=coach_zones(coach_order_from_front or [],order_status=="verified")
    p=profile()
    side,layout,pos=seat_side or p.seat_side,coach_layout or p.coach_layout,coach_position or p.coach_position
    free=[]
    seen=set()
    for raw in seats:
        s=Seat.model_validate(raw)
        key=(s.coach,s.seat)
        if key in seen: raise ValueError("Powtarza się miejsce w wagonie.")
        seen.add(key)
        if s.available is not True: continue
        position=zones.get(s.coach,"unknown")
        criteria=[p for p in (side,layout) if p!="any"]
        matched=all(k in s.tags for k in criteria) and (pos=="any" or pos==position)
        free.append({"coach":s.coach,"seat":s.seat,"tags":s.tags,"position":position,"matches":matched})
    free.sort(key=lambda x:(not x["matches"],x["coach"],x["seat"]))
    return {"free_seats":free,"order_verified":bool(zones),"reserved":False,
            "note":"Dostępność z dostarczonego schematu, nie odświeża się na żywo. Pozycja dotyczy wyłącznie sprawdzonego odcinka."}

@mcp.tool(annotations=LOCAL)
def prepare_checkout(connection_id: str, passengers: int, max_total_pln: str, fare: Fare | None = None) -> dict[str,Any]:
    """Przygotuj przekazanie do ręcznego zakupu na stronie KOLEO. Bez rezerwacji i bez płatności."""
    if not 1<=passengers<=6 or not re.fullmatch(r"[0-9]{1,6}(?:[.,][0-9]{1,2})?",max_total_pln):
        raise ValueError("Podaj liczbę osób 1–6 i limit PLN z dokładnością do grosza.")
    limit=Decimal(max_total_pln.replace(",","."))
    if limit<=0:
        raise ValueError("Limit musi być większy od zera.")
    return {"url":trip_url(connection_id),"reserved":False,"paid":False,"passengers":passengers,"max_total_pln":f"{limit:.2f}",
            "fare_requested":fare or profile().fare, "fare_applied":False,
            "account":"Zaloguj się na własne konto w przeglądarce KOLEO. MCP nie obsługuje hasła ani kodów.",
            "payment_method":"Konto KOLEO, jeśli użytkownik wybierze je w kasie.",
            "next_step":"Na stronie sprawdź kurs, miejsca i końcową kwotę. Jeśli przekracza limit, nie zatwierdzaj. Płatność zatwierdzasz osobiście."}

@mcp.tool(annotations=OPEN)
async def koleo_login(action: Literal["start","status"]="status") -> dict[str, Any]:
    """Sesja KOLEO. status: czy zapisana sesja działa. start: otwiera osobne okno przeglądarki (Chrome, Brave lub Edge,
    a bez nich Chrome for Testing) do ręcznego logowania, także kontem Google (hasło wpisujesz tylko tam, nigdy w czacie). Okno zamyka się samo po zalogowaniu, potem wszystko działa w tle."""
    if action=="start":
        return {**await SESSION.login_start(),"next_step":"Zaloguj się w otwartym oknie i poczekaj, aż samo się zamknie. Potem wywołaj koleo_login(status)."}
    info = SESSION.login_status()
    if info["state"]=="waiting":
        return {**info,"logged_in":False,"next_step":"Dokończ logowanie w otwartym oknie."}
    if not STATE_FILE.is_file():
        return {**info,"logged_in":False,"next_step":"Wywołaj koleo_login(start)."}
    async with SESSION.use() as page:
        ok = await SESSION.logged_in(page)
    return {**info,"logged_in":ok,**({} if ok else {"next_step":"Sesja wygasła. Wywołaj koleo_login(start)."})}


class SeatRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    coach: str = Field(pattern=r"^[0-9]{1,4}$")
    seat: str = Field(pattern=r"^[0-9]{1,4}$")


class Purchase(BaseModel):
    """Parametry jednego przejazdu. Identyfikator pochodzi z KOLEO."""
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    connection_id: str
    origin: str
    destination: str
    date_iso: str
    time_local: str
    max_total_pln: str
    passengers: int = Field(default=1,ge=1,le=6,strict=True)
    passenger_names: list[str] | None = Field(default=None,min_length=1,max_length=6)
    fare: Fare | None = None
    class_number: Literal[1,2] = 2
    seat_side: Side | None = None
    coach_layout: Coach | None = None
    seat_mode: Literal["map","preference","specific","adjacent"] = "map"
    coach: str | None = Field(default=None,pattern=r"^[0-9]{1,4}$")
    seat: str | None = Field(default=None,pattern=r"^[0-9]{1,4}$")
    seats: list[SeatRef] | None = Field(default=None,min_length=1,max_length=6)
    exchange_ticket_id: str | None = Field(default=None,pattern=r"^[0-9]{1,12}$",
        description="Wymiana: ticket_id wymienianego biletu. Puste dla zwykłego zakupu.")
    offer: str | None = Field(default=None,min_length=1,max_length=200,
        description="Dokładna nazwa oferty z options.offers[].name. Puste: oferta domyślna KOLEO.")
    @field_validator("seats", mode="before")
    @classmethod
    def _no_seats(cls, value):
        return None if value == [] else value
    bikes: int = Field(default=0,ge=0,le=6,strict=True,description="Liczba rowerów (płatne). Najwyżej tyle, ilu pasażerów.")
    dogs: int = Field(default=0,ge=0,le=6,strict=True,description="Liczba psów (płatne). Najwyżej tyle, ilu pasażerów.")
    luggage: int = Field(default=0,ge=0,le=6,strict=True,description="Sztuki bagażu PONADWYMIAROWEGO (płatne). "
                         "Nie ustawiaj dla zwykłej walizki ani plecaka. Najwyżej tyle, ilu pasażerów.")


# Preferencje z chwili startu zakupu: późniejsza zmiana profilu nie może zmienić warunków tego zamówienia.
STARTED_PREFS: dict[str, Preferences] = {}


def remember_prefs(connection_id: str) -> None:
    STARTED_PREFS[connection_id] = profile()


def checkout_plan(request: Purchase, prefs: Preferences | None=None) -> tuple[dict,dict]:
    r = Purchase.model_validate(request)
    koleo_link(r.origin,r.destination,r.date_iso,r.time_local)
    prefs = prefs or STARTED_PREFS.get(r.connection_id) or profile()
    given = r.model_fields_set  # pominięte pola biorą wartość z preferencji
    preferred = prefs.passenger_names or []
    if "passenger_names" not in given and preferred and ("passengers" not in given or r.passengers==len(preferred)):
        names = list(preferred)
    else:
        names = r.passenger_names or []
    if any(not NAME_RE.fullmatch(n) for n in names):
        raise ValueError("Imiona pasażerów: litery, spacje, kropka, apostrof lub myślnik.")
    passengers = r.passengers
    if names:
        if "passengers" not in given and len(names)>1:
            passengers = len(names)
        if len(names)!=passengers:
            raise ValueError("Liczba imion pasażerów musi być równa liczbie pasażerów.")
    extras = {k: getattr(r,k) if k in given else min(getattr(prefs,k),passengers) for k in ("bikes","dogs","luggage")}
    r = r.model_copy(update={**extras, "passenger_names": names or None,
        "class_number": r.class_number if "class_number" in given else prefs.class_number,
        "seat_mode": prefs.seat_mode if "seat_mode" not in given and not (r.seats or r.coach) else r.seat_mode})
    if max(r.bikes,r.dogs,r.luggage)>passengers:
        raise ValueError("Rowerów, psów i sztuk bagażu może być najwyżej tyle, ilu pasażerów (limit KOLEO).")
    if bool(r.coach)!=bool(r.seat):
        raise ValueError("Podaj razem numer wagonu i miejsca.")
    seats = [{"coach":x.coach,"seat":x.seat} for x in (r.seats or [])]
    if r.coach and not seats:
        seats = [{"coach":r.coach,"seat":r.seat}]
    if r.seat_mode in ("specific","adjacent") and not seats:
        raise ValueError("Wskazane i sąsiadujące miejsca wymagają numerów wagonu i miejsca.")
    if seats and r.seat_mode=="preference":
        raise ValueError("Numery miejsc nie łączą się z trybem preferencji.")
    if seats and len({(x["coach"],x["seat"]) for x in seats})!=len(seats):
        raise ValueError("Powtarza się to samo miejsce.")
    if seats and r.seat_mode=="adjacent":
        if len(seats)!=1 or passengers<2:
            raise ValueError("Miejsce sąsiadujące: jedno miejsce wskazane, a resztę grupy (min. 2 osoby) dobiera KOLEO.")
    elif seats and len(seats)!=passengers:
        raise ValueError("Liczba wskazanych miejsc musi być równa liczbie pasażerów.")
    data = prepare_checkout(r.connection_id,passengers,r.max_total_pln,r.fare or prefs.fare)
    resolved = r.model_dump()
    resolved.update(fare=data["fare_requested"],seat_side=r.seat_side or prefs.seat_side,passengers=passengers,
                    coach_layout=r.coach_layout or prefs.coach_layout,max_total_pln=data["max_total_pln"],
                    seats=seats or None,coach=seats[0]["coach"] if seats else None,seat=seats[0]["seat"] if seats else None)
    return data,resolved


@mcp.tool(annotations=BROWSER_READ)
async def koleo_passengers() -> dict[str, Any]:
    """Pasażerowie zapisani w koncie KOLEO: imię, inicjał nazwiska i taryfa (np. Student, Bilet normalny).
    Bez dat urodzenia i innych danych. Imion z tej listy używaj w passenger_names przy koleo_start_checkout."""
    if not STATE_FILE.is_file():
        return {"status":"login_required","next_step":"Wywołaj koleo_login(start)."}
    return await flow.list_passengers(SESSION)


@mcp.tool(annotations=BROWSER_READ)
async def koleo_discounts() -> dict[str, Any]:
    """Ulgi i karty zniżkowe dostępne w KOLEO (lista na żywo z formularza nowego pasażera): procent i nazwa, np.
    51% Student (do 26 lat), 37% Uczeń (do 24 lat). Ulga jest cechą pasażera zapisanego w koncie, więc do zakupu z inną
    ulgą potrzebny jest pasażer z taką ulgą (koleo_passengers, koleo_add_passenger). Niczego nie zapisuje."""
    if not STATE_FILE.is_file():
        return {"status":"login_required","next_step":"Wywołaj koleo_login(start)."}
    return await flow.list_discounts(SESSION)


@mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True))
async def koleo_add_passenger(first_name: str, last_name: str, birth_date: str, discount: str,
                              is_child: bool | None=None, discount_card: str | list[str] | None=None,
                              confirm_create: bool=False) -> dict[str, Any]:
    """Dodaj nowego pasażera do konta KOLEO. Dane osoby podaje użytkownik (nie zgaduj ich): imię, nazwisko, data
    urodzenia RRRR-MM-DD i nazwa ulgi z koleo_discounts. discount_card to nazwa karty albo lista nazw. Bez confirm_create=true tylko wypełnia formularz i zwraca
    podgląd (nic nie zapisuje). Zapis (confirm_create=true) wywołuj dopiero po wyraźnej zgodzie użytkownika na
    dodanie tej osoby. Nie podawaj numerów dokumentów ani danych płatniczych."""
    if not STATE_FILE.is_file():
        return {"status":"login_required","next_step":"Wywołaj koleo_login(start)."}
    return await flow.add_passenger(SESSION,first_name,last_name,birth_date,discount,is_child,discount_card,
                                    submit=confirm_create is True)


class PersonName(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    first_name: str = Field(min_length=1, max_length=40)
    last_name: str = Field(min_length=1, max_length=40)


REFUND_PENDING: dict[str, dict] = {}
CHANGE = ToolAnnotations(readOnlyHint=False, destructiveHint=True, idempotentHint=False, openWorldHint=True)


@mcp.tool(annotations=BROWSER_READ)
async def koleo_my_tickets(archive: bool=False, limit: int=30) -> dict[str, Any]:
    """Bilety z konta KOLEO: aktywne (domyślnie) albo archiwalne. Dla każdego: ticket_id, trasa, odjazd, pociąg, wagon, miejsca,
    status (ok, unpaid, returned, exchanged) i dostępne akcje (np. Zwróć, Wymień, Zmień nazwiska, Wystaw fakturę).
    Przy przesiadce legs zawiera każdy pociąg z jego wagonem i miejscami. Tylko odczyt."""
    if not 1<=limit<=100:
        raise ValueError("Limit musi mieścić się w zakresie 1–100.")
    if not STATE_FILE.is_file():
        return {"status":"login_required","next_step":"Wywołaj koleo_login(start)."}
    return await flow.list_tickets(SESSION,archive,limit)


@mcp.tool(annotations=BROWSER_READ)
async def koleo_ticket_details(ticket_id: str) -> dict[str, Any]:
    """Szczegóły kupionego biletu: ważność, klasa, oferta, cena, pociąg, wagon, miejsca. Kodów biletu, kodu awaryjnego i danych osoby
    nie zwraca. ticket_id pochodzi z koleo_my_tickets. Tylko odczyt."""
    return await flow.ticket_details(SESSION,ticket_id)


TICKET_IMAGES = STATE_FILE.parent.parent / "tickets"
TICKET_IMAGE_DAYS = 7


def save_ticket_images(folder: Path, ticket_id: str, view: str, images: list[bytes], suffix: str="png") -> list[str]:
    """Pliki tylko dla właściciela. Starsze niż tydzień znikają przy okazji."""
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    folder.chmod(0o700)
    for old in folder.iterdir():
        if re.fullmatch(r"\d+-(?:ticket|code|pdf)-\d+\.(?:png|pdf)", old.name) and time.time() - old.stat().st_mtime > TICKET_IMAGE_DAYS * 86_400:
            old.unlink(missing_ok=True)
    paths = []
    for n, data in enumerate(images, 1):
        path = folder / f"{ticket_id}-{view}-{n}.{suffix}"
        path.unlink(missing_ok=True)
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as f:
            f.write(data)
        paths.append(str(path))
    return paths


@mcp.tool(annotations=BROWSER_READ, structured_output=False)
async def koleo_show_ticket(ticket_id: str, view: Literal["ticket","code","pdf"] | None=None) -> list[Any]:
    """Pokaż bilet do kontroli: cały bilet (view="ticket", zawiera dane osoby i kod awaryjny) albo sam kod (view="code"),
    albo oficjalny PDF spod „Wydrukuj” (view="pdf", zwraca tylko ścieżkę pliku).
    Przy przesiadce zwraca osobny obraz dla każdego pociągu. Zwraca obrazy i ścieżki plików PNG: pokaż te pliki
    użytkownikowi. Używaj tylko na jego wyraźną prośbę, kodów nie przepisuj i nikomu nie wysyłaj. Tylko odczyt.
    Bez view używany jest ticket_view z preferencji."""
    if not STATE_FILE.is_file():
        return [{"status":"login_required","next_step":"Wywołaj koleo_login(start)."}]
    view = view or profile().ticket_view
    out = await (flow.ticket_pdf(SESSION,ticket_id) if view=="pdf" else flow.ticket_codes(SESSION,ticket_id,view))
    images = out.pop("images",None)
    if not images:
        return [out]
    out["files"] = save_ticket_images(TICKET_IMAGES,out["ticket_id"],view,images,"pdf" if view=="pdf" else "png")
    if view=="pdf":
        return [out]
    return [out, *(Image(data=data,format="png") for data in images)]


@mcp.tool(annotations=BROWSER_READ)
async def koleo_refund_preview(ticket_id: str) -> dict[str, Any]:
    """Podgląd zwrotu biletu: cena, odstępne, kwota zwrotu na Konto KOLEO i termin. Niczego nie zwraca (okno zamykane „Anuluj”,
    żądania zapisu zablokowane). Zwraca jednorazowy token na 10 minut dla koleo_refund_ticket. Zwrot jest nieodwracalny, więc
    pokaż użytkownikowi podgląd i poproś o wyraźne „tak” (chyba że w jego poleceniu jest „definitywnie” z jawnym limitem odstępnego)."""
    out = await flow.refund_snapshot(SESSION,ticket_id)
    if out.get("status")!="read":
        return out
    now = time.monotonic()
    for k in [k for k,v in REFUND_PENDING.items() if v["expires"]<now]:
        REFUND_PENDING.pop(k,None)
    token = secrets.token_urlsafe(16)
    REFUND_PENDING[token] = {"ticket_id":out["ticket_id"],"price_pln":out["price_pln"],"fee_pln":out["fee_pln"],
                             "refund_pln":out["refund_pln"],"expires":now+PAY_TTL}
    return {**out,"token":token,"expires_in_s":PAY_TTL,"executed":False,
            "next_step":"Pokaż podgląd i poczekaj na wyraźne potwierdzenie kwoty zwrotu. Potem koleo_refund_ticket."}


@mcp.tool(annotations=CHANGE)
async def koleo_refund_ticket(token: str, confirm_refund_pln: str) -> dict[str, Any]:
    """Zwróć bilet (NIEODWRACALNE). Tylko po koleo_refund_preview i po wyraźnym potwierdzeniu użytkownika kwoty zwrotu
    (confirm_refund_pln identyczne z podglądem). Token jest jednorazowy. Serwer ponownie czyta okno zwrotu i przerywa, gdy kwoty
    się zmieniły, a po zwrocie weryfikuje wynik (saldo wzrosło o kwotę zwrotu, bilet zniknął z aktywnych). Nie ponawiaj po
    niejednoznacznym wyniku."""
    pending = REFUND_PENDING.pop(token,None)  # jednorazowy
    if pending is None or pending["expires"]<time.monotonic():
        raise ValueError("Token nieważny lub wygasł. Wywołaj koleo_refund_preview ponownie.")
    if f"{money(confirm_refund_pln):.2f}"!=pending["refund_pln"]:
        raise ValueError("Potwierdzona kwota zwrotu różni się od podglądu. Przerwano bez zwrotu.")
    return await flow.refund_execute(SESSION,pending["ticket_id"],pending)


@mcp.tool(annotations=BROWSER_READ)
async def koleo_exchange_preview(ticket_id: str) -> dict[str, Any]:
    """Warunki wymiany biletu: termin, cena wymienianego biletu i zasady (ten sam przewoźnik i stacja odjazdu, inny termin,
    pociąg, klasa lub pasażerowie). Niczego nie rozpoczyna. Wymianę zaczyna koleo_start_checkout z exchange_ticket_id, a kończy koleo_confirm_exchange."""
    return await flow.exchange_preview(SESSION,ticket_id)


@mcp.tool(annotations=CHANGE)
async def koleo_edit_passenger(name: str, first_name: str | None=None, last_name: str | None=None,
                               birth_date: str | None=None, discount: str | None=None, is_child: bool | None=None,
                               discount_cards: list[str] | None=None, confirm_change: bool=False) -> dict[str, Any]:
    """Zmień dane pasażera zapisanego w koncie (name: imię z koleo_passengers). Podaj tylko pola do zmiany;
    discount_cards zastępuje całą listę kart (pusta lista usuwa wszystkie). Bez confirm_change=true tylko podgląd
    „było → będzie” (zapis zablokowany). Zapis wymaga wyraźnej zgody użytkownika. Właściciela konta nie zmienia
    i pasażerów nie usuwa."""
    if not STATE_FILE.is_file():
        return {"status":"login_required","next_step":"Wywołaj koleo_login(start)."}
    changes = {"first_name":first_name,"last_name":last_name,"birth_date":birth_date,"discount":discount,
               "is_child":is_child,"discount_cards":discount_cards}
    return await flow.edit_passenger(SESSION,name,changes,submit=confirm_change is True)


@mcp.tool(annotations=CHANGE)
async def koleo_change_ticket_names(ticket_id: str, people: list[PersonName], confirm_change: bool=False) -> dict[str, Any]:
    """Zmień imię i nazwisko na bilecie (po jednej osobie na parę pól w oknie KOLEO). UWAGA: KOLEO pozwala na to RAZ, przed
    odjazdem, a po zmianie bilet nie podlega już wymianie. Bez confirm_change=true tylko wypełnia okno i zwraca podgląd z terminem
    i ostrzeżeniami (zapis zablokowany). Zapis wymaga wyraźnej zgody użytkownika (albo „definitywnie” w jego poleceniu). Po zapisie
    weryfikuje nazwiska na stronie biletu."""
    return await flow.change_names(SESSION,ticket_id,[(p.first_name,p.last_name) for p in people],confirm_change is True)


@mcp.tool(annotations=CHANGE)
async def koleo_ticket_invoice(ticket_id: str, confirm_issue: bool=False) -> dict[str, Any]:
    """Wystaw fakturę do biletu. W KOLEO kliknięcie wysyła zlecenie od razu, bez okna potwierdzenia, więc bez confirm_issue=true
    tylko sprawdza, czy akcja jest dostępna i czy konto ma dane do faktury (NIP, firma, adres). Wymaga wyraźnej zgody użytkownika
    (albo „definitywnie” w jego poleceniu). Po zleceniu sprawdza, czy lista akcji przy bilecie się zmieniła; jeśli nie, mówi uczciwie,
    że wystawienia nie potwierdzono."""
    return await flow.issue_invoice(SESSION,ticket_id,confirm_issue is True)


@mcp.tool(annotations=OPEN)
async def koleo_start_checkout(request: Purchase) -> dict[str, Any]:
    """Rozpocznij zakup w tle: otwiera kurs, ustawia pasażerów (passenger_names: imiona z koleo_passengers; KOLEO
    pamięta ostatnie zaznaczenie), sprawdza trasę, godzinę, taryfę i cenę względem request, wybiera Dalej do Opcji
    podróży i stosuje klasę, sposób wyboru miejsca i rodzaj wagonu. Dla grup KOLEO może zmienić ofertę na tańszą
    (np. „Taniej z bliskimi”), więc cena nie jest sumą cen jednostkowych. fare=any wyłącza sprawdzanie taryfy
    (np. grupa z różnymi ulgami). bikes, dogs i luggage dokupują rower, psa lub bagaż ponadwymiarowy (domyślnie 0,
    najwyżej po jednym na pasażera). Dopłata zwiększa kwotę, więc max_total_pln musi ją obejmować. Licznik w KOLEO nie
    potwierdza, że w pociągu jest wolne miejsce na rower. Nie tworzy nieopłaconego zamówienia (to robi dopiero koleo_open_summary) i nie płaci.
    offer wybiera inną ofertę niż domyślna (np. okresową w Polregio): pokaż użytkownikowi options.offers z cenami
    i ważnością. Oferty z powrotem (TAM/POWRÓT) serwer nie obsługuje. Użyj connection_id z koleo_search."""
    current = profile()  # nowy start czyta aktualny profil; zapamiętujemy go dopiero po udanym starcie
    data,r = checkout_plan(request,current)
    if not STATE_FILE.is_file():
        return {**data,"status":"login_required","next_step":"Wywołaj koleo_login(start), zaloguj się i ponów."}
    async with SESSION.use() as page:
        state = await flow.start(SESSION,page,r)
    if state.get("status")=="options":
        STARTED_PREFS[r["connection_id"]] = current
    return {**data,"request":r,**state,"paid":False}


@mcp.tool(annotations=OPEN)
async def koleo_open_summary(request: Purchase, create_unpaid_entry: bool=False) -> dict[str, Any]:
    """Przejdź z Opcji podróży do Podsumowania (drugie Dalej). UWAGA: KOLEO tworzy wtedy nieopłacony wpis w Moich biletach,
    bez opcji anulowania, który wygasa sam. Wymaga create_unpaid_entry=true. Nie płaci."""
    if create_unpaid_entry is not True:
        raise ValueError("Drugie Dalej tworzy nieopłacony wpis w Moich biletach. Potwierdź przez create_unpaid_entry=true.")
    _,r = checkout_plan(request)
    async with SESSION.use() as page:
        state = await flow.open_summary(page,r)
    return {**state,"unpaid_entry_created":state.get("status")=="summary","paid":False}


def compare_summary(r: dict, data: dict, observed_class: int | None=None) -> dict[str, Any]:
    diffs, missing = [], []
    if data.get("status")!="read" and data.get("total_pln") is None:
        missing.append("summary")
    for field in ("origin","destination","date_iso","time_local","fare","passengers","class_number"):
        if field=="fare" and r["fare"]=="any":
            continue
        if field=="class_number" and data.get("seat_selection") is False:
            continue
        observed = data.get(field)
        if field=="class_number":
            if data.get("class_conflict"):
                diffs.append("class_conflict")
            if observed_class is not None and observed is not None and observed_class!=observed:
                diffs.append("class_conflict")
            if observed is None:
                observed=observed_class
        if observed is None:
            missing.append(field)
        elif str(observed).casefold()!=str(r[field]).casefold():
            diffs.append(field)
    exchange = data.get("exchange")
    wanted_ticket = r.get("exchange_ticket_id")
    if (exchange or wanted_ticket) and (not exchange or not wanted_ticket
                                        or data.get("exchange_requested")!=wanted_ticket):
        diffs.append("exchange")
    # przy wymianie limit dotyczy ceny nowego biletu, a „Do zapłaty” bywa zerem
    price = exchange.get("new_price_pln") if exchange else data.get("total_pln")
    if data.get("total_pln") is None or price is None:
        missing.append("total_pln")
    elif not Decimal("0")<money(price)<=money(r["max_total_pln"]):
        diffs.append("total_pln")
    seats = data.get("seats",[])
    reserved = data.get("seat_selection") is not False  # np. Polregio: „Pociąg bez rezerwacji miejsc.”
    if not reserved:
        missing = [m for m in missing if m not in ("class_number","seats")]
        seats = []
    elif not seats:
        missing.append("seats")
    elif len(seats)!=r["passengers"] or len({(x["coach"],x["seat"]) for x in seats})!=len(seats):
        diffs.append("seats")
    layout = r["coach_layout"]
    effective = "open_plan" if layout in ("quiet","table") else layout
    if layout in SPECIAL_COACH and reserved:
        missing.append("coach_layout_"+layout)  # Podsumowanie pokazuje tylko wagon przedziałowy lub bezprzedziałowy
    # Przy preferencjach to wymóg. Przy wybranych numerach (mapa, wskazane) rodzaj wagonu i strona to tylko ostrzeżenie.
    warn: list[str] = []
    bucket = diffs if r["seat_mode"]=="preference" else warn
    if effective in ("open_plan","compartment") and any(x["coach_layout"] not in (effective,None) for x in seats):
        bucket.append("coach_layout")
    if effective in ("open_plan","compartment") and any(x["coach_layout"] is None for x in seats):
        if r.get("bikes"):
            warn.append("coach_layout_unknown")  # wagon dla roweru przydziela KOLEO, układu nie da się wybrać
        else:
            missing.append("coach_layout")
    if r["seat_side"]!="any" and any(x["seat_side"]!=r["seat_side"] for x in seats):
        bucket.append("seat_side")
    if r["seat_mode"]=="adjacent":
        missing.append("verify_adjacency_on_map")
        if r["seats"] and (r["seats"][0]["coach"],r["seats"][0]["seat"]) not in {(x["coach"],x["seat"]) for x in seats}:
            diffs.append("coach_or_seat")
    elif r["seats"] and reserved and seats and {(x["coach"],x["seat"]) for x in r["seats"]}!={(x["coach"],x["seat"]) for x in seats}:
        diffs.append("coach_or_seat")
    if not reserved and r["seats"]:
        diffs.append("seats_requested_but_train_has_no_reservation")
    wanted = {k: r.get(k) or 0 for k in flow.EXTRAS}
    shown = data.get("extras")
    if data.get("extras_conflict") or (shown is not None and shown!=wanted):
        diffs.append("extras")
    elif shown is None and any(wanted.values()):
        missing.append("extras")
    if data.get("fare_requested") not in (None, "any") and r.get("fare") != data["fare_requested"]:
        diffs.append("fare")
    if data.get("connection_requested") not in (None, r.get("connection_id")):
        diffs.append("connection")
    if data.get("names_on_page") is False:
        diffs.append("passengers")
    if "names_requested" in data and (sorted(n.casefold() for n in data["names_requested"] or [])
                                      !=sorted(n.casefold() for n in r.get("passenger_names") or [])):
        diffs.append("passengers")
    chosen = data.get("offer_requested")  # zamówienie powstało z wybraną ofertą: request nie może jej pominąć
    if data.get("offer_conflict") or (chosen and not flow._same_offer(chosen,r.get("offer"))):
        diffs.append("offer")
    elif r.get("offer"):
        if data.get("offer") is None:
            missing.append("offer")
        elif not flow._same_offer(data["offer"],r["offer"]):
            diffs.append("offer")
    hint = data.get("class_icon_hint")
    if data.get("class_number") is None and observed_class is None and hint and hint!=r["class_number"]:
        warn.append("class_icon_differs")  # tylko wskazówka: klasa pozostaje niezweryfikowana
    notes = []
    if "fare" in diffs and r["class_number"]==1:
        notes.append("Podsumowanie pokazuje inną taryfę niż żądana (zaobserwowano to w 1. klasie Pendolino dla pasażera z ulgą"
                     "). Sprawdź cenę i taryfę w KOLEO przed płatnością.")
    return {"matches_checked_fields":not (diffs or missing),"differences":diffs,"unverified":missing,
            "warnings":warn,"notes":notes,"fares_observed":data.get("fares",[])}


@mcp.tool(annotations=BROWSER_READ)
async def koleo_check_summary(request: Purchase, observed_class: Literal[1,2] | None=None) -> dict[str, Any]:
    """Porównaj aktywne Podsumowanie KOLEO (po koleo_open_summary) z request z koleo_start_checkout. Bez płatności.
    Sprawdza trasę, datę, godzinę, taryfę, liczbę osób, klasę, miejsca i kwotę względem limitu. Jeśli klasa jest widoczna
    wyłącznie graficznie, podaj observed_class po jej sprawdzeniu."""
    _,r = checkout_plan(request)
    async with SESSION.use() as page:
        data = await flow.read_summary(page)
    out = compare_summary(r,data,observed_class)
    return {**out,"observed":data,"class_read_separately":observed_class,"max_total_pln":r["max_total_pln"],
            "payment_initiated":False,
            "note":"Sprawdź jeszcze pociąg, pasażera i dodatki w KOLEO. Wynik nie upoważnia do płatności."}


def choose_plan(mode: str, seats: list[Seat] | None=None, request: Purchase | None=None, seat_side: Side | None=None,
                coach_layout: Coach | None=None, coach_position: Position | None=None,
                coach_order_from_front: list[str] | None=None, order_status: str="unknown",
                required: list[str] | None=None, prefer: list[str] | None=None) -> dict[str,Any]:
    """Czysta logika doboru miejsca z danych mapy (bez przeglądarki)."""
    plan = checkout_plan(request)[1] if request is not None else None
    p = (STARTED_PREFS.get(plan["connection_id"]) if plan else None) or profile()
    side = seat_side or (plan["seat_side"] if plan else p.seat_side)
    layout = coach_layout or (plan["coach_layout"] if plan else p.coach_layout)
    position = coach_position or p.coach_position
    out = {"mode":mode,"reserved":False,"paid":False,"applied":False,"selected":None,
           "preferences":{"seat_side":side,"coach_layout":layout,"coach_position":position}}
    if plan and (plan["seat_mode"]=="adjacent" or (plan["passengers"]!=1 and seats)):
        return {**out,"status":"needs_map","note":"Sąsiedztwo i dobór grupy z danych mapy wymagają mapy KOLEO. Użyj koleo_choose_seat(manual)."}
    if not seats and (required or position!="any" or (plan and plan["coach"])):
        return {**out,"status":"needs_map","note":"Do potwierdzenia wymagań potrzeba bieżącej mapy odcinka. Brak przydziału."}
    if not seats:
        return {**out,"status":"preferences_only","controls":{
             "method":"Preferencja miejsca",
             "side":{"window":"Okno","aisle":"Korytarz","any":"Dowolne"}[side],
             "layout":LAYOUT_PL[layout]},
             "note":"Brak odczytu mapy. Nie przydzielono numeru. Sprawdź wymagania i faktyczny przydział w KOLEO."}
    pool=seat_window(seats,coach_order_from_front,order_status,side,layout,position)["free_seats"]
    eligible=[x for x in pool if x["matches"] and not ({"window","aisle"}<=set(x["tags"]) or
              {"open_plan","compartment"}<=set(x["tags"]))]
    if plan and plan["coach"]:
        eligible=[x for x in eligible if (x["coach"],x["seat"])==(plan["coach"],plan["seat"])]
    if not eligible:
        return {**out,"status":"no_match","note":"Brak potwierdzonego dopasowania. Nie zamieniaj preferencji bez uzgodnienia."}
    ranked=rank_seats([Seat(coach=x["coach"],seat=x["seat"],tags=x["tags"],available=True)
                       for x in eligible],prefer or [],required or [])["options"]
    if not ranked:
        return {**out,"status":"no_match","note":"Brak miejsca spełniającego wymagania."}
    best=ranked[0]["seats"][0]
    chosen=next(x for x in eligible if x["coach"]==best["coach"] and x["seat"]==best["seat"])
    out.update(status="suggested",selected=chosen,controls={"method":"Wskazane miejsce",
               "Nr wagonu":chosen["coach"],"Nr miejsca":chosen["seat"]},
               note="Propozycja z mapy KOLEO. Sprawdź numer i cechy przed przejściem dalej.")
    if plan and all(re.fullmatch(r"[0-9]{1,4}",chosen[k]) for k in ("coach","seat")):
        out["request"]={**plan,"seat_mode":"specific","coach":chosen["coach"],"seat":chosen["seat"],
                        "seat_side":side,"coach_layout":layout}
    return out


@mcp.tool(annotations=OPEN)
async def koleo_choose_seat(mode: Literal["manual","auto"], seats: list[Seat] | None=None,
                            request: Purchase | None=None, seat_side: Side | None=None,
                            coach_layout: Coach | None=None, coach_position: Position | None=None,
                            coach_order_from_front: list[str] | None=None,
                            order_status: Literal["verified","unknown"]="unknown",
                            required: list[str] | None=None, prefer: list[str] | None=None,
                            apply: bool=True, wait_s: int=240) -> dict[str,Any]:
    """Wybór miejsca w Opcjach podróży (po koleo_start_checkout). auto = „wybierz za mnie”: ustawia w KOLEO preferencję
    (okno/środek/korytarz, rodzaj wagonu, także Strefa ciszy w Pendolino) dla wszystkich pasażerów, bez okna. Przy
    request z numerami (seats) zaznacza wskazane miejsca. manual = pokazuje na czas wyboru pływające okno z oryginalną
    mapą KOLEO i po zatwierdzeniu zaznacza wybrane miejsca w zakupie. Pociągi bez wyboru miejsca (np. Polregio) nie
    potrzebują tego kroku. Nie rezerwuje, nie otwiera Podsumowania i nie płaci."""
    if mode=="manual":
        import picker
        shown = await picker.pick_manually(SESSION,wait_s)
        return {"mode":"manual","reserved":False,"paid":False,**shown}
    if mode!="auto":
        raise ValueError("Wybierz auto lub manual.")
    plan = checkout_plan(request)[1] if request is not None else None
    out = choose_plan("auto",seats,request,seat_side,coach_layout,coach_position,
                      coach_order_from_front,order_status,required,prefer)
    if not apply:
        return out
    if out["status"]=="preferences_only":
        # „Wybierz za mnie”: tryb Preferencja miejsca w KOLEO (okno/środek/korytarz + rodzaj wagonu).
        # KOLEO przydziela konkretne miejsce przy Podsumowaniu, więc numeru jeszcze nie znamy.
        prefs = out["preferences"]
        async with SESSION.use() as page:
            before = await flow.read_options(page)
            if before.get("status")=="read" and not before.get("seat_selection"):
                return {**out,"status":"no_seat_selection","applied":False,"options":{"offer":before.get("offer"),"total_pln":before.get("total_pln")},
                        "note":"Ten pociąg nie ma wyboru miejsca (np. Polregio). Przejdź do koleo_open_summary."}
            done = await flow.apply_preferences(page,prefs["seat_side"],prefs["coach_layout"],plan["passengers"] if plan else 1)
            opts = await flow.read_options(page)
        ok = bool(done.get("mode") and done.get("layout") and done.get("side"))
        missing = [k for k in ("layout","side") if not done.get(k)]
        note = "Ustawiono preferencje w KOLEO. Konkretne miejsce KOLEO przydzieli w Podsumowaniu (koleo_open_summary)."
        if not ok:
            parts = []
            if "layout" in missing:
                parts.append(f"rodzaj wagonu „{prefs['coach_layout']}” jest niedostępny (dostępne: {', '.join(opts.get('available_layouts') or [])})")
            if "side" in missing:
                parts.append(f"położenie „{prefs['seat_side']}” jest niedostępne (dostępne: {', '.join(opts.get('available_sides') or [])})")
            note = "W tym pociągu lub klasie: " + "; ".join(parts) + ". Zmień wymagania albo użyj koleo_choose_seat(manual)." if parts else \
                   "Nie udało się ustawić preferencji w Opcjach podróży."
        return {**out,"status":"preferences_applied" if ok else "preferences_failed","applied":ok,"applied_state":done,
                "options":{k:opts.get(k) for k in ("mode","layout","preferences","class","total_pln","offer","available_layouts","available_sides")},
                "note":note}
    if plan and plan["seats"] and not (required or coach_position) and seats is None:
        wanted = plan["seats"]
        async with SESSION.use() as page:
            if plan["seat_mode"] in ("adjacent","specific"):
                adjacent = plan["seat_mode"]=="adjacent"
                pairs = [(x["coach"],x["seat"]) for x in wanted]
                ok = await flow.fill_specific(page,pairs,adjacent=adjacent)
                done = {"applied":ok,"mode":plan["seat_mode"]}
            else:
                done = {"applied":True,"results":[]}
                for x in wanted:
                    res = await flow.pick_seat(page,x["coach"],x["seat"])
                    done["results"].append(res)
                    if not res.get("applied"):
                        done["applied"] = False
                        done["note"] = res.get("note")
                        break
        applied = bool(done.get("applied"))
        typed = plan["seat_mode"] in ("adjacent","specific")
        status = ("seats_entered" if typed else "selected") if applied else "seat_unavailable"
        note = (done.get("note","Nie udało się zaznaczyć wskazanych miejsc.") if not applied else
                "Numery wpisane w pola KOLEO. Dostępność potwierdzi dopiero Podsumowanie (koleo_open_summary, potem koleo_check_summary)."
                if typed else "Miejsca zaznaczone na mapie KOLEO. Dalej: koleo_open_summary.")
        return {**out,"status":status,"applied":applied,"applied_state":done,"selected":wanted,"note":note}
    if out["status"]=="suggested" and seats is not None:
        async with SESSION.use() as page:
            done = await flow.pick_seat(page,out["selected"]["coach"],out["selected"]["seat"])
        return {**out,"applied":bool(done.get("applied")),"applied_state":done}
    return out


PENDING: dict[str, dict] = {}
PAY_TTL = 600


@mcp.tool(annotations=BROWSER_READ)
async def koleo_prepare_payment(request: Purchase, observed_class: Literal[1,2] | None=None) -> dict[str, Any]:
    """Przygotuj płatność z Konta KOLEO (po koleo_open_summary). Niczego nie płaci. Czyta podsumowanie i saldo, porównuje
    z request i zwraca podgląd (trasa, godzina, miejsce, kwota, saldo) oraz jednorazowy token ważny 10 minut.
    Wymaga zgody pay_from_balance w preferencjach. Odmawia, gdy kwota przekracza saldo albo limit."""
    if not profile().pay_from_balance:
        return {"status":"pay_disabled","note":"Płatność z Konta KOLEO jest wyłączona. Włączy ją użytkownik: set_preferences(pay_from_balance=true)."}
    _,r = checkout_plan(request)
    async with SESSION.use() as page:
        summary = await flow.read_summary(page)
        if summary.get("exchange") or summary.get("exchange_requested"):
            return {"status":"exchange_summary","paid":False,"note":"To wymiana biletu: użyj koleo_prepare_exchange."}
        methods = await flow.payment_state(page)
        order_url = page.url  # token płatności dotyczy tylko tego zamówienia
    balance = await flow.read_balance(SESSION)
    check = compare_summary(r,summary,observed_class)
    out = {"paid":False,"balance_pln":balance,"total_pln":summary.get("total_pln"),"payment":methods,
           **check,"max_total_pln":r["max_total_pln"]}
    if not check["matches_checked_fields"]:
        return {**out,"status":"not_ready","note":"Podsumowanie nie zgadza się z request. Nie przygotowano płatności."}
    total = money(summary["total_pln"])
    if balance is None or money(balance)<total:
        return {**out,"status":"insufficient_balance","note":"Saldo Konta KOLEO nie pokrywa kwoty. Nie używam innych metod płatności."}
    if not methods.get("balance_available"):
        return {**out,"status":"balance_method_missing","note":"W kasie nie znaleziono płatności z Konta KOLEO."}
    now = time.monotonic()
    for k in [k for k,v in PENDING.items() if v["expires"]<now]:
        PENDING.pop(k,None)
    token = secrets.token_urlsafe(16)
    PENDING[token] = {"total":f"{total:.2f}","summary":summary,"url":order_url,"expires":now+PAY_TTL}
    return {**out,"status":"ready","token":token,"expires_in_s":PAY_TTL,
            "preview":{"origin":summary.get("origin"),"destination":summary.get("destination"),
                       "date":summary.get("date_iso"),"time":summary.get("time_local"),
                       "seats":summary.get("seats"),"fare":summary.get("fare"),"extras":summary.get("extras"),
                       "offer":summary.get("offer"),
                       "total_pln":f"{total:.2f}"},
            "next_step":"Pokaż użytkownikowi podgląd i poproś o wyraźne potwierdzenie tej kwoty. Dopiero po potwierdzeniu wywołaj koleo_pay_from_balance."}


@mcp.tool(annotations=SPEND)
async def koleo_pay_from_balance(token: str, confirm_total_pln: str) -> dict[str, Any]:
    """Zapłać za przygotowany zakup z Konta KOLEO (i tylko z niego). Wywołuj wyłącznie po wyraźnym potwierdzeniu
    użytkownika w czacie, z kwotą w confirm_total_pln identyczną z podglądem. Token jest jednorazowy. Nie ponawiaj po
    błędzie lub niejednoznacznym wyniku: sprawdź koleo_account(tickets)."""
    if not profile().pay_from_balance:
        raise ValueError("Płatność z Konta KOLEO jest wyłączona w preferencjach.")
    pending = PENDING.pop(token,None)  # jednorazowy
    if pending is None or pending.get("kind") or pending["expires"]<time.monotonic():
        raise ValueError("Token nieważny lub wygasł. Wywołaj koleo_prepare_payment ponownie.")
    if f"{money(confirm_total_pln):.2f}"!=pending["total"]:
        raise ValueError("Potwierdzona kwota różni się od podglądu. Przerwano bez płatności.")
    async with SESSION.use() as page:
        watched = ("origin","destination","date_iso","time_local","class_number",
                   "total_pln","seats","extras","extras_source","class_conflict","fare","passengers","offer","offer_requested","offer_conflict","fare_requested","names_requested",
                   "exchange","exchange_requested")
        async def unchanged() -> bool:
            fresh = await flow.read_summary(page)
            return not (page.url!=pending["url"] or fresh.get("extras_conflict")
                        or any(fresh.get(k)!=pending["summary"].get(k) for k in watched))
        if not await unchanged():
            return {"status":"changed","paid":False,"note":"Podsumowanie zmieniło się po przygotowaniu. Nie zapłacono."}
        result = await flow.pay_from_balance(page, verify=unchanged)
    return {**result,"total_pln":pending["total"],"method":"Konto KOLEO"}


EXCHANGE_FIELDS = ("origin","destination","date_iso","time_local","class_number","total_pln","seats","fare","passengers",
                   "extras","class_conflict","offer","offer_requested","offer_conflict","names_requested",
                   "exchange","exchange_requested","fares","seat_selection","extras_source","extras_conflict",
                   "content_digest","class_icon_hint","train","connection_requested","names_on_page")


@mcp.tool(annotations=BROWSER_READ)
async def koleo_prepare_exchange(request: Purchase, observed_class: Literal[1,2] | None=None) -> dict[str, Any]:
    """Podgląd wymiany biletu (po koleo_start_checkout z exchange_ticket_id, koleo_choose_seat i koleo_open_summary).
    Niczego nie wymienia. Porównuje Podsumowanie z request i zwraca nowy bilet, kwotę zwrotu oraz jednorazowy token
    (10 minut) dla koleo_confirm_exchange. Wymiana z dopłatą nie jest obsługiwana."""
    _,r = checkout_plan(request)
    async with SESSION.use() as page:
        summary = await flow.read_summary(page)
        url = page.url
        marked = await flow.pending_exchange(SESSION,r["exchange_ticket_id"]) if r.get("exchange_ticket_id") else False
    check = compare_summary(r,summary,observed_class)
    exchange = summary.get("exchange")
    out = {"exchanged":False,"exchange":exchange,**check}
    if not exchange:
        return {**out,"status":"not_exchange_summary","note":"To nie jest Podsumowanie wymiany."}
    if not marked:
        return {**out,"status":"other_ticket","note":"KOLEO nie oznacza tego biletu jako wymienianego. Nie przygotowano wymiany."}
    if exchange.get("pay_pln")!="0.00":
        return {**out,"status":"surcharge_not_supported","note":"Wymiana wymaga dopłaty. Dokończ ją w KOLEO."}
    if not check["matches_checked_fields"]:
        return {**out,"status":"not_ready","note":"Podsumowanie nie zgadza się z request. Nie przygotowano wymiany."}
    now = time.monotonic()
    for k in [k for k,v in PENDING.items() if v["expires"]<now]:
        PENDING.pop(k,None)
    token = secrets.token_urlsafe(16)
    back = exchange.get("return_pln") or "0.00"
    PENDING[token] = {"kind":"exchange","ticket":r["exchange_ticket_id"],"return":back,"summary":summary,"url":url,"expires":now+PAY_TTL}
    return {**out,"status":"ready","token":token,"expires_in_s":PAY_TTL,
            "preview":{"old_ticket_id":r["exchange_ticket_id"],"train":summary.get("train"),
                       "passengers":r.get("passenger_names"),"origin":summary.get("origin"),
                       "destination":summary.get("destination"),"date":summary.get("date_iso"),
                       "time":summary.get("time_local"),"seats":summary.get("seats"),
                       "new_price_pln":exchange.get("new_price_pln"),"return_pln":back},
            "next_step":"Pokaż podgląd i poproś o wyraźne „tak” (wymiana jest nieodwracalna). Potem koleo_confirm_exchange."}


@mcp.tool(annotations=SPEND)
async def koleo_confirm_exchange(token: str, confirm_return_pln: str) -> dict[str, Any]:
    """Wymień bilet (NIEODWRACALNE). Wywołuj tylko po wyraźnej zgodzie użytkownika na podgląd z koleo_prepare_exchange
    (albo gdy w poleceniu jest „definitywnie” z jawną kwotą lub limitem). confirm_return_pln to kwota zwrotu z podglądu
    ("0" gdy bez zwrotu). Token jest jednorazowy. Po błędzie nie ponawiaj, sprawdź Moje bilety."""
    pending = PENDING.pop(token,None)
    if pending is None or pending.get("kind")!="exchange" or pending["expires"]<time.monotonic():
        raise ValueError("Token nieważny lub wygasł. Wywołaj koleo_prepare_exchange ponownie.")
    if money(confirm_return_pln)!=money(pending["return"]):
        raise ValueError("Potwierdzona kwota różni się od podglądu. Przerwano bez wymiany.")
    async with SESSION.use() as page:
        async def unchanged() -> bool:
            if not await flow.pending_exchange(SESSION,pending["ticket"]):
                return False
            fresh = await flow.read_summary(page)
            return page.url==pending["url"] and all(fresh.get(k)==pending["summary"].get(k) for k in EXCHANGE_FIELDS)
        result = await flow.confirm_exchange(page,unchanged)
    return {**result,"return_pln":pending["return"]}


@mcp.tool(annotations=LOCAL)
def koleo_ticket_options(action: Literal["exchange","refund"],
                         carrier: Literal["PKP IC","POLREGIO","ARRIVA RP","KM","LEO","REGIOJET","other"]="other",
                         valid_from: str | None=None, price_pln: str | None=None,
                         new_price_pln: str | None=None) -> dict[str,Any]:
    """Przygotuj wymianę lub zwrot krajowego biletu jednorazowego. Tylko informacje i szacunek.
    valid_from oznacza początek ważności w Polsce YYYY-MM-DDTHH:MM. Nie podawaj numeru biletu ani danych osób.
    Żadna operacja nie zostanie rozpoczęta. Kwoty i dostępność potwierdź przy tym konkretnym bilecie w KOLEO."""
    from decimal import ROUND_HALF_UP
    source="https://pomoc.koleo.pl/pytanie/jak-wymienic-lub-zwrocic-bilet"
    rules={"PKP IC":(5,15),"POLREGIO":(15,10),"ARRIVA RP":(15,15),"KM":(30,10),
           "LEO":(15,None),"REGIOJET":(None,0),"other":(None,None)}
    minutes,percent=rules[carrier]
    if action not in ("exchange","refund") or (action=="refund" and new_price_pln is not None):
        raise ValueError("Cenę nowego biletu podaj tylko przy wymianie.")
    old=money(price_pln) if price_pln is not None else None
    new=money(new_price_pln) if new_price_pln is not None else None
    out={"source":source,"rules_checked":"2026-12-21","url":BASE+ACCOUNT["tickets"],
         "action":action,"carrier":carrier,"executed":False,"status":"check_in_koleo",
         "note":"Szacunek dla standardowego biletu jednorazowego. Sprawdź termin, dostępność i kwotę w KOLEO. Nie zatwierdzaj bez zgody na konkretną operację."}
    if action=="exchange" and carrier in ("LEO","REGIOJET"):
        return {**out,"status":"exchange_unavailable","steps":["Przewoźnik nie oferuje wymiany. Nie zwracaj biletu automatycznie."]}
    out["minutes_before_validity"]=minutes
    if valid_from is not None and minutes is not None:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}",valid_from):
            raise ValueError("Początek ważności powinien mieć format RRRR-MM-DDTGG:MM.")
        wall=datetime.fromisoformat(valid_from)
        start=wall.replace(tzinfo=WARSAW)
        if start.utcoffset()!=start.replace(fold=1).utcoffset():
            raise ValueError("Godzina w czasie zmiany zegara wymaga potwierdzenia na bilecie.")
        deadline=datetime.fromtimestamp(start.timestamp()-minutes*60,WARSAW)
        out["deadline"]=deadline.isoformat(timespec="minutes")
        if datetime.now(WARSAW).timestamp()>=deadline.timestamp():
            return {**out,"status":"deadline_reached","steps":["Sprawdź w KOLEO możliwość reklamacji. Nie ponawiaj operacji po terminie."]}
    steps=["Moje bilety → Aktywne. Sprawdź datę, trasę, pasażerów i status biletu. Wybierz Opcje przy tym bilecie."]
    if carrier=="PKP IC":
        out["maintenance"]="Zaplanowana przerwa e-IC od 23:45 do 00:30, pierwszego dnia miesiąca do 01:00."
    if action=="refund":
        steps.append("Wybierz Zwróć bilet. Odczytaj potrącenie oraz kwotę zwrotu na Konto KOLEO. Zatrzymaj się przed zatwierdzeniem.")
        out["fee_percent"]=percent
        if carrier=="LEO":
            out["fixed_fee_pln"]="6.00"
        if old is not None and (percent is not None or carrier=="LEO"):
            fee=Decimal(6) if carrier=="LEO" else old*percent/Decimal(100)
            fee=min(old,fee.quantize(Decimal("0.01"),rounding=ROUND_HALF_UP))
            out.update(estimated_fee_pln=f"{fee:.2f}",estimated_refund_pln=f"{old-fee:.2f}")
    else:
        steps.append("Zacznij od Wymień przy starym bilecie. Sprawdź warunki przed potwierdzeniem. Nowe połączenie wybieraj w procesie wymiany, bez oddzielnego zakupu.")
        if carrier=="PKP IC":
            out["conditions"]="Wielokrotna wymiana bez opłaty. Ci sami podróżni i ich liczba. Ten sam początek, taka sama trasa lub jej przedłużenie."
        elif carrier!="other":
            out["conditions"]="U przewoźnika regionalnego sprawdź, czy przysługuje jeszcze jednorazowa bezpłatna wymiana."
        if old is not None and new is not None:
            out["price_difference_pln"]=f"{new-old:.2f}"
    return {**out,"steps":steps}


@mcp.prompt()
def koleo_podroz(origin: str, destination: str, date_iso: str, time_local: str) -> str:
    """Wyszukaj, porównaj i przygotuj podróż w KOLEO (w tle)."""
    return (
        f"Wyszukaj w KOLEO przejazd z {origin} do {destination} w dniu {date_iso} od {time_local}: użyj koleo_search. "
        "Porównaj ceny, godziny i przesiadki. Jeżeli poproszę o zakup, wykonaj koleo_start_checkout dla wskazanego kursu "
        "i limitu, następnie koleo_choose_seat (auto dla „wybierz za mnie”, manual gdy chcę wybrać z mapy). "
        "Przy samym teście zakończ przed koleo_open_summary, bo tworzy nieopłacony wpis. Przed płatnością użyj koleo_open_summary, "
        "koleo_check_summary i koleo_prepare_payment, pokaż mi podgląd i poczekaj na moje wyraźne potwierdzenie kwoty. "
        "Płać tylko z Konta KOLEO. Brak wyniku nie upoważnia do ponowienia. Bez słowa „definitywnie” w moim poleceniu "
        "każdą operację potwierdzaj ze mną. Z tym słowem (i jawnym limitem kwoty) wykonaj ją bez pytania, ale sam zweryfikuj wynik."
    )


if __name__=="__main__":
    mcp.run(transport="stdio")
