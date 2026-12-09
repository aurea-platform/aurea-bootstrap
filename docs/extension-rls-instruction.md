# Instrukcja migracji usługi do OrganizationAware i RLS

Ten dokument opisuje standard dla usług, które przechowują dane należące do organizacji. Usługa OrganizationAware musi izolować dane w trzech miejscach:

- w kontekście requestu i autoryzacji,
- w zapytaniach aplikacyjnych,
- w PostgreSQL przez Row Level Security (RLS).

RLS jest warstwą ochronną, a nie zamiennikiem filtrów aplikacyjnych. Każdy endpoint, use case i repository operujący na danych organizacji musi jawnie działać w aktywnej organizacji.

## 1. Przyjęte nazewnictwo

Nowy kod używa wyłącznie terminologii organizacji:

| Stara nazwa | Nowa nazwa |
| --- | --- |
| tenant | organization |
| `TenantAware` | `OrganizationAware` |
| `TenantEntityListener` | `OrganizationEntityListener` |
| `TenantContextHolder` | `OrganizationContextHolder` |
| `@EnableTenant` | `@EnableOrganization` |
| `TenantAwareHikariDataSource` | `OrganizationAwareHikariDataSource` |
| `tenant_id` | `organization_id` |
| `app.current_tenant` | `app.current_organization` |
| `tenant.interceptor-paths` | `organization.interceptor-paths` |
| `tenant.database-variable` | `organization.database-variable` |

Nazwy tenantowe mogą pozostać wyłącznie w istniejących migracjach, kompatybilności lub danych historycznych. Nie należy dodawać nowych klas, właściwości, tabel ani kolumn z nazwą `tenant`.

W szczególności `organization_id` jest identyfikatorem organizacji, który odpowiada identyfikatorowi `keycloak.org.id`. Nie należy generować osobnego identyfikatora organizacji w usłudze.

## 2. Konfiguracja `application.yaml`

Minimalna konfiguracja usługi:

```yaml
spring:
  datasource:
    url: "${DATABASE_URL:jdbc:postgresql://localhost:5432/service}"
    username: "${DATABASE_USERNAME:service}"
    password: "${DATABASE_PASSWORD:service}"
    type: software.aurea.security.hikari.OrganizationAwareHikariDataSource

  jpa:
    hibernate:
      ddl-auto: validate

organization:
  database-variable: "app.current_organization"
  interceptor-paths: "/api/**"
```

`organization.interceptor-paths` musi obejmować wszystkie ścieżki, które wykonują operacje organization-scoped. Preferowane jest `/api/**`, a nie `/api/*`, ponieważ wzorzec płytki nie obejmuje na przykład `/api/v1/menus` ani `/api/workspaces/main/properties`.

Jeżeli usługa ma chronione endpointy poza `/api/**`, należy dodać je jawnie, na przykład:

```yaml
organization:
  interceptor-paths: "/api/**, /internal/wiki/**"
```

Nie używać `app.current_tenant` w nowych usługach. Nazwa ustawienia w datasource musi być identyczna z nazwą używaną przez funkcje i polityki RLS.

## 3. Włączenie `@EnableOrganization`

Adnotację należy umieścić na głównej klasie Spring Boot albo na aktywnej klasie konfiguracji bezpieczeństwa:

```java
import software.aurea.security.EnableKeycloakUserToken;
import software.aurea.security.EnableOrganization;

@SpringBootApplication
@EnableKeycloakUserToken
@EnableOrganization
public class ServiceApplication {
}
```

`software.aurea.security.EnableOrganization` importuje:

- konfigurację `OrganizationAwareHikariDataSource`,
- interceptor ustawiający aktywną organizację,
- konfigurację propagacji kontekstu dla zadań asynchronicznych,
- aspekt ról organization-scoped,
- właściwości z prefiksem `organization`.

Nie należy jednocześnie włączać `@EnableTenant`. `@EnableTenant`, `TenantAwareHikariDataSource` i klasy z pakietu `tenant` są przeznaczone tylko do przejściowej kompatybilności.

### Jak działa kontekst

`OrganizationWebInterceptor` rozpoznaje organizację z tokena użytkownika albo z obsługi client-tokena, a następnie zapisuje ją w `OrganizationContextHolder`. Przy pobraniu połączenia `OrganizationAwareHikariDataSource` wykonuje logicznie:

```sql
SELECT set_config('app.current_organization', '<organization-id>', false);
```

Jeżeli nie ma aktywnej organizacji, wartość jest pusta lub `NULL`. Polityki muszą wtedy zwracać pusty wynik, a nie wykonywać niebezpieczny globalny fallback ani rzucać błędem castowania UUID.

## 4. Zmiana datasource

W każdym miejscu, w którym usługa jawnie konfiguruje datasource, należy zmienić:

