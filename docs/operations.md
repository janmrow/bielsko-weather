# Operacje

Ten dokument opisuje codzienną eksploatację wdrożenia produkcyjnego: usługę
systemd, healthcheck, logi, backup, odtwarzanie i diagnostykę. Konfiguracja
serwera, pierwsze wdrożenie, GitHub Actions i rollback kodu są opisane w
[docs/deployment.md](deployment.md).

Wdrożenie jest przygotowane dla jednego procesu Uvicorn na pętli zwrotnej i
jednego workera. Nie uruchamiaj wielu workerów: każdy miałby własny kolektor i
własny cache, co podwoiłoby ruch do dostawców.

## Ścieżki

| Element | Ścieżka |
| --- | --- |
| Wydania | `/opt/bielsko-weather/releases/<sha>` |
| Aktywne wydanie | `/opt/bielsko-weather/current` (symlink) |
| Baza | `/var/lib/bielsko-weather/weather.sqlite3` |
| Backup lokalny | `/var/backups/bielsko-weather/` |
| Konfiguracja runtime | `/etc/bielsko-weather/environment` |
| Stan wdrożenia | `/var/lib/bielsko-weather/deploy-state` |
| Stan healthcheck | `/var/lib/bielsko-weather-health/state.json` |
| Lock wdrożenia | `/var/lib/bielsko-weather/deploy.lock` |

Pliki wydania są tylko do odczytu dla użytkownika usługi. Baza i backupy są
poza katalogami wydań, więc przełączenie albo rollback kodu ich nie zmienia.

## Usługa

```bash
systemctl status bielsko-weather
systemctl is-active bielsko-weather
readlink -f /opt/bielsko-weather/current
systemctl show -p MainPID --value bielsko-weather
```

Uruchomienie, zatrzymanie i restart wymagają roota:

```bash
sudo systemctl restart bielsko-weather
sudo systemctl stop bielsko-weather
sudo systemctl start bielsko-weather
```

Po zmianie plików w `/etc/systemd/system/`:

```bash
sudo systemctl daemon-reload
sudo systemctl restart bielsko-weather
```

Usługa ma `Restart=on-failure`, ograniczenie `StartLimitBurst=5` w oknie 300 s,
`TimeoutStartSec=90` i `TimeoutStopSec=30`. Systemd restartuje proces po
nieoczekiwanym zakończeniu. Nie restartuje aplikacji z powodu awarii dostawcy.

### Aktywne wydanie

```bash
readlink -f /opt/bielsko-weather/current
sudo cat /var/lib/bielsko-weather/deploy-state
```

`deploy-state` zawiera `STATUS`, `ACTIVE`, `PREVIOUS`, `TARGET` i `UPDATED_AT`.
Jeżeli wdrożenie zostało przerwane w stanie `activating`, porównaj
`readlink -f current`, `systemctl status` i logi. Nie usuwaj katalogów wydań
ręcznie; służy do tego rollback i retencja po udanej aktywacji.

Identyfikację procesu można sprawdzić bez dodatkowego endpointu:

```bash
pid=$(systemctl show -p MainPID --value bielsko-weather)
readlink -f "/proc/$pid/cwd"
```

Katalog roboczy procesu powinien wskazywać na aktywne wydanie.

## Health endpoints

### `GET /healthz`

- Liveness procesu; brak żądań do dostawców i kosztownych operacji.
- `{"status":"ok"}`, HTTP 200, gdy proces obsługuje żądania.

### `GET /readyz`

- HTTP 200 i `status: ready` — aplikacja zainicjalizowana, wszystkie pętle
  kolektora działają, storage i dostawcy są w porządku.
- HTTP 200 i `status: degraded` — aplikacja działa, ale storage jest częściowo
  niedostępny lub dostawca jest w stanie `unavailable`/`degraded`. To celowe:
  awaria zewnętrznego API nie powinna powodować restartu.
- HTTP 503 i `status: not_ready` — brak inicjalizacji albo zatrzymana/obumarła
  pętla kolektora.
- Odpowiedź zawiera tylko minimalne statusy: aplikację, kolektor, storage i
  dostawców. Nie zawiera ścieżek, sekretów ani wyjątków.

