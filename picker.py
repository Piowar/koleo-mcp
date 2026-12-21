"""Pływające okno z oryginalną mapą miejsc KOLEO, pokazywane tylko na czas ręcznego wyboru.

Osobna przeglądarka (z tą samą sesją) ładuje krok Opcje podróży, a element mapy jest przenoszony do okna
Picture-in-Picture: samo pływające okno z wagonami, bez paska kart i adresu. Okno główne tej przeglądarki jest
minimalizowane. Mapa pozostaje oryginalnym elementem KOLEO, więc numeracja, dostępność i kliknięcia są jak na stronie.
Po „Zatwierdź wybór” wybór jest powtarzany w karcie w tle, w której trwa zakup.
Gdy Chrome odmówi PiP, mapa pokazuje się w zwykłym oknie z ukrytą resztą strony.
"""
from __future__ import annotations

import asyncio
import shutil
import tempfile
import time

from playwright.async_api import async_playwright

import flow
from browser import CONTEXT_ARGS, KoleoError

WAIT_SECONDS = 600
WINDOW = (1200, 520)

# Przenosi mapę do okna Picture-in-Picture. Wymaga gestu użytkownika (Runtime.evaluate z userGesture).
DETACH_JS = r"""async () => {
  const node = document.querySelector('.reservation-mode-seat-map');
  if (!node) return {ok: false, err: 'brak mapy'};
  if (!window.documentPictureInPicture) return {ok: false, err: 'brak Picture-in-Picture'};
  const parent = node.parentNode, marker = document.createComment('seat-map');
  const box = node.getBoundingClientRect();
  const pip = await documentPictureInPicture.requestWindow({
    width: Math.max(820, Math.min(1180, Math.ceil(box.width) + 40)), height: 500});
  const dest = pip.document;
  dest.title = 'KOLEO · Wybór miejsca';
  dest.documentElement.lang = 'pl';
  dest.documentElement.className = document.documentElement.className;
  dest.body.className = document.body.className;
  const base = dest.createElement('base'); base.href = location.origin + '/'; dest.head.append(base);
  for (const el of document.head.querySelectorAll('link[rel="stylesheet"], style')) dest.head.append(el.cloneNode(true));
  const own = dest.createElement('style');
  own.textContent = 'html,body{background:#f4f3f9!important;margin:0!important;height:auto!important;min-height:0!important;' +
    'width:100%!important;min-width:0!important;overflow:auto!important}#koleo-map-root{box-sizing:border-box;padding:6px 12px 6px;width:100%}' +
    '#koleo-mcp-bar{position:sticky;top:0;z-index:2147483647;display:flex;flex-wrap:wrap;gap:8px 16px;align-items:center;' +
    'justify-content:flex-start;box-sizing:border-box;width:100%;padding:10px 14px;margin:0 0 8px;background:#21145d;color:#fff;' +
    'font:600 15px system-ui;border-radius:10px}' +
    '#koleo-mcp-bar button{font:600 14px system-ui;padding:8px 16px;border:0;border-radius:8px;background:#fff;color:#21145d;cursor:pointer}' +
    '#koleo-mcp-bar button:disabled{opacity:.45;cursor:default}';
  dest.head.append(own);
  const outer = dest.createElement('div'); outer.id = 'koleo-map-root'; dest.body.append(outer);
  // Zachowaj przodków mapy, bo style KOLEO bywają zawężone do ich klas.
  let holder = outer; const chain = [];
  for (let p = parent; p && p !== document.body && chain.length < 8; p = p.parentElement) chain.unshift(p);
  for (const src of chain) {
    const div = dest.createElement('div');
    div.className = src.getAttribute('class') || '';
    for (const key of src.getAttributeNames()) if (/^data-v-[a-z0-9]+$/i.test(key)) div.setAttribute(key, '');
    div.style.cssText = 'display:block!important;position:static!important;overflow:visible!important;margin:0!important;' +
      'padding:0!important;border:none!important;background:transparent!important;width:100%!important;max-width:none!important;' +
      'height:auto!important;min-height:0!important;transform:none!important';
    holder.append(div); holder = div;
  }
  node.before(marker); holder.append(node);
  // Licznik jest w naszym pasku, więc blok „Miejsca / Wybrano…” tylko zabiera miejsce (pola Nr wagonu i Nr miejsca zostają w DOM).
  for (const c of node.children) if (!c.querySelector('[class*="_seat_"]') && /^\s*Miejsca/.test(c.textContent)) c.style.setProperty('display', 'none', 'important');
  const bar = dest.createElement('div'); bar.id = 'koleo-mcp-bar';
  const label = dest.createElement('span'); const ok = dest.createElement('button');
  ok.textContent = 'Zatwierdź wybór'; ok.disabled = true; bar.append(label, ok); outer.prepend(bar);
  const read = () => {
    const m = node.textContent.replace(/\s+/g, ' ').match(/Wybrano (\d+) z (\d+)/);
    return {picked: m ? +m[1] : 0, needed: m ? +m[2] : 0};
  };
  const tick = () => {
    const s = read();
    label.textContent = 'KOLEO · Wybór miejsca · Wybrano ' + s.picked + ' z ' + s.needed;
    if (!window.__koleoDone) ok.disabled = !(s.needed > 0 && s.picked === s.needed);
  };
  let timer = setInterval(tick, 400); tick();
  let finished = false;
  const restore = () => {
    if (finished) return; finished = true; clearInterval(timer);
    if (marker.isConnected) marker.replaceWith(node);
    window.__koleoClosed = true;
    if (!pip.closed) pip.close();
  };
  ok.onclick = () => {
    window.__koleoChosen = [...node.querySelectorAll('input[placeholder="Nr wagonu"]')].map((c, i) => ({
      coach: c.value, seat: (node.querySelectorAll('input[placeholder="Nr miejsca"]')[i] || {}).value || ''})).filter(x => x.coach && x.seat);
    window.__koleoDone = true; ok.textContent = 'Zatwierdzono'; ok.disabled = true;
    setTimeout(restore, 400);
  };
  pip.addEventListener('pagehide', restore, {once: true});
  dest.addEventListener('keydown', ev => { if (ev.key === 'Escape') restore(); });
  window.__pip = pip;
  return {ok: true, diag: {inner: [pip.innerWidth, pip.innerHeight], outer: [pip.outerWidth, pip.outerHeight],
    client: dest.documentElement.clientWidth, scroll: dest.documentElement.scrollWidth, bar: Math.round(bar.getBoundingClientRect().width),
    button: Math.round(ok.getBoundingClientRect().right)}};
}"""

