from odoo import api, fields, models, _
from odoo.exceptions import UserError

import requests
import json
import hashlib
import hmac
import datetime
import logging
import time
from urllib.parse import urlencode

import psycopg2
import pytz

_logger = logging.getLogger(__name__)

# --- General variables ---
BASE_PATH    = 'rest'
# Base path segment for the LianaMailer REST API. Unlike Automation (``rest``)
# the Mailer API is served under ``/api`` and V1 request bodies are positional
# JSON arrays rather than objects.
MAILER_BASE_PATH = 'api'
CONTENT_TYPE = 'application/json'
METHOD       = 'POST'
# Seconds a single Liana request may take. Both APIs are called from crons
# paging through their endpoints, so a stalled connection must not hold on to
# an Odoo worker indefinitely.
REQUEST_TIMEOUT = 30
# POST body: Liana Automation event/tracking payload (channel, no_duplicates, data, ...).
AUTOMATION_API_EVENT_PATH = "v1/import"
# POST body: empty object. Returns list of channels available on the account.
AUTOMATION_API_CHANNEL_LIST_PATH = "v1/channel/list"
# POST body: empty array. Returns the account's customer properties (field catalog).
MAILER_API_PROPERTIES_PATH = "v1/getCustomerProperties"
# POST body: keyed object with the list name/id, base64 CSV payload and folder.
# This is the only endpoint accepting a folder, both when creating a list and
# when moving an existing one.
MAILER_API_IMPORT_LIST_PATH = "v2/import/mailinglist"
# POST body: positional array [list_id, new_name, new_description]. The import
# endpoint cannot carry a description, so it is set in a follow-up call.
MAILER_API_EDIT_LIST_PATH = "v1/editMailingList"
# GET with URL parameters only. Returns recipient tracking events.
MAILER_API_EVENTS_PATH = "v3/events"

# Event types fetched from the Mailer ``events`` endpoint. The endpoint accepts
# a single type per request, so one paged request loop runs per type.
MAILER_EVENT_TYPE_OPEN = "mailopen"
MAILER_EVENT_TYPE_CLICK = "maillink"
MAILER_EVENT_TYPE_SUBSCRIBE = "list-join"
MAILER_FETCHED_EVENT_TYPES = (
    MAILER_EVENT_TYPE_OPEN,
    MAILER_EVENT_TYPE_CLICK,
    MAILER_EVENT_TYPE_SUBSCRIBE,
)
# Backend field switching contact chatter logging on per fetched event type.
MAILER_EVENT_CHATTER_FIELDS = {
    MAILER_EVENT_TYPE_OPEN: "mailer_log_open",
    MAILER_EVENT_TYPE_CLICK: "mailer_log_click",
    MAILER_EVENT_TYPE_SUBSCRIBE: "mailer_log_subscribe",
}
# Events are paged; the API documentation recommends pages of 100.
MAILER_EVENT_PAGE_SIZE = 100
# The API allows four requests per second at most.
MAILER_REQUEST_INTERVAL = 0.25
# Timezone the ``events`` endpoint expects ``at_start``/``at_end`` in.
MAILER_EVENT_TIMEZONE = "Europe/Helsinki"
# Events are re-fetched from slightly before the last run to catch events
# registered late by Liana. Duplicates are dropped on import.
MAILER_EVENT_FETCH_OVERLAP = datetime.timedelta(hours=1)
# Period covered by the very first fetch of a backend.
MAILER_EVENT_INITIAL_LOOKBACK = datetime.timedelta(days=7)
# Partner field carrying the Liana identity, matched against the Mailer
# property it is mapped to.
LIANA_EXTRA1_FIELD = "liana_extra1"

# Property handles reserved by LianaMailer; they must not be sent as custom
# properties in import payloads (see the API "Restrictions" documentation).
MAILER_RESERVED_PROPERTY_NAMES = frozenset({
    "admin", "archive", "delivery_id", "email", "id", "ip", "list_id",
    "list_name", "mail_id", "origin", "reason", "recipient_email",
    "recipient_sms", "scheduled", "sms", "subject", "tracking_id", "url",
    "useragent",
})

# XML ids of the default Liana server actions shipped in
# ``data/default_automations.xml``. Used by
# :meth:`LianaBackend.action_install_default_automations`.
DEFAULT_AUTOMATION_ACTION_XMLIDS = (
    "connector_liana.ir_actions_server_crm_lead_stage_changed",
    "connector_liana.ir_actions_server_sale_order_state_changed",
)

INTEGRATION_TYPE_AUTOMATION = "automation"
INTEGRATION_TYPE_MAILER = "mailer"
INTEGRATION_TYPE_NAMES = {
    INTEGRATION_TYPE_AUTOMATION: "Liana Automation",
    INTEGRATION_TYPE_MAILER: "Liana Mailer",
}

