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
wymiany oraz tablice stacji. Bilety z przesiadką mają w `legs` każdy pociąg z jego wagonem i miejscami.

## Wybór oferty

`options.offers` po `koleo_start_checkout` to lista ofert (także spod „Pokaż więcej”) z nazwą, ważnością, ceną i taryfą.
Inną niż domyślna wybiera pole `offer` (dokładna nazwa). `koleo_open_summary` przechodzi tylko z tym samym request,
z którym udany start ustawił ofertę (wyjątek: limit kwoty, patrz niżej). Oferty z powrotem (TAM/POWRÓT) nie są obsługiwane. Oferta z rozpoznaną inną taryfą niż `fare`
zatrzymuje zakup przed utworzeniem zamówienia.

## Pokazywanie biletu

`koleo_show_ticket` zwraca cały bilet (`ticket`), sam kod (`code`) albo oficjalny PDF (`pdf`). Bilet zawiera dane osoby
i kod awaryjny, a obraz trafia do rozmowy z modelem, więc kto ma dostęp do rozmowy, ma bilet. Pliki leżą w
`~/.config/kolej-mcp/tickets/` z prawami 0600 i są kasowane po tygodniu przy następnym użyciu.

## Pasażerowie

`koleo_add_passenger` (karty zniżkowe jako nazwa albo lista) i `koleo_edit_passenger`: oba bez potwierdzenia pokazują
tylko podgląd. Edycja nie obejmuje właściciela konta, a usuwania pasażerów nie ma.

## Rower, pies i bagaż

Pola `bikes`, `dogs`, `luggage` (domyślnie 0, najwyżej po jednym na pasażera). `luggage` to tylko **bagaż
ponadwymiarowy**. Dopłata musi się mieścić w `max_total_pln`. Licznik w KOLEO nie gwarantuje wolnego miejsca na rower.

## Wymiana biletu

1. `koleo_start_checkout` z `exchange_ticket_id` (nowy bilet od tej samej stacji wyjazdu, ta sama liczba osób).
2. `koleo_choose_seat`, potem `koleo_open_summary` (tworzy rezerwację i nieopłacony wpis; stary bilet ma wtedy status
   `exchange_pending`, a niedokończona rezerwacja wygasa po kilkunastu minutach).
3. `koleo_prepare_exchange` (podgląd i token), potem `koleo_confirm_exchange` z kwotą zwrotu. **Nieodwracalne.**

Obsługiwana jest wymiana na tańszy lub równy bilet. Wymiany z dopłatą serwer nie wykonuje, a wymiany biletu z rowerem, psem lub bagażem może nie rozpoznać i wtedy odmówi.

## Preferencje

`set_preferences` zapisuje domyślne wartości, których używa zakup i pokazywanie biletu, gdy ich nie podasz. To, co
podasz w poleceniu, ma pierwszeństwo. Rozpoczęty zakup trzyma wartości z chwili startu.

| Pole | Znaczenie |
|---|---|
| `fare` | `normal`, `student`, `pupil` albo `any` |
| `passenger_names` | domyślni pasażerowie (imiona z `koleo_passengers`); pusta lista usuwa |
| `class_number` | klasa 1 albo 2 |
| `seat_mode` | `map` albo `preference` (nie działa, gdy podajesz konkretne miejsca) |
| `seat_side`, `coach_layout`, `coach_position` | położenie miejsca, rodzaj i położenie wagonu |
| `bikes`, `dogs`, `luggage` | **płatne** dodatki, najwyżej po jednym na osobę |
| `ticket_view` | `ticket` albo `code` dla `koleo_show_ticket` (PDF tylko na życzenie) |
| `pay_from_balance` | zgoda na płatność z Konta KOLEO (domyślnie wyłączona) |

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

Taryfy w `fare`: `normal`, `student`, `pupil` (uczeń) albo `any` (bez kontroli). Domyślne preferencje: taryfa `normal`, miejsce i rodzaj wagonu dowolne. Jeśli masz ulgę, ustaw ją przez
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
* Zwrot, zmiana nazwisk, faktura oraz dodanie i edycja pasażera były sprawdzone tylko jako podgląd, bez zapisu.
* Wybór oferty sprawdzono na żywo do Opcji podróży. Płatności z wybraną ofertą, zakupu z taryfą `pupil` ani zakupu
  z przesiadką nie sprawdzono.
* Wymiana z dopłatą nie jest obsługiwana; wymianę z przesiadką i dla grupy nie sprawdzono na żywo.

## Znane problemy (jeszcze niepoprawione)

* `koleo_edit_passenger`: imię dopasowuje się po początku, więc „Jan” może wskazać „Janina”. Sprawdź nazwisko w
  podglądzie przed potwierdzeniem. Imię z samych spacji może ujawnić w podglądzie pełne nazwisko.
* `koleo_show_ticket(view="ticket")`: przy nietypowym układzie strony zrzut może objąć więcej niż bilet, np. nagłówek z saldem.
* Przesiadki: pociąg o oznaczeniu innym niż „litery + numer” (np. S1 12345) może zostać pominięty w `legs`.
* `koleo_open_summary`: tuż przed przejściem dalej ponownie sprawdzane są tylko oferta i kwota, a limit `max_total_pln`
  można zmienić po starcie.
* `passenger_names` (także domyślne z preferencji) dopasowują się w zakupie po początku imienia, więc „Jan” może
  zaznaczyć „Janina”. Sprawdź pasażera w KOLEO przed płatnością.
* `koleo_choose_seat(mode="auto")` bez `request` bierze aktualne preferencje i jedną osobę, a nie wartości rozpoczętego
  zakupu. Przekazuj `request`.
* Jeśli w `passenger_names` podasz imię z nazwiskiem, `koleo_check_summary` i odczyt Podsumowania zwrócą je w całości.
* Wymiana: pasażera sprawdza się po imieniu jako fragmencie tekstu („Jan” pasuje do „Janina”), więc zobacz osobę w KOLEO.
* Wymiana: na pociągu bez rezerwacji miejsc klasa nie jest porównywana, a nowy bilet z przesiadką i dwiema rezerwacjami
  zostanie odrzucony.
