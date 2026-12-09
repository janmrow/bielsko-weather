# Wdrożenie produkcyjne

Ten dokument opisuje przygotowanie Mikrusa 2.1, pierwsze wdrożenie, automatyczną
dostawę, rollback i odzyskiwanie po utracie serwera. Codzienna eksploatacja jest
w [docs/operations.md](operations.md).

**Stan:** repozytorium jest przygotowane do wdrożenia. Rzeczywista aktywacja na
serwerze Mikrus, wybór subdomeny, konfiguracja sekretów GitHub i pierwsze
publiczne wdrożenie **nie zostały jeszcze wykonane**. Nie ma potwierdzonego
publicznego adresu ani wdrożonego SHA.

## Architektura

```text
Internet
  | HTTPS (subdomena Mikrusa, certyfikat zarządzany przez Mikrusa)
  v
Proxy Mikrusa (IPv4 -> IPv6)
  |
  | HTTP, przydzielony port IPv6
  v
Nginx na [::]:<port publiczny>  ->  127.0.0.1:18080
                                      |
                                      v
                                  Uvicorn, 1 worker
                                      |
                     +----------------+----------------+
                     |                                 |
             SQLite /var/lib/...                 kolektory IMGW,
             (WAL, trwała)                      Open-Meteo, GIOŚ
```

- Jedna aplikacja, jeden proces, jeden worker.
- Nginx jest jedynym lokalnym reverse proxy. Nie instaluj drugiego proxy.
- Uvicorn nie jest wystawiony publicznie; słucha na pętli zwrotnej.
- Mikrus terminuje TLS i przekazuje plaintext HTTP na port IPv6. Nie używaj
  Certbota, Cloudflare ani własnych certyfikatów, jeśli managed HTTPS Mikrusa
  działa.
- SQLite i backupy są poza katalogami wydań.
- GitHub Actions uruchamia przygotowanie dokładnie tego commita, który przeszedł CI.

## Wymagania

- Mikrus 2.1: około 1 GB RAM, 10 GB dysku, Linux w LXC, root, systemd.
- Publiczny adres IPv6 i przydzielony port IPv6 albo port IPv4 z puli Mikrusa.
- Subdomena Mikrusa: dedykowana albo dynamiczna.
- Repozytorium publiczne `janmrow/bielsko-weather` (CD pobiera dokładny SHA z
  GitHuba). Jeśli repo kiedykolwiek stanie się prywatne, proces przygotowania
  wydania i guard `git ls-remote` trzeba zmienić.
- Dedykowany klucz SSH do wdrożeń. Nie używaj osobistego klucza operatora.
- GitHub Environment `production` z wymaganymi recenzentami i ograniczeniem do
  gałęzi `main`.
- Standardowy GitHub-hosted runner. Projekt jest publiczny; nie używaj
  self-hosted runnera na Mikrusie.

## 1. Preflight (tylko odczyt)

Na serwerze, jako root:

```bash
cd /root/bielsko-weather   # dowolny zaufany checkout repozytorium
sudo deploy/scripts/preflight.sh | tee /tmp/bielsko-preflight.txt
```

Sprawdź i zapisz:

- dystrybucję, architekturę, pamięć, swap, wolne miejsce i inody,
- istniejące usługi, Nginx/Apache/Caddy i nasłuchujące porty,
- przydzielone porty IPv4, publiczny IPv6, SSH,
- Python 3.12, uv, systemd, firewall, istniejące timery i backupy.

Preflight niczego nie zmienia i nie wypisuje sekretów. Nie kontynuuj, jeśli brak
miejsca, port jest zajęty przez inną aplikację albo istniejący reverse proxy
wymaga ręcznej integracji.

## 2. Subdomena i port

W panelu Mikrusa:

1. Wybierz subdomenę dedykowaną (najlepiej czytelną) albo dynamiczną
   `serwer-port.mikrus.cloud`.
2. Przypisz ją do serwera i portu IPv6, na którym będzie nasłuchiwał Nginx.
3. Włącz managed HTTPS. Nie dodawaj własnego certyfikatu.
4. Jeśli panel pozwala wybrać protokół aplikacji, wybierz HTTP (plaintext):
   Nginx nie ma lokalnego certyfikatu, a Mikrus terminuje TLS i tak zawsze
   pokazuje użytkownikowi HTTPS.

