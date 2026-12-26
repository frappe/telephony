import frappe
from frappe.tests import IntegrationTestCase

from telephony.api import create_call_log, get_call_log, get_contact_by_phone_number


class TestContactLookup(IntegrationTestCase):
    def setUp(self):
        frappe.db.savepoint("contact_lookup_test")

    def tearDown(self):
        frappe.db.rollback(save_point="contact_lookup_test")

    def create_contact(self, first_name, *phone_nos):
        return frappe.get_doc(
            {
                "doctype": "Contact",
                "first_name": first_name,
                "phone_nos": phone_nos,
            }
        ).insert(ignore_permissions=True)

    def test_finds_contact_by_any_of_its_numbers(self):
        contact = self.create_contact(
            "Test Many Numbers",
            {"phone": "+91 98000 00001", "is_primary_phone": 1},
            {"phone": "+91 98000 00002", "is_primary_mobile_no": 1},
            {"phone": "+91 98000 00003"},
        )

        for number in ("09800000001", "+919800000002", "98000-00003"):
            with self.subTest(number=number):
                found = get_contact_by_phone_number(number)
                self.assertEqual(found.get("name"), contact.name)

        self.assertEqual(
            get_contact_by_phone_number("09800000004"), {"mobile_no": "9800000004"}
        )

    def test_call_is_linked_to_contact_with_only_a_mobile_number(self):
        contact = self.create_contact(
            "Test Mobile Only", {"phone": "+91 98000 00005", "is_primary_mobile_no": 1}
        )

        call_log = create_call_log(
            id="test-contact-lookup",
            telephony_medium="Manual",
            from_number="09800000005",
            to_number="+15550000001",
            duration=10,
            status="Completed",
            call_type="Incoming",
            caller=None,
            receiver=None,
            links=[],
        )

        self.assertEqual(
            [(link.link_doctype, link.link_name) for link in call_log.links],
            [("Contact", contact.name)],
        )
        self.assertEqual(
            get_call_log(call_log.name)["_caller"]["label"], contact.full_name
        )

    def test_newest_contact_is_used_when_several_share_a_number(self):
        older = self.create_contact(
            "Test Older", {"phone": "+91 98000 00006", "is_primary_phone": 1}
        )
        newer = self.create_contact(
            "Test Newer", {"phone": "+91 98000 00006", "is_primary_mobile_no": 1}
        )
        older.db_set("modified", "2020-01-01", update_modified=False)

        found = get_contact_by_phone_number("09800000006")

        self.assertEqual(found.get("name"), newer.name)
