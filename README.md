# Bielsko Weather

Darmowy, polskojęzyczny panel pogodowy dla Bielska-Białej. Łączy rzeczywiste pomiary ze stacji synoptycznej IMGW-PIB nr 12600 z modelową prognozą Open-Meteo. Pomiary, historia i prognoza są zawsze rozdzielone i opisane źródłem oraz czasem.

## Co działa

- Aktualne pomiary IMGW: temperatura, wilgotność względna, prędkość i kierunek wiatru, ciśnienie oraz suma opadu. Brakujące lub błędne pomiary opcjonalne nie unieważniają temperatury.
- Historia ostatnich 24 godzin w SQLite z wykresem temperatury, wilgotności i ciśnienia. Minimum i maksimum są oznaczone jako zaobserwowane, a przerwy w danych pozostają widoczne.
- Prognoza godzinowa na najbliższe 24 godziny oraz pięć lokalnych dni kalendarzowych (z dzisiejszym): temperatura, prawdopodobieństwo opadu, ikony, wschód i zachód słońca.
- Automatyczne zbieranie obserwacji co około 10 minut, niezależnie od ruchu na stronie. Ostatni pomiar jest odtwarzany po restarcie.
- Współdzielone cache IMGW i Open-Meteo, ochrona przed równoległymi odświeżeniami i zachowanie ostatnich poprawnych danych po awarii.
- Responsywny, dostępny interfejs w trybie jasnym i ciemnym. Bez kont, reklam, analityki, śledzenia i JavaScriptu.

## Wymagania i uruchomienie

