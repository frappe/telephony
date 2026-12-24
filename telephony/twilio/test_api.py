from datetime import datetime, timezone
from unittest.mock import Mock, patch

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils import set_request
from frappe.utils.password import set_encrypted_password
from twilio.base.exceptions import TwilioRestException
from twilio.request_validator import RequestValidator

from telephony.twilio.api import (
    get_next_call_status,
    twilio_incoming_call_handler,
    update_call_log,
    update_call_status_info,
    update_recording_info,
    validate_twilio_request,
    voice,
)

AUTH_TOKEN = "test-auth-token"
HOST = "calls.example.com"
PATH = "/api/method/telephony.twilio.api.twilio_incoming_call_handler"
FORM = {
    "CallSid": "CAtestsignature",
    "Caller": "+15550000000",
    "From": "+15550000000",
    "To": "+15550000001",
    "CallStatus": "ringing",
}


class TestTwilioWebhookSignature(IntegrationTestCase):
    def setUp(self):
        frappe.db.savepoint("twilio_webhook_test")
        frappe.db.set_single_value(
            "TP Twilio Settings", {"enabled": 1, "account_sid": "ACtest"}
        )
        for field, value in {"auth_token": AUTH_TOKEN, "api_secret": "secret"}.items():
            set_encrypted_password(
                "TP Twilio Settings", "TP Twilio Settings", value, field
            )

    def tearDown(self):
        frappe.db.rollback(save_point="twilio_webhook_test")

    def test_accepts_request_signed_for_the_called_url(self):
        # The webhook points at a domain other than the site's host_name.
        self.make_request(sign_with=AUTH_TOKEN, query_string="source=console")
        with (
            patch.dict(frappe.local.conf, {"host_name": "https://site.example.com"}),
            patch.object(frappe.db, "commit"),
        ):
            twilio_incoming_call_handler(**FORM)
        self.assertTrue(frappe.db.exists("TP Call Log", FORM["CallSid"]))

    def test_rejects_unsigned_forged_or_tampered_request(self):
        for token, data in [
            (None, FORM),
            ("wrong-token", FORM),
            (AUTH_TOKEN, {**FORM, "From": "+15559999999"}),
        ]:
            self.make_request(sign_with=token, data=data)
            with self.assertRaises(frappe.PermissionError):
                twilio_incoming_call_handler(**data)
        self.assertFalse(frappe.db.exists("TP Call Log", FORM["CallSid"]))

    def test_every_webhook_rejects_unsigned_requests(self):
        webhooks = [
            voice,
            twilio_incoming_call_handler,
            update_recording_info,
            update_call_status_info,
        ]
        self.make_request()
        with (
            patch("telephony.twilio.api.Twilio") as twilio,
            patch("telephony.twilio.api.create_call_log") as create_call_log,
            patch("telephony.twilio.api.update_call_log") as update_call_log,
        ):
            for webhook in webhooks:
                with self.subTest(webhook=webhook.__name__):
                    with self.assertRaises(frappe.PermissionError):
                        webhook(**FORM)
        for mock in (twilio, create_call_log, update_call_log):
            self.assertFalse(mock.mock_calls)

    def test_rejects_when_twilio_is_disabled(self):
        frappe.db.set_single_value("TP Twilio Settings", "enabled", 0)
        self.make_request(sign_with=AUTH_TOKEN)
        with self.assertRaises(frappe.PermissionError):
            validate_twilio_request()

    def make_request(self, sign_with=None, data=FORM, query_string=""):
        """Sets an HTTPS POST request behind a proxy, signed over FORM rather than `data`."""
        url = f"https://{HOST}{PATH}" + (f"?{query_string}" if query_string else "")
        signature = (
            RequestValidator(sign_with).compute_signature(url, FORM)
            if sign_with
            else ""
        )
        set_request(
            method="POST",
            base_url=f"http://{HOST}",
            path=PATH,
            query_string=query_string,
            data=data,
            headers={"X-Forwarded-Proto": "https", "X-Twilio-Signature": signature},
        )


