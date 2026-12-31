# Engine organization RLS — provisioning and verification

## Podział użytkowników

`aurea-engine` używa `ENGINE_DATABASE_USERNAME` i `ENGINE_DATABASE_PASSWORD`. Jest to użytkownik Liquibase i właściciel obiektów z pełnymi uprawnieniami.

`aurea-process-engine` używa `ENGINE_RUNTIME_DATABASE_USERNAME` i `ENGINE_RUNTIME_DATABASE_PASSWORD`. Użytkownik runtime musi mieć `NOBYPASSRLS`.

`aurea install` tworzy brakujące dane runtime i granty idempotentnie. Nie wykonuje backfillu danych legacy.

## Nowa instalacja

Standardowa instalacja automatycznie uruchamia migracje Liquibase Engine. Dla pustej bazy migracja:

- nadaje technicznemu workspace `default` i projektowi `Default` stały UUID `00000000-0000-0000-0000-000000000001`;
- ustawia `NOT NULL`;
- tworzy indeksy i unikalność workspace w zakresie organizacji;
- włącza `ENABLE ROW LEVEL SECURITY` i `FORCE ROW LEVEL SECURITY`.

Po uruchomieniu usług `aurea install` czeka na zakończenie migracji wszystkich
aktywnych baz. Dopiero po tym kroku wykonuje konfigurację końcową oraz rejestruje
`aurea-features` i `aurea-tasks`.

Administrator wykonuje:

```bash
aurea init
aurea install
```

Pierwsza organizacja jest tworzona podczas pierwszego logowania. Techniczne rekordy nie są organizacją i nie są dostępne przy normalnym kontekście organizacji.

## Weryfikacja

Automatyczna weryfikacja:

```bash
aurea verify-rls-engine
```

Poniższe SQL uruchamiaj jako DBA lub kontem maintenance. Zastąp
`<runtime-role>` nazwą `ENGINE_RUNTIME_DATABASE_USERNAME`.

```sql
-- Baza ma wymagane metadane i schemat.
SELECT to_regclass('public.databasechangelog') AS databasechangelog,
       to_regclass('public.databasechangeloglock') AS databasechangeloglock,
       to_regnamespace('runtime') AS runtime_schema;

-- Runtime role nie może omijać RLS ani mieć uprawnień administracyjnych.
SELECT rolname, rolcanlogin, rolbypassrls, rolsuper, rolcreatedb, rolcreaterole, rolreplication
FROM pg_roles
WHERE rolname = '<runtime-role>';

-- Tabele i sekwencje aplikacji, na których runtime nie ma kompletu uprawnień.
SELECT namespace.nspname AS schema_name, relation.relname AS relation_name, relation.relkind
FROM pg_class relation
JOIN pg_namespace namespace ON namespace.oid = relation.relnamespace
WHERE namespace.nspname IN ('public', 'runtime')
  AND NOT (namespace.nspname = 'public' AND relation.relname IN ('databasechangelog', 'databasechangeloglock'))
  AND CASE
    WHEN relation.relkind IN ('r', 'p', 'v', 'm') THEN NOT (
      has_table_privilege('<runtime-role>', relation.oid, 'SELECT')
      AND has_table_privilege('<runtime-role>', relation.oid, 'INSERT')
      AND has_table_privilege('<runtime-role>', relation.oid, 'UPDATE')
      AND has_table_privilege('<runtime-role>', relation.oid, 'DELETE'))
    WHEN relation.relkind = 'S' THEN NOT (
      has_sequence_privilege('<runtime-role>', relation.oid, 'USAGE')
      AND has_sequence_privilege('<runtime-role>', relation.oid, 'SELECT')
      AND has_sequence_privilege('<runtime-role>', relation.oid, 'UPDATE'))
    ELSE false
  END
ORDER BY namespace.nspname, relation.relname;

-- Rekordy, które nie zostały przypisane do organizacji.
SELECT 't_workspaces' AS table_name, count(*) AS invalid_rows FROM t_workspaces WHERE organization_id IS NULL
UNION ALL
SELECT 't_projects', count(*) FROM t_projects WHERE organization_id IS NULL;

-- Procesy i zadania runtime bez poprawnego workspace.
SELECT process.id AS process_id
FROM t_rt_processes process
LEFT JOIN t_workspaces workspace ON workspace.id = process.t_workspaces_id
WHERE workspace.id IS NULL;

SELECT task.id AS task_id
FROM t_tl_tasks task
LEFT JOIN t_workspaces workspace ON workspace.id = task.t_workspaces_id
WHERE workspace.id IS NULL;

-- Niespójne ownership runtime data.
SELECT id, ownership_scope, t_workspaces_id, organization_id
FROM t_rt_data
WHERE (ownership_scope = 'TENANT' AND (t_workspaces_id IS NULL OR organization_id IS NOT NULL))
   OR (ownership_scope = 'PROJECT' AND (t_workspaces_id IS NOT NULL OR organization_id IS NULL))
   OR (ownership_scope = 'SYSTEM' AND (t_workspaces_id IS NOT NULL OR organization_id IS NOT NULL));

-- Niejednoznaczne kody modeli w aktywnych projektach tej samej organizacji.
SELECT project.organization_id, model.code, count(*) AS active_models
FROM v_active_projects active_project
JOIN t_projects project ON project.id = active_project.id
JOIN t_models model ON model.t_projects_id = project.id
GROUP BY project.organization_id, model.code
HAVING count(*) > 1
ORDER BY project.organization_id, model.code;
```

```sql
SELECT relname, relrowsecurity, relforcerowsecurity
FROM pg_class
WHERE relname IN ('t_workspaces', 't_projects');

SELECT rolname, rolbypassrls, rolsuper
FROM pg_roles
WHERE rolname IN ('<engine-user>', '<engine-runtime-user>');

```

W zapytaniach diagnostycznych oczekiwany jest brak wierszy, poza kontrolą
metadanych, RLS i roli. Dla RLS oczekuj `relrowsecurity = true` i
`relforcerowsecurity = true`; dla runtime usera `rolbypassrls = false`.

## Migracje historyczne

W przypadku danych wymagających historycznej migracji Engine RLS skorzystaj z odpowiedniego tagu bootstrapu wskazanego w [informacjach o aktualizacji](https://docs.aurea.software/release-notes/upgrade-notes).