| Pytanie | Sygnał |
| --- | --- |
| Czy proces żyje? | `/healthz` i kod HTTP |
| Czy aplikacja jest gotowa do ruchu? | `/readyz`, `checks.application` i `checks.collector` |
| Czy pętle kolektora działają? | `/readyz`, `checks.collector` |
| Czy provider ostatnio odpowiedział? | `/readyz`, `checks.providers`; API, pola `last_attempt_at`, `last_success_at`, `retrieved_at`, `fetched_at` |
| Czy dane są świeże? | API, `status` i wiek `observed_at`/`calculated_at`; nie sam `providers` |
| Czy zapis/odczyt bazy działa? | `/readyz`, `checks.storage`; `storage.status` w historii i jakości powietrza |
| Czy prognoza ma pełne pokrycie? | `/api/weather/forecast`, `coverage`; etykieta w UI |

`readyz` opisuje **ostatnią próbę pobrania**, a nie wiek danych. Udane pobranie
starego pomiaru nadal może dać `status: stale` w API i panelu. `providers:
degraded` nie oznacza, że panel jest niedostępny — starsze dane pozostają
widoczne i oznaczone.

Podczas aktywacji skrypt wymaga, aby `/readyz` miało HTTP 200 oraz
`checks.storage.weather == ok` i `checks.storage.air_quality == ok`. Samo HTTP
200 nie wystarcza, bo storage może być niedostępny przy statusie `degraded`.
Nie wymaga natomiast świeżych danych od dostawców.

## Automatyczny healthcheck

Timer `bielsko-weather-healthcheck.timer` uruchamia lokalny test co około 5 minut
(po starcie systemu po 3 minutach). Test sprawdza wyłącznie backend na
`http://127.0.0.1:<port>`, nigdy publiczny Nginx.

```bash
systemctl list-timers bielsko-weather-healthcheck.timer
systemctl status bielsko-weather-healthcheck.service
sudo cat /var/lib/bielsko-weather-health/state.json
sudo journalctl -u bielsko-weather-healthcheck.service -n 50 --no-pager
```

Zasady:

- 120 sekund okresu startowego po uruchomieniu usługi jest ignorowane.
- Dopiero 3 kolejne nieudane testy (503, brak połączenia, zatrzymany kolektor)
  powodują restart.
- Restart jest ograniczony do 3 w ciągu 24 godzin i nie częściej niż co 15 minut.
- Przed restartem wywoływane jest `systemctl reset-failed`, aby limit startów
  systemd nie zablokował celowego restartu.
- Po wyczerpaniu budżetu usługa healthcheck kończy się kodem 1 i zostawia w
  journalu komunikat o potrzebie interwencji operatora. Nie ma pętli restartów.
- 200 `degraded` z powodu awarii dostawcy, starych danych lub niedostępnego
  storage **nie** powoduje restartu.
- Healthcheck nie uruchamia zatrzymanej usługi; od tego jest systemd i operator.
- Podczas wdrożenia, rollbacku lub odtwarzania lock
  `/var/lib/bielsko-weather/deploy.lock` jest zajęty i healthcheck pomija restart.

Planowana konserwacja, która nie korzysta z locka:

```bash
sudo touch /etc/bielsko-weather/maintenance
# ... prace ...
sudo rm -f /etc/bielsko-weather/maintenance
```

Nie zostawiaj markera na stałe. Usuń go po zakończeniu prac.

## Monitoring zewnętrzny (opcjonalny)

Zewnętrzny monitoring uptime nie jest wymagany do działania aplikacji i nie
zastępuje lokalnego healthchecku. Można użyć darmowego planu istniejącej usługi
uptime, jeśli operator ją akceptuje; nie zakładaj płatnego monitoringu ani
konta bez zgody.

Po potwierdzeniu publicznego adresu:

- monitoruj `https://<potwierdzony-host>/healthz` co 5 minut,
- alarmuj przy timeoucie, błędzie DNS/TLS lub kodzie innym niż 200,
- opcjonalnie monitoruj `/readyz` i alarmuj na 503; `200 degraded` traktuj jako
  ostrzeżenie o danych/dostawcach, nie jako niedostępność panelu,
- powiadomienia ustaw według polityki operatora (e-mail, push),
- świeżość danych sprawdzaj osobno przez API (`status`, wiek `observed_at`,
  `last_success_at`, `coverage`), ponieważ `/healthz` i `/readyz` opisują stan
  procesu, a nie wiek pomiarów.

Monitor zewnętrzny może zgłosić awarię proxy, DNS lub TLS, nawet gdy aplikacja
lokalnie działa. Najpierw sprawdź lokalny healthcheck i Nginx, potem publiczną
ścieżkę. Nie restartuj aplikacji wyłącznie z powodu alarmu zewnętrznego.

## Logi

```bash
systemctl status bielsko-weather
journalctl -u bielsko-weather -n 100 --no-pager
journalctl -u bielsko-weather --since today
journalctl -u bielsko-weather -f
```

Dodatkowe jednostki:

