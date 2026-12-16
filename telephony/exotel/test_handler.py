from urllib.parse import urlparse

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import set_request

from telephony.exotel.handler import get_status_updater_url

OTHER_HOST = "elsewhere.invalid"


class TestExotelHandler(IntegrationTestCase):
    def test_status_callback_uses_the_site_host_not_the_request_host(self):
        frappe.db.set_single_value(
            "TP Exotel Settings", "webhook_verify_token", "token-1200"
        )
        conf = frappe.local.conf
        request = getattr(frappe.local, "request", None)
        saved = conf.get("host_name"), conf.get("hostname"), request
        conf.host_name = conf.hostname = None
        set_request(method="POST", path="/", base_url=f"http://{OTHER_HOST}")
        try:
            self.assertIn(OTHER_HOST, frappe.utils.get_url())
            callback = urlparse(get_status_updater_url())
        finally:
            conf.host_name, conf.hostname, frappe.local.request = saved
        self.assertEqual(callback.hostname, frappe.local.site)
        self.assertIn("key=token-1200", callback.query)
