# 2026.12.3

## Key highlights

* Redesigned the Features Store. The new catalog lets users browse Features by category, filter and search them, and explore the interactive CUBE guide. Feature details provide previews of lists and forms, as well as a presentation of Wiki pages. Designers can configure and add a selected Feature while retaining the menu context. Previews do not save data or execute actions.
* The Dictionary control can now display values in a dropdown tree, allowing users to select a single record while seeing its place in the hierarchy. Designers enable this view in the form builder using the existing dictionary source configuration. Search operates within a hierarchy built from up to 5,000 filtered records. **The previous standalone tree control has been discontinued.** Before upgrading, review forms that use it and adapt their configuration.
* Restored and enhanced the embedded application Feature (Frame Extension). It can be configured in the Features Store, with configurable parameters and an expanded view. The embedded application must be available over HTTPS and permit iframe embedding.

## Changes for administrators

* External applications exposing List and Form Features compatible with the Aurea API can now connect to the platform over public HTTPS URLs, without having to run in the same network as Aurea. Application settings support API key and OAuth2 Client Credentials authentication using organization credentials, as well as connection checks and a preview of available Features. The existing application registration mechanism remains available.

## Improvements and feature development

* Modeler now displays the project version next to the project name. The Aurea release history on the About page has also been redesigned, with a searchable version selector, navigation between releases, and direct links to individual release notes.

## Fixes and stabilization

* Improved consistency between the form builder layout and Form Demo, particularly phone and tablet previews, column layouts, and the option to fill the remaining space in a row. Resetting the demo form restores its initial state, including configured default values.
* Corrected how newly uploaded attachments and subsequent attachment versions are assigned to form fields and the attachment panel, including when files have identical names.
