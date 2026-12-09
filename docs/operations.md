# Operacje i gotowość do Milestone 4

Ten dokument opisuje wymagania uruchomieniowe, sygnały diagnostyczne i przekazanie
do wdrożenia. Konfiguracja produkcyjna (systemd, reverse proxy, HTTPS, DNS) należy
do Milestone 4.

## Uruchomienie

Wersja deweloperska:

```bash
uv sync --locked --group dev
uv run uvicorn app.main:app --reload
```

Wersja produkcyjna instaluje wyłącznie zależności runtime. `uv sync --locked`
domyślnie dołącza grupę deweloperską, dlatego w produkcji użyj `--no-dev`:

```bash
uv sync --locked --no-dev
BIELSKO_WEATHER_DB_PATH=/var/lib/bielsko-weather/weather.sqlite3 \
  .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Nie uruchamiaj `uv run` w produkcji: może on wykonać niejawną synchronizację
środowiska. Uruchamiaj **jeden proces** i **jednego workera**. Cache, kolektory i
limity dostawców są procesowe; dodatkowe workery miałyby własne kolektory i
podwoiłyby ruch do dostawców.

- Proces nie wymaga uprawnień roota. Użytkownik usługi musi mieć prawo zapisu do
  katalogu bazy; katalog jest tworzony przy inicjalizacji, jeśli rodzic jest
  zapisywalny.
- Aplikacja nie wymaga zapisu do katalogu źródeł, jeśli ustawiono zewnętrzny
  `BIELSKO_WEATHER_DB_PATH`.
- Po starcie kolektory wykonują pierwszą próbę od razu. Przez krótki czas panel
  może pokazywać uczciwy stan `unavailable` lub dane odtworzone z bazy.
- Baza i pliki `-wal`/`-shm` są ignorowane przez Git.

## Health endpoints

### `GET /healthz`

- Liveness procesu.
- Brak żądań do dostawców i kosztownych operacji.
- Odpowiedź: `{"status":"ok"}`, zawsze `200`, gdy proces obsługuje żądania.

### `GET /readyz`

- `200` — aplikacja została zainicjalizowana i wszystkie trzy pętle kolektora
  działają.
- `200` ze statusem `degraded` — aplikacja działa, ale storage jest częściowo
  niedostępny lub dostawca jest w stanie `unavailable`/`degraded`. To celowe:
  awaria zewnętrznego API nie powinna powodować restartów.
- `503` ze statusem `not_ready` — brak inicjalizacji lub zatrzymana/obumarła pętla
  kolektora.
- Odpowiedź zawiera wyłącznie minimalne statusy: aplikacja, kolektor, storage i
  dostawcy. Nie zawiera ścieżek, sekretów, wyjątków ani surowych odpowiedzi.

### Co oznaczają poszczególne sygnały

| Pytanie | Sygnał |
| --- | --- |
| Czy proces żyje? | `/healthz`, kod HTTP i `status` |
| Czy aplikacja jest gotowa do ruchu? | `/readyz`, `checks.application` i `checks.collector` |
| Czy pętle kolektora działają? | `/readyz`, `checks.collector` (`running`/`stopped`) |
| Czy provider ostatnio odpowiedział? | `/readyz`, `checks.providers`; publiczne API, pola `last_attempt_at`/`last_success_at`/`retrieved_at`/`fetched_at` |
| Czy dane są świeże? | publiczne API, `status` i wiek `observed_at`/`calculated_at`, nie sam `providers` |
| Czy zapis/odczyt bazy działa? | `/readyz`, `checks.storage`; `storage.status` w `/api/weather/history`, `/api/air-quality/history` i `/api/air-quality/current` |
| Czy prognoza ma pełne pokrycie? | `/api/weather/forecast`, `coverage`; UI, etykieta pokrycia |

`providers` w `/readyz` opisuje **ostatnią próbę i wynik pobrania**, a nie wiek
danych. Udane pobranie starego pomiaru nadal może dać `status: stale` w API i
panelu. Odwrotnie, `providers: degraded` nie oznacza, że panel jest niedostępny —
starsze dane pozostają widoczne i oznaczone.

### Monitoring dla M4

Zalecane, lekkie sygnały:

1. Liveness: `GET /healthz` co minutę.
2. Readiness: `GET /readyz`; alarm na `503` lub dowolny wpis
   `checks.collector[...] != running`. `degraded` traktuj jako ostrzeżenie, nie
   jako powód restartu.
3. Postęp i świeżość danych przez publiczne, lokalne API:
   - `GET /api/weather/current` — `observed_at`, `fetched_at`, `status`;
   - `GET /api/weather/forecast` — `retrieved_at`, `stale_after`, `status`,
     `coverage.complete`/`coverage.partial`;
   - `GET /api/air-quality/current` — `last_attempt_at`, `last_success_at`,
     `storage.status`, a dla każdego kanału `observed_at`, `last_attempt_at`,
     `last_success_at` i `status`;
   - `GET /api/air-quality/history?pollutant=pm10` — `storage.status` i
     `coverage.status`.
4. Alarmy progowe ustalaj na podstawie wieku danych i statusu, nie na podstawie
   samego kodu `/readyz`.

Wszystkie powyższe wywołania są lokalne: nie wykonują żądań do IMGW, Open-Meteo
ani GIOŚ i nie czekają na trwające odświeżanie.

### Logowanie

Logi są przeznaczone dla systemd/journald lub prostego pliku:

- start i zatrzymanie aplikacji oraz kolektorów;
- wynik odświeżenia dostawcy, bez logowania każdego pomiaru;
- przejście storage w stan niedostępny i powrót;
- błędy walidacji odpowiedzi z licznikiem odrzuconych rekordów;
- HTTP 429 z informacją o `Retry-After`;
- nieoczekiwane zakończenie pętli dostawcy.

Zdrowy cykl odświeżenia nie emituje osobnego logu postępu. **Brak nowych logów
podczas poprawnej pracy nie jest dowodem zablokowania aplikacji.** Postęp sprawdzaj
przez `/readyz` i znaczniki czasu w API. Podczas dłuższej awarii powtarzające się
błędy storage są logowane bez pełnego tracebacku po pierwszym wystąpieniu, aby
uniknąć zalewu logów.

Kolektor nie restartuje automatycznie zakończonej pętli. Nieoczekiwane zakończenie
jest logowane, `checks.collector` pokazuje `stopped`, a `/readyz` zwraca `503`.
Obsługą takiego stanu jest restart procesu przez nadzorcę (M4), nie wewnętrzna
pętla samonaprawiania.

## SQLite: współdzielenie, wzrost, backup i odtwarzanie

Baza zawiera:

- `observations` — pomiary IMGW, około 24 wiersze/dobę (ok. 9 tys./rok);
- `air_quality_observations` — 8 kanałów GIOŚ, około 192 wiersze/dobę
  (ok. 70 tys./rok).

Pogoda i jakość powietrza korzystają z tej samej bazy w normalnej konfiguracji.
Każdy zapis i odczyt używa krótkiego połączenia SQLite, WAL, `busy_timeout = 5 s`
i `synchronous = NORMAL`. Współbieżne zapisy pogody i GIOŚ oraz odczyty historii są
pokryte testami na prawdziwym pliku SQLite. Schema jest addytywna i idempotentna;
aplikacja nie usuwa ani nie migruje destrukcyjnie istniejącej bazy.

Rząd wielkości: kilkanaście megabajtów rocznie wraz z indeksami, bez automatycznej
retencji. Aplikacja nie usuwa danych.

### GIOŚ: korekty i unieważnienia przy awarii zapisu

- Numeryczna poprawka z nowszym czasem pobrania zastępuje wartość i zdejmuje
  unieważnienie.
- Starsze pobranie nie nadpisuje nowszego.
- Jawny `null` dla godziny starszej niż dwie godziny oznacza unieważnienie
  istniejącego wpisu; `null` dla bieżącej godziny jest ignorowany.
- Jeśli zapis unieważnienia się nie powiedzie, unieważnienie nadal obowiązuje w
  pamięci i w odpowiedziach historii do końca życia procesu. Jest ponawiane przy
  kolejnym udanym cyklu pobrania GIOŚ. Zbiór oczekujących wpisów jest ograniczony
  do okna około trzech dni, odpowiadającego serii GIOŚ; starsze wpisy są odrzucane.
- Po restarcie procesu unieważnienie, którego nie udało się zapisać, nie jest
  trwałe. Stary wpis może wrócić z bazy do najbliższego udanego odświeżenia GIOŚ;
  jest to świadoma granica mechanizmu bez dziennika transakcji. Nie traktuj
  pamięci procesu jako trwałego gwaranta unieważnień.
- Historia filtruje unieważnienia oczekujące na zapis już w trakcie cyklu, więc
  w czasie awarii bazy nie pokazuje wartości, o których wiadomo, że są
  nieaktualne. Publikacja pomiarów i indeksów pozostaje atomowa i czeka na
  zakończenie cyklu.

### Backup

Nie kopiuj wyłącznie aktywnego pliku `.sqlite3`, ignorując `-wal` i `-shm`.
Preferuj mechanizm SQLite:

```bash
sqlite3 /var/lib/bielsko-weather/weather.sqlite3 \
  ".backup '/var/backups/bielsko-weather-$(date +%F).sqlite3'"
