# Operacje i gotowość do Milestone 4

Ten dokument opisuje wymagania uruchomieniowe i przekazanie do wdrożenia. Nie zawiera konfiguracji produkcyjnej, która należy do Milestone 4.

## Uruchomienie

```bash
uv sync --locked --group dev
BIELSKO_WEATHER_DB_PATH=/var/lib/bielsko-weather/weather.sqlite3 \
  uv run uvicorn app.main:app --host 127.0.0.1 --port 8000
```

Dla wdrożenia produkcyjnego zainstaluj zależności bez grupy deweloperskiej: `uv sync --locked`.

- Uruchamiaj **jeden proces** i **jednego workera**. Cache, kolektory i limity dostawców są procesowe.
- Proces nie wymaga uprawnień roota. Użytkownik usługi musi mieć prawo zapisu do katalogu bazy; katalog jest tworzony przy inicjalizacji, jeśli rodzic jest zapisywalny.
- Aplikacja nie wymaga zapisu do katalogu źródeł, jeśli ustawiono zewnętrzny `BIELSKO_WEATHER_DB_PATH`.
- Po starcie kolektory wykonują pierwszą próbę od razu. Przez krótki czas panel może pokazywać uczciwy stan `unavailable` lub dane odtworzone z bazy.

## Health endpoints

### `GET /healthz`

- Liveness procesu.
- Brak żądań do dostawców i kosztownych operacji.
- Odpowiedź: `{"status":"ok"}`, zawsze `200`, gdy proces obsługuje żądania.

### `GET /readyz`

- `200` — aplikacja została zainicjalizowana i wszystkie trzy pętle kolektora działają.
- `200` ze statusem `degraded` — aplikacja działa, ale storage jest częściowo niedostępny lub dostawca jest w stanie `unavailable`/`degraded`. To celowe: awaria zewnętrznego API nie powinna powodować restartów.
- `503` ze statusem `not_ready` — brak inicjalizacji lub zatrzymana/obumarła pętla kolektora.
- Odpowiedź zawiera wyłącznie minimalne statusy: aplikacja, kolektor, storage i dostawcy. Nie zawiera ścieżek, sekretów, wyjątków ani surowych odpowiedzi.

Zalecenie dla M4: używaj `/healthz` do liveness i `/readyz` do readiness. Nie restartuj usługi wyłącznie z powodu `providers.* != ok`; reaguj na `503` i na brak postępu w logach. Progowe alerty dotyczące wieku danych należy oprzeć na API lub logach, a nie na samym `readyz`.

## Logowanie

Logi są przeznaczone dla systemd/journald lub prostego pliku:

- start i zatrzymanie aplikacji oraz kolektorów;
- wynik odświeżenia dostawcy, bez logowania każdego pomiaru;
- przejście storage w stan niedostępny i powrót;
- błędy walidacji odpowiedzi z licznikiem odrzuconych rekordów;
- HTTP 429 z informacją o `Retry-After`;
- nieoczekiwane zakończenie pętli dostawcy.

Podczas dłuższej awarii powtarzające się błędy storage są logowane bez pełnego tracebacku po pierwszym wystąpieniu, aby uniknąć zalewu logów. Pełny wyjątek pojawia się przy przejściu w stan awarii.

## SQLite: wzrost, backup i odtwarzanie

Baza zawiera:

- `observations` — pomiary IMGW, około 24 wiersze/dobę (ok. 9 tys./rok);
- `air_quality_observations` — 8 kanałów GIOŚ, około 192 wiersze/dobę (ok. 70 tys./rok).

Rząd wielkości: kilkanaście megabajtów rocznie wraz z indeksami, bez automatycznej retencji. Aplikacja nie usuwa danych. Baza używa WAL, `busy_timeout = 5 s` i krótkich połączeń; nie ma migracji destrukcyjnych.

### Backup

Nie kopiuj wyłącznie aktywnego pliku `.sqlite3`, ignorując `-wal` i `-shm`. Preferuj mechanizm SQLite:

```bash
sqlite3 /var/lib/bielsko-weather/weather.sqlite3 \
  ".backup '/var/backups/bielsko-weather-$(date +%F).sqlite3'"
```

lub, dla spójnej kopii niezależnej od WAL:

```bash
sqlite3 /var/lib/bielsko-weather/weather.sqlite3 \
  "VACUUM INTO '/var/backups/bielsko-weather-$(date +%F).sqlite3'"
```

Backup wykonuj jako użytkownik mający prawo odczytu bazy i katalogu docelowego. Sprawdź kopię przez `PRAGMA integrity_check`.

### Odtwarzanie

1. Zatrzymaj usługę.
2. Zachowaj bieżący plik bazy i pliki `-wal`/`-shm` na wypadek rollbacku.
3. Podmień bazę na kopię.
4. Usuń osierocone `-wal`/`-shm` należące do starej bazy (jeśli istnieją).
5. Uruchom usługę i sprawdź `/readyz`, historię oraz logi.

Rollback aplikacji: poprzednia wersja korzysta z tych samych tabel IMGW; nowa tabela jakości powietrza jest addytywna. Przed rollbackiem wykonaj backup.

## Zasoby i wyniki pomiarów

Pomiar lokalny na deterministycznych danych demonstracyjnych (jeden proces, 6 równoległych klientów, 30 serii):

| Endpoint | p50 | p95 | Rozmiar odpowiedzi |
| --- | ---: | ---: | ---: |
| `/` | 15,9 ms | 19,2 ms | ok. 71 kB |
| `/api/weather/current` | 4,8 ms | 5,7 ms | 644 B |
| `/api/weather/history` | 10,6 ms | 16,1 ms | ok. 7,6 kB |
| `/api/weather/forecast` | 7,8 ms | 12,8 ms | ok. 6,6 kB |
| `/api/air-quality/current` | 5,5 ms | 6,2 ms | ok. 7,6 kB |
| `/api/air-quality/history` | 15,8 ms | 17,9 ms | ok. 8,7 kB |

- RSS procesu: około 30 MB; 2 wątki OS w czasie pomiaru.
- Baza demonstracyjna: 48 wierszy pogody i 576 wierszy jakości powietrza, 128 kB.
- Pomiar nie obejmował zimnego startu, kompresji ani HTTPS.
- Celem było sprawdzenie, że czas odpowiedzi nie zależy od sieci dostawców. Test z zablokowanymi żądaniami IMGW/Open-Meteo/GIOŚ potwierdził obsługę wszystkich odczytów w czasie poniżej 1 s.

## Bezpieczeństwo operacyjne

- Brak publicznych endpointów zapisu.
- Wszystkie adresy wychodzące są stałe; przekierowania nie są śledzone.
- Odpowiedzi dostawców mają limity rozmiaru i czasu, także dla strumieni bez `Content-Length`.
- Nagłówki: restrykcyjny CSP, `nosniff`, `no-referrer`, `X-Frame-Options: DENY`, `Permissions-Policy`.
- Nie ma HSTS ani założeń o reverse proxy — to elementy M4.
- `pip-audit` nie wykazał znanych podatności w dniu weryfikacji; zależności pozostają zablokowane przez `uv.lock`.

## Poza zakresem M3 (M4)

- systemd i konto usługi;
- reverse proxy, HTTPS, HSTS, DNS;
- CD i automatyzacja wdrożeń;
- zewnętrzny monitoring/alerting;
- automatyczne backupy i retencja;
- zmiany na serwerze Mikrus 2.1.
