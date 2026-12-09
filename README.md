# Bielsko Weather

Darmowy, polskojęzyczny, lokalny panel pogodowy i środowiskowy dla Bielska-Białej. Łączy rzeczywiste pomiary IMGW-PIB, pomiary jakości powietrza GIOŚ, historię w SQLite oraz modelową prognozę Open-Meteo. Obserwacje i prognozy są zawsze rozdzielone i opisane źródłem, jednostką i czasem.

## Status produkcyjny

Repozytorium zawiera gotową konfigurację wdrożenia produkcyjnego na Mikrusie 2.1:
usługę systemd, Nginx, wydania oparte na dokładnym SHA, backup SQLite, monitoring
lokalny i GitHub Actions CD. **Aktywnacja na rzeczywistym serwerze nie została
jeszcze wykonana** — wymaga dostępu operatorskiego, wybrania subdomeny i
konfiguracji środowiska GitHub. Publiczny adres nie jest jeszcze potwierdzony.

Instrukcja aktywacji, wdrożeń, rollbacku i odtwarzania:
[docs/deployment.md](docs/deployment.md). Codzienna eksploatacja:
[docs/operations.md](docs/operations.md).

## Co działa

- Aktualne pomiary IMGW ze stacji synoptycznej 12600: temperatura, wilgotność, wiatr, ciśnienie i suma opadu.
- Oficjalne pomiary jakości powietrza GIOŚ z dwóch stacji w Bielsku-Białej: Kossak-Szczuckiej i Partyzantów.
- Oficjalny polski indeks jakości powietrza GIOŚ, kategoria, czas obliczenia, czynnik krytyczny i indeksy cząstkowe, jeśli GIOŚ je udostępnia.
- Czytelne karty stacji z pokryciem pomiarów, jednostkami, czasem uśredniania, aktualnością i stanami braku danych.
- Wybór wykresu jakości powietrza: PM2,5, PM10, NO2, O3, SO2 lub CO. Obie stacje są pokazywane na wspólnej skali tylko wtedy, gdy mierzą dany parametr.
- Historia pogody z ostatnich 24 godzin: temperatura, wilgotność, ciśnienie, zaobserwowane minimum i maksimum.
- Prognoza godzinowa na najbliższe 24 godziny oraz pięć lokalnych dni kalendarzowych, z ikonami nocnymi opartymi na wschodzie i zachodzie słońca.
- Automatyczne zbieranie danych niezależnie od ruchu na stronie: IMGW co około 10 minut, Open-Meteo i GIOŚ co około 30 minut.
- Odporność na częściowe awarie: brak jednego dostawcy, stacji, czujnika lub indeksu nie usuwa pozostałych danych.
- Lekkie endpointy `/healthz` i `/readyz` dla monitoringu.
- Responsywny, dostępny interfejs w trybie jasnym i ciemnym. Bez kont, reklam, analityki, śledzenia i JavaScriptu.

## Wymagania i uruchomienie