# Authentication schemes a backend can use. The legacy HMAC signing stays the
# default so backends configured before OAuth was available keep working.
AUTH_METHOD_HMAC = "hmac"
AUTH_METHOD_OAUTH = "oauth"
# LianaCloud token service shared by all Liana products. LianaAccount shows the
# token URL of each application, so the field is editable.
DEFAULT_TOKEN_URL = "https://tokens.lianacloud.com/token"
# Credentials are created per application and carry the product's scope plus
# its ``:read``/``:write``/``:delete`` sub-scopes. Automation enforces the
# sub-scopes, Mailer ignores them, so the bare product scope is requested.
OAUTH_SCOPE_AUTOMATION = "automation-api"
OAUTH_SCOPE_MAILER = "mailer-api"
INTEGRATION_OAUTH_SCOPES = {
    INTEGRATION_TYPE_AUTOMATION: OAUTH_SCOPE_AUTOMATION,
    INTEGRATION_TYPE_MAILER: OAUTH_SCOPE_MAILER,
}
# Base path segment of each integration's REST API.
INTEGRATION_BASE_PATHS = {
    INTEGRATION_TYPE_AUTOMATION: BASE_PATH,
    INTEGRATION_TYPE_MAILER: MAILER_BASE_PATH,
}
# Tokens live for 15 minutes. They are refreshed slightly early so a request
# cannot be sent with a token that expires while it is in flight.
TOKEN_EXPIRY_MARGIN = datetime.timedelta(seconds=60)
# Lifetime assumed when the token service answers without a usable
# ``expires_in``. It is shorter than the margin above, so such a token is used
# for the request at hand and never reused.
TOKEN_FALLBACK_LIFETIME = datetime.timedelta(seconds=30)
# How long storing a token may wait for another worker storing one for the same
# backend. The token is usable without being stored, so the wait is kept short.
TOKEN_LOCK_TIMEOUT = "5s"

# Records owned by each integration type, as ``(model, field)`` pairs. A backend
# cannot be retyped while any of them still points at it.
INTEGRATION_TYPE_REFERENCES = {
    INTEGRATION_TYPE_AUTOMATION: (
        ("liana.channel", "backend_id"),
        ("ir.actions.server", "liana_backend_id"),
        ("liana.event", "backend_id"),
    ),
    INTEGRATION_TYPE_MAILER: (
        ("liana.property", "backend_id"),
        ("liana.field.mapping", "backend_id"),
        ("liana.mailing.list", "liana_backend_id"),
        ("liana.mailer.event", "backend_id"),
    ),
}


class LianaError(Exception):
    pass