```yaml
spring:
  datasource:
    type: software.aurea.security.hikari.TenantAwareHikariDataSource
```

na:

```yaml
spring:
  datasource:
    type: software.aurea.security.hikari.OrganizationAwareHikariDataSource
```

Należy usunąć własną konfigurację, która tworzy `UserAwareHikariDataSource` lub zwykły `HikariDataSource`, jeżeli zastępuje bean dostarczany przez `@EnableOrganization`. Biblioteka tworzy datasource na podstawie `spring.datasource.url`, `username` i `password`.

Po zmianie należy sprawdzić wszystkie profile i pliki `application-*.yaml`, ponieważ profil środowiskowy może nadpisać typ datasource albo ścieżki interceptora.

## 5. Encje JPA

Encja będąca agregatem-korzeniem danych organizacji powinna:

1. implementować `software.aurea.security.organization.OrganizationAware`,
2. mieć `organization_id` mapowane jako UUID lub String zgodnie ze schematem,
3. mieć `OrganizationEntityListener` w `@EntityListeners`.

Przykład:

```java
import jakarta.persistence.Column;
import jakarta.persistence.EntityListeners;
import software.aurea.security.organization.OrganizationAware;
import software.aurea.security.organization.OrganizationEntityListener;

@EntityListeners({AuditingEntityListener.class, OrganizationEntityListener.class})
public class ProjectEntity implements OrganizationAware {

  @Column(name = "ORGANIZATION_ID", nullable = false)
  private UUID organizationId;

  @Override
  public String getOrganizationId() {
    return organizationId == null ? null : organizationId.toString();
  }

  @Override
  public void setOrganizationId(String organizationId) {
    this.organizationId = organizationId == null ? null : UUID.fromString(organizationId);
  }
}
```

Listener ustawia organizację przy `@PrePersist` z `OrganizationContextHolder`. Wartość organizacji z request body nie może decydować o organizacji nowego rekordu. Backend powinien nadpisywać ją aktywnym kontekstem.

Samo dodanie interfejsu do encji nie zabezpiecza odczytu. Repository musi używać filtra po `organization_id`, a operacje po identyfikatorze z requestu muszą najpierw rozwiązać rekord w aktywnej organizacji.

## 6. Co oznacza tabela organization-aware

### Tabela główna

Do każdej tabeli, której rekord ma własność organizacji, należy dodać:

```sql
organization_id UUID NOT NULL
```

Typ musi odpowiadać typowi identyfikatora w `keycloak.org.id`. Dla istniejących danych kolumnę najpierw dodaje się jako nullable, wykonuje backfill, a dopiero potem można dodać `NOT NULL`.

Zalecane są również:

- indeks zaczynający się od `organization_id`,
- unikalność w zakresie organizacji zamiast globalnej unikalności,
- jawny filtr aplikacyjny po `organization_id`,
- polityka RLS z `USING` i `WITH CHECK`,
- `ENABLE ROW LEVEL SECURITY` oraz `FORCE ROW LEVEL SECURITY`.

Przykład:

```sql
CREATE INDEX ix_projects_organization_id ON projects (organization_id);

CREATE UNIQUE INDEX uk_projects_organization_business_id
  ON projects (organization_id, business_id);
```

### Tabela zależna

Nie trzeba denormalizować `organization_id` do każdej tabeli. Tabela zależna może być chroniona przez relację do organization-aware rodzica, na przykład `project_id`, `workspace_id` albo `feature_id`.

Przykład polityki:

```sql
CREATE POLICY organization_isolation_policy ON project_permissions
  USING (
    EXISTS (
      SELECT 1
      FROM projects p
      WHERE p.project_id = project_permissions.project_id
        AND p.organization_id = current_app_organization_uuid()
    )
  )
  WITH CHECK (
    EXISTS (
      SELECT 1
      FROM projects p
      WHERE p.project_id = project_permissions.project_id
        AND p.organization_id = current_app_organization_uuid()
    )
  );
```

Ten wariant ogranicza zmiany modelu, ale wymaga indeksów na kluczach obcych i sprawdzenia planów zapytań. `organization_id` należy dodać bezpośrednio do tabeli zależnej, gdy nie ma jednoznacznego rodzica, tabela jest używana niezależnie albo wydajność polityki `EXISTS` jest niewystarczająca.

### Dane globalne

Nie każda tabela wymaga RLS. Globalne słowniki, definicje funkcji, języki i konfiguracja wspólna mogą pozostać globalne. Decyzję trzeba zapisać w migracji lub dokumentacji. Nie wolno jednak traktować jako globalnych danych użytkowników, grup, ustawień profilu albo konfiguracji, które wpływają na zachowanie w organizacji.

## 7. Funkcje i polityki RLS

