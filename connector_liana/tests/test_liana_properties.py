from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase


@tagged("post_install", "-at_install")
class TestLianaPropertySync(TransactionCase):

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
        cls.properties = cls.env["liana.property"]

    def _sync(self, items):
        return self.properties._update_from_api(self.backend, items)

    def _map_to_partner_field(self, liana_property, field_name="function"):
        field = self.env["ir.model.fields"]._get("res.partner", field_name)
        return self.env["liana.field.mapping"].create({
            "backend_id": self.backend.id,
            "partner_field_id": field.id,
            "liana_property_id": liana_property.id,
        })

    def test_properties_are_created_from_the_api(self):
        """Each item becomes a property; one without a name falls back to its handle."""
        synced = self._sync([
            {"handle": "1", "name": "firstname", "type": "text"},
            {"handle": "2", "name": "company", "type": "text"},
            # A property the API returns without a name.
            {"handle": "7"},
        ])

        self.assertEqual(synced.mapped("name"), ["7", "company", "firstname"])
        self.assertEqual(synced.mapped("handle"), ["7", "2", "1"])
        self.assertEqual(synced.mapped("property_type"), [False, "text", "text"])

    def test_a_renamed_property_is_updated_in_place(self):
        """A renamed property keeps its record, matched on its handle."""
        self._sync([{"handle": "1", "name": "firstname", "type": "text"}])
        synced = self._sync([{"handle": "1", "name": "given_name", "type": "string"}])

        self.assertEqual(len(synced), 1)
        self.assertEqual(synced.name, "given_name")
        self.assertEqual(synced.property_type, "string")

    def test_a_removed_property_is_deleted(self):
        """A property gone from the API is dropped locally too."""
        self._sync([
            {"handle": "1", "name": "firstname"},
            {"handle": "2", "name": "company"},
        ])
        synced = self._sync([{"handle": "1", "name": "firstname"}])

        self.assertEqual(synced.mapped("name"), ["firstname"])

    def test_a_removed_property_used_by_a_mapping_is_kept(self):
        """A property a mapping exports to survives its removal from the API."""
        self._sync([
            {"handle": "1", "name": "firstname"},
            {"handle": "2", "name": "company"},
        ])
        company = self.properties.search([
            ("backend_id", "=", self.backend.id), ("handle", "=", "2"),
        ])
        mapping = self._map_to_partner_field(company)

        synced = self._sync([{"handle": "1", "name": "firstname"}])

        self.assertEqual(synced.mapped("name"), ["company", "firstname"])
        self.assertTrue(mapping.exists())
        self.assertEqual(mapping.liana_property_id, company)

    def test_an_unusable_response_keeps_the_known_properties(self):
        """A response the sync cannot read never deletes what is already known."""
        self._sync([{"handle": "1", "name": "firstname"}])

        for payload in ([], [{"name": "no handle here"}, "not a dict"]):
            with self.subTest(payload=payload):
                self.assertEqual(self._sync(payload).mapped("name"), ["firstname"])

        # Not a list at all, so the sync gives up without returning anything.
        self.assertFalse(self._sync({"result": "not a list"}))
        self.assertEqual(
            self.properties.search([("backend_id", "=", self.backend.id)]).mapped("name"),
            ["firstname"],
        )

    def test_only_an_unmapped_property_can_be_deleted(self):
        """A property becomes deletable once no field mapping exports to it."""
        synced = self._sync([{"handle": "1", "name": "firstname"}])
        mapping = self._map_to_partner_field(synced)

        with self.assertRaises(UserError) as cm:
            synced.unlink()
        self.assertIn("firstname", str(cm.exception))

        mapping.unlink()
        synced.unlink()

        self.assertFalse(synced.exists())

    def test_deleting_the_backend_removes_properties_and_mappings(self):
        """Dropping a backend takes its properties and their mappings with it."""
        synced = self._sync([{"handle": "1", "name": "firstname"}])
        mapping = self._map_to_partner_field(synced)

        self.backend.unlink()

        self.assertFalse(synced.exists())
        self.assertFalse(mapping.exists())
