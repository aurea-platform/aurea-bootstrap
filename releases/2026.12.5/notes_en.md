# 2026.12.5

## Key highlights

* The standard Aurea installation now includes a built-in OCR module. You can enable it to process scans on your own server or continue using third-party OCR services.
* Users can set up open-ended substitutions and end them at any time. Supervisors can manage substitutions for their direct and indirect reports.
* Organizations can sync their structure from LDAP independently of how users sign in. Administrators can preview account matches before syncing.

## Changes for administrators

* In the experimental document recognition panel, administrators can compare results with the original document and restore earlier template versions. An optional local AI model suggests missing values and provides supporting quotes from the source document.
* The same account can have different attributes and a different manager in each organization. Values synced from LDAP remain read-only.
* Superadministrators can manage memberships and roles in each organization. Each organization can choose which interface languages to offer.
* Administrators can set Dashboards to sign users out after a period of inactivity. Enabling this setting disables “Remember me”.
* Workspace menus now support experimental YAML import and export.

## Improvements and feature development

* Designers can add a “Fill from document” button to task forms. Aurea reads values such as the invoice number and issue date from an attachment. It fills only empty, editable fields outside tables, preserving existing values, including zero.
* Users can choose a personal home page for each workspace.
* Before importing an XLSX file into a form table, users can adjust column mappings and check the preview for errors. The import preserves existing rows.
* Designers can enable a calculator in numeric fields, including table cells, and assign actions to icons and links on forms.
* In form calendars, users can edit or delete one occurrence of a recurring event, that occurrence and all future ones, or the whole series.

## Fixes and stabilization

* Fixed an issue that could leave a process started by a message stuck at an intermediate or boundary timer. The fix does not automatically resume previously stalled instances.
* After claiming a task, users can immediately edit eligible table cells. Read-only field groups stay locked.
