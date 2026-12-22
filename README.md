# KOLEO MCP (nieoficjalny)

Lokalny serwer [MCP](https://modelcontextprotocol.io) do [KOLEO](https://koleo.pl): wyszukiwanie połączeń, zakup biletu
z wyborem miejsca i dodatkami, płatność z Konta KOLEO oraz obsługa kupionych biletów. Przeglądarka działa w tle
(Playwright, headless). Okno pojawia się tylko przy logowaniu i przy ręcznym wyborze miejsca.

> **Projekt nieoficjalny, niezwiązany z KOLEO ani Astarium.** Steruje stroną koleo.pl na Twoim koncie i może wydawać
> prawdziwe pieniądze. Przed użyciem sprawdź regulamin KOLEO. Używasz na własną odpowiedzialność.

## Instalacja

Sprawdzane na macOS z Pythonem 3.14.

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m playwright install chromium
```

Claude Code (podaj pełne ścieżki):

```bash
claude mcp add koleo -- /ścieżka/do/koleo-mcp/.venv/bin/python /ścieżka/do/koleo-mcp/server.py
```

Inne klienty MCP: serwer stdio, polecenie `.venv/bin/python`, argument `server.py` (pełne ścieżki).

Logowanie (jednorazowo): narzędzie `koleo_login(action="start")` albo `.venv/bin/python login_cli.py`. Otwiera się
zwykłe okno Chrome, Brave lub Edge z pustym, tymczasowym profilem, bez portu sterowania i bez automatyzacji. Zaloguj
się ręcznie, także kontem Google. Po zalogowaniu okno zamyka się samo (do około pół minuty, możesz też nacisnąć Cmd+Q).
Dopiero wtedy serwer czyta z profilu wyłącznie sesję `koleo.pl` i kasuje profil. Bez takiej przeglądarki otwiera się
Chrome for Testing (wtedy bez logowania Google). Hasło nie przechodzi przez kod serwera.

## Przebieg zakupu

| Krok | Narzędzie | Skutek w koncie |
|---|---|---|
| 1 | `koleo_search`: kursy, ceny, `connection_id` | brak |
| 2 | `koleo_start_checkout`: trasa, godzina, pasażerowie, limit kwoty, klasa, dodatki | brak |
| 3 | `koleo_choose_seat`: `auto` (preferencja) albo `manual` (okno z mapą) | brak |
| 4 | `koleo_open_summary` (wymaga `create_unpaid_entry=true`) | **nieopłacony wpis w Moich biletach** |
| 5 | `koleo_check_summary`: porównanie z zamówieniem | brak |
| 6 | `koleo_prepare_payment`: podgląd i jednorazowy token | brak |
| 7 | `koleo_pay_from_balance` | **płatność** |

Pozostałe narzędzia obejmują pasażerów i ulgi, listę i szczegóły biletów, zwrot, zmianę nazwisk, fakturę, podgląd
wymiany oraz tablice stacji.

## Rower, pies i bagaż

Pola `bikes`, `dogs`, `luggage` (domyślnie 0, najwyżej po jednym na pasażera). `luggage` to tylko **bagaż
ponadwymiarowy**. Dopłata musi się mieścić w `max_total_pln`. Licznik w KOLEO nie gwarantuje wolnego miejsca na rower.

## Zabezpieczenia

* Płatność jest domyślnie **wyłączona** (`set_preferences(pay_from_balance=true)`) i możliwa tylko z Konta KOLEO.
  Serwer nie obsługuje kart, BLIK-a ani przelewów.
* Płatność i zwrot są dwuetapowe: podgląd z kwotą, potem jednorazowy token i ta sama kwota.
* Instrukcje serwera każą klientowi prosić o potwierdzenie każdej operacji zmieniającej stan. Wyjątek: słowo
  „definitywnie” w Twoim poleceniu (przy pieniądzach tylko z jawną kwotą). To instrukcja dla modelu, nie blokada w kodzie.
* Serwer otwiera wyłącznie adresy KOLEO z listy w `urls.py`.

## Dane lokalne

Sesja: `~/.config/kolej-mcp/session/state.json` (katalog 0700, plik 0600). Preferencje:
`~/.config/kolej-mcp/preferences.json`. To Twoje prywatne dane, nie dodawaj ich do repozytorium.

Domyślne preferencje: taryfa `normal`, miejsce i rodzaj wagonu dowolne. Jeśli masz ulgę, ustaw ją przez
`set_preferences(fare="student")`.

## Testy

```bash
.venv/bin/python -m unittest test_server test_selection test_pages test_flow
```

Testy używają przeglądarki bez okna i nie łączą się z KOLEO. Dane w testach są zmyślone.

## Ograniczenia

* KOLEO nie udostępnia tu publicznego API: serwer czyta stronę. Po zmianie jej układu narzędzia zwrócą błąd zamiast zgadywać.
* Podsumowanie z rowerem, psem i bagażem sprawdzono na żywo (pociąg IC). Płatności z dodatkami **nie sprawdzono**.
* Na czas logowania profil tymczasowy (katalog dostępny tylko dla Ciebie) nie jest szyfrowany pękiem kluczy systemu.
  Znika po logowaniu; po awarii najpóźniej przy kolejnym użyciu po godzinie.
* Logowanie kontem Google w zwykłej przeglądarce sprawdzono na żywo w Google Chrome na macOS. W Brave przycisk
  Google nie zadziałał, Edge nie był sprawdzany.
* Zwrot, zmiana nazwisk, faktura i dodanie pasażera były sprawdzone tylko jako podgląd, bez zapisu.
* Wymiana biletu nie jest zautomatyzowana (tylko podgląd).
