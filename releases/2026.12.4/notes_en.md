# 2026.12.4

## Key highlights

* Modeler now lets designers create DMN decisions visually and use them in Business Rule Tasks on BPMN diagrams. Designers can link the same decision to a button on a start or task form so users can check an approval path, for example, before saving their work. The form action is also available through MCP. The REST API can evaluate a decision from a specific project version without starting a process.
* The new DataGrid control lets users enter rows of data on a form or import them from XLSX files. In Forms Builder, designers can configure column types, order and widths, and enable Excel imports for existing tables as well.
* The project details view shows administrators which active process instances can move to a target project version. They can move selected instances or all eligible instances for the chosen pair of versions, regardless of list filters.
* Wiki authors can write content directly in the Markdown editor or display a read-only document from a selected project version. Documents can include images and links to other documents in the project. Designers can upload and preview images in Modeler.

## Changes for administrators

* Administrators can view, grant and revoke Superadministrator privileges in user management. Changing these privileges signs the affected user out.
* Groups can have attributes assigned manually or mapped from LDAP. Attributes synchronized from LDAP are read-only in Aurea. Designers can filter the groups available in a form field by their attributes.
* Extensions using OAuth2 Client Credentials can now use HTTP on a private network if the hostname resolves exclusively to private addresses. Public endpoints still require HTTPS.

## Improvements and feature development

* Groovy scripts can now send process messages using `ctx.messages().emit()`, for example to start another process asynchronously. Messages are sent only after the transaction commits.
* Hierarchical dictionaries can load branches as users expand them.
* A collapsed form section can now show a summary in its header, such as the total value of an order.
* Designers can now assign a group to a process role by its exact name.
* The attachment list now shows image thumbnails. Users can navigate between files in the current folder directly from the preview.

## Fixes and stabilization

* Fixed an issue with archiving and restoring projects where multiple versions share the same process model.
* When a substitution ends, the substitute remains responsible for tasks they have already claimed.
* Date and time fields that require a past or future value now use the current time instead of midnight when validating entries for today.
