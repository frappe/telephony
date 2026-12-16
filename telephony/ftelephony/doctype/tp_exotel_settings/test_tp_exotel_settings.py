# Copyright (c) 2025, Frappe Technologies Pvt. Ltd. and Contributors
# See license.txt

import frappe
from frappe.client import get
from frappe.tests import IntegrationTestCase
from frappe.utils.password import get_decrypted_password

from telephony.patches.v1_0 import encrypt_exotel_webhook_verify_token

# On IntegrationTestCase, the doctype test records and all
# link-field test record dependencies are recursively loaded
# Use these module variables to add/remove to/from that list
EXTRA_TEST_RECORD_DEPENDENCIES = []  # eg. ["User"]
IGNORE_TEST_RECORD_DEPENDENCIES = []  # eg. ["User"]

DOCTYPE = "TP Exotel Settings"
TOKEN = "test-token"
READER_EMAIL = "exotel-settings-reader@example.com"


class IntegrationTestTPExotelSettings(IntegrationTestCase):
    def setUp(self):
        frappe.db.savepoint("exotel_settings_test")

    def tearDown(self):
        frappe.set_user("Administrator")
        frappe.db.rollback(save_point="exotel_settings_test")

    def get_reader(self):
        if user := frappe.db.get_value("User", {"email": READER_EMAIL}):
            return user
        user = frappe.get_doc(
            {"doctype": "User", "email": READER_EMAIL, "first_name": "Settings Reader"}
        )
        return user.insert(ignore_permissions=True).name

    def test_settings_read_by_a_user_without_admin_roles_has_no_token(self):
        settings = frappe.get_single(DOCTYPE)
        settings.update(
            {"enabled": 0, "webhook_verify_token": TOKEN, "api_token": "api-secret"}
        )
        settings.save(ignore_permissions=True)

        frappe.set_user(self.get_reader())
        settings = get(DOCTYPE)

        self.assertNotIn(TOKEN, settings.values())
        self.assertNotIn("api-secret", settings.values())

    def test_patch_encrypts_a_plain_token(self):
        frappe.db.set_single_value(DOCTYPE, "webhook_verify_token", TOKEN)

        encrypt_exotel_webhook_verify_token.execute()
        encrypt_exotel_webhook_verify_token.execute()

        self.assertEqual(
            get_decrypted_password(DOCTYPE, DOCTYPE, "webhook_verify_token"), TOKEN
        )
        self.assertEqual(
            frappe.db.get_single_value(DOCTYPE, "webhook_verify_token"),
            "*" * len(TOKEN),
        )