Wymagania i ograniczenia:

- Dedykowana subdomena i `mikrus.cloud` wymagają nasłuchu na IPv6. Dlatego
  bootstrap konfiguruje Nginx na `[::]:<port>`.
- Dynamiczny `wykr.es` jest przeznaczony dla portów IPv4. Jeśli go używasz,
  dodaj `listen 0.0.0.0:<port>;` do obu bloków `server` w
  `/etc/nginx/sites-available/bielsko-weather`, sprawdź `nginx -t` i przeładuj
  Nginx.
- Dedykowana subdomena i `mikrus.cloud` nie wymagają kupna domeny.
- Nie zakładaj z góry, że nazwa jest wolna; potwierdź ją w panelu.
- Port publiczny nie może kolidować z inną aplikacją na serwerze.
- Bootstrap nie zmienia firewalla. Jeśli firewall jest aktywny, dopuść
  przydzielony port IPv6 zgodnie z istniejącą polityką serwera; nie zastępuj
  globalnej konfiguracji firewalla.

## 3. Klucz SSH do wdrożeń

Na zaufanej stacji operatorskiej:

```bash
ssh-keygen -t ed25519 -a 64 -C 'bielsko-weather-deploy' -f bielsko-weather-deploy
```

- Klucz prywatny trafi wyłącznie do GitHub Environment `production` jako sekret.
- Klucz publiczny przekaż do bootstrapu.
- Nie kopiuj klucza prywatnego do repozytorium, `/root/.ssh` ani aplikacji.
- Klucz publiczny jest instalowany z opcją `restrict` w
  `~bielsko-deploy/.ssh/authorized_keys`.

### Host key

Mikrus SSH działa na porcie `10000 + ID` (potwierdź w panelu). GitHub-hosted
runners mogą nie mieć bezpośredniego IPv6, dlatego najprostszy jest przydzielony
port IPv4 SSH. Nie zgaduj adresu ani portu.

Na serwerze odczytaj fingerprint publicznego klucza hosta:

```bash
sudo ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub
sudo cat /etc/ssh/ssh_host_ed25519_key.pub
```

Porównaj fingerprint z niezależnym źródłem (panel Mikrusa, konsola, znany
operator). Dopiero potem zbuduj sekret `DEPLOY_SSH_KNOWN_HOSTS` w formacie:

```text
[<ssh-host>]:<ssh-port> ssh-ed25519 <klucz-publiczny-hosty>
```

Nie używaj `StrictHostKeyChecking=no` ani `ssh-keyscan` jako jedynego źródła
zaufania.

## 4. Bootstrap serwera

Na serwerze, z checkoutu zaufanego repozytorium, jako root:

```bash
cd /root/bielsko-weather
sudo deploy/scripts/bootstrap.sh \
  --public-host '<potwierdzona-subdomena>' \
  --public-port '<przydzielony-port-ipv6>' \
  --deploy-pubkey /root/bielsko-weather-deploy.pub
```

Opcjonalnie:

- `--internal-port 18080` — port pętli zwrotnej; musi być wolny.
- `--skip-proxy` — nie instaluj/nie edytuj Nginx; użyj istniejącego proxy.
- `--uv-version 0.12.15` — wersja uv instalowana, jeśli brakuje.

Bootstrap:

- tworzy użytkowników `bielsko-weather` (runtime, bez logowania i sudo) oraz
  `bielsko-deploy` (wdrożenia, bez grup administracyjnych),
- tworzy katalogi wydań, danych, backupów, konfiguracji i cache,
- instaluje uv oraz Python 3.12 w `/opt/bielsko-weather/python` (poza `/home`,
  ponieważ usługa działa z `ProtectHome=true`); po instalacji interpreter jest
  root-owned i tylko do odczytu dla użytkownika wdrożeniowego,
- instaluje skrypty root-owned w `/usr/local/bin`, `/usr/local/sbin` i
  `/usr/local/lib/bielsko-weather`,
