from unittest.mock import patch

import requests

from odoo import SUPERUSER_ID, api
from odoo.exceptions import UserError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

from odoo.addons.connector_liana.models import liana_backend as liana_backend_module

# ``expires_in`` of a token that has already expired when it is stored.
EXPIRED = -300


class FakeResponse:
    """Minimal stand-in for a ``requests`` response object."""

    def __init__(self, status_code=200, json_data=None, headers=None, text=""):
        self.status_code = status_code
        self._json_data = json_data
        self.headers = headers or {}
        self.text = text

    def json(self):
        if self._json_data is None:
            raise ValueError("no JSON body")
        return self._json_data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.exceptions.HTTPError(
                f"{self.status_code} Error", response=self,
            )


def token_response(access_token="token-1", expires_in=900, scope="automation-api"):
    return FakeResponse(json_data={
        "access_token": access_token,
        "token_type": "Bearer",
        "expires_in": expires_in,
        "scope": scope,
    })


class TestLianaBackendAutomationConnection(TransactionCase):

    def _create_full_backend(self):
        return self.env["liana.backend"].create(
            {
                "name": "Test backend",
                "liana_address": "https://automation.example.test",
                "liana_secret": "test-secret-key",
                "liana_user": "api-user",
                "liana_realm": "TestRealm",
            }
        )

    @patch.object(liana_backend_module.requests, "post")
    def test_test_automation_connection_success(self, mock_post):
        """A ping answered with a pong reports success to the user."""
        mock_response = mock_post.return_value
        mock_response.json.return_value = {"pong": "pong"}
        mock_response.raise_for_status.return_value = None

        backend = self._create_full_backend()
        result = backend.test_automation_connection()

        mock_post.assert_called_once()
        called_kwargs = mock_post.call_args.kwargs
        self.assertEqual(called_kwargs.get("data"), '{"ping": "pong"}')
        self.assertIn("Authorization", called_kwargs["headers"])
        self.assertEqual(
            called_kwargs["timeout"], liana_backend_module.REQUEST_TIMEOUT,
        )

        self.assertEqual(result["type"], "ir.actions.client")
        self.assertEqual(result["tag"], "display_notification")
        self.assertEqual(result["params"]["type"], "success")

    def test_test_automation_connection_missing_settings(self):
        """Incomplete credentials are caught before any request is sent."""
        backend = self.env["liana.backend"].create(
            {
                "name": "Incomplete",
                "liana_address": "https://example.test",
            }
        )
        with self.assertRaises(UserError) as cm:
            backend.test_automation_connection()
        self.assertIn("Please fill in all Liana Automation settings", str(cm.exception))

    @patch.object(liana_backend_module.requests, "post")
    def test_test_automation_connection_unexpected_response(self, mock_post):
        """A 200 that is not a pong is reported as an unexpected response."""
        mock_response = mock_post.return_value
        mock_response.json.return_value = {"unexpected": True}
        mock_response.raise_for_status.return_value = None

        backend = self._create_full_backend()
        with self.assertRaises(UserError) as cm:
            backend.test_automation_connection()
        self.assertIn("Unexpected response from Liana Automation", str(cm.exception))

    @patch.object(liana_backend_module.requests, "post")
    def test_test_automation_connection_request_failure(self, mock_post):
        """A transport error is reported as a failed API request."""
        mock_post.side_effect = requests.exceptions.Timeout("too slow")

        backend = self._create_full_backend()
        with self.assertRaises(UserError) as cm:
            backend.test_automation_connection()
        self.assertIn("API request failed", str(cm.exception))