- Python 3.12 (`.python-version`)
- [uv](https://docs.astral.sh/uv/)

```bash
uv sync --locked --group dev
uv run uvicorn app.main:app --reload
```

Panel: <http://127.0.0.1:8000>. API: <http://127.0.0.1:8000/api/weather/current>.

Wdrożenie produkcyjne instaluje tylko zależności runtime i uruchamia zainstalowany
plik wykonywalny, bez niejawnej synchronizacji `uv`:

```bash
uv sync --locked --no-dev
.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 18080 --workers 1
```

Wydania produkcyjne są przygotowywane w osobnych katalogach i aktywowane przez
`/opt/bielsko-weather/current`; nie uruchamiaj `uv run` w usłudze produkcyjnej.
Konfiguracja, pierwsze wdrożenie i rollback: [docs/deployment.md](docs/deployment.md).
Backup, monitoring i diagnostyka: [docs/operations.md](docs/operations.md).

Baza domyślnie powstaje w `data/bielsko-weather.sqlite3`. Ścieżkę można zmienić przez `BIELSKO_WEATHER_DB_PATH`:

```bash
BIELSKO_WEATHER_DB_PATH=/var/lib/bielsko-weather/weather.sqlite3 \
  uv run uvicorn app.main:app
```

Katalog nadrzędny bazy musi być zapisywalny przez proces aplikacji. Aplikacja jest przewidziana dla **jednego procesu i jednej pętli zdarzeń**. Każdy dodatkowy worker miałby własny cache i własny kolektor, dlatego nie należy uruchamiać wielu workerów.

## API

- `GET /` — panel HTML. `?metric=temperature|humidity|pressure` wybiera wykres pogody, a `?aq=pm25|pm10|no2|o3|so2|co` wykres jakości powietrza. Nieprawidłowa wartość jest odrzucana kodem 400. Wybory są niezależne i zachowywane w linkach przełączników.
- `GET /api/weather/current` — najnowszy zaakceptowany pomiar IMGW.
- `GET /api/weather/history` — pomiary IMGW z poprzednich 24 godzin.
- `GET /api/weather/forecast` — znormalizowana prognoza Open-Meteo. `coverage` podaje dostępne i oczekiwane liczby godzin/dni, liczbę braków oraz `partial`/`complete`.
- `GET /api/air-quality/current` — obie stacje GIOŚ, metadane, oficjalny indeks, pomiary, jednostki, znaczniki czasu, aktualność i pokrycie.
- `GET /api/air-quality/history?pollutant=pm10` — ograniczone 24-godzinne serie dla obsługiwanego zanieczyszczenia. Domyślnie `pm10`; inne wartości są odrzucane kodem 400.
- `GET /healthz` — lekka liveness. Nie wykonuje żadnych zewnętrznych ani kosztownych operacji.
- `GET /readyz` — readiness. `200` oznacza aplikację gotową do obsługi ruchu; `503` oznacza brak inicjalizacji lub zatrzymany kolektor. Awaria dostawcy lub degradacja bazy daje `200` ze statusem `degraded`, aby nie wywoływać pętli restartów.

Odpowiedzi dynamiczne mają `Cache-Control: no-store`. Brak wartości to `null`, nie zero. API zachowuje dotychczasowe pola pogodowe; doszły m.in. `coverage`, `storage`, `units`, `interval`, `status` i informacje o źródle.

### Znaczenie statusów

- Pogoda: `fresh` (pomiar nie starszy niż 90 minut), `stale` (po nieudanym odświeżeniu lub po przekroczeniu progu) i `unavailable` (brak poprawnego pomiaru).
- Jakość powietrza: `fresh`/`stale`/`unavailable` dla każdego kanału oraz `no_index` dla oficjalnego „Brak indeksu”. Indeks może być niedostępny mimo poprawnych stężeń; nie jest wtedy odtwarzany z pomiarów.
- Prognoza: `fresh`/`stale`/`unavailable`. Wyczerpana prognoza nie jest prezentowana jako przyszła. `coverage.partial` oznacza, że w obrębie obiecanego horyzontu brakuje części z 24 przyszłych godzin lub 5 lokalnych dni; `coverage.complete` wymaga pełnych obu serii. Późniejsze wpisy spoza horyzontu nie zastępują brakujących wcześniejszych. Czas pobrania pozostaje widoczny.
- Historia: `coverage.status` to `empty`/`partial`/`complete`, a `storage.status` odróżnia poprawny pusty odczyt od awarii bazy. W `/api/air-quality/current` pokrycie stacji ma osobne wartości `unavailable`/`partial`/`complete`.

## Źródła i znaczniki czasu

Szczegóły kontraktów, mapowań czujników i weryfikacji live opisuje [docs/data-sources.md](docs/data-sources.md).

- IMGW: stacja 12600 Bielsko-Biała. Czas pomiaru jest interpretowany jako UTC; interfejs pokazuje czas lokalny `Europe/Warsaw`.
- Open-Meteo: stała lokalizacja Bielsko-Biała, centrum (`49.8224, 19.0435`). Godziny są jednoznacznymi znacznikami UTC, dni są lokalnymi datami kalendarzowymi, a wschód/zachód słońca to rzeczywiste znaczniki UTC.
- GIOŚ: bieżące pomiary są podawane w czasie lokalnym. Znacznik godziny opisuje **koniec** 60-minutowego okresu uśredniania (`19:00–20:00`). Wartości są normalizowane do UTC, a oryginalny `source_timestamp` jest zachowany.
- W godzinie zmiany czasu GIOŚ podaje czas lokalny bez offsetu. Godziny nieistniejące i powtórzone są pomijane, zamiast zgadywania. Może to zostawić widoczną lukę raz w roku.
- Wszystkie stężenia GIOŚ, w tym CO, są przechowywane i prezentowane w `µg/m³`. Aplikacja nie przelicza CO na `mg/m³`.

### Stacje i mierzone parametry

| Stacja | Id | Typ | Automatyczne kanały godzinowe |
| --- | ---: | --- | --- |
| Kossak-Szczuckiej | 789 | tło miejskie | PM10, NO2, O3, SO2 |
| Partyzantów | 10158 | stacja komunikacyjna | PM2,5, PM10, NO2, CO |

Mapowanie jest stałe i zweryfikowane. Aplikacja nie pobiera metadanych wszystkich stacji kraju i nie wyszukuje stacji położonych blisko użytkownika. Zmiana kanału w GIOŚ jest widoczna jako niedostępny kanał; sposób aktualizacji mapowania opisuje dokument źródeł.

## Zbieranie, cache i historia

- IMGW jest odpytywane najwyżej raz na 10 minut, Open-Meteo i GIOŚ raz na 30 minut. Każdy dostawca ma niezależną pętlę, własny budżet i własne znaczniki ostatniej próby oraz ostatniego sukcesu.
- Kolektor startuje od razu, także bez odwiedzin. Żądania HTTP mają limity czasu, rozmiaru i przekierowań; 429 respektuje `Retry-After` w granicach bezpieczeństwa.
- Normalne zużycie: około 144 żądań IMGW, 48 Open-Meteo i 480 GIOŚ na dobę (8 kanałów + 2 indeksy co 30 minut). Strony metadanych GIOŚ nie są pobierane w czasie działania. Przy nieoczekiwanej paginacji liczba żądań GIOŚ jest ograniczona do maksymalnie 1248 na dobę.
- Czytanie panelu i API nie wykonuje żądań do dostawców i nie czeka na ich blokady. Podczas trwającego odświeżania nadal serwowany jest poprzedni spójny snapshot.
- GIOŚ przy pierwszym pobraniu dostarcza około trzech dni danych, więc wykres 24-godzinny jest użyteczny od razu, bez czekania dobę.
- Obserwacje IMGW trafiają do tabeli `observations`, a jakość powietrza do `air_quality_observations`. Klucz GIOŚ obejmuje stację, kanał i czas obserwacji.
- Numeryczna poprawka z nowszym czasem pobrania zastępuje wartość i zdejmuje unieważnienie. Starsze pobranie nie nadpisuje nowszego. Jawny `null` dla godziny starszej niż dwie godziny oznacza unieważnienie istniejącego wpisu; `null` dla bieżącej godziny jest ignorowany. Błąd żądania nigdy nie usuwa historii.
- Unieważnienie obowiązuje w pamięci nawet wtedy, gdy zapis do bazy się nie powiedzie; historia nie pokazuje wtedy unieważnionej wartości, a zapis jest ponawiany przy kolejnym udanym cyklu GIOŚ. Po restarcie procesu unieważnienie, którego nie udało się zapisać, nie jest trwałe — stary wpis może wrócić do najbliższego odświeżenia. To świadoma granica bez dziennika transakcji.
- Po restarcie odtwarzane są ostatnie pomiary z bazy. Oficjalny indeks GIOŚ nie jest zapisywany; po restarcie jest niedostępny do pierwszego udanego odświeżenia i nie jest rekonstruowany ze stężeń.
- Inicjalizacja schematu jest addytywna i idempotentna. Aplikacja nie usuwa ani nie migruje destrukcyjnie istniejącej bazy.
- Pogoda i jakość powietrza współdzielą jedną bazę SQLite w typowej konfiguracji. Baza używa WAL, `busy_timeout = 5 s` i krótkich połączeń; współbieżne zapisy obu providerów i odczyty historii są pokryte testami na prawdziwym pliku. Przy typowym ruchu przybywa około 9 tys. wierszy pogody i 70 tys. wierszy jakości powietrza rocznie; bez retencji odpowiada to kilkunastu megabajtom rocznie. Szczegóły backupu i wzrostu: [docs/operations.md](docs/operations.md).

## Bezpieczeństwo i prywatność

- Brak kont, reklam, analityki i śledzenia. Przeglądarka ładuje wyłącznie zasoby z tego serwera i nie wykonuje żądań do IMGW, Open-Meteo ani GIOŚ.
- Adresy dostawców są stałe; nie ma dowolnych żądań wychodzących ani publicznych endpointów zapisu.
- Zapytania SQL są parametryzowane, a dane dostawców traktowane jako niezaufane. Błędy wewnętrzne nie są ujawniane w HTML/API.
- Nagłówki bezpieczeństwa obejmują m.in. restrykcyjny CSP bez inline script/style, `nosniff`, `no-referrer`, `DENY` dla ramek oraz `base-uri`/`form-action`.
- Zależności są zablokowane w `uv.lock`. Lokalny `pip-audit` nie zgłosił znanych podatności 9 grudnia 2026.

## Sprawdzenia

```bash
uv sync --locked --group dev
uv run ruff check .
uv run ruff format --check .
uv run pytest
shellcheck -x deploy/scripts/*.sh
```

Testy są deterministyczne: używają tymczasowych baz, wstrzykiwanych zegarów, kontrolowanych zadań asynchronicznych, atrap HTTP i zapisanych odpowiedzi dostawców. Nie usypiają i nie łączą się z publicznymi API. Testy infrastruktury używają prawdziwych tymczasowych katalogów i SQLite; `nginx -t` oraz `systemd-analyze verify` są uruchamiane, gdy narzędzia są dostępne. CI w GitHub Actions uruchamia te same polecenia na Pythonie 3.12.

Opcjonalny audyt zależności:

```bash
uvx --from pip-audit pip-audit
```

## Testy manualne

Po uruchomieniu aplikacji:

1. Otwórz <http://127.0.0.1:8000/> i sprawdź aktualny pomiar IMGW: dużą temperaturę, stan, czas pomiaru i pobrania, kafelki oraz źródło.
2. Sprawdź sekcję jakości powietrza: dwie stacje, typ stacji, oficjalny indeks z kategorią i czasem obliczenia, wartości z jednostkami, okresy uśredniania, aktualność, stany braku danych i informację o nieobsługiwanych parametrach. Upewnij się, że brak pomiaru nie jest pokazany jako zero.
3. Przełącz wykres jakości powietrza między PM2,5, PM10, NO2, O3, SO2 i CO. Sprawdź wspólną skalę, dwie różne linie, legendę, przerwy w danych i tabelę dokładnych wartości.
4. Sprawdź historię pogody: przełącz temperature/wilgotność/ciśnienie, min./maks., etykiety osi i komunikat o pokryciu.
5. Sprawdź prognozę: 24 godziny, pięć dni, ikony nocne, prawdopodobieństwo opadu, wschód/zachód i etykietę „prognoza modelowa”. Nie może ona wyglądać jak pomiar IMGW. Przy brakujących godzinach lub dniach w obrębie horyzontu musi pojawić się „Prognoza częściowa” z rzeczywistą liczbą dostępnych pozycji, a nie fałszywe „pełne pokrycie”.
6. Porównaj dane z API:

   ```bash
   curl -s http://127.0.0.1:8000/api/weather/current | python3 -m json.tool --no-ensure-ascii
   curl -s http://127.0.0.1:8000/api/air-quality/current | python3 -m json.tool --no-ensure-ascii
   curl -s 'http://127.0.0.1:8000/api/air-quality/history?pollutant=pm10' | python3 -m json.tool --no-ensure-ascii
   curl -s http://127.0.0.1:8000/healthz
   curl -s http://127.0.0.1:8000/readyz
   ```

7. Sprawdź cache: dwa odświeżenia w krótkim odstępie nie powinny zwiększać liczby pobrań; po restarcie historia i ostatnie pomiary pozostają, a indeks GIOŚ wraca po pierwszym odświeżeniu.
8. Zostaw aplikację na ponad 30 minut bez odwiedzin. Powinny pojawić się nowe pomiary GIOŚ i prognoza; panel nadal działa po restarcie.
9. Sprawdź responsywność przy 360 px, 768 px i szerokości desktopowej, w trybie jasnym i ciemnym, przy powiększeniu tekstu do 200%: brak poziomego przewijania, czytelne wykresy i tabele, widoczny focus klawiatury, stany opisane tekstem, nie tylko kolorem.
10. Sprawdź DevTools → Network: strona ładuje tylko własne `/static/...`; nie ma JavaScriptu ani żądań do dostawców. Sprawdź, że CSP nie zgłasza naruszeń.
11. Stany `stale`/`unavailable`, awarie pojedynczych kanałów i bazy są pokryte testami. Opcjonalnie sprawdź je ręcznie, odcinając dostęp do źródła lub wskazując bazę w katalogu bez prawa zapisu.

## Znane ograniczenia

- Mapowanie stacji i czujników jest stałe; zmiana po stronie GIOŚ wymaga świadomej aktualizacji kodu i testów.
- Nie istnieje archiwum długoterminowe, retencja, zakresy dowolne ani forecast jakości powietrza.
- Aplikacja nie oblicza własnego indeksu miejskiego i nie porównuje stężeń godzinowych z normami rocznymi lub dobowymi jako „przekroczenia”.
- Godziny niejednoznaczne przy zmianie czasu są pomijane; nie są zgadywane ani scalane.
- Indeks GIOŚ nie jest trwały między restartami.
- Unieważnienie GIOŚ, którego nie udało się zapisać przed restartem, nie jest trwałe; szczegóły w sekcji o zbieraniu i w [docs/operations.md](docs/operations.md).
- Panel jest publiczny i nie ma uwierzytelniania; jest przeznaczony do odczytu.
- Aktywnacja produkcyjna (serwer Mikrus, subdomena, sekrety GitHub) jest opisana w
  [docs/deployment.md](docs/deployment.md) i nie została jeszcze wykonana.
- Zewnętrzny monitoring uptime jest opcjonalny; aplikacja działa bez niego. Lokalny
  healthcheck i systemd obsługują podstawowe awarie procesu.