- instaluje jednostki systemd i fragment sudoers, walidując go przez `visudo`,
- instaluje klucz publiczny wdrożenia,
- konfiguruje Nginx (jeśli użyty), sprawdza `nginx -t` i przywraca poprzednią
  konfigurację, jeśli test się nie powiedzie.

Bootstrap jest powtarzalny/resumowalny: nie nadpisuje istniejącego pliku
środowiska, bazy, backupów ani kluczy SSH. Ponowne uruchomienie aktualizuje
skrypty, jednostki i witrynę Nginx. **Nie uruchamia aplikacji** — pierwsze
wdrożenie jest osobne.

Po bootstrapie sprawdź:

```bash
getent passwd bielsko-weather bielsko-deploy
sudo -l -U bielsko-deploy
sudo systemctl status nginx
sudo nginx -t
sudo ls -l /etc/bielsko-weather/environment
sudo cat /etc/bielsko-weather/environment   # bez sekretów; plik ich nie zawiera
```

Plik środowiska ma `root:bielsko-weather`, tryb `0640`, i zawiera:

```dotenv
BIELSKO_WEATHER_DB_PATH=/var/lib/bielsko-weather/weather.sqlite3
BIELSKO_WEATHER_HOST=127.0.0.1
BIELSKO_WEATHER_PORT=18080
BIELSKO_WEATHER_PUBLIC_URL=https://<host>
```

Jeśli istniejący reverse proxy nie jest Nginx, użyj `--skip-proxy` i skonfiguruj
go ręcznie: nasłuch na właściwym IPv6, przekierowanie na `127.0.0.1:18080`,
limit body, brak serwowania katalogów, czyszczenie `X-Forwarded-*`, bez
duplikowania nagłówków bezpieczeństwa aplikacji.

## 5. GitHub Environment `production`

W ustawieniach repozytorium:

1. Utwórz Environment `production`.
2. Dodaj wymaganych recenzentów i włącz „Prevent self-review”, jeśli to możliwe.
3. Ogranicz deployment branches do `main`.
4. Dodaj zmienne środowiskowe:
   - `DEPLOY_SSH_HOST` — host SSH (np. `srvXX.mikr.us`),
   - `DEPLOY_SSH_PORT` — przydzielony port SSH (liczba),
   - `DEPLOY_SSH_USER` — `bielsko-deploy`,
   - `PRODUCTION_URL` — potwierdzony `https://...`.
5. Dodaj sekrety środowiskowe:
   - `DEPLOY_SSH_PRIVATE_KEY` — cały prywatny klucz wdrożeniowy,
   - `DEPLOY_SSH_KNOWN_HOSTS` — zweryfikowany wpis `[host]:port ...`.
6. Dodaj **repozytoriową** zmienną `DEPLOY_ENABLED` z wartością `false` na
   czas przygotowań. Ustaw `true` dopiero po pierwszym udanym wdrożeniu i
   weryfikacji.

Workflow używa `contents: read` i nie ma uprawnień zapisu do repozytorium.
Sekrety są dostępne tylko w jobie z environment `production`; joby PR i gałęzi
funkcyjnych ich nie widzą.

Jeśli `DEPLOY_ENABLED=true`, a brakuje wymaganej zmiennej lub sekretu, workflow
kończy się błędem. Nie traktuje niekompletnej konfiguracji jako sukcesu.

## 6. Pierwsze wdrożenie

Zalecane pierwsze wdrożenie wykonaj ręcznie z **merged main**, po przejściu CI,
aby potwierdzić działanie serwera przed włączeniem automatu.

Na stacji operatorskiej:

```bash
git fetch origin
git rev-parse origin/main
```

Klucz wdrożeniowy jest instalowany z opcją `restrict`, więc nie otwieraj
interaktywnej powłoki. Użyj nieinteraktywnych poleceń SSH jako
`bielsko-deploy`:

```bash
SHA='<40-znakowy-sha>'
PORT='<port>'
HOST='<host>'
ssh -T -p "$PORT" "bielsko-deploy@$HOST" \
  "/usr/local/bin/bielsko-weather-prepare '$SHA'"
ssh -T -p "$PORT" "bielsko-deploy@$HOST" \
  "sudo -n /usr/local/sbin/bielsko-weather-activate '$SHA'"
```