class TestLianaBackendMailerConnection(TransactionCase):

    def _create_full_backend(self):
        return self.env["liana.backend"].create(
            {
                "name": "Test mailer backend",
                "integration_type": "mailer",
                "liana_address": "https://rest.example.test",
                "liana_secret": "mailer-secret",
                "liana_user": "mailer-user",
                "liana_realm": "MailerRealm",
            }
        )

    @patch.object(liana_backend_module.requests, "post")
    def test_test_mailer_connection_success(self, mock_post):
        """An echoed message reports success to the user."""
        mock_response = mock_post.return_value
        mock_response.json.return_value = {"result": "hello"}
        mock_response.raise_for_status.return_value = None

        backend = self._create_full_backend()
        result = backend.test_mailer_connection()

        mock_post.assert_called_once()
        called_kwargs = mock_post.call_args.kwargs
        self.assertEqual(called_kwargs.get("data"), '["hello"]')
        self.assertEqual(
            called_kwargs["timeout"], liana_backend_module.REQUEST_TIMEOUT,
        )
        self.assertEqual(result["params"]["type"], "success")

    def test_test_mailer_connection_missing_settings(self):
        """Incomplete credentials are caught before any request is sent."""
        backend = self.env["liana.backend"].create(
            {
                "name": "Incomplete",
                "integration_type": "mailer",
                "liana_address": "https://rest.example.test",
            }
        )
        with self.assertRaises(UserError) as cm:
            backend.test_mailer_connection()
        self.assertIn("Please fill in all Liana Mailer settings", str(cm.exception))

    @patch.object(liana_backend_module.requests, "post")
    def test_test_mailer_connection_unexpected_response(self, mock_post):
        """A 200 echoing something else is reported as an unexpected response."""
        mock_response = mock_post.return_value
        mock_response.json.return_value = {"result": "goodbye"}
        mock_response.raise_for_status.return_value = None

        backend = self._create_full_backend()
        with self.assertRaises(UserError) as cm:
            backend.test_mailer_connection()
        self.assertIn("Unexpected response from Liana Mailer", str(cm.exception))

    @patch.object(liana_backend_module.requests, "post")
    def test_test_mailer_connection_request_failure(self, mock_post):
        """A transport error is reported as a failed API request."""
        mock_post.side_effect = requests.exceptions.Timeout("too slow")

        backend = self._create_full_backend()
        with self.assertRaises(UserError) as cm:
            backend.test_mailer_connection()
        self.assertIn("API request failed", str(cm.exception))


