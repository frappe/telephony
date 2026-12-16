from contextlib import contextmanager
from unittest.mock import patch
from urllib.parse import urlparse

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import set_request
from frappe.utils.password import set_encrypted_password

from telephony.exotel.handler import get_status_updater_url
from telephony.ftelephony.doctype.tp_twilio_settings import tp_twilio_settings
from telephony.twilio import utils as twilio_utils
from telephony.utils import site_url
from telephony.utils.site_url import get_site_url

OTHER_HOST = "elsewhere.invalid"


@contextmanager
def request_from_other_host(headers=None):
    """Run as a request whose Host header names another domain, without host_name."""
    conf = frappe.local.conf
    request = getattr(frappe.local, "request", None)
    saved = conf.get("host_name"), conf.get("hostname"), request
    conf.host_name = conf.hostname = None
    set_request(
        method="POST", path="/", base_url=f"http://{OTHER_HOST}", headers=headers
    )
    try:
        yield
    finally:
        conf.host_name, conf.hostname, frappe.local.request = saved


class TestCallbackUrls(IntegrationTestCase):
    def test_exotel_status_callback_uses_the_site_host(self):
        set_encrypted_password(
            "TP Exotel Settings",
            "TP Exotel Settings",
            "token-1200",
            "webhook_verify_token",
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


class TestSiteUrl(IntegrationTestCase):
    """get_site_url keeps the site's host and takes only the scheme from the request."""

    def test_https_from_a_tls_proxy_keeps_https(self):
        with request_from_other_host(headers={"X-Forwarded-Proto": "https"}):
            url = urlparse(get_site_url("/app"))
        self.assertEqual((url.scheme, url.hostname), ("https", frappe.local.site))

    def test_host_name_wins(self):
        with request_from_other_host(headers={"X-Forwarded-Proto": "https"}):
            frappe.local.conf.host_name = "http://calls.example.com"
            url = urlparse(get_site_url("/app"))
        self.assertEqual((url.scheme, url.hostname), ("http", "calls.example.com"))

    def test_older_frappe_without_allow_header_override(self):
        with patch.object(site_url, "CAN_IGNORE_REQUEST_HOST", False):
            with request_from_other_host(headers={"X-Forwarded-Proto": "https"}):
                request = frappe.local.request
                url = urlparse(get_site_url("/app"))
                self.assertIs(frappe.local.request, request)
        self.assertEqual((url.scheme, url.hostname), ("https", frappe.local.site))
