from contextlib import contextmanager
from urllib.parse import urlparse

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import set_request

from telephony.exotel.handler import get_status_updater_url
from telephony.ftelephony.doctype.tp_twilio_settings import tp_twilio_settings
from telephony.twilio import utils as twilio_utils

OTHER_HOST = "elsewhere.invalid"


@contextmanager
def request_from_other_host():
    """Run as a request whose Host header names another domain, without host_name."""
    conf = frappe.local.conf
    request = getattr(frappe.local, "request", None)
    saved = conf.get("host_name"), conf.get("hostname"), request
    conf.host_name = conf.hostname = None
    set_request(method="POST", path="/", base_url=f"http://{OTHER_HOST}")
    try:
        yield
    finally:
        conf.host_name, conf.hostname, frappe.local.request = saved


class TestCallbackUrls(IntegrationTestCase):
    def test_exotel_status_callback_uses_the_site_host(self):
        frappe.db.set_single_value(
            "TP Exotel Settings", "webhook_verify_token", "token-1200"
        )
        with request_from_other_host():
            self.assertIn(OTHER_HOST, frappe.utils.get_url())
            callback = urlparse(get_status_updater_url())
        self.assertEqual(callback.hostname, frappe.local.site)
        self.assertIn("key=token-1200", callback.query)

    def test_twilio_public_urls_use_the_site_host(self):
        path = "/api/method/telephony.twilio.api.voice"
        with request_from_other_host():
            urls = [
                twilio_utils.get_public_url(path),
                tp_twilio_settings.get_public_url(path),
            ]
        for url in urls:
            self.assertEqual(urlparse(url).hostname, frappe.local.site)
            self.assertEqual(urlparse(url).path, path)
