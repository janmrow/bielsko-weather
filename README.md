# Bielsko Weather

Darmowy, polskojęzyczny panel pogodowy dla Bielska-Białej. Ten pierwszy wycinek pokazuje wyłącznie najnowszy rzeczywisty pomiar temperatury powietrza ze stacji synoptycznej IMGW-PIB nr 12600 — bez prognoz, historii i danych zastępczych.

## Co działa

- `GET /` — jeden responsywny kafelek z temperaturą, stacją, czasem pomiaru w Europe/Warsaw i uczciwym stanem danych.
- `GET /api/weather/current` — te same znormalizowane dane w JSON (temperatura w °C, stacja, źródło, czas pomiaru, czas pobrania, status).
- Statusy: `fresh` (pomiar nie starszy niż 90 minut), `stale` (ostatni poprawny pomiar po nieudanym odświeżeniu — również gdy późniejsze odpowiedzi zawierają już tylko starszy pomiar — albo gdy pomiar jest starszy niż 90 minut) i `unavailable` (brak poprawnego pomiaru).
- Współdzielony cache w pamięci jednego procesu: odświeżenie najwyżej raz na 10 minut, także po błędzie; równoległe żądania nie wywołują wielu pobrań. Ostatni poprawny pomiar jest zachowywany i oznaczany jako `stale`; nie ma górnego limitu retencji.
- Brak kont, reklam, śledzenia i JavaScriptu; przeglądarka nie łączy się bezpośrednio z IMGW.

## Czego jeszcze nie ma

Brak bazy danych, historii, wykresów, prognoz, jakości powietrza, innych stacji i uwierzytelniania. Cache jest ulotny — po restarcie procesu dane trzeba pobrać ponownie. Aplikacja jest przewidziana dla jednego procesu i jednej pętli zdarzeń serwera; każdy dodatkowy worker miałby własny cache.

## Wymagania

- Python 3.12 (plik `.python-version`; `uv` może pobrać odpowiednią wersję)
- [uv](https://docs.astral.sh/uv/)

## Uruchomienie

```bash
uv sync --locked --group dev
uv run uvicorn app.main:app --reload
```

Otwórz <http://127.0.0.1:8000>. API: <http://127.0.0.1:8000/api/weather/current>.

## Sprawdzenia

```bash
uv run ruff check .
uv run ruff format --check .
uv run pytest
```

Testy są deterministyczne: nie usypiają, nie łączą się z IMGW i kontrolują czas oraz odpowiedzi źródła. CI w GitHub Actions uruchamia te same polecenia na Pythonie 3.12.

## Testy manualne

Po uruchomieniu aplikacji:

1. Otwórz <http://127.0.0.1:8000/> i sprawdź kafelek: temperatura w °C, stacja `12600 Bielsko-Biała`, źródło IMGW-PIB, status (`Aktualne` / `Nieaktualne` / `Niedostępne`), czas pomiaru i pobrania oraz oba zdania atrybucji w stopce.
2. Porównaj stronę z API:

   ```bash
   curl -s http://127.0.0.1:8000/api/weather/current | python3 -m json.tool --no-ensure-ascii
   ```

   `temperature_c` powinno odpowiadać kafelkowi (UI używa przecinka), `observed_at` ma offset `+01:00` lub `+02:00`, `fetched_at` jest w UTC i kończy się `Z`, a `status` odpowiada etykiecie w UI.
3. Sprawdź cache: dwa żądania API w ciągu 10 minut powinny zwrócić ten sam `fetched_at`. Po 10 minutach kolejne żądanie może odświeżyć dane; restart procesu również czyści cache i wymusza nowe pobranie.
4. Sprawdź responsywność i dostępność: szerokości około 360 px, 768 px i desktop, brak poziomego przewijania, tryb jasny i ciemny, powiększenie 200%, widoczny focus na linku w stopce. Status nie może być przekazywany wyłącznie kolorem.
5. Sprawdź prywatność: w DevTools → Network strona ładuje tylko własne `/static/...`; nie ma JavaScriptu ani automatycznych żądań do IMGW. Link w stopce to zwykła nawigacja użytkownika.
6. Stanów `stale` i `unavailable` nie trzeba testować ręcznie przez odcinanie sieci — pokrywa je `uv run pytest` (m.in. błąd sieci, zachowanie ostatniego pomiaru i brak danych).

## Źródło danych i warunki

- Stacja: **IMGW-PIB, Bielsko-Biała, id 12600**.
- Endpoint (stały, bez danych użytkownika): <https://danepubliczne.imgw.pl/api/data/synop/id/12600>.
- Dokumentacja API: <https://danepubliczne.imgw.pl/pl/apiinfo>.
- Pola `data_pomiaru` i `godzina_pomiaru` są interpretowane jako UTC. Dokumentacja API nie deklaruje strefy czasowej wprost; przyjęto konwencję pomiarów SYNOP i potwierdzono empirycznie, że publikacja pomiaru następuje około 15 minut po pełnej godzinie UTC. Interfejs i pole `observed_at` w API prezentują czas w `Europe/Warsaw`.
- `fetched_at` to czas ostatniego **zaakceptowanego** pobrania, a nie ostatniej próby. Nieudane próby oraz odpowiedzi zawierające tylko starszy pomiar nie zmieniają tej wartości.
- Limit świeżości (90 minut) jest niezależny od TTL cache/odświeżania (10 minut). Wynika z nominalnie godzinowej kadencji źródła i zostawia margines na jedno opóźnione wydanie. Ostatni poprawny pomiar nie jest usuwany po przekroczeniu progu — pozostaje widoczny jako `stale`.
- Wymagana atrybucja: „Źródłem pochodzenia danych jest Instytut Meteorologii i Gospodarki Wodnej – Państwowy Instytut Badawczy.” Ponieważ dane są normalizowane, interfejs zawiera też: „Dane Instytutu Meteorologii i Gospodarki Wodnej – Państwowego Instytutu Badawczego zostały przetworzone.”
- Dane IMGW są bezpłatne do celów prywatnych, a dane o wysokiej wartości mają szersze zasady ponownego wykorzystania. Komercyjne użycie poza tym zakresem może wymagać umowy z IMGW-PIB; szczegóły są w [regulaminie](https://danepubliczne.imgw.pl/pl/regulations).

## Następne

Historia, prognozy i jakość powietrza.