- Python 3.12 (`.python-version`)
- [uv](https://docs.astral.sh/uv/)

```bash
uv sync --locked --group dev
uv run uvicorn app.main:app --reload
```

Panel: <http://127.0.0.1:8000>. API: <http://127.0.0.1:8000/api/weather/current>.

Baza domyślnie powstaje w `data/bielsko-weather.sqlite3`. Ścieżkę można zmienić przez `BIELSKO_WEATHER_DB_PATH`:

```bash
BIELSKO_WEATHER_DB_PATH=/var/lib/bielsko-weather/weather.sqlite3 \
  uv run uvicorn app.main:app
```

Aplikacja jest przewidziana dla **jednego procesu i jednej pętli zdarzeń**. Każdy dodatkowy worker miałby własny cache i własny kolektor, dlatego nie należy uruchamiać wielu workerów.

## API

- `GET /` — panel HTML. Wykres historii można przełączyć przez `?metric=temperature`, `?metric=humidity` lub `?metric=pressure`; inna wartość jest odrzucana kodem 400.
- `GET /api/weather/current` — najnowszy zaakceptowany pomiar IMGW.
- `GET /api/weather/history` — pomiary z poprzednich 24 godzin zegarowych.
- `GET /api/weather/forecast` — znormalizowana prognoza Open-Meteo.

Odpowiedzi dynamiczne mają `Cache-Control: no-store`. Pola obecne wcześniej w `/api/weather/current` pozostają bez zmian; doszły `relative_humidity_pct`, `wind_speed_kmh`, `wind_direction_deg`, `wind_direction_compass`, `wind_direction_label`, `pressure_hpa`, `precipitation_mm` i `units`. Brak wartości to `null`, nie zero.

`status` w `/api/weather/current` ma znaczenie `fresh` (pomiar nie starszy niż 90 minut), `stale` (po nieudanym odświeżeniu, po odpowiedzi starszej niż zaakceptowana albo po przekroczeniu 90 minut) i `unavailable` (brak poprawnego pomiaru). `fetched_at` to czas ostatniego **zaakceptowanego** pobrania, a nie ostatniej próby.

`/api/weather/history` zwraca granice okna w UTC, uporządkowane pomiary, źródło, jednostki oraz `coverage` (status `empty`/`partial`/`complete`, liczbę pomiarów, pierwszy i ostatni pomiar, luki i informację o brakującym początku lub końcu okna). Oczekiwana kadencja to 60 minut, a przerwa większa niż 90 minut jest traktowana jako luka. Historia jest ograniczona do 24 godzin; nie ma API dowolnych zakresów.

`/api/weather/forecast` zwraca stałą lokalizację, źródło i licencję, status `fresh`/`stale`/`unavailable`, czas pobrania, próg `stale_after`, godzinowe `valid_at` w UTC, dzienne daty lokalne oraz ustandaryzowane warunki. Open-Meteo nie podaje czasu inicjalizacji modelu, więc API nie tworzy takiego pola.

## Zbieranie, cache i historia

- IMGW jest odpytywane najwyżej raz na 10 minut. Kolektor działa od startu aplikacji, także bez odwiedzin, i wykonuje pierwszą próbę od razu. Żądania HTTP korzystają z tego samego limitu i tej samej blokady, więc ruch na stronie nie zwiększa liczby pobrań.
- Prognoza jest odświeżana najwyżej raz na 30 minut. Cache jest niezależny od IMGW, współdzielony przez odwiedzających, a nieudane próby są ograniczane tym samym interwałem. Po błędzie, w tym HTTP 429, ostatnia poprawna prognoza pozostaje widoczna jako `stale`; po dwóch godzinach bez sukcesu również jest oznaczana jako nieaktualna.
- Normalne zużycie to około 144 żądań IMGW i 48 żądań Open-Meteo na dobę. Awaria jednego dostawcy nie wyłącza drugiego.
- Obserwacje są zapisywane w SQLite (standardowa biblioteka Pythona) jako liczby całkowite mikrosekund epoki UTC. Klucz to stacja + czas pomiaru. Powtórne pobranie tego samego pomiaru nie tworzy duplikatu.
- Poprawka z tym samym czasem pomiaru zastępuje **cały** zapis wartościami z najnowszego poprawnego pobrania; pola nie są łączone między wersjami. Starsze pobranie nie nadpisuje nowszego. Starsza, ale poprawna obserwacja może uzupełnić historię, nigdy nie zastępuje jednak aktualnego pomiaru.
- Po restarcie najnowszy zapis jest odtwarzany z bazy, a historia pozostaje dostępna. Baza tworzy się idempotentnie; nie ma migracji ani automatycznego usuwania danych. Przy nominalnym ruchu to około 24–25 wierszy na dobę (ok. 9 tys. rocznie); 144 to liczba prób pobrania, a nie wierszy. Retencja nie jest potrzebna. Aby wyczyścić historię, zatrzymaj aplikację i usuń plik bazy wraz z plikami `-wal`/`-shm`.
- Nowa instalacja zaczyna z pustą historią. Aplikacja nie importuje archiwów IMGW i nie wypełnia historii danymi demonstracyjnymi ani prognozami.

## Źródła, jednostki i ograniczenia

### IMGW-PIB

- Stacja synoptyczna **12600 Bielsko-Biała**, wysokość 396 m n.p.m.
- Endpoint (stały): <https://danepubliczne.imgw.pl/api/data/synop/id/12600>
- Dokumentacja: <https://danepubliczne.imgw.pl/pl/apiinfo>
- Jednostki: temperatura °C, wilgotność %, wiatr m/s zamieniany na km/h, kierunek °, ciśnienie hPa, suma opadu mm.
- `data_pomiaru` i `godzina_pomiaru` są interpretowane jako UTC. Dokumentacja nie deklaruje strefy wprost; przyjęto konwencję SYNOP i potwierdzono empirycznie, że publikacja następuje zwykle około 15 minut po pełnej godzinie UTC. Interfejs prezentuje czas w `Europe/Warsaw`, a `observed_at` w API ma jawny offset.
- `predkosc_wiatru` jest podawana w m/s. Publiczne API nie dokumentuje okresu uśredniania, więc wartość jest opisana jako pomiar wiatru, a nie poryw.
- Pole `cisnienie` nie ma potwierdzonego poziomu odniesienia w publicznym API. Interfejs nie twierdzi, że jest to ciśnienie na poziomie morza, i pokazuje zastrzeżenie „poziom odniesienia nieokreślony”.
- Okres akumulacji `suma_opadu` nie jest jednoznacznie udokumentowany. Wartość jest prezentowana jako „suma z pomiaru · okres nieokreślony”; nie służy do wnioskowania, że w danej chwili pada.
- Kierunek wiatru 0–360° jest mapowany na 16-punktową różę wiatrów; 360° oznacza północ. Wartości spoza zakresu są odrzucane.
- Każde opcjonalne pole jest walidowane niezależnie. Wartości nieliczbowe, nieskończone i spoza przyjętych zakresów stają się `null`; temperatura i identyfikator stacji są wymagane. Znaczniki czasu przekraczające bieżący czas o więcej niż 10 minut są odrzucane; regresywna odpowiedź nie zastępuje nowszego pomiaru, ale może uzupełnić historię.
- Wymagana atrybucja: „Źródłem pochodzenia danych jest Instytut Meteorologii i Gospodarki Wodnej – Państwowy Instytut Badawczy.” Ponieważ dane są normalizowane, interfejs zawiera też: „Dane Instytutu Meteorologii i Gospodarki Wodnej – Państwowego Instytutu Badawczego zostały przetworzone.”
- Dane IMGW są bezpłatne do celów prywatnych; dane o wysokiej wartości mają szersze zasady ponownego wykorzystania. Komercyjne użycie poza tym zakresem może wymagać umowy z IMGW-PIB. Szczegóły: [regulamin](https://danepubliczne.imgw.pl/pl/regulations).

### Open-Meteo

- Stała lokalizacja: **Bielsko-Biała, centrum**, `49.8224° N, 19.0435° E`. Open-Meteo może użyć najbliższego oczka siatki; parametry zapytania są stałe i nie pochodzą od użytkownika.
- Endpoint: <https://api.open-meteo.com/v1/forecast>
- Dokumentacja: <https://open-meteo.com/en/docs>
- Warunki i limity: <https://open-meteo.com/en/pricing>
- Pobierane są tylko potrzebne zmienne: temperatura, prawdopodobieństwo opadu i kod pogody godzinowo oraz temperatura min./maks., kod pogody, maksymalne prawdopodobieństwo opadu, wschód i zachód słońca dziennie.
- Zapytanie używa `timeformat=unixtime` i `timezone=Europe/Warsaw`. Godziny są przechowywane i zwracane jako jednoznaczne znaczniki UTC; daty dzienne są lokalnymi datami kalendarzowymi. Przejścia czasu letniego/zimowego są obsługiwane przez rzeczywiste znaczniki czasu, bez deduplikowania powtórzonych godzin lokalnych.
- Kody WMO są mapowane na polskie opisy i lokalne ikony. Nieznany kod degraduje się do „Nieznane warunki”, a brak wartości do „Brak danych”.
- Prognoza jest danymi modelowymi, nie pomiarem IMGW. Czas pobrania jest przechowywany osobno od czasu ważności godzin; nie znamy czasu inicjalizacji modelu i nie jest on prezentowany.
- Dane Open-Meteo są udostępniane na licencji [CC BY 4.0](https://open-meteo.com/en/license). Wersja darmowa jest przeznaczona do użytku niekomercyjnego; aplikacja nie wyświetla reklam ani nie pobiera opłat.

## Prywatność

Brak kont, reklam, analityki i śledzenia. Przeglądarka ładuje wyłącznie zasoby z tego serwera i nie wykonuje żadnych żądań do IMGW ani Open-Meteo. Dane zewnętrzne pobiera wyłącznie backend.

## Sprawdzenia

```bash
uv sync --locked --group dev
uv run ruff check .
uv run ruff format --check .
uv run pytest
```

Testy są deterministyczne: używają tymczasowych baz, wstrzykiwanych zegarów i atrap HTTP; nie usypiają i nie łączą się z publicznymi API. CI w GitHub Actions uruchamia te same polecenia na Pythonie 3.12.

## Testy manualne

Po uruchomieniu aplikacji:

1. Otwórz <http://127.0.0.1:8000/> i sprawdź aktualny pomiar: dużą temperaturę, stan (`Aktualne` / `Nieaktualne` / `Niedostępne`), czas pomiaru i pobrania, cztery kafelki oraz źródło IMGW.
2. Sprawdź sekcję historii: przełącz temperaturę/wilgotność/ciśnienie, min./maks., etykiety osi, czas lokalny, braki danych i komunikat o pokryciu. Na nowej instalacji powinien być komunikat o zbieraniu historii.
3. Sprawdź prognozę: 24 godziny, pięć dni, ikony, prawdopodobieństwo opadu, wspólną skalę temperatur, wschód/zachód i etykietę „prognoza modelowa”. Nie może ona wyglądać jak pomiar IMGW.
4. Porównaj dane z API:

   ```bash
   curl -s http://127.0.0.1:8000/api/weather/current | python3 -m json.tool --no-ensure-ascii
   curl -s http://127.0.0.1:8000/api/weather/history | python3 -m json.tool --no-ensure-ascii
   curl -s http://127.0.0.1:8000/api/weather/forecast | python3 -m json.tool --no-ensure-ascii
   ```

   Sprawdź `observed_at` z offsetem, `fetched_at`/`retrieved_at` w UTC, `status`, puste wartości jako `null` oraz źródła i jednostki.
5. Sprawdź cache: dwa żądania IMGW w ciągu 10 minut powinny mieć ten sam `fetched_at`; prognoza w ciągu 30 minut ten sam `retrieved_at`. Restart procesu nie usuwa historii, ale opróżnia cache prognozy.
6. Zostaw aplikację na ponad 10 minut bez odwiedzin. W bazie/historii powinny pojawić się nowe obserwacje; po restarcie panel nadal je pokazuje.
7. Sprawdź responsywność przy 360 px, 768 px i szerokości desktopowej: brak poziomego przewijania strony, wygodne kafelki, przewijany pasek godzinowy, tryb jasny i ciemny, powiększenie 200%, widoczny focus klawiatury i statusy opisane tekstem, nie tylko kolorem.
8. Sprawdź prywatność w DevTools → Network: strona ładuje tylko własne `/static/...`; nie ma JavaScriptu ani żądań do IMGW/Open-Meteo z przeglądarki.
9. Stany `stale`/`unavailable` i awarie dostawców są pokryte testami. Opcjonalnie można sprawdzić je ręcznie, odcinając dostęp do odpowiedniego źródła; panel powinien zachować ostatnie poprawne dane i nie ujawniać szczegółów błędu.
