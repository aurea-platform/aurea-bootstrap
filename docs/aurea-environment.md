# Instrukcja stawiania środowiska Aurea 2.0

Zakładam, że jesteś już na maszynie, na której chcesz zainstalować środowisko, i masz zainstalowany Docker oraz Docker Compose. Standardowa instalacja używa PostgreSQL zarządzanego przez Compose, więc osobny serwer PostgreSQL nie jest wymagany.

## 0. Przygotowanie instalatora

Przygotuj repozytorium przy pomocy `aurea-get`, korzystając z instrukcji dla wybranego źródła dystrybucji. Szczegóły dalszej instalacji i wymagania środowiskowe opisuje [Aurea CLI](aurea-cli.md).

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
