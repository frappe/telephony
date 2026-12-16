from unittest.mock import patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils.password import set_encrypted_password

from telephony.exotel.handler import get_status_updater_url, handle_request

TOKEN = "test-token"
AGENT_EMAIL = "test@example.com"


class TestExotelCallEvent(IntegrationTestCase):
    def setUp(self):
        frappe.db.savepoint("exotel_handler_test")
        frappe.db.set_single_value("TP Exotel Settings", "enabled", 1)
        set_encrypted_password(
            "TP Exotel Settings", "TP Exotel Settings", TOKEN, "webhook_verify_token"
        )
        self.agent = (
            frappe.db.get_value("User", {"email": AGENT_EMAIL}) or self.make_agent()
        )

    def tearDown(self):
        frappe.db.rollback(save_point="exotel_handler_test")

    def make_agent(self):
        user = frappe.get_doc(
            {"doctype": "User", "email": AGENT_EMAIL, "first_name": "Exotel Agent"}
        )
        return user.insert(ignore_permissions=True).name

    def send_webhook(self, key=TOKEN, **payload):
        args = {"key": key}
        request = frappe._dict(args=args, headers={})
        with (
            patch.object(frappe.local, "request", request, create=True),
            patch("frappe.publish_realtime") as publish,
            patch.object(frappe.db, "commit"),
        ):
            # frappe puts the query string into the method's kwargs, as for a real webhook
            handle_request(**args, **payload)
        return [
            call for call in publish.call_args_list if call.args[0] == "exotel_call"
        ]

    def test_call_event_has_the_call_fields_and_no_webhook_token(self):
        (event,) = self.send_webhook(
            CallSid="test-exotel-payload",
            AgentEmail=AGENT_EMAIL,
            Status="free",
            EventType="answered",
            Direction="incoming",
            CallFrom="+15550000000",
            DialCallDuration="12",
            **{"Legs[1][Status]": "in-progress"},
        )
        payload = event.args[1]

        self.assertNotIn("key", payload)
        self.assertNotIn(TOKEN, payload.values())
        self.assertEqual(
            payload,
            {
                "CallSid": "test-exotel-payload",
                "AgentEmail": AGENT_EMAIL,
                "Status": "free",
                "EventType": "answered",
                "Direction": "incoming",
                "CallFrom": "+15550000000",
                "DialCallDuration": "12",
                "Legs[1][Status]": "in-progress",
            },
        )

    def test_call_event_goes_only_to_the_agent(self):
        (event,) = self.send_webhook(
            CallSid="test-exotel-agent", AgentEmail=AGENT_EMAIL, Status="free"
        )

        self.assertEqual(event.kwargs.get("user"), self.agent)

    def test_outgoing_call_event_goes_to_the_caller(self):
        call_log = frappe.new_doc("TP Call Log")
        call_log.update(
            {
                "id": "test-exotel-outgoing",
                "type": "Outgoing",
                "status": "Ringing",
                "from": "+15550000001",
                "to": "+15550000000",
                "caller": self.agent,
                "telephony_medium": "Exotel",
            }
        )
        call_log.insert(ignore_permissions=True)

        (event,) = self.send_webhook(
            CallSid="test-exotel-outgoing", Direction="outbound-api", Status="free"
        )

        self.assertEqual(event.kwargs.get("user"), self.agent)

    def test_call_event_without_a_known_agent_is_not_sent(self):
        events = self.send_webhook(CallSid="test-exotel-unknown", Status="free")

        self.assertEqual(events, [])

    def test_wrong_token_is_refused(self):
        for key in ("wrong-token", ""):
            with self.subTest(key=key), self.assertRaises(frappe.PermissionError):
                self.send_webhook(
                    key=key,
                    CallSid="test-exotel-wrong-token",
                    AgentEmail=AGENT_EMAIL,
                    Status="free",
                )

    def test_status_callback_url_carries_the_webhook_token(self):
        self.assertIn(f"key={TOKEN}", get_status_updater_url())
