# RLS and migration

## Warianty uruchomienia

### Nowe środowisko z PostgreSQL managed

- `aurea init` generuje runtime i liquibase credentials.
- `aurea db bootstrap` używa admina managed PostgreSQL z `.env`.
- Tworzy role, bazy, ownerów i granty automatycznie.
- Po uruchomieniu usług `aurea install` czeka na zakończenie migracji Liquibase wszystkich aktywnych baz, a dopiero potem wykonuje konfigurację końcową i rejestruje aplikacje.
- Operator nie robi nic dodatkowego.

### External PostgreSQL

```bash
aurea init
aurea install
```

## Najważniejsze zasady

- Runtime user nigdy nie dostaje `BYPASSRLS`.
- Użytkownik Liquibase/maintenance jest ownerem obiektów i może posiadać `BYPASSRLS`.
- `aurea install` nie wykonuje niejednoznacznego backfillu danych biznesowych.
- Zwykłe instalowanie i aktualizowanie środowiska pozostaje idempotentne.
- Dla bundle v5 Features używa osobnego konta `FEATURES_DATABASE_*` we wspólnej bazie Engine (bez własnego Liquibase). Konto dziedziczy `pg_read_all_data`: odczyt obecnych i przyszłych obiektów, bez ogólnego zapisu i bez omijania RLS. Rola obejmuje cały klaster, również inne bazy dostępne przez `CONNECT`. Bundle v4 zachowuje dotychczasową topologię. Zobacz [instrukcję CLI](aurea-cli.md).
- Dynamic features mogą otrzymywać osobne granty `INSERT`/`UPDATE`/`DELETE` do tabel aplikacyjnych i wymagane uprawnienia do sekwencji. Bootstrap ich nie odbiera i akceptuje je podczas weryfikacji; nadal zabronione są członkostwo w `pg_write_all_data`, uprawnienia administracyjne i trwałe DDL.

## Pozostałe migracje RLS

`aurea db bootstrap` i `aurea db render-rls-provisioning-sql` obsługują provisioning ról, ownership, grantów, FDW i wymaganych uprawnień Large Objects dla usług, które już korzystają z RLS. Nie należy uruchamiać tych komend jako zamiennika migracji danych Engine.

## Migracje historyczne

Procedury migracji wcześniejszych instalacji, w tym tenantów Keycloaka, powiadomień i Engine RLS, opisano w [informacjach o aktualizacji](https://docs.aurea.software/release-notes/upgrade-notes).
