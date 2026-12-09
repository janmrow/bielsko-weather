# Źródła danych

Dokument opisuje faktycznie używane kontrakty, jednostki, znaczniki czasu i ograniczenia. Testy korzystają z małych zapisanych odpowiedzi w `tests/fixtures/gios/`, a zwykłe CI nie łączy się z dostawcami.

## IMGW-PIB

- Stacja synoptyczna **12600 Bielsko-Biała**, wysokość 396 m n.p.m.
- Endpoint: <https://danepubliczne.imgw.pl/api/data/synop/id/12600>
- Dokumentacja: <https://danepubliczne.imgw.pl/pl/apiinfo>
- Jednostki: temperatura °C, wilgotność %, wiatr m/s zamieniany na km/h, kierunek °, ciśnienie hPa, suma opadu mm.
- `data_pomiaru` i `godzina_pomiaru` są interpretowane jako UTC. Dokumentacja nie deklaruje strefy wprost; przyjęto konwencję SYNOP i potwierdzono empirycznie, że publikacja następuje zwykle około 15 minut po pełnej godzinie UTC.
- Publiczne API nie dokumentuje okresu uśredniania wiatru ani poziomu odniesienia ciśnienia. Interfejs nie twierdzi, że ciśnienie jest morskie, a wiatr jest opisany jako pomiar, nie poryw.
- Okres akumulacji `suma_opadu` nie jest jednoznacznie udokumentowany; wartość jest prezentowana jako suma z pomiaru o nieokreślonym okresie.
- Wymagana atrybucja: „Źródłem pochodzenia danych jest Instytut Meteorologii i Gospodarki Wodnej – Państwowy Instytut Badawczy.” Ponieważ dane są normalizowane, interfejs zawiera też informację o przetworzeniu.
- Warunki: <https://danepubliczne.imgw.pl/pl/regulations>.

## Open-Meteo