```bash
journalctl -u bielsko-weather-backup.service --since today
journalctl -u bielsko-weather-healthcheck.service --since today
sudo tail -n 100 /var/log/nginx/bielsko-weather-error.log
```

- Logi trafiają do journald. Aplikacja nie loguje pełnych odpowiedzi dostawców
  ani sekretów.
- Nginx nie prowadzi access logu dla tej witryny: adres proxy Mikrusa jest
  współdzielony i nie identyfikuje użytkownika. Error log jest prowadzony przez
  Nginx i objęty standardową rotacją pakietu.
- Uvicorn ma wyłączony access log (`--no-access-log`).
- Zdrowy cykl odświeżenia nie emituje logu postępu. Brak nowych logów nie jest
  dowodem awarii; sprawdzaj `/readyz` i znaczniki czasu w API.
- Nie zmieniaj globalnych ustawień journald na współdzielonym VPS bez zgody
  operatora. Zużycie sprawdzisz przez `journalctl --disk-usage` i `du -sh
  /var/log/journal` (jeśli istnieje).

## GIOŚ: korekty i unieważnienia

- Numeryczna poprawka z nowszym czasem pobrania zastępuje wartość i zdejmuje
  unieważnienie. Starsze pobranie nie nadpisuje nowszego.
- Jawny `null` dla godziny starszej niż dwie godziny oznacza unieważnienie
  istniejącego wpisu; `null` dla bieżącej godziny jest ignorowany.
- Błąd żądania nigdy nie usuwa historii. Jeśli zapis unieważnienia się nie
  powiedzie, obowiązuje ono w pamięci do końca życia procesu i jest ponawiane
  przy kolejnym udanym cyklu GIOŚ. Zbiór oczekujących wpisów jest ograniczony do
  około trzech dni.
- Po restarcie procesu unieważnienie, którego nie udało się zapisać, nie jest
  trwałe; stary wpis może wrócić do najbliższego udanego odświeżenia. To
  świadoma granica mechanizmu bez dziennika transakcji.
- Historia filtruje unieważnienia oczekujące na zapis już w trakcie cyklu, więc
  podczas awarii bazy nie pokazuje wartości, o których wiadomo, że są
  nieaktualne.

## Backup

Baza używa WAL. Nigdy nie kopiuj wyłącznie aktywnego pliku `.sqlite3` bez
uwzględnienia `-wal`/`-shm`. Mechanizm używa `sqlite3.Connection.backup()`,
sprawdza `PRAGMA integrity_check` i publikuje kopię atomowo.

### Harmonogram

- Codziennie o 03:15 czasu lokalnego serwera, z losowym opóźnieniem do 15 minut.
  Timer jest `Persistent=true`, więc po restarcie serwera wykona zaległy backup.
  Sprawdź strefę czasową przez `timedatectl`; jeśli serwer działa w UTC, timer
  również używa UTC.
- Przed każdym wdrożeniem lub rollbackiem, jeśli baza istnieje, tworzony jest
  backup `predeploy`.
- Ręcznie:

```bash
sudo -u bielsko-weather /usr/bin/python3 \
  /usr/local/lib/bielsko-weather/database.py backup \
  --database /var/lib/bielsko-weather/weather.sqlite3 \
  --destination-dir /var/backups/bielsko-weather \
  --kind manual
```

### Retencja

- 7 najnowszych `daily`,
- 3 najnowsze `predeploy`,
- 5 najnowszych `manual`,
- zawsze najnowszy poprawny backup i cel symlinku `latest.sqlite3`.

Retencja usuwa wyłącznie pliki pasujące do wzorca
`weather-YYYYmmddTHHMMSSZ-<kind>[-N].sqlite3` w katalogu backupu. Nie usuwa
katalogów, bazy ani plików poza tym katalogiem. Nie usuwaj ręcznie
`latest.sqlite3` ani najnowszej kopii.

### Weryfikacja

```bash
sudo ls -lh /var/backups/bielsko-weather/
sudo /usr/bin/python3 /usr/local/lib/bielsko-weather/database.py verify \
  --database /var/backups/bielsko-weather/latest.sqlite3
```

Polecenie wypisuje rozmiar, tabele i liczbę wierszy oraz kończy się błędem,
jeśli `integrity_check` nie zwróci `ok` albo brakuje tabel aplikacji. Samo
istnienie pliku nie oznacza poprawnego backupu.

### Odtwarzanie

Odtwarzanie jest świadomą operacją operatora, nigdy automatycznym skutkiem
rollbacku kodu. Użyj pliku z katalogu backupu:

