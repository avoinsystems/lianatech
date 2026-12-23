from odoo.tools import SQL
from odoo.tools.sql import column_exists

TABLE = "liana_backend"
# Credential columns of the pre-merge field pairs, merged by pre-migration.py
# except for the cached tokens, which are discarded.
SUFFIXES = (
    "address", "secret", "user", "realm",
    "auth_method", "client_id", "client_secret", "token_url",
    "oauth_scope", "access_token", "token_expiry",
)


def migrate(cr, version):
    """Drop the per-integration credential columns left by the merge.

    Odoo drops the columns of removed fields on its own at the end of the
    upgrade; doing it here makes sure the obsolete secrets leave the table
    together with the data that was merged.
    """
    for suffix in SUFFIXES:
        for prefix in ("liana_automation_", "liana_mailer_"):
            column = "%s%s" % (prefix, suffix)
            if column_exists(cr, TABLE, column):
                cr.execute(SQL(
                    "ALTER TABLE %s DROP COLUMN %s",
                    SQL.identifier(TABLE), SQL.identifier(column),
                ))