# Zapas: mapa w zwykłym oknie, reszta strony ukryta.
ISOLATE_JS = r"""() => {
  const target = document.querySelector('.reservation-mode-seat-map');
  if (!target) return false;
  for (let el = target; el && el !== document.body; el = el.parentElement) {
    for (const sib of el.parentElement.children) if (sib !== el) sib.style.setProperty('display', 'none', 'important');
    el.style.setProperty('margin', '0', 'important');
    el.style.setProperty('max-width', 'none', 'important');
  }
  document.documentElement.style.setProperty('overflow-y', 'auto', 'important');
  const bar = document.createElement('div');
  bar.style.cssText = 'position:sticky;top:0;z-index:2147483647;display:flex;flex-wrap:wrap;gap:8px 16px;align-items:center;' +
    'justify-content:flex-start;padding:10px 14px;background:#21145d;color:#fff;font:600 15px system-ui';
  const label = document.createElement('span');
  const ok = document.createElement('button');
  ok.textContent = 'Zatwierdź wybór'; ok.disabled = true;
  ok.style.cssText = 'font:600 14px system-ui;padding:9px 16px;border:0;border-radius:8px;background:#fff;color:#21145d;cursor:pointer';
  ok.onclick = () => {
    window.__koleoChosen = [...target.querySelectorAll('input[placeholder="Nr wagonu"]')].map((c, i) => ({
      coach: c.value, seat: (target.querySelectorAll('input[placeholder="Nr miejsca"]')[i] || {}).value || ''})).filter(x => x.coach && x.seat);
    window.__koleoDone = true; ok.textContent = 'Zatwierdzono'; ok.disabled = true;
  };
  bar.append(label, ok); target.parentElement.prepend(bar);
  const tick = () => {
    const m = target.textContent.replace(/\s+/g, ' ').match(/Wybrano (\d+) z (\d+)/);
    const picked = m ? +m[1] : 0, needed = m ? +m[2] : 0;
    label.textContent = 'KOLEO · Wybór miejsca · Wybrano ' + picked + ' z ' + needed;
    if (!window.__koleoDone) ok.disabled = !(needed > 0 && picked === needed);
  };
  tick(); setInterval(tick, 400);
  return true;
}"""

STATE_JS = "() => ({done: !!window.__koleoDone, closed: !!window.__koleoClosed, chosen: window.__koleoChosen || null})"