```bash
sudo /usr/local/sbin/bielsko-weather-restore \
  /var/backups/bielsko-weather/weather-20261209T031500Z-daily.sqlite3
```

Skrypt:

1. weryfikuje backup i tabele,
2. zakłada lock wdrożenia,
3. zatrzymuje usługę,
4. przenosi bieżącą bazę i `-wal`/`-shm` do katalogu `recovery/` obok
   skonfigurowanej bazy (domyślnie
   `/var/lib/bielsko-weather/recovery/<czas>-pre-restore/`),
5. instaluje backup atomowo z właścicielem `bielsko-weather`,
6. uruchamia usługę i czeka na `/healthz` oraz `/readyz` ze sprawnym storage,
7. uruchamia lokalny smoke test.

Kwarantanna nie jest usuwana automatycznie. Jeśli odtwarzanie się nie powiedzie,
usługa pozostaje zatrzymana lub uruchomiona do diagnozy, a poprzednia baza jest
zachowana w kwarantannie. Nie uruchamiaj aplikacji z pustą bazą, jeśli wcześniej
istniała — najpierw wyjaśnij, gdzie jest baza i backup.

### Rollback kodu a baza

Rollback kodu nie przywraca starszej bazy. Schema jest addytywna i idempotentna,
więc poprzednie wydanie korzysta z tej samej bazy i nie traci obserwacji
zebranych po wdrożeniu. Odtworzenie bazy cofa także dane — rób je tylko przy
potwierdzonym uszkodzeniu lub Disaster Recovery. Przed rollbackiem skrypt
tworzy backup `predeploy`, jeśli baza istnieje.

### Off-site: Mikrus Strych

Strych to opcjonalny współdzielony serwer backupowy z limitem około 200 MB na
użytkownika. Nie jest włączony przez bootstrap i nie jest wymagany do działania
aplikacji. Lokalny backup nie chroni przed utratą całego VPS.

1. Aktywuj Strych w panelu Mikrusa (sekcja Backup) i pobierz/umieść klucz
   wskazany przez Mikrusa, np. `/backup_key` (tylko root, `0600`).
2. Zweryfikuj host key `strych.mikr.us` poza pasmem i dodaj wpis do
   `/root/.ssh/known_hosts`. Nie używaj `StrictHostKeyChecking=no`.
3. Utwórz katalog zdalny raz, po weryfikacji hosta:

```bash
sudo ssh -i /backup_key -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes \
  '<strych-user>@strych.mikr.us' 'mkdir -p bielsko-weather'
```

4. Zweryfikuj lokalny backup i skopiuj tylko najnowszą, poprawną kopię:

```bash
latest=$(sudo readlink -f /var/backups/bielsko-weather/latest.sqlite3)
sudo /usr/bin/python3 /usr/local/lib/bielsko-weather/database.py verify --database "$latest"
sudo rsync -a --delete --chmod=F600 \
  -e 'ssh -i /backup_key -o IdentitiesOnly=yes -o StrictHostKeyChecking=yes' \
  "$latest" '<strych-user>@strych.mikr.us:bielsko-weather/'
```

`--delete` utrzymuje jedną najnowszą kopię zdalną i chroni limit 200 MB. To
znaczy, że Strych nie przechowuje historii wersji; historię dzienną i
przedwdrożeniową trzyma lokalny katalog backupów. RPO dla utraty VPS wynosi do
24 godzin (plus backup przedwdrożeniowy), o ile transfer Strych zakończył się
sukcesem. Sprawdzaj wynik transferu; błąd nie może być ignorowany.

Nie umieszczaj klucza Strych ani danych logowania w repozytorium. Aplikacja i
użytkownik `bielsko-weather` nie mają dostępu do `/backup_key`.

## Zasoby

Typowe zużycie na Mikrusie 2.1 (1 GB RAM, 10 GB dysku) należy mierzyć na
serwerze, a nie zgadywać:

```bash
systemctl status bielsko-weather
ps -o pid,rss,pcpu,etime,cmd -p "$(systemctl show -p MainPID --value bielsko-weather)"
free -m
df -h / /opt /var
du -sh /opt/bielsko-weather/releases /var/lib/bielsko-weather \
  /var/backups/bielsko-weather /var/cache/bielsko-weather
journalctl --disk-usage 2>/dev/null || true
```

- Oczekiwany RSS samej aplikacji to rząd kilkudziesięciu MB; pomiary lokalne w
  README są punktem odniesienia, nie SLA.
- Nginx i trzy pętle kolektora są lekkie; nie ma tu bazy PostgreSQL, Redis ani
  kontenerów.