```

lub, dla spójnej kopii niezależnej od WAL:

```bash
sqlite3 /var/lib/bielsko-weather/weather.sqlite3 \
  "VACUUM INTO '/var/backups/bielsko-weather-$(date +%F).sqlite3'"
```

Backup wykonuj jako użytkownik mający prawo odczytu bazy i katalogu docelowego.
Sprawdź kopię przez `PRAGMA integrity_check`.

### Odtwarzanie

1. Zatrzymaj usługę.
2. Zachowaj bieżący plik bazy i pliki `-wal`/`-shm` na wypadek rollbacku.
3. Podmień bazę na kopię.
4. Usuń osierocone `-wal`/`-shm` należące do starej bazy (jeśli istnieją).
5. Uruchom usługę i sprawdź `/readyz`, historię oraz logi.

Rollback aplikacji: poprzednia wersja korzysta z tych samych tabel IMGW; tabela
jakości powietrza jest addytywna. Przed rollbackiem wykonaj backup.

## Zasoby i wyniki pomiarów

Pomiar lokalny na deterministycznych danych demonstracyjnych (jeden proces,
6 równoległych klientów, 30 serii na endpoint):

| Endpoint | p50 | p95 | Rozmiar odpowiedzi |
| --- | ---: | ---: | ---: |
| `/` | 76 ms | 86 ms | ok. 71 kB |
| `/api/weather/current` | 11 ms | 13 ms | 648 B |
| `/api/weather/history` | 29 ms | 34 ms | ok. 8,5 kB |
| `/api/weather/forecast` | 12 ms | 13 ms | ok. 6,1 kB |
| `/api/air-quality/current` | 12 ms | 13 ms | ok. 7,3 kB |
| `/api/air-quality/history` | 49 ms | 55 ms | ok. 8,4 kB |

- Pomiar obejmuje lokalny serwer HTTP, bez kompresji, HTTPS i zimnego startu.
- Wartości to mediana trzech przebiegów. Baseline przed refaktoryzacją dał odpowiednio 78/11/30/12/12/50 ms i RSS około 69 MB; nie zaobserwowano istotnego regresu.
- Środowisko: Linux, 4 vCPU, Python 3.12.14, Uvicorn. RSS procesu w tym wariancie: około 71 MB; wynik obejmuje interpreter, framework i klienta pomiarowego, więc nie jest bezpośrednio porównywalny z samym `ps` usługi produkcyjnej.
- p50/p95 wahają się między przebiegami o około ±20%; traktuj tabelę jako porównanie baseline'u i finalnego stanu, nie jako SLA.
- Baza demonstracyjna: 48 wierszy pogody i 576 wierszy jakości powietrza.
- Celem jest porównanie baseline'u i finalnego stanu, nie deklaracja SLA.

## Bezpieczeństwo operacyjne

- Brak publicznych endpointów zapisu.
- Wszystkie adresy wychodzące są stałe; przekierowania nie są śledzone.
- Odpowiedzi dostawców mają limity rozmiaru i czasu, także dla strumieni bez
  `Content-Length`; limit dotyczy treści po dekompresji.
- Nagłówki: restrykcyjny CSP, `nosniff`, `no-referrer`, `X-Frame-Options: DENY`,
  `Permissions-Policy`.
- Nie ma HSTS ani założeń o reverse proxy — to elementy M4.
- `pip-audit` nie wykazał znanych podatności w dniu 9 grudnia 2026; zależności
  pozostają zablokowane przez `uv.lock`.

## Poza zakresem M3 (M4)

- systemd i konto usługi;
- reverse proxy, HTTPS, HSTS, DNS;
- CD i automatyzacja wdrożeń;
- zewnętrzny monitoring/alerting;
- automatyczne backupy i retencja;
- zmiany na serwerze Mikrus 2.1.