class _Run:
    def __init__(self) -> None:
        self.task: asyncio.Task | None = None
        self.result: dict | None = None


_current: _Run | None = None
_LAST_DIAG: dict = {}


MEASURE_JS = """() => {
  const p = window.__pip; if (!p || p.closed) return null;
  const d = p.document, bar = d.getElementById('koleo-mcp-bar');
  // Kontener mapy rozciąga się w PiP na tysiące pikseli, więc mierzymy dolną krawędź wagonu widocznego w oknie.
  const vis = [...d.querySelectorAll('[class*="_carriage_"]')].map(e => e.getBoundingClientRect()).filter(r => r.right > 0 && r.left < p.innerWidth);
  const wanted = vis.length ? Math.ceil(Math.max(...vis.map(r => r.bottom)) + p.scrollY + 26) : 440;
  return {wanted, frame: Math.max(0, p.outerHeight - p.innerHeight), outer: [p.outerWidth, p.outerHeight], inner: [p.innerWidth, p.innerHeight]};
}"""


async def _fit_window(cdp, page) -> dict:
    """Dopasuj wysokość pływającego okna do mapy. Otwarcie PiP zużywa gest użytkownika, więc zmiana rozmiaru dostaje własny."""
    try:
        m = await page.evaluate(MEASURE_JS)
        if not m:
            return {}
        height = max(360, m["wanted"] + m["frame"])
        await cdp.send("Runtime.evaluate", {"expression": f"window.__pip.resizeTo(window.__pip.outerWidth, {height})",
                                            "userGesture": True, "returnByValue": True})
        await page.wait_for_timeout(700)
        after = await page.evaluate(MEASURE_JS)
        return {"fit": {"wanted_outer_h": height, "before": m["outer"], "after": (after or {}).get("outer")}}
    except Exception as err:
        return {"fit_error": type(err).__name__}


async def _minimize(ctx, page) -> bool:
    """Zminimalizuj okno główne popupu, żeby widać było tylko pływającą mapę."""
    try:
        cdp = await ctx.new_cdp_session(page)
        win = await cdp.send("Browser.getWindowForTarget")
        await cdp.send("Browser.setWindowBounds", {"windowId": win["windowId"], "bounds": {"windowState": "minimized"}})
        return True
    except Exception:
        return False


async def _restore(ctx, page) -> bool:
    try:
        cdp = await ctx.new_cdp_session(page)
        win = await cdp.send("Browser.getWindowForTarget")
        await cdp.send("Browser.setWindowBounds", {"windowId": win["windowId"], "bounds": {"windowState": "normal"}})
        return True
    except Exception:
        return False


async def _open_popup(state: dict, url: str, options_class: int | None, headless: bool, floating: bool = True):
    pw = await async_playwright().start()
    tmp = tempfile.mkdtemp(prefix="koleo-map-")
    w, h = WINDOW
    args = [] if headless else ["--start-minimized", f"--window-size={w},{h}", "--window-position=70,90"]
    ctx = await pw.chromium.launch_persistent_context(
        tmp, headless=headless, args=args, viewport={"width": w, "height": h} if headless else None, **CONTEXT_ARGS)
    try:
        await ctx.add_cookies(state.get("cookies", []))
        page = ctx.pages[0] if ctx.pages else await ctx.new_page()
        if not headless:
            await _minimize(ctx, page)  # przygotowanie zakupu (klasa, tryb mapy) ma być niewidoczne
        await page.goto(url, wait_until="domcontentloaded", timeout=45_000)
        await page.wait_for_selector("input[name=reservation_mode]", timeout=20_000)
        await page.wait_for_timeout(600)
        if options_class:
            await flow._click_label(page, f"Klasa {options_class}", exact=False)
        await flow._click_label(page, flow.MODE_LABEL["map"])
        await page.wait_for_selector("[class*='_seat_']", timeout=20_000)
        await page.wait_for_timeout(800)
        mode = "headless"
        diag: dict = {}
        if not headless:
            mode = "window"
            if floating:
                for attempt in (1, 2):
                    try:
                        cdp = await ctx.new_cdp_session(page)
                        res = await cdp.send("Runtime.evaluate", {"expression": f"({DETACH_JS})()", "awaitPromise": True,
                                                                  "userGesture": True, "returnByValue": True})
                        value = res.get("result", {}).get("value", {}) or {}
                        if value.get("ok"):
                            mode = "floating"
                            diag.update(value.get("diag", {}))
                            diag.update(await _fit_window(cdp, page))
                            diag["opener_minimized_at_pip"] = attempt == 1
                            break
                    except Exception:
                        pass
                    if attempt == 1:
                        await _restore(ctx, page)  # Chrome bywa niechętny PiP z zminimalizowanego okna
                        await page.wait_for_timeout(500)
                if mode == "floating":
                    await _minimize(ctx, page)
                else:
                    await _restore(ctx, page)
        if mode != "floating" and not await page.evaluate(ISOLATE_JS):
            raise KoleoError("Nie znaleziono mapy miejsc na stronie.")
        _LAST_DIAG.clear(); _LAST_DIAG.update(diag)
        return pw, ctx, page, tmp, mode
    except Exception:
        await ctx.close()
        await pw.stop()
        shutil.rmtree(tmp, ignore_errors=True)
        raise