- Retencja wydań utrzymuje aktywne wydanie, poprzednie i dwa dodatkowe. Nie
  usuwaj aktywnego wydania ani celu rollbacku.
- Cache `uv` znajduje się w `/var/cache/bielsko-weather/uv` i jest przycinany po
  każdym przygotowaniu wydania (`uv cache prune`). Nie rośnie bez ograniczeń.
- Nie ustawiaj arbitralnego `MemoryMax`, jeśli pomiary nie wykażą problemu.
  Nagłe zabicie procesu przy chwilowym szczycie jest gorsze niż krótki wzrost
  zużycia.
- Jeśli brakuje miejsca, najpierw sprawdź backupy, stare wydania, cache i logi.
  Nie usuwaj bazy ani najnowszego backupu.

## Diagnostyka

| Objaw | Co sprawdzić |
| --- | --- |
| Usługa nie startuje | `systemctl status`, `journalctl -u bielsko-weather`, `readlink -f current`, uprawnienia `/var/lib/bielsko-weather` |
| `/readyz` 503 | `checks.collector` i `checks.application`; zatrzymana pętla wymaga restartu procesu. Sprawdź, czy nie trwa wdrożenie (lock) |
| `/readyz` 200 degraded | To nie jest awaria procesu. Sprawdź `checks.storage` i `checks.providers`, świeżość danych w API. Nie restartuj rutynowo |
| Panel publiczny nie działa, lokalnie działa | `systemctl status nginx`, `nginx -t`, error log Nginx, konfiguracja subdomeny i portu IPv6 w panelu Mikrusa |
| Brak nowych danych, proces żyje | `/readyz`, `last_attempt_at`/`last_success_at` w API, logi dostawcy. Awaria providera nie wymaga restartu |
| Backup się nie tworzy | `journalctl -u bielsko-weather-backup`, obecność i uprawnienia bazy, miejsce na dysku, `database.py verify` |
| Odtwarzanie nie powiodło się | Kwarantanna w `/var/lib/bielsko-weather/recovery`, logi usługi, poprawność backupu. Nie usuwaj kwarantanny |
| Podejrzenie braku bazy | Nie uruchamiaj pustej bazy. Sprawdź `BIELSKO_WEATHER_DB_PATH`, kwarantannę i backupy; użyj procedury odtwarzania |
| Wdrożenie przerwane | `readlink -f current`, `deploy-state`, `systemctl status`, logi aktywacji. Użyj rollbacku lub ponów aktywację tego samego SHA |

Szybka kontrola lokalna:

```bash
curl -fsS http://127.0.0.1:18080/healthz
curl -fsS http://127.0.0.1:18080/readyz
python3 /usr/local/lib/bielsko-weather/smoke_test.py \
  --base-url http://127.0.0.1:18080 --mode local
```

Publiczny smoke test uruchamiaj z zaufanego klienta, po potwierdzeniu HTTPS:

```bash
python3 deploy/scripts/smoke_test.py \
  --base-url 'https://<potwierdzony-host>' --mode public
```

## Bezpieczeństwo operacyjne

- Aplikacja jest publiczna, anonimowa i tylko do odczytu. Nie ma kont, zapisu,
  uploadu ani endpointów administracyjnych.
- Uvicorn słucha wyłącznie na pętli zwrotnej. Publiczny ruch wchodzi przez Nginx
  na porcie IPv6 przydzielonym przez Mikrusa.
- Nginx nie ufa nagłówkom `X-Forwarded-*` i czyści je przed przekazaniem do
  aplikacji. Nie ma `set_real_ip_from` dla niezweryfikowanych adresów.
- HSTS nie jest ustawiany przez aplikację ani Nginx. Jeśli Mikrus ustawia go na
  granicy TLS, nie dodawaj `includeSubDomains` ani `preload` dla domeny, której
  operator nie kontroluje.
- Bezpośredni dostęp do portu IPv6 Nginx jest możliwy, jeśli zna się adres
  serwera; prowadzi wyłącznie do tego samego publicznego, read-only panelu.
  Uvicorn pozostaje niewystawiony. Opcjonalne ograniczenie do adresów proxy
  wolno dodać tylko po zaobserwowaniu rzeczywistych adresów w logach.
- Nie loguj sekretów, kluczy SSH, zawartości środowiska ani pełnych odpowiedzi
  dostawców.
- Użytkownik `bielsko-weather` nie ma sudo i nie może modyfikować jednostek
  systemd, konfiguracji Nginx, skryptów w `/usr/local` ani pliku środowiska.
  Użytkownik `bielsko-deploy` ma tylko przygotowanie wydania i wąskie sudo do
  aktywacji/rollbacku/odtwarzania.
