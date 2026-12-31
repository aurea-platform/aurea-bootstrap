-- wykonujemy z poziomu superużytkownika lub użytkownika z odpowiednimi uprawnieniami administratora
CREATE EXTENSION IF NOT EXISTS postgres_fdw;
CREATE SCHEMA IF NOT EXISTS keycloak AUTHORIZATION CHANGE_admin_CHANGE;

CREATE SERVER keycloak FOREIGN DATA WRAPPER postgres_fdw
    OPTIONS (dbname 'CHANGE_keycloak_CHANGE', host 'localhost', use_remote_estimate 'true');

DROP USER MAPPING IF EXISTS FOR CHANGE_admin_CHANGE SERVER keycloak;
CREATE USER MAPPING FOR CHANGE_admin_CHANGE SERVER keycloak
    OPTIONS (user 'CHANGE_keycloak_CHANGE', password 'CHANGE_keycloak_CHANGE');


GRANT USAGE ON FOREIGN SERVER keycloak TO CHANGE_admin_CHANGE;

-- wykonujemy z poziomu użytkownika CHANGE_admin_CHANGE
IMPORT FOREIGN SCHEMA public LIMIT TO (
    admin_event_entity,
    credential,
    event_entity,
    user_manager_organization_view,
    org_profile_attribute,
    org_protected_attribute,
    group_attribute,
    group_role_mapping,
    keycloak_group,
    keycloak_role,
    org,
    org_domain,
    org_invitation,
    organization_role_assignment,
    user_attribute,
    user_entity,
    user_group_membership,
    user_role_mapping,
    replacement,
    active_replacements,
    tenant,
    tenant_invitation,
    tenant_invitation_role,
    tenant_membership,
    tenant_membership_group,
    tenant_membership_role
    )
    FROM SERVER keycloak
    INTO keycloak;