async def _run(session, run: _Run, headless: bool, auto_confirm: list[dict] | None, floating: bool) -> None:
    pw = ctx = tmp = None
    try:
        async with session.use() as page:
            if not flow.OPTIONS_URL.match(page.url):
                run.result = {"status": "not_options_page", "note": "Najpierw koleo_start_checkout."}
                return
            url, opts = page.url, await flow.read_options(page)
            state = await session.context.storage_state()
        pw, ctx, popup, tmp, mode = await _open_popup(state, url, opts.get("class"), headless, floating)
        deadline = time.monotonic() + WAIT_SECONDS
        chosen: list[dict] | None = None
        while time.monotonic() < deadline:
            await asyncio.sleep(0.7)
            if popup.is_closed():
                run.result = {"status": "cancelled", "note": "Okno z mapą zamknięto bez zatwierdzenia."}
                return
            if auto_confirm is not None:  # tylko testy
                break
            st = await popup.evaluate(STATE_JS)
            if st["done"]:
                chosen = st["chosen"] or []
                break
            if st["closed"]:
                run.result = {"status": "cancelled", "note": "Pływające okno z mapą zamknięto bez zatwierdzenia."}
                return
        if auto_confirm is not None:
            chosen = auto_confirm
        if chosen is None:
            run.result = {"status": "timeout", "note": "Nie zatwierdzono wyboru w ciągu 10 minut."}
            return
        if not chosen:
            run.result = {"status": "cancelled", "note": "Nie wybrano żadnego miejsca."}
            return
        async with session.use() as page:
            applied = []
            for s in chosen:
                applied.append(await flow.pick_seat(page, s["coach"], s["seat"]))
            got = await flow.read_options(page)
        ok = all(a.get("applied") for a in applied)
        run.result = {"status": "selected" if ok else "selected_not_applied", "selected": chosen,
                      "applied": ok, "window": mode, "window_diag": dict(_LAST_DIAG),
                      "options": {k: got[k] for k in ("mode", "picked", "needed", "selected", "total_pln")},
                      "note": ("Miejsce zaznaczone w zakupie. Dalej: koleo_open_summary." if ok else
                               "Nie udało się powtórzyć wyboru w zakupie. Wybierz ponownie.")}
    except Exception as err:
        run.result = {"status": "error", "note": type(err).__name__ + ": " + str(err)[:160]}
    finally:
        try:
            if ctx:
                await ctx.close()
        except Exception:
            pass
        try:
            if pw:
                await pw.stop()
        except Exception:
            pass
        if tmp:
            shutil.rmtree(tmp, ignore_errors=True)


async def pick_manually(session, wait_s: int = 240, headless: bool = False, auto_confirm: list[dict] | None = None,
                        floating: bool = True) -> dict:
    """Otwórz pływające okno z mapą i poczekaj na zatwierdzenie. Gdy czas minie, okno zostaje, a wywołanie można powtórzyć."""
    global _current
    if not 1 <= wait_s <= 600:
        raise ValueError("wait_s musi mieścić się w zakresie 1–600.")
    if _current is None:
        _current = _Run()
        _current.task = asyncio.create_task(_run(session, _current, headless, auto_confirm, floating))
    run = _current
    done, _ = await asyncio.wait({run.task}, timeout=wait_s)
    if not done:
        return {"status": "waiting_for_user",
                "note": "Okno z mapą jest otwarte. Poproś użytkownika o wybór i „Zatwierdź wybór”, potem wywołaj ponownie."}
    _current = None
    return run.result or {"status": "error", "note": "Brak wyniku."}
