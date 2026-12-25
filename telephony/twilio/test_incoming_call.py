from unittest.mock import Mock, patch
from xml.etree import ElementTree

import frappe
from frappe.tests import IntegrationTestCase
from frappe.utils.password import set_encrypted_password

from telephony.twilio.api import (
    twilio_incoming_call_handler,
    update_incoming_call_agent_status,
    update_incoming_call_result,
)
from telephony.twilio.twilio_handler import MAX_SIMULTANEOUS_CALLS, Twilio

CALL_SID = "CAtestincoming"
CALLER = "+15550000000"
TWILIO_NUMBER = "+15550000001"


class TestTwilioIncomingCall(IntegrationTestCase):
    def setUp(self):
        frappe.db.savepoint("twilio_incoming_test")
        frappe.db.set_single_value(
            "TP Twilio Settings", {"enabled": 1, "account_sid": "ACtest"}
        )
        for field in ("auth_token", "api_secret"):
            set_encrypted_password(
                "TP Twilio Settings", "TP Twilio Settings", "secret", field
            )
        for patcher in (
            patch("telephony.twilio.api.validate_twilio_request"),
            patch.object(frappe.db, "commit"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self):
        frappe.db.rollback(save_point="twilio_incoming_test")

    def test_rings_all_available_agents_at_once(self):
        self.make_agent("a", "Computer", logged_in=True)
        self.make_agent("b", "Phone", mobile_no="+15550000012")
        self.make_agent("c", "Computer", logged_in=True)
        self.make_agent("logged-out", "Computer")
        self.make_agent("no-number", "Phone")

        dial = self.receive_call().find("Dial")

        self.assertCountEqual(
            [(leg.tag, leg.text) for leg in dial],
            [
                ("Client", "tp-a(at)example.com"),
                ("Number", "+15550000012"),
                ("Client", "tp-c(at)example.com"),
            ],
        )
        self.assertIn("update_incoming_call_result", dial.get("action"))
        # nobody has answered yet
        self.assertFalse(self.get_log().receiver)

    def test_rings_one_agent_as_before(self):
        self.make_agent("b", "Phone", mobile_no="+15550000012")

        dial = self.receive_call().find("Dial")

        self.assertEqual(
            [(leg.tag, leg.text) for leg in dial], [("Number", "+15550000012")]
        )
        self.assertIsNone(dial.get("ringTone"))
        self.assertEqual(self.get_log().receiver, "tp-b@example.com")

    def test_does_not_ring_more_agents_than_twilio_allows(self):
        for i in range(MAX_SIMULTANEOUS_CALLS + 2):
            self.make_agent(f"{i}", "Computer", logged_in=True)

        clients = [leg.text for leg in self.receive_call().find("Dial")]

        self.assertEqual(len(clients), MAX_SIMULTANEOUS_CALLS)
        self.assertEqual(len(set(clients)), MAX_SIMULTANEOUS_CALLS)

    def test_without_an_available_agent_the_caller_is_told(self):
        self.make_agent("a", "Computer")

        response = self.receive_call()

        self.assertIsNone(response.find("Dial"))
        self.assertIn("unavailable", response.find("Say").text)

    def test_log_has_the_agent_who_answered(self):
        self.make_two_agents()
        self.receive_call()

        self.answer("tp-b@example.com")
        log = self.get_log()
        self.assertEqual(
            (log.status, log.receiver), ("In Progress", "tp-b@example.com")
        )

        response = self.end_dial("completed")
        log = self.get_log()
        self.assertEqual((log.status, log.receiver), ("Completed", "tp-b@example.com"))
        self.assertTrue(log.start_time and log.end_time)
        self.assertIsNone(response.find("Say"))

    def test_first_agent_to_answer_keeps_the_call(self):
        self.make_two_agents()
        self.receive_call()

        self.answer("tp-b@example.com")
        self.answer("tp-a@example.com")

        self.assertEqual(self.get_log().receiver, "tp-b@example.com")

    def test_late_callbacks_do_not_change_the_result(self):
        self.make_two_agents()
        self.receive_call()

        self.end_dial("completed")
        self.send_agent_status("tp-a@example.com", "canceled", "completed")
        self.answer("tp-b@example.com")

        log = self.get_log()
        self.assertEqual((log.status, log.receiver), ("Completed", "tp-b@example.com"))

    def test_other_agents_not_answering_do_not_end_the_call(self):
        self.make_two_agents()
        self.receive_call()

        self.send_agent_status("tp-a@example.com", "busy")
        self.assertEqual(self.get_log().status, "Ringing")

        self.answer("tp-b@example.com")
        self.send_agent_status("tp-a@example.com", "canceled")
        # answered at the same moment, but too late
        self.send_agent_status("tp-a@example.com", "completed")

        log = self.get_log()
        self.assertEqual(
            (log.status, log.receiver), ("In Progress", "tp-b@example.com")
        )

    # Twilio may not request the action URL of <Dial> when the caller hangs up first
    def test_caller_ends_an_answered_call(self):
        self.make_two_agents()
        self.receive_call()

        self.answer("tp-b@example.com")
        self.send_agent_status("tp-b@example.com", "completed", "completed")

        log = self.get_log()
        self.assertEqual((log.status, log.receiver), ("Completed", "tp-b@example.com"))
        self.assertTrue(log.start_time and log.end_time)

    def test_caller_hangs_up_while_it_rings(self):
        self.make_two_agents()
        self.receive_call()

        for agent in ("tp-a@example.com", "tp-b@example.com"):
            self.send_agent_status(agent, "no-answer", "completed")

        log = self.get_log()
        self.assertEqual(log.status, "No Answer")
        self.assertFalse(log.receiver)

    def test_only_agent_does_not_answer(self):
        self.make_agent("b", "Phone", mobile_no="+15550000012")
        self.receive_call()

        self.send_agent_status("tp-b@example.com", "busy")

        self.assertEqual(self.get_log().status, "Busy")

    def test_call_that_nobody_answers(self):
        self.make_two_agents()
        for dial_status, status in [
            ("no-answer", "No Answer"),
            ("busy", "Busy"),
            ("failed", "Failed"),
            ("canceled", "Canceled"),
        ]:
            with self.subTest(dial_status=dial_status):
                frappe.db.delete("TP Call Log", {"name": CALL_SID})
                self.receive_call()
                response = self.end_dial(dial_status)

                log = self.get_log()
                self.assertEqual(log.status, status)
                self.assertFalse(log.receiver)
                self.assertIn("unavailable", response.find("Say").text)

    def test_duration_is_the_time_since_the_call_came_in(self):
        self.make_two_agents()
        self.receive_call()
        started = frappe.utils.add_to_date(None, seconds=-90)
        frappe.db.set_value("TP Call Log", CALL_SID, "creation", started)

        self.end_dial("completed")

        self.assertAlmostEqual(self.get_log().duration, 90, delta=5)

    def test_twilio_gets_instructions_when_the_log_cannot_be_saved(self):
        with (
            patch(
                "telephony.twilio.api.get_locked_call_log",
                side_effect=frappe.DoesNotExistError,
            ),
            patch.object(frappe.db, "rollback"),
            patch("frappe.log_error") as log_error,
        ):
            self.assertIsNotNone(self.end_dial("no-answer").find("Say"))
        log_error.assert_called_once()

    def make_two_agents(self):
        for name in ("a", "b"):
            self.make_agent(name, "Computer", logged_in=True)

    def make_agent(self, name, device, mobile_no=None, logged_in=False):
        user = f"tp-{name}@example.com"
        frappe.get_doc(
            {
                "doctype": "User",
                "email": user,
                "first_name": name,
                "mobile_no": mobile_no,
                "send_welcome_email": 0,
            }
        ).insert(ignore_permissions=True)
        frappe.get_doc(
            {
                "doctype": "TP Telephony Agent",
                "user": user,
                "twilio": 1,
                "twilio_number": TWILIO_NUMBER,
                "call_receiving_device": device,
            }
        ).insert(ignore_permissions=True)
        if logged_in:
            frappe.db.sql(
                "INSERT INTO `tabSessions` (`user`, `sid`) VALUES (%s, %s)",
                (user, f"test-{user}"),
            )

    def receive_call(self):
        return self.parse(
            twilio_incoming_call_handler(
                CallSid=CALL_SID,
                Caller=CALLER,
                From=CALLER,
                To=TWILIO_NUMBER,
                CallStatus="ringing",
            )
        )

    def answer(self, agent):
        self.send_agent_status(agent, "in-progress")

    def send_agent_status(self, agent, status, call_status="in-progress"):
        """Twilio reports `status` for the agent, while the call itself has `call_status`"""
        with patch.object(
            Twilio, "get_call_info", return_value=Mock(status=call_status)
        ):
            update_incoming_call_agent_status(
                ParentCallSid=CALL_SID,
                CallSid=f"CAtest{agent}",
                CallStatus=status,
                agent=agent,
            )

    def end_dial(self, status):
        return self.parse(
            update_incoming_call_result(CallSid=CALL_SID, DialCallStatus=status)
        )

    def parse(self, response):
        return ElementTree.fromstring(response.get_data(as_text=True))

    def get_log(self):
        return frappe.get_doc("TP Call Log", CALL_SID)
