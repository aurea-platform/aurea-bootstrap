# Instrukcja stawiania środowiska Aurea 2.0

Zakładam, że jesteś już na maszynie, na której chcesz zainstalować środowisko, i masz zainstalowany Docker oraz Docker Compose. Standardowa instalacja używa PostgreSQL zarządzanego przez Compose, więc osobny serwer PostgreSQL nie jest wymagany.

## 0. Przygotowanie instalatora

Przygotuj repozytorium przy pomocy `aurea-get`, korzystając z instrukcji dla wybranego źródła dystrybucji. Szczegóły dalszej instalacji i wymagania środowiskowe opisuje [Aurea CLI](aurea-cli.md).

Ta wersja instalatora obsługuje bundle v5. Jeśli aktualizujesz istniejącą instalację, sprawdź `./aurea target show` i wykonaj kopię zapasową przy użyciu zgodnej wersji instalatora. Dla v4 i starszych skorzystaj z [procedury aktualizacji z historycznego tagu Git](aurea-cli.md#upgrading-historical-installations).

## 1. Inicjalizacja konfiguracji środowiska

Uruchamiamy kreator konfiguracji. Standardowy przepływ przygotowuje produkcyjną konfigurację dla najnowszego wydania, z zarządzanym PostgreSQL, BPMN, wewnętrznym `aurea-proxy` i publicznym URL opartym o wykryty hostname oraz port proxy.
```shell
aurea init
```

Po zaakceptowaniu podsumowania konfiguracji powstaje plik `.env`. Instalację usług, bootstrap baz danych i konfigurację Keycloaka wykonuje aktualny przepływ:

```shell
aurea install
```

`.env` jest trwałą konfiguracją środowiska i kontenerów. Obsługiwane bundle korzystają z natywnych organizacji Keycloaka i nie wymagają zmiennej `SECURITY_TENANT_ID`. `aurea init` zapisuje nazwę aplikacji jako `PWA_NAME`, generuje z niej `PROJECT_NAME` i zapisuje publiczny adres aplikacji jako `AUREA_PUBLIC_URL`.

Jeżeli przed Aureą stoi zewnętrzny Apache/nginx z TLS, najpierw skonfiguruj reverse proxy na wewnętrzny port proxy, a następnie ustaw publiczny adres:

```shell
aurea config public-url set https://aurea.example.com
aurea up
```

Domyślne pierwsze logowanie do Aurea:

- username: `admin`
- password: generowane podczas `aurea install` i wypisywane tylko w konsoli

Podczas instalacji organizacja nie jest tworzona. W wersjach z nowym ekranem powitalnym administrator po zalogowaniu wybiera utworzenie organizacji lub ustawienia systemu. Ekran powitalny jest domyślną stroną, dopóki administrator nie ma aktywnej organizacji. Starsze wersje wyświetlają formularz tworzenia organizacji w Keycloak.

Po pierwszym logowaniu należy zmienić hasło. Hasło nie jest zapisywane do żadnego pliku. Jeżeli użytkownik `admin` już istnieje i nie ma required action `UPDATE_PASSWORD`, seed nie resetuje hasła. Techniczny admin Keycloaka z `.env` (`KEYCLOAK_ADMIN_USERNAME` / `KEYCLOAK_ADMIN_PASSWORD`) to inne konto niż aplikacyjny initial admin.

### Opcjonalne rozpoznawanie dokumentów

OCR jest domyślnie wyłączony i działa niezależnie od BPMN. W wydaniach i kanałach z lokalnym OCR wybierz w `aurea init` opcję `Open advanced configuration` i potwierdź `Enable local document recognition (OCR)?`. Instalator doda profil `ocr` i ustawi lokalny adres w Dashboards. Wersję obrazu określa plik `images.env` wybranego wydania lub kanału.

Jeśli wybrane wydanie lub kanał zawiera OCR, po aktualizacji instalatora wykonaj `aurea target refresh`. Dopisz `ocr` do obecnej wartości `COMPOSE_PROFILES` w `.env` i uruchom `aurea up --pull ocr dashboards`. Jeśli wcześniej używałeś zewnętrznego OCR, usuń jego adres z `AUREA_OCR_ENDPOINT`. [Instrukcja CLI](aurea-cli.md#document-recognition) opisuje też wyłączanie OCR i używanie zewnętrznego serwera.

### Opcjonalne podpowiedzi modelu językowego

W zaawansowanej konfiguracji `aurea init` możesz włączyć lokalny model Qwen3 4B. Profil `llm` jest domyślnie wyłączony i niezależny od `ocr` i `bpmn`. Kontener ma limit 4 vCPU i 4 GiB RAM. Przy pierwszym starcie pobiera ok. 2,5 GB z Hugging Face. Kolejne uruchomienia korzystają z lokalnego wolumenu.

Jeśli wybrany kanał lub wydanie zawiera usługę `aurea-llm`, po aktualizacji instalatora wykonaj `aurea target refresh`. Dopisz `llm` do istniejącej listy `COMPOSE_PROFILES` w `.env`, usuń ewentualny własny adres i alias modelu, a następnie wykonaj `aurea up --pull llm dashboards`. CLI uzupełni adres `http://aurea-llm:8080/v1`.

Dashboards przekazuje tekst całej analizowanej strony, identyfikator definicji i opisy pól. Używaj tylko zaufanego serwera. Podpowiedzi wymagają weryfikacji. [Konfiguracja własnego serwera, praca offline i wyłączenie usługi](aurea-cli.md#local-language-model).

## 2. Zewnętrzny PostgreSQL jako opcja zaawansowana

Standardowy przepływ używa zarządzanego PostgreSQL w Compose. Zewnętrzny PostgreSQL wybieraj tylko wtedy, gdy instalacja ma korzystać z istniejącego serwera bazodanowego.

W takim wariancie wybierz `Open advanced configuration` w `aurea init`, ustaw tryb zewnętrznego PostgreSQL i podaj host, port oraz schemat nazewnictwa baz. Serwer PostgreSQL musi akceptować połączenia z kontenerów Aurea, używać zgodnej metody uwierzytelniania, mieć przygotowane role i bazy albo pozwalać na ich utworzenie zgodnie z wybranym trybem wdrożenia.

## 3. Operacje po instalacji

Do ponownego uruchamiania usług używaj:

```shell
aurea up
```

Do pobrania obrazów bez uruchamiania kontenerów używaj:

```shell
aurea pull
```


> Troubleshooting:
Gdy widzisz błąd `library initialization failed - unable to allocate file descriptor table - ... `
> [Link](docker-issue.md)