class LianaBackend(models.Model):
    _name = "liana.backend"
    _description = "Liana Integration Backend Configuration"

    name = fields.Char(required=True)

    integration_type = fields.Selection(
        selection=[
            (INTEGRATION_TYPE_AUTOMATION, "Liana Automation"),
            (INTEGRATION_TYPE_MAILER, "Liana Mailer"),
        ],
        string="Integration",
        required=True,
        default=INTEGRATION_TYPE_AUTOMATION,
        help="Integration this backend connects to. A backend serves one "
             "integration; configure a second backend for the other one.",
    )

    liana_address = fields.Char(
        string="Address",
        help="Base URL of the REST API of the Liana application this backend "
             "connects to, e.g. https://rest.lianamailer.com",
    )

    liana_auth_method = fields.Selection(
        selection=[
            (AUTH_METHOD_HMAC, "Signed request (legacy)"),
            (AUTH_METHOD_OAUTH, "OAuth 2.0 client credentials"),
        ],
        string="Authentication",
        required=True,
        default=AUTH_METHOD_HMAC,
        help="How requests to Liana are authenticated. OAuth 2.0 needs client "
             "credentials created for this backend's application in "
             "LianaAccount; credentials of one product are rejected by the "
             "other.",
    )

    liana_secret = fields.Char(
        string="Secret",
        copy=False,
    )

    liana_user = fields.Char(
        string="User",
        copy=False,
    )

    liana_realm = fields.Char(
        string="Realm",
    )

    liana_client_id = fields.Char(
        string="Client ID",
        copy=False,
    )

    liana_client_secret = fields.Char(
        string="Client Secret",
        copy=False,
    )

    liana_token_url = fields.Char(
        string="Token URL",
        default=DEFAULT_TOKEN_URL,
        help="OAuth 2.0 token endpoint of the Liana application this backend "
             "connects to, shown in LianaAccount below the credentials.",
    )

    liana_oauth_scope = fields.Char(
        string="Scope",
        compute="_compute_liana_oauth_scope",
        store=True,
        readonly=False,
        help="Scope requested from the token service. Leave empty to get "
             "every scope the credentials have.",
    )

    liana_token_expiry = fields.Datetime(
        string="Token Expiry",
        compute="_compute_liana_token_expiry",
        compute_sudo=True,
        help="Expiry of the cached OAuth access token, which is renewed "
             "automatically.",
    )

    mailing_list_folder = fields.Char(
        string="Mailing List Folder",
        help="Default Liana Mailer folder path for lists exported through this "
             "backend. Multi-level paths are supported and created on demand.",
        default="Odoo",
    )

    mailer_event_fetch_date = fields.Datetime(
        string="Events Fetched Until",
        readonly=True,
        copy=False,
        help="Start of the period covered by the next Liana Mailer event fetch. "
             "Set automatically after each successful fetch.",
    )

    mailer_log_chatter = fields.Boolean(
        string="Log Events on Contact Chatter",
        help="Log every imported Liana Mailer event of the types selected "
             "below as a note on the chatter of the matched contact. Off by "
             "default: a busy campaign posts a note per open and per click.",
    )

    mailer_log_open = fields.Boolean(
        string="Log Opens",
        default=True,
    )

    mailer_log_click = fields.Boolean(
        string="Log Clicks",
        default=True,
    )

    mailer_log_subscribe = fields.Boolean(
        string="Log Subscribes",
        default=True,
    )

    mailer_extra1_property_id = fields.Many2one(
        comodel_name="liana.property",
        string="Liana ID Property",
        compute="_compute_mailer_extra1_property_id",
        help="Liana Mailer property the contacts' Liana ID is exported to, "
             "taken from the field mappings below. When set, mailer events are "
             "matched to contacts by this property instead of the email address.",
    )

    property_ids = fields.One2many(
        comodel_name="liana.property",
        inverse_name="backend_id",
        string="Liana Properties",
    )

    mapping_ids = fields.One2many(
        comodel_name="liana.field.mapping",
        inverse_name="backend_id",
        string="Field Mappings",
    )

    liana_channel_id = fields.Many2one(
        comodel_name="liana.channel",
        string="Default Liana Channel",
        domain="[('backend_id', '=', id), ('system_name', 'not in', ('system', 'esp'))]",
    )

    @api.depends("integration_type")
    def _compute_liana_oauth_scope(self):
        """Follow the integration's default scope, keeping a typed-in one."""
        for backend in self:
            scope = backend.liana_oauth_scope
            default_scope = INTEGRATION_OAUTH_SCOPES.get(backend.integration_type)
            if default_scope and (
                not scope or scope in INTEGRATION_OAUTH_SCOPES.values()
            ):
                backend.liana_oauth_scope = default_scope

    @api.depends(
        "liana_client_id", "liana_client_secret", "liana_token_url",
        "liana_oauth_scope",
    )
    def _compute_liana_token_expiry(self):
        """Show the expiry of the cached token the backend can still use."""
        tokens = self.env["liana.access.token"].search([
            ("backend_id", "in", self._origin.ids),
        ])
        token_by_backend = {token.backend_id.id: token for token in tokens}
        for backend in self:
            token = token_by_backend.get(backend._origin.id)
            is_current = token and token.fingerprint == backend._token_fingerprint()
            backend.liana_token_expiry = token.expiry if is_current else False

    def _token_fingerprint(self):
        """Return a hash of the credentials a token is requested with.

        A cached token is only used while its fingerprint matches the backend.
        Changing the credentials therefore needs no cleanup, and a token stored
        late by a request still using the old credentials is ignored.
        """
        self.ensure_one()
        credentials = json.dumps([
            self.liana_client_id or "",
            self.liana_client_secret or "",
            self.liana_token_url or DEFAULT_TOKEN_URL,
            self.liana_oauth_scope or "",
        ])
        return hashlib.sha256(credentials.encode("utf-8")).hexdigest()

    def _get_access_token(self, force_refresh=False):
        """Return a valid OAuth access token.

        The cached token is reused until it is about to expire: the token
        service allows ten requests a minute per client id, so a token per API
        call would fail under load.
        """
        self.ensure_one()
        if not force_refresh:
            token = self._read_access_token()
            if token:
                return token
        return self._request_access_token()

    def _read_access_token(self):
        """Return the cached access token, or None when it cannot be used.

        The token is read through a cursor of its own: the caller's transaction
        only sees tokens committed before its snapshot, and would request a new
        one although another worker, or this one, already stored it. Only the
        token of a backend that is not committed yet is found in the caller's
        transaction instead.
        """
        self.ensure_one()
        domain = [("backend_id", "=", self.id)]
        field_names = ["token", "expiry", "fingerprint"]
        with self.env.registry.cursor() as cr:
            stored = self.env(cr=cr)["liana.access.token"].sudo().search_read(
                domain, field_names,
            )
        if not stored:
            stored = self.env["liana.access.token"].sudo().search_read(
                domain, field_names,
            )
        if not stored or stored[0]["fingerprint"] != self._token_fingerprint():
            return None
        if stored[0]["expiry"] - fields.Datetime.now() <= TOKEN_EXPIRY_MARGIN:
            return None
        return stored[0]["token"]

    def _request_access_token(self):
        """Run the OAuth 2.0 client credentials grant and cache the token.

        The parameters go in a form body; the token service answers a JSON
        body with ``400 invalid_request``.
        """
        self.ensure_one()
        payload = {
            "grant_type": "client_credentials",
            "client_id": self.liana_client_id,
            "client_secret": self.liana_client_secret,
        }
        if self.liana_oauth_scope:
            # Without a scope the token gets every scope of the credentials.
            payload["scope"] = self.liana_oauth_scope

        token_url = self.liana_token_url or DEFAULT_TOKEN_URL
        try:
            response = requests.post(
                token_url, data=payload, timeout=REQUEST_TIMEOUT,
            )
        except requests.exceptions.RequestException as err:
            raise LianaError(f"Token request failed: {err}") from err

        if response.status_code != 200:
            raise LianaError(self._token_error_message(response))

        try:
            result = response.json()
        except ValueError as err:
            raise LianaError(
                f"Unexpected response from the Liana token service: "
                f"{response.text!r}"
            ) from err
        token = result.get("access_token") if isinstance(result, dict) else None
        if not token:
            raise LianaError(
                f"Unexpected response from the Liana token service: {result!r}"
            )

        self._store_access_token(token, result.get("expires_in"))
        return token

    @staticmethod
    def _token_error_message(response):
        """Describe a refused token request in terms of what to do about it."""
        try:
            body = response.json()
        except ValueError:
            body = None
        error = body.get("error") if isinstance(body, dict) else None
        if error == "invalid_client":
            return (
                "Liana refused the client credentials (invalid_client). Check "
                "the client ID and secret; if the credentials have expired, "
                "create new ones in LianaAccount, and if the secret is lost, "
                "rotate it."
            )
        if error == "invalid_scope":
            return (
                "Liana refused the requested scope (invalid_scope). Request "
                "only scopes the credentials have, or leave the scope empty."
            )
        if error == "invalid_request":
            return (
                "Liana refused the token request (invalid_request). The "
                "parameters must be sent as a form."
            )
        if response.status_code == 429:
            retry_after = response.headers.get("Retry-After")
            return (
                "Too many token requests (rate_limit_exceeded). Retry after "
                f"{retry_after or 'a while'}s."
            )
        return (
            f"Token request failed with HTTP {response.status_code}: "
            f"{response.text!r}"
        )

    def _store_access_token(self, token, expires_in):
        """Cache an access token and the moment it expires.

        The token is committed through a cursor of its own, so that every
        worker shares it and it survives a rollback of the caller's
        transaction: the token service allows ten requests a minute per
        client id. A token that cannot be stored is still good for the request
        at hand, so a database error is logged rather than raised.
        """
        self.ensure_one()
        try:
            lifetime = datetime.timedelta(seconds=int(expires_in))
        except (TypeError, ValueError):
            lifetime = TOKEN_FALLBACK_LIFETIME
        expiry = fields.Datetime.now() + lifetime
        fingerprint = self._token_fingerprint()

        try:
            with self.env.registry.cursor() as cr:
                cr.execute("SET LOCAL lock_timeout = %s", (TOKEN_LOCK_TIMEOUT,))
                # The ORM has no upsert, and two workers can store the first
                # token of a backend at the same time. Selecting the backend
                # inserts nothing when it is not committed yet.
                cr.execute(
                    """
                    INSERT INTO liana_access_token
                        (backend_id, token, expiry, fingerprint)
                    SELECT id, %s, %s, %s FROM liana_backend WHERE id = %s
                    ON CONFLICT (backend_id) DO UPDATE
                    SET token = EXCLUDED.token,
                        expiry = EXCLUDED.expiry,
                        fingerprint = EXCLUDED.fingerprint
                    """,
                    (token, expiry, fingerprint, self.id),
                    log_exceptions=False,
                )
                is_committed = bool(cr.rowcount)
        except psycopg2.Error:
            _logger.warning(
                "Could not store the Liana access token of backend %s (id=%s); "
                "it is used for the current request only.",
                self.name, self.id, exc_info=True,
            )
            return

        if not is_committed:
            self._store_uncommitted_access_token({
                "token": token,
                "expiry": expiry,
                "fingerprint": fingerprint,
            })
        self.invalidate_recordset(["liana_token_expiry"], flush=False)

    def _store_uncommitted_access_token(self, values):
        """Cache the token of a backend only the current transaction can see."""
        self.ensure_one()
        access_tokens = self.env["liana.access.token"].sudo()
        stored = access_tokens.search([("backend_id", "=", self.id)])
        if stored:
            stored.write(values)
        else:
            access_tokens.create({"backend_id": self.id, **values})

    def _auth_headers(
        self, method, body, date_str, content_md5, full_api_path,
        force_refresh=False,
    ):
        """Build the authentication headers of one request.

        A backend is authenticated either with the legacy HMAC signature or
        with an OAuth 2.0 bearer token from the LianaCloud token service.
        """
        self.ensure_one()
        if self.liana_auth_method == AUTH_METHOD_OAUTH:
            token = self._get_access_token(force_refresh=force_refresh)
            return {
                "Authorization": f"Bearer {token}",
                "Content-Type": CONTENT_TYPE,
            }

        # Signature content order: Method, MD5, Content-Type, Date, Body, Path.
        # The path must include the query string exactly as requested.
        signature_payload = "\n".join([
            method,
            content_md5,
            CONTENT_TYPE,
            date_str,
            body,
            full_api_path,
        ])
        signature = hmac.new(
            (self.liana_secret or "").encode('utf-8'),
            signature_payload.encode('utf-8'),
            hashlib.sha256,
        ).hexdigest()

        return {
            "Authorization": f"{self.liana_realm} {self.liana_user}:{signature}",
            "Date": date_str,
            "Content-MD5": content_md5,
            "Content-Type": CONTENT_TYPE,
        }

    @staticmethod
    def _is_auth_failure(response):
        """Tell whether a response means the token was rejected or expired.

        Automation and Mailer v3 answer 401, while Mailer v1 and v2 answer
        HTTP 200 with ``succeed: false`` and a message starting with
        ``Unauthorized``. A 404 is never a token problem: Mailer v1 and v2
        return it for a missing or malformed header and for unknown URLs, and
        a new token fixes neither.
        """
        if response.status_code == 401:
            return True
        if response.status_code != 200:
            return False
        try:
            body = response.json()
        except ValueError:
            return False
        if not isinstance(body, dict) or body.get("succeed"):
            return False
        message = body.get("message")
        return isinstance(message, str) and message.startswith("Unauthorized")

    def _send_api_request(self, path, data, method=METHOD):
        """Send an authenticated request to a Liana REST API and return the JSON body.

        Only the base path segment and the body encoding differ between the
        Automation and Mailer APIs.

        V3 Mailer endpoints are GET-only and take their parameters in the URL,
        so ``path`` carries the query string and the signed body is empty.
        """
        self.ensure_one()

        body = "" if method == "GET" else json.dumps(data)

        # ISO 8601 date; PHP's 'c' format is roughly equivalent to isoformat().
        date_str = datetime.datetime.now().astimezone().isoformat(timespec='seconds')

        content_md5 = hashlib.md5(body.encode('utf-8')).hexdigest()

        base_path = INTEGRATION_BASE_PATHS[self.integration_type]
        full_api_path = f"/{base_path}/{path}"
        full_url = f"{self.liana_address.rstrip('/')}{full_api_path}"

        response = self._perform_request(
            method, full_url, body, date_str, content_md5, full_api_path,
        )
        is_oauth = self.liana_auth_method == AUTH_METHOD_OAUTH
        if is_oauth and self._is_auth_failure(response):
            # Tokens are short-lived, and the cached one can also have been
            # revoked. Fetch a new one and replay the request once.
            response = self._perform_request(
                method, full_url, body, date_str, content_md5,
                full_api_path, force_refresh=True,
            )

        try:
            response.raise_for_status()  # Raises an error for 4xx or 5xx responses
            return response.json()
        except requests.exceptions.RequestException as e:
            raise LianaError(f"API request failed: {str(e)}")

    def _perform_request(
        self, method, full_url, body, date_str, content_md5,
        full_api_path, force_refresh=False,
    ):
        """Send one attempt of a request and return the raw response."""
        headers = self._auth_headers(
            method, body, date_str, content_md5, full_api_path,
            force_refresh=force_refresh,
        )
        try:
            send = requests.get if method == "GET" else requests.post
            return send(
                full_url, data=body, headers=headers, timeout=REQUEST_TIMEOUT,
            )
        except requests.exceptions.RequestException as e:
            raise LianaError(f"API request failed: {str(e)}")

    def automation_send_api_request(self, path, data):
        """Sends an authenticated API request to Liana Automation."""
        return self._send_api_request(path, data)

    def mailer_send_api_request(self, path, params):
        """Send an authenticated request to the LianaMailer REST API.

        V1 endpoints identify parameters positionally, so ``params`` is a list
        there (empty for endpoints taking no parameters). V2 endpoints identify
        them by key, so ``params`` is a dict.
        """
        return self._send_api_request(path, params)

    def mailer_get_api_request(self, path, params):
        """Send an authenticated GET request to the LianaMailer REST API.

        V3 endpoints take all their parameters in the URL. The query string is
        built once and signed as part of the path, so it has to reach the
        request unchanged.
        """
        query = urlencode(params or {})
        return self._send_api_request(
            f"{path}?{query}" if query else path,
            None,
            method="GET",
        )

    def _has_credentials(self):
        """Tell whether the backend is configured for its auth method.

        OAuth needs the client credentials and the token endpoint, the legacy
        scheme the signing secret, user and realm.
        """
        self.ensure_one()
        if not self.liana_address:
            return False
        if self.liana_auth_method == AUTH_METHOD_OAUTH:
            return all((
                self.liana_client_id,
                self.liana_client_secret,
                self.liana_token_url,
            ))
        return all((self.liana_secret, self.liana_user, self.liana_realm))

    def _check_integration_type(self, expected):
        """Refuse to run one integration against the other's backend."""
        self.ensure_one()
        if self.integration_type != expected:
            raise UserError(_(
                "Backend %(backend)s is a %(actual)s backend and cannot be "
                "used for %(expected)s.",
                backend=self.display_name,
                actual=INTEGRATION_TYPE_NAMES[self.integration_type],
                expected=INTEGRATION_TYPE_NAMES[expected],
            ))

    def _check_automation_settings(self):
        self._check_integration_type(INTEGRATION_TYPE_AUTOMATION)
        if not self._has_credentials():
            raise UserError("Please fill in all Liana Automation settings to test the connection.")

    def _has_mailer_settings(self):
        self.ensure_one()
        return (
            self.integration_type == INTEGRATION_TYPE_MAILER
            and self._has_credentials()
        )

    def _check_mailer_settings(self):
        self._check_integration_type(INTEGRATION_TYPE_MAILER)
        if not self._has_mailer_settings():
            raise UserError(_("Please fill in all Liana Mailer settings first."))

    def test_mailer_connection(self):
        """Test connection to the LianaMailer API using the ``echoMessage`` endpoint."""
        self.ensure_one()
        self._check_mailer_settings()

        try:
            response = self.mailer_send_api_request("v1/echoMessage", ["hello"])
            if not (isinstance(response, dict) and response.get("result") == "hello"):
                raise LianaError(
                    f"Unexpected response from Liana Mailer: {response!r}"
                )
        except LianaError as err:
            raise UserError(str(err)) from err

        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Success"),
                "message": _("Liana Mailer connection successful!"),
                "type": "success",
                "sticky": False,
            },
        }

    def fetch_properties(self):
        """Call ``getCustomerProperties`` and upsert results into ``liana.property``.

        Returns the recordset of properties present for this backend after sync.
        """
        self.ensure_one()
        self._check_mailer_settings()

        response = self.mailer_send_api_request(MAILER_API_PROPERTIES_PATH, [])
        # Successful responses wrap the payload in a ``result`` list.
        if not isinstance(response, dict) or "result" not in response:
            raise LianaError(
                f"Unexpected response from Liana Mailer getCustomerProperties: {response!r}"
            )
        items = response.get("result")
        if not isinstance(items, list):
            raise LianaError(
                f"Unexpected response from Liana Mailer getCustomerProperties: {response!r}"
            )
        return self.env["liana.property"].sudo()._update_from_api(self, items)

    def action_fetch_liana_properties(self):
        """Refresh ``liana.property`` from the LianaMailer ``getCustomerProperties`` endpoint."""
        self.ensure_one()
        try:
            properties = self.fetch_properties()
        except LianaError as err:
            raise UserError(str(err)) from err
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Liana Properties"),
                "message": _("Fetched %s propert(y/ies) from Liana Mailer.") % len(properties),
                "type": "success",
                "sticky": False,
                "next": {"type": "ir.actions.client", "tag": "reload"},
            },
        }

    @api.depends("mapping_ids.partner_field_id", "mapping_ids.liana_property_id")
    def _compute_mailer_extra1_property_id(self):
        for backend in self:
            backend.mailer_extra1_property_id = backend._get_extra1_property()

    def _get_extra1_property(self):
        """Return the Mailer property the contacts' Liana ID is exported to."""
        self.ensure_one()
        mapping = self.mapping_ids.filtered(
            lambda m: m.partner_field_id.name == LIANA_EXTRA1_FIELD
        )
        return mapping[:1].liana_property_id

    def _get_mailer_event_types(self):
        """Return the Mailer event types fetched by this backend."""
        return MAILER_FETCHED_EVENT_TYPES

    def _get_mailer_chatter_event_types(self):
        """Return the event types this backend logs on the contact chatter."""
        self.ensure_one()
        if not self.mailer_log_chatter:
            return frozenset()
        return frozenset(
            event_type
            for event_type, field_name in MAILER_EVENT_CHATTER_FIELDS.items()
            if self[field_name]
        )

    def _mailer_event_datetime_param(self, value):
        """Format a naive UTC datetime as the local time the API expects."""
        local = pytz.utc.localize(value).astimezone(
            pytz.timezone(MAILER_EVENT_TIMEZONE)
        )
        return local.replace(tzinfo=None).isoformat(timespec="seconds")

    def _mailer_event_params(self, event_type, date_from, date_to, offset):
        """Build the query parameters of one ``events`` request."""
        self.ensure_one()
        params = {
            "type": event_type,
            "at_start": self._mailer_event_datetime_param(date_from),
            "at_end": self._mailer_event_datetime_param(date_to),
            "limit": MAILER_EVENT_PAGE_SIZE,
            "offset": offset,
            "sort": "at",
            "list_data": "true",
        }
        extra1_property = self._get_extra1_property()
        if extra1_property:
            # Recipient properties are omitted from the response unless asked
            # for by name.
            params["properties[0]"] = extra1_property.name
        return params

    def _fetch_mailer_event_page(self, event_type, date_from, date_to, offset):
        """Return one page of events, validating the response envelope."""
        self.ensure_one()
        response = self.mailer_get_api_request(
            MAILER_API_EVENTS_PATH,
            self._mailer_event_params(event_type, date_from, date_to, offset),
        )
        items = response.get("items") if isinstance(response, dict) else None
        if not isinstance(items, list):
            raise LianaError(
                f"Unexpected response from Liana Mailer "
                f"{MAILER_API_EVENTS_PATH}: {response!r}"
            )
        return items

    def fetch_mailer_events(self, date_from=None, date_to=None):
        """Import Liana Mailer events into ``liana.mailer.event``.

        One paged request loop runs per event type since the endpoint accepts a
        single type at a time. Without an explicit period the events since the
        previous fetch are imported and the high-water mark is moved forward;
        an explicit period leaves it untouched. Events the connector could not
        read also hold the high-water mark back, so a payload it does not
        understand is retried instead of being skipped for good.
        """
        self.ensure_one()
        self._check_mailer_settings()

        started_at = fields.Datetime.now()
        explicit_period = bool(date_to)
        date_to = date_to or started_at
        date_from = date_from or self.mailer_event_fetch_date or (
            date_to - MAILER_EVENT_INITIAL_LOOKBACK
        )

        events = self.env["liana.mailer.event"]
        skipped = 0
        for event_type in self._get_mailer_event_types():
            offset = 0
            while True:
                if offset:
                    # Stay below the four requests per second the API allows.
                    time.sleep(MAILER_REQUEST_INTERVAL)
                items = self._fetch_mailer_event_page(
                    event_type, date_from, date_to, offset,
                )
                imported, page_skipped = events._import_events(self, items)
                events |= imported
                skipped += page_skipped
                if len(items) < MAILER_EVENT_PAGE_SIZE:
                    break
                offset += MAILER_EVENT_PAGE_SIZE

        events._relink_unmatched(self)
        if skipped:
            _logger.warning(
                "Liana Mailer returned %s event(s) that backend %s (id=%s) could "
                "not read; the period is kept for the next fetch.",
                skipped, self.name, self.id,
            )
        elif not explicit_period:
            self.mailer_event_fetch_date = started_at - MAILER_EVENT_FETCH_OVERLAP
        return events

    def action_fetch_mailer_events(self):
        """Import Liana Mailer events and report how many were new."""
        self.ensure_one()
        try:
            events = self.fetch_mailer_events()
        except LianaError as err:
            raise UserError(str(err)) from err
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Liana Mailer Events"),
                "message": _("Imported %s new event(s) from Liana Mailer.") % len(events),
                "type": "success",
                "sticky": False,
                "next": {"type": "ir.actions.client", "tag": "reload"},
            },
        }

    def action_fetch_liana_channels(self):
        """Refresh `liana.channel` from the Liana Automation `channel/list` endpoint."""
        self.ensure_one()
        try:
            channels = self.fetch_channels()
        except LianaError as err:
            raise UserError(str(err)) from err
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Liana Channels"),
                "message": _("Fetched %s channel(s) from Liana Automation.") % len(channels),
                "type": "success",
                "sticky": False,
                "next": {"type": "ir.actions.client", "tag": "reload"},
            },
        }

    def test_automation_connection(self):
        """Test connection to Liana Automation API using pingpong endpoint.
        
        Shows a notification message to the user on success.
                
        Raises:
            UserError: If connection fails, settings are missing or the API
                response is unexpected
            
        Returns:
            dict: Client action to display success notification
        """
        self._check_automation_settings()

        expected_response = {"pong": "pong"}
        try:
            response = self.automation_send_api_request('v1/pingpong', {"ping": "pong"})
            if response != expected_response:
                raise LianaError(
                    f"Unexpected response from Liana Automation: {response}"
                )
        except LianaError as err:
            raise UserError(str(err)) from err

        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': 'Success',
                'message': 'Liana Automation connection successful!',
                'type': 'success',
                'sticky': False,
            }
        }

    def fetch_channels(self):
        """Call channel/list and upsert results into liana.channel.

        Returns the recordset of channels present for this backend after sync.
        """
        self.ensure_one()
        self._check_automation_settings()

        response = self.automation_send_api_request(
            AUTOMATION_API_CHANNEL_LIST_PATH, {}
        )
        # Automation reports some errors, such as an unknown method, as
        # HTTP 200 with a ``message`` envelope.
        if isinstance(response, dict) and "message" in response:
            raise LianaError(
                f"Liana Automation channel/list failed: {response.get('message')}"
            )
        if not isinstance(response, list):
            raise LianaError(
                f"Unexpected response from Liana Automation channel/list: {response!r}"
            )
        return self.env["liana.channel"].sudo()._update_from_api(self, response)

    def action_install_default_automations(self):
        """Stamp this backend (+ its default channel) onto the shipped Liana
        automation templates and activate them.

        The two template rules are created (inactive, with no backend/channel)
        by ``data/default_automations.xml``. This action makes them runnable
        by filling in the missing backend/channel references and flipping the
        parent ``base.automation`` records to active.

        Re-running the action is safe: it overwrites the same fields on the
        same records (looked up by XML id).
        """
        self.ensure_one()
        if not self.liana_channel_id:
            raise UserError(_(
                "Pick a default Liana channel before installing the default "
                "automations."
            ))
        actions = self.env["ir.actions.server"]
        missing = []
        for xmlid in DEFAULT_AUTOMATION_ACTION_XMLIDS:
            action = self.env.ref(xmlid, raise_if_not_found=False)
            if action:
                actions |= action
            else:
                missing.append(xmlid)
        if missing:
            raise UserError(_(
                "Default Liana automation templates are missing: %s. "
                "Reinstall or update the connector_liana module."
            ) % ", ".join(missing))

        actions.write({
            "liana_backend_id": self.id,
            "liana_channel_id": self.liana_channel_id.id,
        })
        actions.mapped("base_automation_id").write({"active": True})

        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Liana Automations"),
                "message": _(
                    "Installed %s default Liana automation(s) using channel %s."
                ) % (len(actions), self.liana_channel_id.display_name),
                "type": "success",
                "sticky": False,
            },
        }

    def _build_recipient_values(self, partner):
        """Build the LianaMailer recipient dict for a ``res.partner``.

        ``email`` is always taken from the partner; the configured field
        mappings add custom property values keyed by their Liana property name.
        Reserved property names are skipped defensively.
        """
        self.ensure_one()
        values = {"email": partner.email}
        for mapping in self.mapping_ids:
            property_name = mapping.liana_property_id.name
            field_name = mapping.partner_field_id.name
            if not property_name or not field_name:
                continue
            if property_name in MAILER_RESERVED_PROPERTY_NAMES:
                continue
            raw = partner[field_name]
            if raw is False or raw is None:
                raw = ""
            elif not isinstance(raw, (str, int, float)):
                raw = str(raw)
            values[property_name] = raw
        return values

    @api.model
    def _get_default_backend(self, integration_type=None):
        """Return the unique backend of ``integration_type``, or empty recordset.

        Used as the implicit fallback when a Liana action does not pin a
        specific backend and exactly one is configured for the integration.
        """
        domain = [("integration_type", "=", integration_type)] if integration_type else []
        backends = self.sudo().search(domain, limit=2)
        return backends if len(backends) == 1 else self.browse()

    def write(self, vals):
        new_type = vals.get("integration_type")
        if new_type:
            for backend in self:
                if backend.integration_type != new_type:
                    backend._check_retype_allowed()
        return super().write(vals)

    def _check_retype_allowed(self):
        """Refuse to change the integration type while it is still in use."""
        self.ensure_one()
        used_by = []
        for model_name, field_name in INTEGRATION_TYPE_REFERENCES[self.integration_type]:
            count = self.env[model_name].sudo().search_count([(field_name, "=", self.id)])
            if count:
                used_by.append("%s (%s)" % (self.env[model_name]._description, count))
        if used_by:
            raise UserError(_(
                "Backend %(backend)s cannot change integration because it is "
                "still used by: %(records)s.",
                backend=self.display_name,
                records=", ".join(used_by),
            ))