Każda usługa powinna zdefiniować null-safe funkcje używane przez polityki:

```sql
CREATE OR REPLACE FUNCTION current_app_organization_text()
RETURNS text
LANGUAGE sql
STABLE
AS $$
  SELECT NULLIF(current_setting('app.current_organization', true), '')
$$;

CREATE OR REPLACE FUNCTION current_app_organization_uuid()
RETURNS uuid
LANGUAGE sql
STABLE
AS $$
  SELECT NULLIF(current_setting('app.current_organization', true), '')::uuid
$$;
```

Dla tabel z wymaganym kontekstem:

```sql
ALTER TABLE projects ENABLE ROW LEVEL SECURITY;
ALTER TABLE projects FORCE ROW LEVEL SECURITY;

CREATE POLICY organization_isolation_policy ON projects
  USING (organization_id = current_app_organization_uuid())
  WITH CHECK (organization_id = current_app_organization_uuid());
```

`FORCE ROW LEVEL SECURITY` jest wymagane, ponieważ samo `ENABLE` może nie chronić przed właścicielem tabeli. Runtime user nie może otrzymać `BYPASSRLS`. Właścicielem obiektów po migracji powinien być użytkownik Liquibase/maintenance, nie użytkownik runtime.

Dla pustego kontekstu porównanie `organization_id = NULL` nie zwróci rekordów. Nie należy dodawać warunku dopuszczającego wszystkie rekordy przy braku organizacji. Wyjątek `organization_id IS NULL` można dopuścić tylko świadomie dla legacy/globalnych rekordów i wyłącznie w polityce, która tego wymaga.

Widoki na danych Keycloak należy filtrować po `current_app_organization_text()`. Nie należy włączać RLS bezpośrednio na tabelach należących do Keycloak, jeśli mogłoby to zmienić działanie samego Keycloak. W takim przypadku separację realizuje się w widoku i filtrze aplikacyjnym.

## 8. Changesety Liquibase

### Kolejność migracji istniejącej usługi

Migrację należy podzielić logicznie na następujące kroki:

1. Dodać plik changesetu, np. `020-add-organization-rls.xml`, i podpiąć go w `000-version.xml`.
2. Dodać `organization_id` do tabel głównych jako nullable.
3. Uzupełnić dane historyczne bezpiecznym backfillem.
4. Dodać indeksy i zmienić globalne unique constraints na unique per organization.
5. Zmienić encje, repository i use case’y.
6. Włączyć `ENABLE ROW LEVEL SECURITY`, polityki `USING`/`WITH CHECK` i `FORCE ROW LEVEL SECURITY`.
7. Po potwierdzeniu kompletnego backfillu dodać `NOT NULL`, jeżeli tabela nie dopuszcza danych globalnych.

Przykładowy szkielet:

```xml
<?xml version="1.1" encoding="UTF-8" standalone="no"?>
<databaseChangeLog xmlns="http://www.liquibase.org/xml/ns/dbchangelog"
                   xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
                   xsi:schemaLocation="http://www.liquibase.org/xml/ns/dbchangelog
                   http://www.liquibase.org/xml/ns/dbchangelog/dbchangelog-latest.xsd">
  <changeSet author="service-team" id="add-organization-rls-service-20260721">
    <addColumn tableName="projects">
      <column name="organization_id" type="UUID"/>
    </addColumn>

    <sql dbms="postgresql" splitStatements="false">
      DO $$
      DECLARE
        organization_count integer;
        current_organization_id uuid;
      BEGIN
        SELECT count(*) INTO organization_count FROM keycloak.org;
        SELECT id::uuid INTO current_organization_id FROM keycloak.org LIMIT 1;

        IF EXISTS (SELECT 1 FROM projects WHERE organization_id IS NULL) THEN
          IF organization_count != 1 THEN
            RAISE EXCEPTION
              'Cannot backfill organization_id: expected exactly one organization, found %',
              organization_count;
          END IF;

          UPDATE projects
          SET organization_id = current_organization_id
          WHERE organization_id IS NULL;
        END IF;
      END
      $$;
    </sql>

    <sql dbms="postgresql" splitStatements="false">
      ALTER TABLE projects ENABLE ROW LEVEL SECURITY;
      ALTER TABLE projects FORCE ROW LEVEL SECURITY;
      CREATE POLICY organization_isolation_policy ON projects
        USING (organization_id = current_app_organization_uuid())
        WITH CHECK (organization_id = current_app_organization_uuid());
    </sql>
  </changeSet>
</databaseChangeLog>
```

Backfill z jedynej organizacji jest bezpieczny tylko dla starego środowiska single-organization. Jeżeli istnieją rekordy bez `organization_id`, a organizacji jest zero albo więcej niż jedna, migracja musi przerwać się przez `RAISE EXCEPTION`. Nie wolno automatycznie przypisywać danych do wybranej organizacji.