`bielsko-weather-prepare` pobiera dokładny commit, weryfikuje SHA, instaluje
tylko runtime (`uv sync --locked --no-dev`), sprawdza import i publikuje katalog
wydania. Nie dotyka aktywnego wydania.

Aktywacja:

1. zakłada lock,
2. sprawdza kandydata i miejsce na dysku,
3. wymaga istniejącej bazy po pierwszym wdrożeniu (brak bazy to błąd, nie
   „świeży start”),
4. tworzy zweryfikowany backup `predeploy`, jeśli baza istnieje,
5. atomowo przełącza `current`,
6. restartuje usługę i czeka na `/healthz` + `/readyz` z `storage == ok`,
7. sprawdza, że proces działa z katalogu kandydata,
8. uruchamia lokalny smoke test,
9. przy błędzie przywraca poprzednie wydanie i weryfikuje je.

Pierwsze wdrożenie bez poprzedniego wydania, które nie przejdzie weryfikacji,
zatrzymuje usługę i zostawia kandydata do diagnozy. Nie ma wtedy rollbacku do
poprzedniej wersji.

Po aktywacji sprawdź:

```bash
readlink -f /opt/bielsko-weather/current
systemctl status bielsko-weather
curl -fsS http://127.0.0.1:18080/healthz
curl -fsS http://127.0.0.1:18080/readyz
python3 /usr/local/lib/bielsko-weather/smoke_test.py \
  --base-url http://127.0.0.1:18080 --mode local
```

Następnie z zaufanego klienta:

```bash
python3 deploy/scripts/smoke_test.py \
  --base-url 'https://<potwierdzony-host>' --mode public
```

Publiczny test sprawdza HTTPS, certyfikat (przez standardową walidację),
przekierowania, nagłówki, dashboard, API i statyczne CSS. Nie wymaga świeżych
danych od dostawców. Awaria dostawcy nie jest błędem wdrożenia.

## 7. Automatyczna dostawa

Po ustawieniu `DEPLOY_ENABLED=true`:

1. Zmiana trafia przez PR i zostaje zrecenzowana.
2. Po merge do `main` uruchamia się CI (Ruff, format, pytest, ShellCheck).
3. Job `deploy` zależy od `checks`; nie startuje, jeśli CI nie przeszło.
4. Environment `production` może wymagać zatwierdzenia przez recenzenta.
5. Runner sprawdza, że jego SHA jest aktualnym `main`; starsze zakolejkowane
   wdrożenia są pomijane.
6. Na serwerze przygotowywany jest dokładny SHA, potem aktywacja.
7. Po aktywacji runner uruchamia publiczny smoke test.
8. Wynik jest widoczny w GitHub Actions.

Konkurencja:

- CI dla PR może być anulowane przez nowszy commit.
- Wdrożenie na `main` nie jest anulowane przez nowszy commit.
- Job deploy ma grupę `production-deploy` i `cancel-in-progress: false`.
- Serwerowy `flock` serializuje także ręczne wdrożenia, rollback i restore.
- Jeśli runner rozłączy się podczas aktywacji, skrypt działa jako transient unit
  systemd i kończy lub wycofuje zmianę; operator może sprawdzić stan.

Jeśli publiczny smoke test zawiedzie, workflow kończy się błędem, ale **nie
wycofuje automatycznie** zdrowej lokalnie aplikacji: przyczyna może być w DNS,
TLS, proxy Mikrusa lub sieci runnera. Sprawdź klasyfikację błędu i lokalny stan.

### Ręczne ponowienie

- W GitHub Actions użyj „Re-run jobs” dla tego samego SHA. Jeśli `main` już
  wskazuje nowszy commit, guard pominie nieaktualne wdrożenie.
- Alternatywnie wykonaj ręcznie `bielsko-weather-prepare` i aktywację dla
  zweryfikowanego SHA z `main`. Nie wdrażaj nieprzejrzanej gałęzi funkcjonalnej.

