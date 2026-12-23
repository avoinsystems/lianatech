import logging

from odoo.tools import SQL
from odoo.tools.sql import column_exists, rename_column

_logger = logging.getLogger(__name__)

TABLE = "liana_backend"
# The credentials of both integrations are merged into one set of
# ``liana_<suffix>`` fields. 19.0.1.3.0 only has the first four suffixes; the
# rest exist in databases that already ran the OAuth work. Cached tokens are not
# merged: they are short-lived and requested again when needed.
SUFFIXES = (
    "address", "secret", "user", "realm",
    "auth_method", "client_id", "client_secret", "token_url",
    "oauth_scope",
)


def migrate(cr, version):
    merged = []
    for suffix in SUFFIXES:
        target = "liana_%s" % suffix
        automation = "liana_automation_%s" % suffix
        mailer = "liana_mailer_%s" % suffix
        if not column_exists(cr, TABLE, target) and column_exists(cr, TABLE, automation):
            # Renaming keeps the Automation backends' values and stops the ORM
            # from creating the column and stamping the field default on them.
            rename_column(cr, TABLE, automation, target)
        if column_exists(cr, TABLE, target) and column_exists(cr, TABLE, mailer):
            merged.append((target, mailer))

    _log_discarded(cr, [mailer for _target, mailer in merged])
    for target, mailer in merged:
        # A backend only ever reads the half matching its integration, so the
        # Mailer half is taken as it is, NULLs included.
        cr.execute(SQL(
            "UPDATE %s SET %s = %s WHERE integration_type = %s",
            SQL.identifier(TABLE),
            SQL.identifier(target),
            SQL.identifier(mailer),
            "mailer",
        ))


def _log_discarded(cr, mailer_columns):
    """Name the Automation backends whose unused Mailer half held data."""
    if not mailer_columns:
        return
    filled = SQL(" OR ").join(
        SQL("%s IS NOT NULL", SQL.identifier(column)) for column in mailer_columns
    )
    cr.execute(SQL(
        "SELECT id, name FROM %s WHERE integration_type IS DISTINCT FROM %s AND (%s)",
        SQL.identifier(TABLE), "mailer", filled,
    ))
    for backend_id, name in cr.fetchall():
        _logger.warning(
            "Liana backend %s (id=%s) is an Automation backend carrying Liana "
            "Mailer credentials; they are dropped by the credential merge.",
            name, backend_id,
        )
