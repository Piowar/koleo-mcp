"""Przeglądarka KOLEO w tle (Playwright, headless) z zapisaną sesją.

Hasło nigdy nie przechodzi przez ten kod. Logowanie odbywa się ręcznie w widocznym oknie,
a do pliku trafia wyłącznie stan sesji (uprawnienia 0600, katalog 0700).
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from playwright.async_api import async_playwright

import pages
from urls import BASE, allowed, on_koleo

STATE_DIR = Path(os.environ.get("KOLEO_STATE_DIR", "~/.config/kolej-mcp/session")).expanduser()
STATE_FILE = STATE_DIR / "state.json"
IDLE_SECONDS = 20 * 60
LOGIN_SECONDS = 600
ACCOUNT_SECONDS = 20
STALE_PROFILE_SECONDS = 3600  # logowanie trwa najwyżej 10 minut
# przy odczycie profilu przeglądarka otwiera też karty z okna logowania: mogą łączyć się wyłącznie z KOLEO
READER_HOSTS = "MAP * ~NOTFOUND, EXCLUDE koleo.pl, EXCLUDE *.koleo.pl"
LOGIN_PATHS = ("/login", "/users/sign_in")
LOGIN_POLL = 2
# Google odmawia logowania w przeglądarce sterowanej automatycznie, więc logujemy w zwykłej przeglądarce.
BROWSERS = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Brave Browser.app/Contents/MacOS/Brave Browser",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
)
CONTEXT_ARGS = dict(locale="pl-PL", timezone_id="Europe/Warsaw")


class KoleoError(RuntimeError):
    """Błąd z czytelnym komunikatem dla użytkownika."""


def secure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)


def koleo_only(state: dict) -> dict:
    """Zapisujemy tylko dane koleo.pl, nigdy ciasteczka Google ani innych stron."""
    def ours(host: str) -> bool:
        return host == "koleo.pl" or host.endswith(".koleo.pl")

    return {"cookies": [c for c in state.get("cookies", []) if ours(c.get("domain", "").lstrip("."))],
            "origins": [o for o in state.get("origins", []) if ours(urlsplit(o.get("origin", "")).hostname or "")]}


def save_state(state: dict) -> None:
    secure_dir(STATE_DIR)
    fd, temporary = tempfile.mkstemp(prefix=".state-", dir=STATE_DIR)  # od razu 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle)
        os.replace(temporary, STATE_FILE)  # czytający zawsze widzi cały plik: stary albo nowy
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def state_stamp() -> tuple[int, int] | None:
    """Odcisk pliku sesji. Zmienia się, gdy zapisze go inny proces (np. logowanie z wiersza poleceń)."""
    try:
        info = STATE_FILE.stat()
    except FileNotFoundError:
        return None
    return info.st_mtime_ns, info.st_ino


def remove_stale_profiles(folder: Path | None = None) -> None:
    """Profil po przerwanym logowaniu (awaria, zabity proces) zawiera sesje, więc nie może zostać na dysku."""
    for profile in Path(folder or tempfile.gettempdir()).glob("koleo-login-*"):
        with contextlib.suppress(OSError):
            if time.time() - profile.stat().st_mtime > STALE_PROFILE_SECONDS:
                shutil.rmtree(profile, ignore_errors=True)


async def write_state(context) -> None:
    save_state(koleo_only(await context.storage_state()))


def find_browser() -> str | None:
    """Zainstalowany Chrome, Brave lub Edge. None: zostaje okno Chrome for Testing (bez logowania Google)."""
    return next((path for path in BROWSERS if Path(path).is_file()), None) or shutil.which("google-chrome")


AUTH_COOKIES = ("_koleo_token", "_koleo_refresh_token")  # KOLEO ustawia je dopiero po zalogowaniu


class LoginWindow:
    """Zwykła przeglądarka z tymczasowym profilem: bez portu sterowania i bez automatyzacji, więc żaden program
    nie ma przez nią dostępu do tego, co wpisujesz. Po zalogowaniu jest zamykana, a sesję czytamy z profilu."""

    # mock-keychain i basic: profil da się potem odczytać bez pęku kluczy systemu;
    # restore-last-session: ciasteczka sesyjne zostają po zamknięciu przeglądarki
    FLAGS = ("--use-mock-keychain", "--password-store=basic", "--restore-last-session", "--no-first-run",
             "--no-default-browser-check")

    def __init__(self, executable: str, url: str, extra_args: tuple[str, ...] = ()) -> None:
        self.executable, self.url, self.extra_args = executable, url, extra_args
        self.profile: str | None = None
        self.process: subprocess.Popen | None = None

    def open(self) -> None:
        self.profile = tempfile.mkdtemp(prefix="koleo-login-")
        self.process = subprocess.Popen(
            [self.executable, f"--user-data-dir={self.profile}", *self.FLAGS, *self.extra_args, self.url],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def closed(self) -> bool:
        return self.process is None or self.process.poll() is not None

    def has_cookies(self, host: str, *names: str) -> bool:
        """Czy profil ma już wszystkie te ciasteczka. Pytamy tylko o nazwy, wartości nie czytamy.
        immutable=1, bo przeglądarka trzyma bazę na wyłączność; odczyt w trakcie zapisu daje najwyżej
        False i sprawdzamy ponownie."""
        marks = ", ".join("?" * len(names))
        query = f"select count(distinct name) from cookies where name in ({marks}) and host_key in (?, ?)"
        for db in (Path(self.profile, "Default", "Cookies"), Path(self.profile, "Default", "Network", "Cookies")):
            if not db.is_file():
                continue
            try:
                with contextlib.closing(sqlite3.connect(f"{db.as_uri()}?mode=ro&immutable=1", uri=True)) as base:
                    return base.execute(query, (*names, host, "." + host)).fetchone()[0] == len(names)
            except sqlite3.Error:
                return False  # przeglądarka właśnie zapisuje; sprawdzimy za chwilę
        return False

    async def quit(self) -> None:
        if self.closed():
            return
        self.process.terminate()
        try:
            await asyncio.to_thread(self.process.wait, 10)
        except subprocess.TimeoutExpired:
            self.process.kill()
            await asyncio.to_thread(self.process.wait, 5)

    def discard(self) -> bool:
        """Usuń tymczasowy profil. False: coś zostało na dysku."""
        if self.profile:
            shutil.rmtree(self.profile, ignore_errors=True)
        return not (self.profile and Path(self.profile).exists())


class Session:
    """Jedna przeglądarka w tle i jedna karta. Etapy zakupu zostają w karcie między wywołaniami."""

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self._pw = None
        self._browser = None
        self.context = None
        self.page = None
        self._last = time.monotonic()
        self._reaper: asyncio.Task | None = None
        self.login_info: dict = {"state": "idle"}
        self._login_task: asyncio.Task | None = None
        self._stamp: tuple[int, int] | None = None  # wersja pliku sesji wczytana do karty

    # --- cykl życia -------------------------------------------------------------------------
    async def _start(self) -> None:
        if self.context:
            if state_stamp() == self._stamp:
                return
            await self._stop()  # inny proces zapisał nowszą sesję: wczytujemy ją
        remove_stale_profiles()
        self._stamp = state_stamp()
        self._pw = await async_playwright().start()
        self._browser = await self._pw.chromium.launch(headless=True)
        kwargs = dict(CONTEXT_ARGS, viewport={"width": 1280, "height": 1000})
        if STATE_FILE.is_file():
            kwargs["storage_state"] = str(STATE_FILE)
        self.context = await self._browser.new_context(**kwargs)
        self.context.set_default_timeout(20_000)
        self.page = await self.context.new_page()
        self._reaper = asyncio.create_task(self._idle_watch())

    async def _stop(self) -> None:
        if self._reaper and self._reaper is not asyncio.current_task():
            self._reaper.cancel()
        self._reaper = None
        for closer in (self.context, self._browser):
            try:
                if closer:
                    await closer.close()
            except Exception:
                pass
        try:
            if self._pw:
                await self._pw.stop()
        except Exception:
            pass
        self._pw = self._browser = self.context = self.page = None

    async def _idle_watch(self) -> None:
        while True:
            await asyncio.sleep(60)
            if time.monotonic() - self._last > IDLE_SECONDS and not self.lock.locked():
                async with self.lock:
                    await self._stop()
                return

    @asynccontextmanager
    async def use(self):
        """Wyłączny dostęp do karty w tle. Sesja jest zapisywana po każdym użyciu."""
        async with self.lock:
            await self._start()
            self._last = time.monotonic()
            try:
                yield self.page
            finally:
                self._last = time.monotonic()
                # nie nadpisujemy sesji, którą w międzyczasie zapisał inny proces
                if self.context and STATE_FILE.is_file() and state_stamp() == self._stamp:
                    try:
                        await write_state(self.context)
                        self._stamp = state_stamp()
                    except Exception:
                        pass

    async def side_context(self, **extra):
        """Osobny kontekst z tą samą sesją (np. większa skala do zrzutu). Wołać wewnątrz use(), zamyka wywołujący."""
        kwargs = dict(CONTEXT_ARGS, viewport={"width": 1280, "height": 1000}, **extra)
        if STATE_FILE.is_file():
            kwargs["storage_state"] = str(STATE_FILE)
        context = await self._browser.new_context(**kwargs)
        context.set_default_timeout(20_000)
        return context

    async def reset(self) -> None:
        async with self.lock:
            await self._stop()

    # --- nawigacja --------------------------------------------------------------------------
    async def open(self, page, url: str, ready: str | None = None) -> None:
        """Otwórz dozwolony adres i opcjonalnie poczekaj na selektor CSS."""
        if not allowed(url):
            raise KoleoError("Adres spoza listy dozwolonych widoków KOLEO.")
        status = None
        for attempt in (1, 2, 3):  # KOLEO przez Cloudflare zwraca czasem 502: ponawiamy z krótką przerwą
            response = await page.goto(url, wait_until="domcontentloaded", timeout=45_000)
            status = response.status if response else None
            if status is None or status < 500:
                break
            await asyncio.sleep(2.5 * attempt)
        if status is not None and status >= 500:
            raise KoleoError(f"KOLEO zwróciło błąd serwera ({status}). Spróbuj ponownie za chwilę.")
        if not on_koleo(page.url):
            raise KoleoError("Strona przekierowała poza KOLEO. Przerwano.")
        if ready:
            try:
                await page.wait_for_selector(ready, timeout=25_000)
            except Exception:
                pass

    async def on_account(self, page) -> bool:
        """True tylko wtedy, gdy otwarta strona konta pokazała coś, co widzi wyłącznie zalogowany.

        KOLEO wysyła wylogowanych na /login dopiero po starcie skryptów strony, więc ani adres zaraz po
        otwarciu, ani sam tekst (ładowanie, błąd) niczego nie potwierdzają. Każda strona zalogowanej
        sesji ma w nagłówku saldo Konta KOLEO."""
        deadline = time.monotonic() + ACCOUNT_SECONDS
        while time.monotonic() < deadline:
            if urlsplit(page.url).path.startswith(LOGIN_PATHS):
                return False
            try:
                header = pages.lines_of(await page.inner_text("body"))[:3]
            except Exception:  # strona właśnie się przełącza
                header = []
            anonymous = any("Zaloguj" in line for line in header)
            if on_koleo(page.url) and not anonymous and any(re.fullmatch(pages.PRICE, line) for line in header):
                return True
            await asyncio.sleep(0.25)
        return False

    async def logged_in(self, page) -> bool:
        await self.open(page, BASE + "/my")
        return await self.on_account(page)

    # --- logowanie --------------------------------------------------------------------------
    def login_status(self) -> dict:
        return {**self.login_info, "session_saved": STATE_FILE.is_file()}

    async def login_start(self) -> dict:
        if self._login_task and not self._login_task.done():
            return self.login_status()
        self.login_info = {"state": "waiting", "seconds": LOGIN_SECONDS}
        self._login_task = asyncio.create_task(self._login())
        await asyncio.sleep(0.3)
        return self.login_status()

    async def _login(self) -> None:
        """Ręczne logowanie: w zwykłej przeglądarce, a gdy żadnej nie ma, w oknie Chrome for Testing."""
        executable = find_browser()
        if not executable:
            await self._login_in_playwright()
            return
        remove_stale_profiles()
        window = LoginWindow(executable, BASE + "/login")
        result = {"state": "timeout", "note": "Nie zalogowano w ciągu 10 minut."}
        try:
            window.open()
            deadline, seen = time.monotonic() + LOGIN_SECONDS, False
            while time.monotonic() < deadline:
                await asyncio.sleep(LOGIN_POLL)
                # tokeny pojawiają się w profilu dopiero po zalogowaniu; można też samemu zamknąć przeglądarkę
                seen = window.has_cookies("koleo.pl", *AUTH_COOKIES)
                if seen or window.closed():
                    break
            closed = window.closed()
            await window.quit()
            # profil czytamy zawsze, także po upływie czasu: sprawdzenie ciasteczek mogło przeoczyć logowanie
            if await self._finish_login(await self._read_profile(window)):
                result = {"state": "logged_in"}
            elif seen:
                result = {"state": "error", "note": "Wykryto logowanie, ale nie udało się odczytać sesji z profilu."}
            elif closed:
                result = {"state": "closed", "note": "Przeglądarkę zamknięto przed zalogowaniem."}
        except Exception as err:  # przeglądarka niedostępna albo profil nie do odczytania
            result = {"state": "error", "note": type(err).__name__}
        finally:
            with contextlib.suppress(Exception):
                await window.quit()
            if not window.discard():
                left = f"Nie udało się usunąć tymczasowego profilu: {window.profile}"
                result["note"] = f"{result.get('note', '')} {left}".strip()
            self.login_info = result  # dopiero po zapisaniu sesji i posprzątaniu

    async def _read_profile(self, window: LoginWindow) -> dict | None:
        """Otwórz profil z okna logowania bez wyświetlania i zwróć sesję KOLEO. None: nie zalogowano."""
        async with async_playwright() as pw:
            context = await pw.chromium.launch_persistent_context(
                window.profile, executable_path=window.executable, headless=True,
                args=["--restore-last-session", f"--host-resolver-rules={READER_HOSTS}"], **CONTEXT_ARGS)
            try:
                page = await context.new_page()
                if not await self.logged_in(page):
                    return None
                # tylko koleo.pl: reszta profilu (np. sesja Google) w ogóle nie trafia do serwera
                items = await page.evaluate("Object.entries(localStorage)") if on_koleo(page.url) else []
                origins = [{"origin": BASE, "localStorage": [{"name": k, "value": v} for k, v in items]}] if items else []
                return koleo_only({"cookies": await context.cookies(BASE + "/"), "origins": origins})
            finally:
                await context.close()

    async def _finish_login(self, state: dict | None) -> bool:
        """Zapisz nową sesję pod blokadą i zamknij starą kartę, żeby trwająca operacja jej nie nadpisała."""
        if not state:
            return False
        async with self.lock:
            save_state(state)
            await self._stop()
        return True

    async def _login_in_playwright(self) -> None:
        pw = browser = None
        last_path = None
        try:
            pw = await async_playwright().start()
            browser = await pw.chromium.launch(headless=False)
            context = await browser.new_context(**CONTEXT_ARGS)
            first = await context.new_page()
            await first.goto(BASE + "/login", wait_until="domcontentloaded")
            deadline = time.monotonic() + LOGIN_SECONDS
            done = False
            while time.monotonic() < deadline:
                await asyncio.sleep(2)
                open_pages = [p for p in context.pages if not p.is_closed()]
                if not open_pages:
                    self.login_info = {"state": "closed", "note": "Okno zamknięto przed zalogowaniem.",
                                       "last_path": last_path}
                    return
                for p in open_pages:
                    last_path = urlsplit(p.url).path or last_path
                    path = urlsplit(p.url).path
                    if on_koleo(p.url) and not any(x in path for x in (*LOGIN_PATHS, "/oauth")):
                        if await self.logged_in(p):
                            done = True
                            break
                if done:
                    break
            if not done:
                self.login_info = {"state": "timeout", "note": "Nie zalogowano w ciągu 10 minut.", "last_path": last_path}
                return
            await self._finish_login(koleo_only(await context.storage_state()))
            self.login_info = {"state": "logged_in"}
        except Exception as err:  # okno zamknięte ręcznie albo przeglądarka niedostępna
            self.login_info = {"state": "error", "note": type(err).__name__, "last_path": last_path}
        finally:
            try:
                if browser:
                    await browser.close()
            except Exception:
                pass
            try:
                if pw:
                    await pw.stop()
            except Exception:
                pass


SESSION = Session()