class TestLianaBackendOAuth(TransactionCase):
    """OAuth 2.0 client credentials authentication against both APIs."""

    def _create_automation_backend(self, **values):
        return self.env["liana.backend"].create({
            "name": "OAuth automation backend",
            "liana_address": "https://automation.example.test",
            "liana_auth_method": "oauth",
            "liana_client_id": "client-id",
            "liana_client_secret": "client-secret",
            **values,
        })

    def _create_mailer_backend(self, **values):
        return self.env["liana.backend"].create({
            "name": "OAuth mailer backend",
            "integration_type": "mailer",
            "liana_address": "https://rest.example.test",
            "liana_auth_method": "oauth",
            "liana_client_id": "mailer-client-id",
            "liana_client_secret": "mailer-client-secret",
            **values,
        })

    @patch.object(liana_backend_module.requests, "post")
    def test_token_is_requested_as_a_form_and_sent_as_bearer(self, mock_post):
        """The token is asked for as form data and sent back as a bearer header."""
        mock_post.side_effect = [
            token_response(),
            FakeResponse(json_data={"pong": "pong"}),
        ]

        backend = self._create_automation_backend()
        backend.test_automation_connection()

        self.assertEqual(mock_post.call_count, 2)
        token_call, api_call = mock_post.call_args_list
        self.assertEqual(
            token_call.args[0], liana_backend_module.DEFAULT_TOKEN_URL,
        )
        self.assertEqual(token_call.kwargs["data"], {
            "grant_type": "client_credentials",
            "client_id": "client-id",
            "client_secret": "client-secret",
            "scope": liana_backend_module.OAUTH_SCOPE_AUTOMATION,
        })
        self.assertEqual(
            api_call.kwargs["headers"]["Authorization"], "Bearer token-1",
        )
        # The signed-request headers have no place in an OAuth request.
        self.assertNotIn("Content-MD5", api_call.kwargs["headers"])

    @patch.object(liana_backend_module.requests, "post")
    def test_token_is_cached_between_calls(self, mock_post):
        """A second API call reuses the stored token instead of asking for a new one."""
        mock_post.side_effect = [
            token_response(),
            FakeResponse(json_data={"pong": "pong"}),
            FakeResponse(json_data={"pong": "pong"}),
        ]

        backend = self._create_automation_backend()
        backend.test_automation_connection()
        backend.test_automation_connection()

        # One token request for two API calls.
        self.assertEqual(mock_post.call_count, 3)
        self.assertEqual(backend._read_access_token(), "token-1")
        self.assertTrue(backend.liana_token_expiry)

        # The token of other credentials is not shown as the current one.
        backend.liana_client_secret = "rotated-secret"
        self.assertFalse(backend.liana_token_expiry)

    @patch.object(liana_backend_module.requests, "post")
    def test_expired_token_is_renewed(self, mock_post):
        """A token past its expiry is replaced before the API call goes out."""
        mock_post.side_effect = [
            token_response(access_token="token-2"),
            FakeResponse(json_data={"pong": "pong"}),
        ]

        backend = self._create_automation_backend()
        backend._store_access_token("stale", EXPIRED)
        backend.test_automation_connection()

        self.assertEqual(mock_post.call_count, 2)
        self.assertEqual(
            mock_post.call_args_list[-1].kwargs["headers"]["Authorization"],
            "Bearer token-2",
        )
        self.assertEqual(backend._read_access_token(), "token-2")

    def _committed_backend(self, **values):
        """Return a committed backend in a transaction of its own.

        The test transaction cannot see a backend committed after its
        snapshot, so a caller's transaction is opened after the commit, as in
        production. It is rolled back at the end of the test.
        """
        with self.registry.cursor() as cr:
            env = api.Environment(cr, SUPERUSER_ID, {})
            backend_id = env["liana.backend"].create({
                "name": "Committed OAuth backend",
                "liana_auth_method": "oauth",
                "liana_client_id": "client-id",
                "liana_client_secret": "client-secret",
                **values,
            }).id

        def delete_backend():
            with self.registry.cursor() as cr:
                cr.execute("DELETE FROM liana_backend WHERE id = %s", (backend_id,))

        self.addCleanup(delete_backend)
        return self._in_new_transaction(self.env["liana.backend"].browse(backend_id))

    def _in_new_transaction(self, backend):
        """Return the backend in another transaction, as another worker sees it."""
        cr = self.registry.cursor()
        self.addCleanup(cr.close)
        return backend.with_env(api.Environment(cr, SUPERUSER_ID, {}))

    def _committed_token(self, backend):
        with self.registry.cursor() as cr:
            cr.execute(
                "SELECT token FROM liana_access_token WHERE backend_id = %s",
                (backend.id,),
            )
            return cr.fetchone()[0]

    @patch.object(liana_backend_module.requests, "get")
    @patch.object(liana_backend_module.requests, "post")
    def test_event_fetch_with_new_token_can_be_flushed(self, mock_post, mock_get):
        """Storing a token does not conflict with the fetch's own backend write."""
        mock_post.return_value = token_response(scope="mailer-api")
        mock_get.return_value = FakeResponse(json_data={"items": []})
        backend = self._committed_backend(
            integration_type="mailer",
            liana_address="https://rest.example.test",
        )
        self._in_new_transaction(backend)._store_access_token("stale", EXPIRED)

        backend.fetch_mailer_events()
        backend.env.flush_all()

        mock_post.assert_called_once()
        self.assertTrue(backend.mailer_event_fetch_date)
        self.assertEqual(self._committed_token(backend), "token-1")

    def test_token_is_committed_despite_writes_on_the_backend(self):
        """Neither pending nor flushed backend writes hold the token back."""
        backend = self._committed_backend()

        backend.name = "Pending write"
        backend._store_access_token("token-1", 900)
        self.assertEqual(self._committed_token(backend), "token-1")

        # Once flushed, this transaction holds the lock of the backend row.
        backend.env.flush_all()
        backend._store_access_token("token-2", 900)
        self.assertEqual(self._committed_token(backend), "token-2")

        backend.name = "Written after the token"
        backend.env.flush_all()

    @patch.object(liana_backend_module.requests, "post")
    def test_open_transaction_reuses_token_of_another_worker(self, mock_post):
        """A token committed after this transaction's snapshot is still found."""
        backend = self._committed_backend()
        # Reading the backend takes the snapshot of its transaction.
        self.assertEqual(backend.name, "Committed OAuth backend")
        self.assertFalse(backend.liana_token_expiry)

        self._in_new_transaction(backend)._store_access_token("shared", 900)

        self.assertEqual(backend._get_access_token(), "shared")
        mock_post.assert_not_called()

    @patch.object(liana_backend_module.requests, "post")
    def test_token_of_old_credentials_is_ignored(self, mock_post):
        """Changed credentials get their own token, whenever the old one came."""
        mock_post.side_effect = [
            token_response(access_token="new-1"),
            token_response(access_token="new-2"),
        ]
        backend = self._committed_backend()
        in_flight = self._in_new_transaction(backend)
        in_flight._store_access_token("old", 900)
        self.assertEqual(backend._get_access_token(), "old")

        backend.liana_client_secret = "rotated-secret"
        self.assertEqual(backend._get_access_token(), "new-1")

        # A request that started before the change stores its token afterwards.
        in_flight._store_access_token("old-late", 900)
        self.assertEqual(self._committed_token(backend), "old-late")
        self.assertEqual(backend._get_access_token(), "new-2")
        self.assertEqual(mock_post.call_count, 2)

    @patch.object(liana_backend_module, "TOKEN_LOCK_TIMEOUT", "100ms")
    @patch.object(liana_backend_module.requests, "post")
    def test_locked_token_does_not_fail_the_request(self, mock_post):
        """A token that cannot be stored is used anyway, and logged."""
        mock_post.return_value = token_response(access_token="token-2")
        backend = self._committed_backend()
        self._in_new_transaction(backend)._store_access_token("stale", EXPIRED)

        with self.registry.cursor() as cr:
            cr.execute(
                "SELECT id FROM liana_access_token WHERE backend_id = %s FOR UPDATE",
                (backend.id,),
            )
            with self.assertLogs(liana_backend_module._logger, "WARNING") as logs:
                token = backend._get_access_token()

        self.assertEqual(token, "token-2")
        self.assertIn("Could not store the Liana access token", logs.output[0])
        self.assertEqual(self._committed_token(backend), "stale")
        # The caller's transaction is still usable.
        backend.name = "Written after the timeout"
        backend.env.flush_all()

    @patch.object(liana_backend_module.requests, "post")
    def test_automation_401_triggers_one_refresh_and_retry(self, mock_post):
        """Automation rejects a stale token with 401, so it is refreshed and retried."""
        mock_post.side_effect = [
            token_response(),
            FakeResponse(status_code=401),
            token_response(access_token="token-2"),
            FakeResponse(json_data={"pong": "pong"}),
        ]

        backend = self._create_automation_backend()
        backend.test_automation_connection()

        self.assertEqual(mock_post.call_count, 4)
        self.assertEqual(
            mock_post.call_args_list[-1].kwargs["headers"]["Authorization"],
            "Bearer token-2",
        )

    @patch.object(liana_backend_module.requests, "post")
    def test_mailer_404_is_not_retried(self, mock_post):
        """A 404 is not a token problem, so it costs no token request."""
        mock_post.side_effect = [
            token_response(scope="mailer-api"),
            FakeResponse(status_code=404),
        ]

        backend = self._create_mailer_backend()
        with self.assertRaises(UserError) as cm:
            backend.test_mailer_connection()
        self.assertIn("API request failed", str(cm.exception))
        self.assertEqual(mock_post.call_count, 2)

    @patch.object(liana_backend_module.requests, "post")
    def test_mailer_unauthorized_envelope_triggers_refresh_and_retry(self, mock_post):
        """Mailer v1 and v2 reject an expired token as HTTP 200 with succeed: false."""
        mock_post.side_effect = [
            token_response(scope="mailer-api"),
            FakeResponse(json_data={
                "succeed": False,
                "message": "Unauthorized (token expired) ",
            }),
            token_response(access_token="token-2", scope="mailer-api"),
            FakeResponse(json_data={"result": "hello"}),
        ]

        backend = self._create_mailer_backend()
        backend.test_mailer_connection()

        self.assertEqual(mock_post.call_count, 4)

    @patch.object(liana_backend_module.requests, "get")
    @patch.object(liana_backend_module.requests, "post")
    def test_mailer_v3_401_triggers_refresh_and_retry(self, mock_post, mock_get):
        """Mailer v3 rejects a stale token with a plain 401 on its GET endpoints."""
        mock_post.side_effect = [
            token_response(scope="mailer-api"),
            token_response(access_token="token-2", scope="mailer-api"),
        ]
        mock_get.side_effect = [
            FakeResponse(status_code=401),
            FakeResponse(json_data={"items": []}),
        ]

        backend = self._create_mailer_backend()
        result = backend.mailer_get_api_request("v3/events", {"type": "mailopen"})

        self.assertEqual(result, {"items": []})
        self.assertEqual(mock_get.call_count, 2)
        self.assertEqual(
            mock_get.call_args_list[-1].kwargs["headers"]["Authorization"],
            "Bearer token-2",
        )

    @patch.object(liana_backend_module.requests, "post")
    def test_second_rejection_is_not_retried(self, mock_post):
        """A refreshed token that is rejected again raises instead of looping."""
        mock_post.side_effect = [
            token_response(),
            FakeResponse(status_code=401),
            token_response(access_token="token-2"),
            FakeResponse(status_code=401),
        ]

        backend = self._create_automation_backend()
        with self.assertRaises(UserError) as cm:
            backend.test_automation_connection()
        self.assertIn("API request failed", str(cm.exception))
        self.assertEqual(mock_post.call_count, 4)

    @patch.object(liana_backend_module.requests, "post")
    def test_trailing_slash_in_address_is_ignored(self, mock_post):
        """A trailing slash must not produce a ``//api`` URL, which Liana 404s."""
        mock_post.side_effect = [
            token_response(scope="mailer-api"),
            FakeResponse(json_data={"result": "hello"}),
        ]

        backend = self._create_mailer_backend(
            liana_address="https://rest.example.test/",
        )
        backend.test_mailer_connection()

        self.assertEqual(
            mock_post.call_args_list[-1].args[0],
            "https://rest.example.test/api/v1/echoMessage",
        )

    @patch.object(liana_backend_module.requests, "post")
    def test_invalid_client_is_reported(self, mock_post):
        """The token endpoint's own error code reaches the user."""
        mock_post.return_value = FakeResponse(
            status_code=401, json_data={"error": "invalid_client"},
        )

        backend = self._create_automation_backend()
        with self.assertRaises(UserError) as cm:
            backend.test_automation_connection()
        self.assertIn("invalid_client", str(cm.exception))

    @patch.object(liana_backend_module.requests, "post")
    def test_rate_limited_token_request_is_reported(self, mock_post):
        """A throttled token request reports the delay the server asked for."""
        mock_post.return_value = FakeResponse(
            status_code=429,
            json_data={"error": "rate_limit_exceeded"},
            headers={"Retry-After": "30"},
        )

        backend = self._create_automation_backend()
        with self.assertRaises(UserError) as cm:
            backend.test_automation_connection()
        self.assertIn("30", str(cm.exception))

    def test_missing_oauth_settings_are_refused(self):
        """OAuth without a client id or secret is caught before any request."""
        backend = self.env["liana.backend"].create({
            "name": "Incomplete OAuth",
            "liana_address": "https://automation.example.test",
            "liana_auth_method": "oauth",
        })
        with self.assertRaises(UserError) as cm:
            backend.test_automation_connection()
        self.assertIn("Please fill in all Liana Automation settings", str(cm.exception))

    def test_signed_settings_do_not_satisfy_oauth(self):
        """Signed-request credentials do not make an OAuth backend usable."""
        backend = self.env["liana.backend"].create({
            "name": "Mixed up",
            "integration_type": "mailer",
            "liana_address": "https://rest.example.test",
            "liana_auth_method": "oauth",
            "liana_secret": "secret",
            "liana_user": "user",
            "liana_realm": "Realm",
        })
        self.assertFalse(backend._has_mailer_settings())

    def test_oauth_scope_follows_the_integration(self):
        """The default scope changes with the integration the backend serves."""
        backend = self.env["liana.backend"].create({"name": "Scoped"})
        self.assertEqual(
            backend.liana_oauth_scope, liana_backend_module.OAUTH_SCOPE_AUTOMATION,
        )

        backend.integration_type = "mailer"
        self.assertEqual(
            backend.liana_oauth_scope, liana_backend_module.OAUTH_SCOPE_MAILER,
        )

    def test_custom_oauth_scope_survives_a_type_change(self):
        """A hand-written scope is not overwritten when the integration changes."""
        backend = self.env["liana.backend"].create({
            "name": "Narrow scope",
            "liana_oauth_scope": "automation-api:read",
        })
        backend.integration_type = "mailer"
        self.assertEqual(backend.liana_oauth_scope, "automation-api:read")