## 8. Rollback

Rollback kodu nie przywraca bazy. Schema jest zgodna wstecz w ramach M4, więc
poprzednie wydanie korzysta z bieżącej bazy i nie traci nowych obserwacji.

```bash
sudo /usr/local/sbin/bielsko-weather-rollback previous
# albo konkretne zachowane wydanie:
sudo /usr/local/sbin/bielsko-weather-rollback '<40-znakowy-sha>'
```

Skrypt używa tego samego locka i tych samych sprawdzeń co wdrożenie, tworzy
backup `predeploy`, przełącza wydanie, restartuje usługę, weryfikuje readiness,
storage, tożsamość procesu i smoke test. Przy niepowodzeniu zostawia usługę do
diagnozy i zgłasza potrzebę interwencji; nie zatrzymuje działającej aplikacji
bez potrzeby.

Nie usuwaj aktywnego wydania ani celu rollbacku. Retencja zachowuje aktywne,
poprzednie i dwa dodatkowe wydania.

## 9. Typowe problemy

| Problem | Rozwiązanie |
| --- | --- |
| `DEPLOY_ENABLED` wyłączone | To celowe przed aktywacją; włącz po pierwszym ręcznym wdrożeniu |
| Brak wymaganej zmiennej/sekretu | Workflow zgłasza nazwę brakującego elementu; uzupełnij Environment |
| SSH: host key verification failed | Zbuduj `DEPLOY_SSH_KNOWN_HOSTS` z zweryfikowanego `[host]:port`; nie wyłączaj weryfikacji |
| SSH: permission denied | Sprawdź klucz publiczny w `authorized_keys`, użytkownika `bielsko-deploy`, `sudo -l` |
| `prepare` nie może pobrać SHA | Repo musi być publiczne i SHA musi istnieć; sprawdź sieć i `git ls-remote` |
| `prepare` kończy się brakiem miejsca | Sprawdź `df -h`, backupy, cache, stare wydania; nie usuwaj aktywnego wydania |
| Aktywacja nie przeszła readiness | `journalctl -u bielsko-weather`, storage i collector; skrypt powinien wrócić do poprzedniego wydania |
| Rollback też nie przeszedł | Usługa zostaje uruchomiona do diagnozy; sprawdź storage, bazę i logi; nie uruchamiaj pustej bazy |
| Publiczny smoke nie działa, lokalny tak | DNS, TLS, subdomena/port IPv6, Nginx, proxy Mikrusa; nie rollbackuj od razu |
| Baza zniknęła | Traktuj jako incydent. Sprawdź ścieżkę, kwarantannę i backupy; użyj restore, nie „świeżej” bazy |
| Po restarcie brak indeksu GIOŚ | To normalne; indeks wraca po pierwszym udanym odświeżeniu |

## 10. Aktualizacja narzędzi wdrożeniowych

Zmiany skryptów, jednostek i Nginx wymagają ponownego uruchomienia bootstrapu z
zaufanego checkoutu jako root:

```bash
git fetch origin
git checkout '<zweryfikowany-main-sha>'
sudo deploy/scripts/bootstrap.sh \
  --public-host '<host>' --public-port '<port>'
```

Bootstrap nie nadpisuje środowiska, danych ani backupów. Jeśli zmieniasz port
lub ścieżkę bazy, zrób to świadomie: zaktualizuj `/etc/bielsko-weather/environment`
i Nginx, sprawdź `nginx -t`, a następnie aktywuj wydanie. Nie zmieniaj portu
środowiska bez jednoczesnej aktualizacji proxy.

## 11. Disaster Recovery na nowym Mikrusie

Gdy oryginalny VPS jest niedostępny:

1. Zamów/otwórz nowy Mikrus zgodnie z posiadanym planem; nie zakładaj większego
   serwera bez potrzeby.
2. Zainstaluj czysty Linux (Ubuntu/Debian), potwierdź systemd i IPv6.
3. Sklonuj publiczne repozytorium na nowy serwer.
4. Wykonaj preflight i bootstrap z nowym hostem/portem/subdomeną.
5. Wdróż ostatni zweryfikowany `main` (ręcznie albo przez CD po konfiguracji).
6. Pobierz zweryfikowany backup ze Strycha lub innego off-site do
   `/var/backups/bielsko-weather/`, sprawdź `database.py verify`.