- Stała lokalizacja: **Bielsko-Biała, centrum**, `49.8224° N, 19.0435° E`.
- Endpoint: <https://api.open-meteo.com/v1/forecast>
- Dokumentacja: <https://open-meteo.com/en/docs>, warunki: <https://open-meteo.com/en/pricing>.
- Zapytanie używa `timeformat=unixtime`, `timezone=Europe/Warsaw`, `forecast_days=6` i `forecast_hours=28`. Sześć dni zapewnia pięć lokalnych dni także po północy w czasie ważności cache; 28 godzin zapewnia 24 przyszłe godziny przez cały okres ważności.
- Widoczny horyzont to dokładnie 24 przyszłe pełne godziny UTC i 5 lokalnych dat kalendarzowych od dnia bieżącego. Pokrycie liczy obecność wpisów w tych dokładnych slotach; brak wewnętrznej godziny lub dnia jest widoczny jako `partial`, a późniejszy wpis spoza horyzontu nie zastępuje brakującego.
- Przy `timeformat=unixtime` godziny są jednoznacznymi znacznikami UTC. Daty dzienne są znacznikami UTC lokalnej północy (zimą np. `23:00Z` poprzedniego dnia); aplikacja waliduje, że po konwersji do `Europe/Warsaw` jest to dokładnie północ.
- `sunrise` i `sunset` są rzeczywistymi znacznikami UTC. Aplikacja odrzuca je, jeśli nie należą do reprezentowanego lokalnego dnia, i nie tworzy wtedy długości dnia.
- Kody WMO są mapowane na polskie opisy i lokalne ikony. Przy znanej nocy bezchmurne i częściowo pochmurne warunki dostają neutralne ikony nocne.
- Prognoza jest danymi modelowymi, nie pomiarem IMGW. Czas inicjalizacji modelu nie jest udostępniany i nie jest tworzony.
- Licencja: [CC BY 4.0](https://open-meteo.com/en/license). Wersja darmowa jest przeznaczona do użytku niekomercyjnego.

## GIOŚ

### Usługi i limity

- Bazowy URL: `https://api.gios.gov.pl/pjp-api/v1/rest`
- Dokumentacja: <https://powietrze.gios.gov.pl/pjp/content/api>
- OpenAPI: <https://api.gios.gov.pl/pjp-api/swagger-ui/index.html>
- Regulamin: <https://powietrze.gios.gov.pl/pjp/content/terms_of_service>
- Bieżące dane i indeks: limit **1500 żądań/min**.
- Metadane, archiwum i część usług pomocniczych: limit **2 żądania/min**. Aplikacja nie pobiera metadanych w czasie działania.
- Wycofane endpointy bez wersji (`/pjp-api/rest/...`) nie są używane.

Wykorzystywane usługi:

| Usługa | Zastosowanie |
| --- | --- |
| `/station/findAll` | Jednorazowa weryfikacja odkrywania stacji; nieużywana w runtime |
| `/station/sensors/{stationId}` | Jednorazowa weryfikacja listy kanałów; nieużywana w runtime |
| `/data/getData/{sensorId}?page=0&size=200` | Bieżące serie 1-godzinne, do około 3 dób |
| `/aqindex/getIndex/{stationId}` | Oficjalny indeks i indeksy cząstkowe |

### Format i pułapki

- Odpowiedzi są w JSON-LD (`application/ld+json`), z polskimi nazwami pól, envelope i metadanymi schema.org.
- Lista danych ma klucz `Lista danych pomiarowych`; elementy zawierają `Kod stanowiska`, `Data` i `Wartość`.
- Lista jest sortowana od najnowszych; zawiera jawne `null` dla brakujących godzin i przerwy. Aplikacja sortuje, deduplikuje i nie zakłada ciągłości.
- Przy paginacji `latest_missing` jest wyliczany raz z globalnie scalonej serii: najnowszy znany znacznik upstream jest porównywany z najnowszym poprawnym pomiarem. Starsza strona z `null` nie może oznaczyć nowszej poprawnej godziny jako brakującej. Nieudana lub pominięta strona przerywa całe pobranie kanału, zamiast udawać kompletność.
- `Data` ma format `YYYY-MM-DD HH:MM:SS` i jest czasem **lokalnym** `Europe/Warsaw`. Oficjalna strona bieżących danych opisuje najnowszą godzinę jako przedział, np. `19:00–20:00`; znacznik `20:00` jest końcem 60-minutowego okresu uśredniania.
- Wartości stężeń są w `µg/m³`, również CO. Przykładowe CO to setki `µg/m³`, nie `mg/m³`.
- Błędy mają envelope `error_code`, `error_reason`, `error_solution`, `error_help`, `error_result`. Manualny kanał PM10 zwraca HTTP 400 z `API-ERR-100003`; aplikacja klasyfikuje taki kanał jako trwale niedostępny i nie ponawia go w każdej pętli.
- `totalPages` występuje w każdej odpowiedzi. Aplikacja pobiera maksymalnie 3 strony i odrzuca odpowiedź zapowiadającą więcej stron, zamiast po cichu ucinać historię. Brak lub niepoprawny `totalPages` jest błędem kanału, a nie domniemaniem jednej strony; to świadoma preferencja uczciwej niedostępności nad cichym ucięciem historii.

### Stacje i mapowanie

Oba identyfikatory i kody zostały zweryfikowane w API i na stronach GIOŚ 8 grudnia 2026.

| Stacja | Id | Kod | Adres | Typ | Wysokość |
| --- | ---: | --- | --- | --- | ---: |
| Kossak-Szczuckiej | 789 | `SlBielKossak` | ul. Kossak-Szczuckiej 19 | tło miejskie | 365 m |
| Partyzantów | 10158 | `SlBielPartyz` | ul. Partyzantów | stacja komunikacyjna | 333 m |

Wybrane kanały automatyczne, 1-godzinne:

| Stacja | Parametr | Sensor ID | Kod stanowiska |
| --- | --- | ---: | --- |
| Kossak | PM10 | 5167 | `SlBielKossak-PM10-1g` |
| Kossak | NO2 | 5162 | `SlBielKossak-NO2-1g` |
| Kossak | O3 | 5164 | `SlBielKossak-O3-1g` |
| Kossak | SO2 | 5171 | `SlBielKossak-SO2-1g` |
| Partyzantów | PM2,5 | 16551 | `SlBielPartyz-PM2.5-1g` |
| Partyzantów | PM10 | 33260 | `SlBielPartyz-PM10-1g` |
| Partyzantów | NO2 | 16549 | `SlBielPartyz-NO2-1g` |
| Partyzantów | CO | 16550 | `SlBielPartyz-CO-1g` |

Kossak ma również manualny kanał PM10 5168 (`-24g`), którego nie wolno mylić z automatycznym 5167. Mapowanie w kodzie wiąże sensor ID, oczekiwany `Kod stanowiska` i sufiks `-1g`; test porównuje je z zapisanymi odpowiedziami API.

**Utrzymanie mapowania:** po zmianie po stronie GIOŚ sprawdź stronę stacji, `/station/sensors/{id}` i `/metadata/sensors?filter[kod-stacji]=...`, wykonaj pojedyncze żądanie `getData`, zaktualizuj `STATIONS` w `app/air_quality.py` i dodaj/zmień fixture oraz test. Nie dodawaj miast ani stacji spoza Bielska-Białej.

### Indeks

- Envelope: `AqIndex`.
- `Data wykonania obliczeń indeksu` to czas lokalny obliczenia; `Data danych źródłowych, z których policzono wartość indeksu dla wskaźnika st` to czas danych źródłowych (uwaga: klucz jest ucięty w oryginalnym API).
- `Wartość indeksu` jest liczbą 0–5. Aplikacja mapuje ją na stałe etykiety: 0 „Bardzo dobry”, 1 „Dobry”, 2 „Umiarkowany”, 3 „Dostateczny”, 4 „Zły”, 5 „Bardzo zły”.
- `Status indeksu ogólnego dla stacji pomiarowej` musi być `true`, a wartość i czas obliczenia muszą być poprawne. W przeciwnym razie indeks jest niedostępny.
- Stacja bez indeksu zwraca envelope z samymi `null`ami. Aplikacja pokazuje „Brak indeksu” i nie interpretuje tego jako dobrej jakości powietrza.
- `Kod zanieczyszczenia krytycznego` (`PYL`/`OZON`) i indeksy cząstkowe są zachowywane, jeśli GIOŚ je podaje.
- Indeks nie jest obliczany przez aplikację, nie jest uśredniany między stacjami i nie jest odtwarzany z samych stężeń.
- Indeks nie jest zapisywany w SQLite. Po restarcie jest niedostępny do pierwszego udanego odświeżenia.

### Znaczniki czasu i DST

- Bieżące dane GIOŚ są w czasie lokalnym, w przeciwieństwie do archiwum GIOŚ w stałym UTC+01:00. Aplikacja nie stosuje konwencji archiwalnej.
- Każdy znacznik jest konwertowany przez `ZoneInfo("Europe/Warsaw")` do UTC.
- Godzina nieistniejąca (wiosna) i godzina powtórzona (jesień) są wykrywane przez porównanie `fold=0`/`fold=1` oraz round-trip. Taki pojedynczy pomiar jest pomijany; reszta odpowiedzi jest przetwarzana.
- Oryginalny tekst `source_timestamp` jest zachowany w bazie i API. Dzięki temu można wyjaśnić lukę przy zmianie czasu.
- Aplikacja nie zgaduje offsetu dla powtórzonej godziny i nie scala dwóch różnych pomiarów w jeden.
- Unieważnienie (`null` starszy niż dwie godziny) jest najpierw autorytatywne w pamięci, także gdy zapis się nie powiedzie. Oczekujące unieważnienia są ponawiane z oryginalnym czasem pobrania; nie nadpisują nowszej poprawki. Po restarcie procesu oczekujące unieważnienie nie jest trwałe i może zostać ponownie wyprowadzone z kolejnej odpowiedzi GIOŚ.

### Weryfikacja live

9 grudnia 2026 wykonano ograniczone żądania do IMGW, Open-Meteo i GIOŚ oraz przepuszczono odpowiedzi przez produkcyjne parsery. Potwierdzono:

- IMGW zwracał bieżącą godzinę UTC zgodną z zegarem systemowym.
- Open-Meteo zwracał 28 godzin, 6 dni, lokalną północ jako `23:00Z` i poprawne wschody/zachody.
- Oba indeksy GIOŚ były dostępne („Bardzo dobry” i „Dobry”); odpowiedzi zawierały też indeksy cząstkowe i czynnik krytyczny `PYL`.
- Wszystkie 8 mapowanych kanałów zwracało poprawne serie. Kossak PM10 miała jawny `null` dla najnowszej godziny, co parser poprawnie pokazał jako `latest_missing`, bez fałszywego zera i bez oznaczania starszych poprawnych godzin jako brakujących.
- Jeden wcześniejszy testowy request przekroczył 6 s, dlatego limit wynosi 8 s na pojedyncze żądanie HTTP i 15 s na pojedynczą stronę. Kanał może pobrać do 3 stron, więc budżet całego cyklu GIOŚ jest ograniczony, ale nie jest sumą 15 s.
- Wcześniejsza weryfikacja manualnego kanału PM10 zwróciła HTTP 400 z `API-ERR-100003`, co potwierdziło potrzebę klasyfikacji trwałej niedostępności.

Nie można było zaobserwować na żywo letniego offsetu ani przejść DST w grudniu; te przypadki są pokryte testami na podstawie udokumentowanej semantyki `Europe/Warsaw` i oficjalnego opisu GIOŚ. Nie jest to deklaracja pełnej weryfikacji produkcyjnej w każdej porze roku.
