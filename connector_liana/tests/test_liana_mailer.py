import base64
import csv
import io
from unittest.mock import patch

from odoo.exceptions import UserError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

from odoo.addons.connector_liana.models import liana_backend as liana_backend_module

IMPORT_PATH = liana_backend_module.MAILER_API_IMPORT_LIST_PATH
EDIT_PATH = liana_backend_module.MAILER_API_EDIT_LIST_PATH


class LianaMailerCommon(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.backend = cls.env["liana.backend"].create({
            "name": "Mailer backend",
            "integration_type": "mailer",
            "liana_address": "https://rest.example.test",
            "liana_secret": "mailer-secret",
            "liana_user": "mailer-user",
            "liana_realm": "MailerRealm",
        })
        cls.partners = cls.env["res.partner"].create([
            {
                "name": "Alice",
                "email": "alice@example.test",
                "function": "ACME",
            },
            {
                "name": "Bob",
                "email": "bob@example.test",
                "function": "Globex",
            },
        ])
        cls.mailing_list = cls.env["liana.mailing.list"].create({
            "name": "Newsletter",
            "liana_backend_id": cls.backend.id,
            "partner_ids": [(6, 0, cls.partners.ids)],
        })

    def _make_side_effect(self, create_result=42, responses=None):
        """Return a callable emulating ``mailer_send_api_request`` by path.

        ``responses`` maps an endpoint path to the value it should return;
        endpoints not listed default to a successful envelope.
        """
        responses = responses or {}

        def _side_effect(path, params):
            if path in responses:
                return responses[path]
            if path == IMPORT_PATH:
                return {
                    "succeed": True,
                    "result": {"succeed": True, "list_id": create_result},
                }
            return {"succeed": True}

        return _side_effect

    def _patch_mailer(self, **kwargs):
        return patch.object(
            liana_backend_module.LianaBackend,
            "mailer_send_api_request",
            side_effect=self._make_side_effect(**kwargs),
            autospec=False,
        )

    def _params_for(self, mock_req, path):
        """Return the payload of the last call made to ``path``."""
        calls = [
            call for call in mock_req.call_args_list if call.args[0] == path
        ]
        self.assertTrue(calls, "No call to %s" % path)
        return calls[-1].args[1]

    def _import_params(self, mock_req):
        """Return the payload of the last import call."""
        return self._params_for(mock_req, IMPORT_PATH)

    def _edit_params(self, mock_req):
        """Return the payload of the last list edit call."""
        return self._params_for(mock_req, EDIT_PATH)

    def _imported_csv(self, mock_req):
        """Return the decoded CSV text sent by the last import call."""
        data = self._import_params(mock_req)["data"]
        return base64.b64decode(data).decode("utf-8")

    def _imported_recipients(self, mock_req):
        """Return the recipients of the last import call as dicts."""
        reader = csv.DictReader(
            io.StringIO(self._imported_csv(mock_req)),
            delimiter=";",
            quotechar='"',
        )
        return list(reader)


@tagged("post_install", "-at_install")
class TestLianaMailerExport(LianaMailerCommon):

    def test_export_creates_list_and_imports(self):
        """A first export imports the recipients, then names the list it created."""
        with self._patch_mailer(create_result=77) as mock_req:
            result = self.mailing_list.action_export_to_liana()

        self.assertEqual(self.mailing_list.liana_list_id, 77)
        self.assertTrue(self.mailing_list.date_liana_export)

        paths = [call.args[0] for call in mock_req.call_args_list]
        self.assertEqual(paths, [IMPORT_PATH, EDIT_PATH])

        params = self._import_params(mock_req)
        self.assertEqual(params["name"], "Newsletter")
        self.assertEqual(params["type"], "csv")
        self.assertFalse(params["truncate"])
        # No list id yet, so the endpoint creates the list from the name.
        self.assertNotIn("list_id", params)

        recipients = self._imported_recipients(mock_req)
        self.assertEqual(
            sorted(r["email"] for r in recipients),
            ["alice@example.test", "bob@example.test"],
        )

        self.assertEqual(result["type"], "ir.actions.client")
        self.assertEqual(result["params"]["type"], "success")
        self.assertIn("2 recipient(s)", result["params"]["message"])

    def test_export_reuses_existing_list_id(self):
        """A list that already exists in Liana is imported into by its id."""
        self.mailing_list.liana_list_id = 500
        with self._patch_mailer() as mock_req:
            self.mailing_list.action_export_to_liana()

        paths = [call.args[0] for call in mock_req.call_args_list]
        self.assertEqual(paths, [IMPORT_PATH, EDIT_PATH])
        self.assertEqual(self._import_params(mock_req)["list_id"], 500)

    def test_export_truncates_when_enabled(self):
        """The truncate flag asks Liana to empty the list before the import."""
        self.mailing_list.write({"liana_list_id": 12, "liana_truncate": True})
        with self._patch_mailer() as mock_req:
            self.mailing_list.action_export_to_liana()

        self.assertTrue(self._import_params(mock_req)["truncate"])

    def test_export_skips_contacts_without_email(self):
        """Contacts with no address are left out of the CSV."""
        no_email = self.env["res.partner"].create({"name": "No Email"})
        self.mailing_list.partner_ids = [(4, no_email.id)]
        with self._patch_mailer() as mock_req:
            self.mailing_list.action_export_to_liana()

        self.assertEqual(len(self._imported_recipients(mock_req)), 2)

    def test_export_includes_mapped_properties(self):
        """Mapped contact fields become CSV columns next to the address."""
        self._add_company_mapping()

        with self._patch_mailer() as mock_req:
            self.mailing_list.action_export_to_liana()

        header = self._imported_csv(mock_req).splitlines()[0]
        self.assertEqual(header, '"email";"company"')

        recipients = self._imported_recipients(mock_req)
        by_email = {r["email"]: r for r in recipients}
        self.assertEqual(by_email["alice@example.test"]["company"], "ACME")
        self.assertEqual(by_email["bob@example.test"]["company"], "Globex")

    def test_export_csv_quotes_separators_and_quotes(self):
        """A value holding the separator and quotes survives the round trip."""
        self._add_company_mapping()
        self.partners[0].function = 'ACME; "the best"'

        with self._patch_mailer() as mock_req:
            self.mailing_list.action_export_to_liana()

        recipients = self._imported_recipients(mock_req)
        by_email = {r["email"]: r for r in recipients}
        self.assertEqual(
            by_email["alice@example.test"]["company"], 'ACME; "the best"'
        )

    def test_export_missing_mailer_settings(self):
        """Incomplete credentials stop the export before the first request."""
        self.mailing_list.liana_backend_id = self.env["liana.backend"].create({
            "name": "Incomplete",
            "integration_type": "mailer",
            "liana_address": "https://rest.example.test",
        })
        with self._patch_mailer() as mock_req:
            with self.assertRaises(UserError) as cm:
                self.mailing_list.action_export_to_liana()
        self.assertIn("Liana Mailer settings", str(cm.exception))
        mock_req.assert_not_called()

    def test_export_no_backend_raises(self):
        """An export needs a backend, either pinned on the list or the only one."""
        self.backend.unlink()
        self.mailing_list.liana_backend_id = False
        with self.assertRaises(UserError) as cm:
            self.mailing_list.action_export_to_liana()
        self.assertIn("No Liana Mailer backend", str(cm.exception))

    def test_export_uses_default_backend_when_unset(self):
        """A list without a backend falls back to the only Mailer one."""
        self.mailing_list.liana_backend_id = False
        with self._patch_mailer(create_result=9):
            self.mailing_list.action_export_to_liana()
        self.assertEqual(self.mailing_list.liana_list_id, 9)

    def test_export_response_without_list_id(self):
        """An import that returns no list id is an error, not a silent success."""
        responses = {IMPORT_PATH: {"succeed": True, "result": {"succeed": True}}}
        with self._patch_mailer(responses=responses):
            with self.assertRaises(UserError) as cm:
                self.mailing_list.action_export_to_liana()
        self.assertIn(IMPORT_PATH, str(cm.exception))
        self.assertFalse(self.mailing_list.liana_list_id)
        self.assertFalse(self.mailing_list.date_liana_export)

    def test_export_import_failure_raises(self):
        """A rejected import surfaces Liana's message and marks nothing as exported."""
        responses = {
            IMPORT_PATH: {"succeed": False, "message": "quota exceeded"},
        }
        with self._patch_mailer(responses=responses):
            with self.assertRaises(UserError) as cm:
                self.mailing_list.action_export_to_liana()
        self.assertIn("quota exceeded", str(cm.exception))
        # A failed import leaves the list unmarked (no export timestamp).
        self.assertFalse(self.mailing_list.date_liana_export)

    def test_cron_exports_all_lists(self):
        """The scheduled export covers every list."""
        other_list = self.env["liana.mailing.list"].create({
            "name": "Second list",
            "liana_backend_id": self.backend.id,
        })
        with self._patch_mailer(create_result=1):
            self.env["liana.mailing.list"]._cron_export_all_to_liana()

        self.assertTrue(self.mailing_list.date_liana_export)
        self.assertTrue(other_list.date_liana_export)

    def test_cron_swallows_user_errors(self):
        """One misconfigured list does not stop the others from exporting."""
        broken_list = self.env["liana.mailing.list"].create({
            "name": "Broken list",
            "liana_backend_id": self.env["liana.backend"].create({
                "name": "No mailer creds",
                "integration_type": "mailer",
            }).id,
        })
        with self._patch_mailer(create_result=1):
            self.env["liana.mailing.list"]._cron_export_all_to_liana()

        # The healthy list still exported despite the broken one raising.
        self.assertTrue(self.mailing_list.date_liana_export)
        self.assertFalse(broken_list.date_liana_export)

    def _add_company_mapping(self):
        prop = self.env["liana.property"].create({
            "name": "company",
            "handle": "company",
            "backend_id": self.backend.id,
        })
        function_field = self.env["ir.model.fields"]._get("res.partner", "function")
        return self.env["liana.field.mapping"].create({
            "backend_id": self.backend.id,
            "partner_field_id": function_field.id,
            "liana_property_id": prop.id,
        })


@tagged("post_install", "-at_install")
class TestLianaMailingListDescription(LianaMailerCommon):

    def test_default_description(self):
        """A new list describes itself as coming from Odoo."""
        self.assertEqual(self.mailing_list.description, "source: Odoo")

    def test_description_sent_after_import(self):
        """The description reaches Liana through the edit call following the import."""
        with self._patch_mailer(create_result=77) as mock_req:
            self.mailing_list.action_export_to_liana()

        # The edit call identifies its parameters positionally.
        self.assertEqual(
            self._edit_params(mock_req), [77, "Newsletter", "source: Odoo"]
        )

    def test_empty_description_sent_as_empty_string(self):
        """An empty description is sent as an empty string rather than as false."""
        self.mailing_list.description = False
        with self._patch_mailer(create_result=78) as mock_req:
            self.mailing_list.action_export_to_liana()

        self.assertEqual(self._edit_params(mock_req)[2], "")

    def test_description_failure_leaves_export_successful(self):
        """A rejected description is only warned about; the export still counts."""
        responses = {EDIT_PATH: {"succeed": False, "message": "list locked"}}
        with self._patch_mailer(create_result=79, responses=responses):
            with self.assertLogs(
                "odoo.addons.connector_liana.models.liana_mailing_list",
                level="WARNING",
            ) as logs:
                self.mailing_list.action_export_to_liana()

        self.assertTrue(any("list locked" in message for message in logs.output))
        self.assertEqual(self.mailing_list.liana_list_id, 79)
        self.assertTrue(self.mailing_list.date_liana_export)


@tagged("post_install", "-at_install")
class TestLianaMailingListFolder(LianaMailerCommon):

    def test_backend_folder_used_as_default(self):
        """A list with no folder of its own lands in the backend's folder."""
        self.backend.mailing_list_folder = "Odoo/Newsletters"
        with self._patch_mailer() as mock_req:
            self.mailing_list.action_export_to_liana()

        self.assertEqual(
            self._import_params(mock_req)["folder"], "Odoo/Newsletters"
        )

    def test_list_folder_overrides_backend_folder(self):
        """The list's own folder wins over the backend default."""
        self.backend.mailing_list_folder = "Odoo/Newsletters"
        self.mailing_list.liana_folder = "Odoo/Campaigns"
        with self._patch_mailer() as mock_req:
            self.mailing_list.action_export_to_liana()

        self.assertEqual(
            self._import_params(mock_req)["folder"], "Odoo/Campaigns"
        )

    def test_folder_sent_with_list_id_to_move_existing_list(self):
        """A folder sent together with the list id moves an existing list."""
        self.mailing_list.write({
            "liana_list_id": 31,
            "liana_folder": "Odoo/Moved",
        })
        with self._patch_mailer() as mock_req:
            self.mailing_list.action_export_to_liana()

        params = self._import_params(mock_req)
        self.assertEqual(params["list_id"], 31)
        self.assertEqual(params["folder"], "Odoo/Moved")

    def test_root_folder_is_sent(self):
        """The root folder is a deliberate choice, not an empty value to drop."""
        self.mailing_list.liana_folder = "/"
        with self._patch_mailer() as mock_req:
            self.mailing_list.action_export_to_liana()

        self.assertEqual(self._import_params(mock_req)["folder"], "/")


@tagged("post_install", "-at_install")
class TestLianaMailingListRecipientMode(LianaMailerCommon):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.tagged_partners = cls.env["res.partner"].create([
            {"name": "Carol", "email": "carol@example.test", "ref": "LIANA"},
            {"name": "Dave", "email": "dave@example.test", "ref": "LIANA"},
        ])
        cls.domain_list = cls.env["liana.mailing.list"].create({
            "name": "Domain list",
            "liana_backend_id": cls.backend.id,
            "recipient_mode": "domain",
            "partner_domain": "[('ref', '=', 'LIANA')]",
        })

    def test_default_mode_is_manual(self):
        """A new list takes its recipients from a hand-picked selection."""
        self.assertEqual(self.mailing_list.recipient_mode, "manual")

    def test_domain_mode_count_follows_matching_contacts(self):
        """The count of a domain list tracks the contacts the domain matches."""
        self.assertEqual(self.domain_list.partner_count, 2)

        self.env["res.partner"].create({
            "name": "Erin",
            "email": "erin@example.test",
            "ref": "LIANA",
        })
        self.domain_list.invalidate_recordset(["partner_count"])
        self.assertEqual(self.domain_list.partner_count, 3)

    def test_domain_mode_exports_matching_contacts(self):
        """A domain list exports whatever its domain matches."""
        with self._patch_mailer(create_result=21) as mock_req:
            self.domain_list.action_export_to_liana()

        recipients = self._imported_recipients(mock_req)
        self.assertEqual(
            sorted(r["email"] for r in recipients),
            ["carol@example.test", "dave@example.test"],
        )

    def test_domain_mode_ignores_selected_contacts(self):
        """Contacts picked by hand are ignored while the list runs on a domain."""
        self.domain_list.partner_ids = [(6, 0, self.partners.ids)]
        with self._patch_mailer(create_result=22) as mock_req:
            self.domain_list.action_export_to_liana()

        recipients = self._imported_recipients(mock_req)
        self.assertEqual(
            sorted(r["email"] for r in recipients),
            ["carol@example.test", "dave@example.test"],
        )

    def test_manual_mode_ignores_domain(self):
        """A leftover domain is ignored while the list runs on a selection."""
        self.mailing_list.partner_domain = "[('ref', '=', 'LIANA')]"
        with self._patch_mailer(create_result=23) as mock_req:
            self.mailing_list.action_export_to_liana()

        recipients = self._imported_recipients(mock_req)
        self.assertEqual(
            sorted(r["email"] for r in recipients),
            ["alice@example.test", "bob@example.test"],
        )

    def test_domain_mode_skips_contacts_without_email(self):
        """A matched contact with no address is left out of the CSV."""
        self.env["res.partner"].create({"name": "No Email", "ref": "LIANA"})
        with self._patch_mailer(create_result=24) as mock_req:
            self.domain_list.action_export_to_liana()

        self.assertEqual(len(self._imported_recipients(mock_req)), 2)

    def test_empty_domain_matches_all_contacts(self):
        """An empty domain means every contact, as everywhere else in Odoo."""
        self.domain_list.partner_domain = "[]"
        expected = self.env["res.partner"].search_count([])
        self.assertEqual(self.domain_list.partner_count, expected)

    def test_unusable_domain_rejected(self):
        """A domain that cannot be parsed or names an unknown field is refused."""
        for domain in ("not a domain", "[('no_such_field', '=', 1)]"):
            with self.subTest(domain=domain), self.assertRaises(ValidationError):
                # The savepoint drops the rejected domain, so the next case
                # starts from the one the fixture set.
                with self.env.cr.savepoint():
                    self.domain_list.partner_domain = domain

    def test_malformed_domain_allowed_in_manual_mode(self):
        """The domain is left unvalidated while the list runs on a selection."""
        self.mailing_list.partner_domain = "not a domain"
        self.assertEqual(self.mailing_list.partner_count, 2)
