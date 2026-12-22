"""Przeglądarka KOLEO w tle (Playwright, headless) z zapisaną sesją.

Hasło nigdy nie przechodzi przez ten kod. Logowanie odbywa się ręcznie w widocznym oknie,
a do pliku trafia wyłącznie stan sesji (uprawnienia 0600, katalog 0700).
"""
from __future__ import annotations

import asyncio
import os
import re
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
LOGIN_PATHS = ("/login", "/users/sign_in")
CONTEXT_ARGS = dict(locale="pl-PL", timezone_id="Europe/Warsaw")


class KoleoError(RuntimeError):
    """Błąd z czytelnym komunikatem dla użytkownika."""


def secure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)


async def write_state(context) -> None:
    secure_dir(STATE_DIR)
    fd = os.open(STATE_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.close(fd)
    await context.storage_state(path=str(STATE_FILE))
    os.chmod(STATE_FILE, 0o600)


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

    # --- cykl życia -------------------------------------------------------------------------
    async def _start(self) -> None:
        if self.context:
            return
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
                if self.context and STATE_FILE.is_file():
                    try:
                        await write_state(self.context)
                    except Exception:
                        pass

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
            await write_state(context)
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
            if self.login_info.get("state") == "logged_in":
                await self.reset()  # następne użycie wczyta świeżą sesję


SESSION = Session()