7. Odtwórz bazę przez `bielsko-weather-restore`.
8. Sprawdź historię pogody i jakości powietrza, `/readyz`, publiczny HTTPS i
   smoke test.
9. Skonfiguruj Strych dla nowego serwera i potwierdź nowy backup.

Repozytorium, konfiguracja runtime i zweryfikowany backup off-site powinny
wystarczyć do odtworzenia. Sekrety i klucze SSH są poza repozytorium; operator
musi mieć do nich bezpieczny dostęp.

## 12. Model zaufania i bezpieczeństwo

- `bielsko-deploy` może przygotować kod z publicznego repozytorium dla
  dowolnego dokładnego SHA i wywołać wąskie sudo do aktywacji. Po aktywacji
  katalog wydania staje się root-owned i nie jest zapisywalny przez użytkownika
  wdrożeniowego. Katalog `releases/` jest root-owned, group-writable dla
  wdrożeń i ma sticky bit, więc wdrożenie nie może przemianować ani usunąć
  aktywowanego wydania. Nie może on zmienić root-owned skryptów, jednostek,
  sudoers, konfiguracji Nginx ani środowiska.
- Skrypty aktywacji, rollbacku i restore są instalowane jako root-owned i
  przyjmują wyłącznie zwalidowany SHA lub plik backupu; nie przyjmują dowolnych
  ścieżek ani poleceń powłoki.
- Użytkownik runtime `bielsko-weather` nie ma sudo i ma prawo zapisu tylko do
  danych aplikacji oraz katalogu backupów. Stan healthcheck jest root-owned.
  Nie może modyfikować kodu wydania, jednostek systemd ani konfiguracji.
- Użytkownik wdrożeniowy, który może przygotować kod, może wykonać ten kod jako
  runtime. To nieunikniona granica zaufania; nie jest to izolacja przed
  złośliwym administratorem serwera.
- Publiczny panel jest read-only. Brak administracyjnego API i endpointów
  backupu/restore.
- Nginx nie ufa `X-Forwarded-*`; aplikacja nie potrzebuje tożsamości klienta.
  Bezpośredni dostęp do portu IPv6 Nginx jest możliwy (proxy Mikrusa nie ma
  opublikowanej stałej puli adresów), ale prowadzi tylko do tego samego
  publicznego panelu; Uvicorn pozostaje na pętli zwrotnej. Opcjonalny allowlist
  dodawaj dopiero po weryfikacji rzeczywistych adresów proxy w logach.
- HSTS nie jest ustawiany przez tę konfigurację. Jeśli Mikrus ustawia go na
  granicy TLS, nie dodawaj `includeSubDomains`/`preload`.
- Sekrety GitHub są tylko w environment `production`; PR-y i gałęzie funkcjonalne
  nie mają do nich dostępu. Akcje są przypięte do pełnych SHA.

## 13. Lista operatorska

1. Uruchom preflight i zapisz wynik.
2. Potwierdź wolny port IPv6 i wybierz subdomenę w panelu Mikrusa.
3. Wygeneruj dedykowany klucz wdrożeniowy; zapisz publiczny.
4. Zweryfikuj host key SSH poza pasmem.
5. Uruchom bootstrap z hostem, portem i kluczem publicznym.
6. Sprawdź użytkowników, sudo, Nginx, środowisko i jednostki.
7. Skonfiguruj GitHub Environment `production`, zmienne i sekrety; ustaw
   `DEPLOY_ENABLED=false`.
8. Wdróż ręcznie dokładny SHA z merged `main`; sprawdź lokalny i publiczny smoke.
9. Sprawdź codzienny backup i timer; skonfiguruj Strych lub inny
   zweryfikowany off-site (jest wymagany dla pełnego Disaster Recovery).
10. Ustaw `DEPLOY_ENABLED=true`, dodaj required reviewer i przejdź na delivery
    przez merge do `main`. Zachowaj instrukcje rollbacku i restore.