class TestTwilioCallStatus(IntegrationTestCase):
    CALL_SID = "CAteststatus"

    def setUp(self):
        self.call_info = Mock(
            status="in-progress", duration=None, start_time=None, end_time=None
        )
        for target in ("Twilio", "validate_twilio_request"):
            patcher = patch(f"telephony.twilio.api.{target}")
            setattr(self, target, patcher.start())
            self.addCleanup(patcher.stop)
        self.get_call_info = self.Twilio.connect.return_value.get_call_info
        self.get_call_info.return_value = self.call_info
        client = self.Twilio.get_twilio_client.return_value
        self.send_message = client.calls.return_value.user_defined_messages.create

        # The webhooks commit, and a second connection only sees committed rows,
        # so the log is committed here and deleted again.
        self.addCleanup(self.delete_call_log)
        self.create_call_log()

    def test_late_callback_does_not_replace_a_later_status(self):
        for callbacks, expected in [
            (["initiated", "ringing", "in-progress", "completed"], "Completed"),
            (["in-progress", "ringing"], "In Progress"),
            (["completed", "in-progress", "ringing"], "Completed"),
            (["no-answer", "initiated"], "No Answer"),
            (["busy", "ringing"], "Busy"),
            (["failed", "initiated"], "Failed"),
            (["canceled", "ringing"], "Canceled"),
        ]:
            with self.subTest(callbacks=callbacks):
                self.create_call_log()
                for status in callbacks:
                    self.send_callback(status)
                self.assertEqual(self.get_value("status"), expected)

    def test_late_callback_keeps_duration_and_times(self):
        ended = datetime(2026, 1, 1, 10, 0, tzinfo=timezone.utc)
        self.get_call_info.return_value = Mock(
            status="completed", duration="42", start_time=ended, end_time=ended
        )
        self.send_callback("completed")
        fields = ["duration", "start_time", "end_time"]
        saved = self.get_value(fields)
        self.assertTrue(all(saved))

        self.get_call_info.return_value = self.call_info
        self.send_callback("ringing")
        self.assertEqual(self.get_value(fields), saved)

    def test_callback_saved_while_waiting_for_twilio(self):
        """Another callback saves the log while this one fetches the call."""
        self.open_secondary_connection()

        def save_from_other_callback(call_sid):
            with self.secondary_connection():
                call_log = frappe.get_doc("TP Call Log", call_sid)
                call_log.status = "Completed"
                call_log.recording_url = "https://example.com/recording"
                call_log.save(ignore_permissions=True)
                frappe.db.commit()  # nosemgrep
            return self.call_info

        self.get_call_info.side_effect = save_from_other_callback
        with patch("frappe.log_error") as log_error:
            self.send_callback("ringing")

        log_error.assert_not_called()
        self.get_call_info.assert_called_once()
        self.assertEqual(
            self.get_value(["status", "recording_url"]),
            ("Completed", "https://example.com/recording"),
        )

    def test_log_is_locked_between_read_and_save(self):
        self.open_secondary_connection()

        def read_from_other_callback(*args):
            with self.secondary_connection():
                with self.assertRaises(frappe.QueryTimeoutError):
                    frappe.db.get_value(
                        "TP Call Log",
                        self.CALL_SID,
                        "status",
                        for_update=True,
                        wait=False,
                    )
            return get_next_call_status(*args)

        with patch(
            "telephony.twilio.api.get_next_call_status",
            side_effect=read_from_other_callback,
        ) as next_status:
            self.assertTrue(update_call_log(self.CALL_SID, "completed"))
        next_status.assert_called_once_with("Ringing", "Completed")

    def test_recording_does_not_reopen_a_finished_call(self):
        self.send_callback("completed")
        update_recording_info(
            CallSid=self.CALL_SID, RecordingUrl="https://example.com/recording"
        )
        self.assertEqual(
            self.get_value(["status", "recording_url"]),
            ("Completed", "https://example.com/recording"),
        )

    def test_only_outgoing_calls_get_a_message(self):
        self.send_callback("ringing")
        self.send_message.assert_called_once()

        self.send_message.reset_mock()
        self.create_call_log(type="Incoming")
        self.send_callback("ringing")
        self.send_message.assert_not_called()
        self.assertEqual(self.get_value("status"), "Ringing")

    def test_message_to_an_ended_call_is_not_an_error(self):
        for code, logged in [(21220, False), (20003, True)]:
            with self.subTest(code=code), patch("frappe.log_error") as log_error:
                self.send_message.side_effect = TwilioRestException(
                    400, "/UserDefinedMessages", code=code
                )
                self.send_callback("completed")
                self.assertEqual(log_error.called, logged)

    def test_message_is_sent_when_the_log_cannot_be_updated(self):
        self.get_call_info.side_effect = TwilioRestException(500, "/Calls")
        with patch("frappe.log_error") as log_error:
            self.send_callback("in-progress")
        log_error.assert_called_once()
        self.send_message.assert_called_once()

    def open_secondary_connection(self):
        # The first use leaves the new connection active, so switch back.
        with self.primary_connection(), self.secondary_connection():
            pass

    def send_callback(self, status):
        update_call_status_info(
            ParentCallSid=self.CALL_SID, CallSid="CAtestchild", CallStatus=status
        )

    def get_value(self, fields):
        return frappe.db.get_value("TP Call Log", self.CALL_SID, fields)

    def create_call_log(self, type="Outgoing"):
        self.delete_call_log()
        frappe.get_doc(
            {
                "doctype": "TP Call Log",
                "id": self.CALL_SID,
                "from": "+15550000000",
                "to": "+15550000001",
                "type": type,
                "status": "Ringing",
            }
        ).insert(ignore_permissions=True)
        frappe.db.commit()  # nosemgrep

    def delete_call_log(self):
        frappe.db.delete("TP Call Log", {"name": self.CALL_SID})
        frappe.db.commit()  # nosemgrep