@tagged("post_install", "-at_install")
class TestLianaBackendIntegrationType(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.automation_backend = cls.env["liana.backend"].create({
            "name": "Automation backend",
            "integration_type": "automation",
        })
        cls.mailer_backend = cls.env["liana.backend"].create({
            "name": "Mailer backend",
            "integration_type": "mailer",
        })

    def test_default_integration_type_is_automation(self):
        """A backend created without a type serves Liana Automation."""
        backend = self.env["liana.backend"].create({"name": "Untyped"})
        self.assertEqual(backend.integration_type, "automation")

    def test_default_backend_is_scoped_by_integration_type(self):
        """The implicit backend is the unique one of its integration, if any."""
        backends = self.env["liana.backend"]
        self.assertEqual(
            backends._get_default_backend("automation"), self.automation_backend
        )
        self.assertEqual(
            backends._get_default_backend("mailer"), self.mailer_backend
        )
        # Untyped, both backends match, so there is no unique one to pick.
        self.assertFalse(backends._get_default_backend())

    def test_mailer_backend_rejected_on_liana_action(self):
        """A Liana action cannot point at a Mailer backend."""
        partner_model = self.env.ref("base.model_res_partner")
        automation = self.env["base.automation"].create({
            "name": "Liana export on partner write",
            "model_id": partner_model.id,
            "trigger": "on_create_or_write",
            "trigger_field_ids": [(6, 0, [
                self.env["ir.model.fields"]._get("res.partner", "name").id,
            ])],
        })
        with self.assertRaises(ValidationError) as cm:
            self.env["ir.actions.server"].create({
                "name": "Send to Liana",
                "model_id": partner_model.id,
                "state": "liana",
                "usage": "base_automation",
                "base_automation_id": automation.id,
                "liana_backend_id": self.mailer_backend.id,
                "liana_event_verb": "subscribe",
            })
        self.assertIn("not a Liana Automation backend", str(cm.exception))

    def test_automation_backend_rejected_on_mailing_list(self):
        """A mailing list cannot point at an Automation backend."""
        with self.assertRaises(ValidationError) as cm:
            self.env["liana.mailing.list"].create({
                "name": "Newsletter",
                "liana_backend_id": self.automation_backend.id,
            })
        self.assertIn("not a Liana Mailer backend", str(cm.exception))

    def test_mailer_backend_rejected_on_liana_event(self):
        """A Liana event cannot point at a Mailer backend."""
        with self.assertRaises(ValidationError) as cm:
            self.env["liana.event"].create({
                "name": "Manual event",
                "backend_id": self.mailer_backend.id,
            })
        self.assertIn("not a Liana Automation backend", str(cm.exception))

    def test_retyping_is_refused_once_the_backend_is_referenced(self):
        """An unused backend can change integration; a referenced one cannot."""
        self.automation_backend.integration_type = "mailer"
        self.assertEqual(self.automation_backend.integration_type, "mailer")
        self.automation_backend.integration_type = "automation"

        self.env["liana.channel"].create({
            "name": "Test channel",
            "channel_id": 1,
            "backend_id": self.automation_backend.id,
        })
        self.env["liana.mailing.list"].create({
            "name": "Newsletter",
            "liana_backend_id": self.mailer_backend.id,
        })

        references = (
            (self.automation_backend, "mailer"),
            (self.mailer_backend, "automation"),
        )
        for backend, new_type in references:
            with self.subTest(backend.name):
                with self.assertRaises(UserError) as cm:
                    backend.integration_type = new_type
                self.assertIn("cannot change integration", str(cm.exception))

    def test_connection_tests_are_refused_on_the_other_integration(self):
        """Each connection test refuses the other integration's backend."""
        credentials = {
            "liana_address": "https://rest.example.test",
            "liana_secret": "secret",
            "liana_user": "user",
            "liana_realm": "Realm",
        }
        self.automation_backend.write(credentials)
        self.mailer_backend.write(credentials)

        cases = (
            (self.automation_backend, "test_mailer_connection", "Liana Mailer"),
            (self.mailer_backend, "test_automation_connection", "Liana Automation"),
        )
        for backend, method, integration in cases:
            with self.subTest(method):
                with self.assertRaises(UserError) as cm:
                    getattr(backend, method)()
                self.assertIn(
                    "cannot be used for %s" % integration, str(cm.exception),
                )
