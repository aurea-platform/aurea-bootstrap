# Docker: diagnostyka i uwierzytelnianie

`access forbidden` podczas pobierania obrazu klienta PostgreSQL oznacza problem
z dostępem do obrazu, nie timeout PostgreSQL. Sprawdź adres rejestru w efektywnej
konfiguracji Compose. Jeżeli rejestr wymaga uwierzytelnienia, użyj
`docker login <registry>` jako użytkownik uruchamiający Aurea i sprawdź
uprawnienia do repozytorium/tagu. Logowanie Git ani logowanie Docker
wykonane przez root/innego użytkownika nie zapewnia tych uprawnień.

Sprawdź `HOME`, `DOCKER_CONFIG` oraz dostępność skonfigurowanych credential helpers.
Doctor pokazuje kontekst użytkownika i ścieżkę konfiguracji, ale nie wypisuje
poświadczeń. Nie publikuj zawartości sekcji `auths` ani sekretów.
Po korekcie uruchom `aurea doctor`, następnie `aurea install`. Obraz jest ustalany
z efektywnej konfiguracji Compose, więc sprawdź również overrides i wybrany target.
Brak tagu wymaga korekty obrazu/release; błędy sieci wymagają sprawdzenia DNS,
proxy i zaufania TLS, nie zmiany hasła bazy.

Pełny opis pierwszej instalacji: [Aurea CLI](aurea-cli.md#first-installation-and-docker-authentication).

## Limit otwartych plików demona

```shell
sudo systemctl edit docker
```

Następnie:

```shell
[Service]
ExecStart=
ExecStart=/usr/bin/dockerd --default-ulimit nofile=65536:65536 -H fd://
```

Następnie:

```shell
sudo systemctl daemon-reload
sudo systemctl restart docker
```

Gdyby były problemy, że się nie zapisuje to trzeba ręcznie utworzyć plik i do niego wpisać powyższe.

```shell
sudo vi /etc/systemd/system/docker.service.d/override.conf
```
