from odoo import fields, models


class LianaAccessToken(models.Model):
    """Cached OAuth access token of a backend.

    Tokens are committed on a cursor of their own while the caller's
    transaction is still open. They have their own table so that such a commit
    never conflicts with the caller's writes on the backend.
    """

    _name = "liana.access.token"
    _description = "Liana OAuth Access Token"
    _rec_name = "backend_id"
    # Rows are written with SQL, which would leave the log fields empty.
    _log_access = False

    backend_id = fields.Many2one(
        comodel_name="liana.backend",
        string="Liana Backend",
        required=True,
        readonly=True,
        ondelete="cascade",
    )

    token = fields.Char(
        string="Access Token",
        required=True,
        readonly=True,
    )

    expiry = fields.Datetime(
        string="Token Expiry",
        required=True,
        readonly=True,
    )

    fingerprint = fields.Char(
        string="Credential Fingerprint",
        required=True,
        readonly=True,
        help="Hash of the credentials the token was issued for. The token is "
             "ignored once the backend's credentials no longer match it.",
    )

    _backend_unique = models.Constraint(
        "UNIQUE(backend_id)",
        "A Liana backend can only have one access token.",
    )
