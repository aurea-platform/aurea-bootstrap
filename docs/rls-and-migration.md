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
- Przy włączonym profilu `bpmn` Features łączy się z bazą Engine przez `ENGINE_DATABASE_URL`, używając własnego konta `FEATURES_DATABASE_USERNAME` i hasła `FEATURES_DATABASE_PASSWORD`. Migracje wykonuje Engine. Konto Features dziedziczy `pg_read_all_data`: odczyt obecnych i przyszłych obiektów, bez ogólnego zapisu i bez omijania RLS. Rola obejmuje cały klaster, również inne bazy dostępne przez `CONNECT`. Zobacz [instrukcję CLI](aurea-cli.md).
- Dynamic features mogą otrzymywać osobne granty `INSERT`/`UPDATE`/`DELETE` do tabel aplikacyjnych i wymagane uprawnienia do sekwencji. Bootstrap ich nie odbiera i akceptuje je podczas weryfikacji; nadal zabronione są członkostwo w `pg_write_all_data`, uprawnienia administracyjne i trwałe DDL.

## Pozostałe migracje RLS

`aurea db bootstrap` i `aurea db render-rls-provisioning-sql` obsługują provisioning ról, ownership, grantów, FDW i wymaganych uprawnień Large Objects dla usług, które już korzystają z RLS. Nie należy uruchamiać tych komend jako zamiennika migracji danych Engine.

## Migracje historyczne

Bieżący Bootstrap obsługuje wyłącznie bundle v5. Jeśli instalacja wymaga historycznej migracji tenantów Keycloaka i powiadomień, użyj tagu `2026.08.1`. Dla migracji Engine RLS użyj `2026.10.0`. Przed zmianami wykonaj kopię zapasową i sprawdź [procedurę zmiany tagu](aurea-cli.md#upgrading-historical-installations) oraz [informacje o aktualizacji](https://docs.aurea.software/release-notes/upgrade-notes).
