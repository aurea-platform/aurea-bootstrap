# 2026.12.2

## Key highlights

* Installation administrators can now sign in to Aurea without belonging to an organization. A new welcome screen lets them open system settings or create an organization and begin configuring it without signing in again. System settings also provide a list of active organizations and the option to create additional ones.
* Added email invitations to organizations, including for people who already have an Aurea account. Organization administrators can manage, resend and cancel invitations, review their history, and configure domains. Installation administrators can define domain restrictions for individual organizations. Removing a user from an organization is now clearly described as removing membership, and an existing account can be invited to rejoin.
* Designers can define shared appearance options for a process's forms in a project JSON file, including styling options for controls and control groups. The file can be selected in the process properties in Modeler, and project resources can be updated independently to refresh the configuration of processes that use them. Existing form styles are not changed automatically.

## Improvements and feature development

* Refined the configuration wizard for the experimental List Feature data source for form tables. Source settings, aggregates, and actions and filters are now organized into separate tabs, with improved source URL preview and aggregate mapping validation.
* Improved process readiness checks in the project installation wizard, particularly the detection of existing task lists and links and the configuration of message-started processes. In DEV mode, projects can now be updated without selecting forms, scripts or resources, for example to apply pending database migrations.

## Changes for administrators

* SMTP settings for the authentication server, used for purposes such as invitations and password resets, are now available directly in Aurea's system settings, including the option to send a test email. These settings remain independent of email delivery and notifications for individual organizations. To redirect users to Aurea after they accept an invitation, configure the application address (Home URL) for the `public` client on the authentication server.
* Introduced installation-specific encryption keys for stored email and license credentials and Git tokens. **Upgrading an existing installation requires preparing the keys and, where applicable, migrating previously stored credentials.** Review the [migration instructions](https://docs.aurea.software/release-notes/upgrade-notes#2026122-installation-specific-encryption-keys) before upgrading. New installations require no additional steps.
* Refined the separation of installation and organization administrator permissions, including the management of shared Active Directory/LDAP integrations.

## Fixes and stabilization

* Restored references between Features belonging to different applications, including redirects from lists to process details, while preserving access restrictions and unambiguous Feature resolution.
* Corrected email and in-app notifications about newly granted Feature access, including the Feature name, grant details, and link. Also improved multiline text editing in form tables and the preview of pinned PDF files.
