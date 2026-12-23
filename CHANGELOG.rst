Liana Connector 19.0-2026.12.08 (2026-12-08)
=============================================

General
-------

- **OAuth 2 authentication support**

  Backends can now authenticate with Liana using OAuth 2 (client ID and
  client secret) in addition to the existing HMAC authentication (realm,
  user and secret). The authentication method is chosen on the backend.

  The backend form has also been simplified: both LianaAutomation and
  LianaMailer backends now share a single set of API connection fields.
  Existing backend credentials are migrated automatically.


Liana Connector 19.0-2026.09.22 (2026-09-22)
============================================

LianaMailer
-----------

- **Added LianaMailer integration**

  Odoo contacts can now be synchronized to LianaMailer mailing lists.

  - Mailing lists are managed in Odoo and exported to a configurable
    folder in LianaMailer, together with the list description.
  - Contacts can be added to mailing lists directly from the contact list
    view.
  - Odoo fields can be mapped to LianaMailer properties, so the contact
    data in LianaMailer stays up to date.
  - The contact form shows a smart button for the mailing lists the
    contact belongs to.

- **Mailer events in Odoo**

  Email events from LianaMailer, such as opens, clicks and subscriptions,
  are fetched to Odoo periodically and shown on the related contacts.

  Optionally, opens, clicks and subscriptions can also be logged to the
  contact's chatter. This can be configured per event type on the backend.


General
-------

- **Separate backends for LianaAutomation and LianaMailer**

  Each backend is now dedicated to either LianaAutomation or LianaMailer,
  and only shows the settings relevant to that integration.

- **Reorganized menus**

  The Liana app menus have been reorganized to accommodate the new
  LianaMailer features.

- **Reliability and security improvements**

  - Mailer features are only visible to users with the appropriate access
    rights.
  - LianaMailer properties that are still used by a field mapping are no
    longer removed, which prevents exports from silently losing data.


Liana Connector 19.0-2026.06.11 (2026-06-11)
============================================

LianaAutomation
---------------

- **New options for automation actions**

  - **Allow Identity Update**: choose whether changes to the contact's
    identity data, such as email address, are sent to LianaAutomation.
  - **Send Extra1**: send a unique identifier to LianaAutomation so that
    contacts can still be tracked if their email address changes.
  - **No Duplicates** is now enabled by default for new actions.

- **User interface improvements**

  - The dashboard now opens in the pivot view by default.
  - The event list now shows the creation date of each event.


Liana Connector 19.0-2026.05.21 (2026-05-21)
============================================

General
-------

- **First version of the Liana Connector for Odoo 19**

  Connects Odoo to LianaAutomation. Changes in Odoo, such as a lead moving
  to a new stage or a sales order changing state, can trigger automated
  marketing journeys in LianaAutomation. Default automations for leads and
  sales orders are included, and a dashboard gives an overview of the
  events sent to Liana.
