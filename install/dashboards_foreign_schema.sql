-- wykonujemy z poziomu superużytkownika lub użytkownika z odpowiednimi uprawnieniami administratora
CREATE EXTENSION IF NOT EXISTS postgres_fdw;
CREATE SCHEMA IF NOT EXISTS keycloak AUTHORIZATION CHANGE_dashboards_CHANGE;

CREATE SERVER keycloak FOREIGN DATA WRAPPER postgres_fdw
    OPTIONS (dbname 'CHANGE_keycloak_CHANGE', host 'localhost', use_remote_estimate 'true');

DROP USER MAPPING IF EXISTS FOR CHANGE_dashboards_CHANGE SERVER keycloak;
CREATE USER MAPPING FOR CHANGE_dashboards_CHANGE SERVER keycloak
    OPTIONS (user 'CHANGE_keycloak_CHANGE', password 'CHANGE_keycloak_CHANGE');


GRANT USAGE ON FOREIGN SERVER keycloak TO CHANGE_dashboards_CHANGE;

-- wykonujemy z poziomu użytkownika CHANGE_dashboards_CHANGE
IMPORT FOREIGN SCHEMA public LIMIT TO (
    admin_event_entity,
    credential,
    event_entity,
    user_manager_organization_view,
    group_attribute,
    group_role_mapping,
    keycloak_group,
    keycloak_role,
    org,
    organization_role_assignment,
    user_attribute,
    user_entity,
    user_group_membership,
    user_role_mapping,
    tenant,
    tenant_membership
    )
    FROM SERVER keycloak
    INTO keycloak;