Jeżeli migracja jest rozbita na kilka changesetów, backfill musi wykonać się przed `FORCE ROW LEVEL SECURITY` i przed `NOT NULL`. Każdy plik musi być podpięty w głównym changelogu we właściwej kolejności.

## 9. Zmiany w kodzie aplikacji

Należy wyszukać i przejrzeć:

- wszystkie `findById`, `getById`, `findOneByBusinessId` i natywne SQL-e dla danych organizacji,
- operacje po identyfikatorach z requestu,
- generowanie business ID i unikalności,
- cache zależny od organizacji,
- zadania asynchroniczne i schedulery,
- widoki oraz projekcje użytkowników i grup,
- role używane w decyzjach dostępu.

Dla decyzji organization-scoped nie używać globalnego `hasRole(...)`, jeżeli biblioteka udostępnia `hasOrganizationRole(...)` lub równoważną metodę. Brak aktywnej organizacji nie może oznaczać globalnego odczytu. Bez kontekstu należy zwrócić pusty wynik albo odmowę, zależnie od kontraktu endpointu.

Unikalność biznesowa powinna być liczona w organizacji. Na przykład generator `business_id` nie może sprawdzać wszystkich organizacji naraz, a constraint powinien mieć postać `(organization_id, business_id)`.

## 10. Weryfikacja

Przed wdrożeniem:

```bash
xmllint --noout src/main/resources/db/v1.0/020-add-organization-rls.xml \
  src/main/resources/db/v1.0/000-version.xml
mvn compile -DskipTests
mvn test-compile -DskipTests
```

Należy dodać testy z dwiema organizacjami:

- użytkownik organizacji A nie widzi danych organizacji B,
- ten sam `business_id` może istnieć w A i B, jeżeli jest unikalny tylko w organizacji,
- odczyt po ID z organizacji B nie zwraca rekordu użytkownikowi z A,
- zapis nie może przyjąć `organization_id` z request body,
- brak aktywnej organizacji nie daje globalnego wyniku,
- endpointy głębokie, np. `/api/v1/...`, ustawiają kontekst organizacji.

Po uruchomieniu środowiska należy sprawdzić:

```sql
SELECT current_setting('app.current_organization', true);
```

oraz stan zabezpieczeń:

```sql
SELECT relname, relrowsecurity, relforcerowsecurity
FROM pg_class
WHERE relname IN ('projects');
```

Warto też zweryfikować, że runtime user nie ma `BYPASSRLS`, a ownerem tabeli jest użytkownik maintenance/Liquibase.

## 11. Checklist wdrożeniowy

- [ ] Dodano `@EnableOrganization`.
- [ ] Usunięto nowe użycia `@EnableTenant` i klas `tenant`.
- [ ] Ustawiono `spring.datasource.type` na `OrganizationAwareHikariDataSource`.
- [ ] Ustawiono `organization.database-variable` na `app.current_organization`.
- [ ] `organization.interceptor-paths` obejmuje wszystkie endpointy organization-scoped.
- [ ] Encje główne implementują `OrganizationAware` i używają `OrganizationEntityListener`.
- [ ] Nowe tabele mają `organization_id` albo jednoznacznego organization-aware rodzica.
- [ ] Dodano indeksy i unikalność w zakresie organizacji.
- [ ] Dodano null-safe funkcje `current_app_organization_*`.
- [ ] Dodano RLS z `USING` i `WITH CHECK`.
- [ ] Dodano zarówno `ENABLE ROW LEVEL SECURITY`, jak i `FORCE ROW LEVEL SECURITY`.
- [ ] Backfill przerywa migrację, gdy nie ma dokładnie jednej organizacji dla nieuzupełnionych danych legacy.
- [ ] Repository i natywne zapytania mają jawny filtr organizacji.
- [ ] Nie ma globalnych fallbacków przy braku aktywnej organizacji.
- [ ] Sprawdzono widoki, cache, zadania asynchroniczne i generowanie business ID.
- [ ] Wykonano test izolacji dla co najmniej dwóch organizacji.

## Źródła wzorca

- `aurea-dashboards/docs/rls/rls-integration.md`
- `aurea-bootstrap/docs/rls-and-migration.md`
- `aurea-backend-libraries/aurea-keycloak/src/main/java/software/aurea/security/EnableOrganization.java`
- `aurea-backend-libraries/aurea-keycloak/src/main/java/software/aurea/security/OrganizationDataSourceConfig.java`
- `aurea-admin-service/src/main/resources/db/v1.0/013-finalize-organization-model.xml`
- `aurea-admin-service/src/main/resources/db/v1.0/014-enforce-organization-rls.xml`
