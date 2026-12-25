import random
from urllib.parse import urlencode

import frappe
from frappe import _
from frappe.utils.password import get_decrypted_password
from twilio.jwt.access_token import AccessToken
from twilio.jwt.access_token.grants import VoiceGrant
from twilio.rest import Client as TwilioClient
from twilio.twiml.voice_response import Dial, VoiceResponse

from .utils import get_public_url, merge_dicts

# Twilio can ring this many phones and browsers at once
# https://www.twilio.com/docs/voice/twiml/number#simultaneous-dialing
MAX_SIMULTANEOUS_CALLS = 10


class Twilio:
    """Twilio connector over TwilioClient."""

    def __init__(self, settings):
        """
        :param settings: `TP Twilio Settings` doctype
        """
        self.settings = settings
        self.account_sid = settings.account_sid
        self.application_sid = settings.twiml_sid
        self.api_key = settings.api_key
        self.api_secret = settings.get_password("api_secret")
        self.twilio_client = self.get_twilio_client()

    @classmethod
    def connect(self):
        """Make a twilio connection."""
        # Cached: this runs on every send, and the settings are a Single that
        # changes rarely. Both save() and db.set_single_value() call
        # clear_document_cache, so the credentials cannot go stale here.
        settings = frappe.get_cached_doc("TP Twilio Settings")
        if not (settings and settings.enabled):
            return
        return Twilio(settings=settings)

    def get_phone_numbers(self):
        """Get account's twilio phone numbers."""
        numbers = self.twilio_client.incoming_phone_numbers.list()
        return [n.phone_number for n in numbers]

    def generate_voice_access_token(self, identity: str, ttl=60 * 60):
        """Generates a token required to make voice calls from the browser."""
        # identity is used by twilio to identify the user uniqueness at browser(or any endpoints).
        identity = self.safe_identity(identity)

        # Create access token with credentials
        token = AccessToken(
            self.account_sid, self.api_key, self.api_secret, identity=identity, ttl=ttl
        )

        # Create a Voice grant and add to token
        voice_grant = VoiceGrant(
            outgoing_application_sid=self.application_sid,
            incoming_allow=True,  # Allow incoming calls
        )
        token.add_grant(voice_grant)
        return token.to_jwt()

    @classmethod
    def safe_identity(cls, identity: str):
        """Create a safe identity by replacing unsupported special charaters `@` with (at)).
        Twilio Client JS fails to make a call connection if identity has special characters like @, [, / etc)
        https://www.twilio.com/docs/voice/client/errors (#31105)
        """
        return identity.replace("@", "(at)")

    @classmethod
    def emailid_from_identity(cls, identity: str):
        """Convert safe identity string into emailID."""
        return identity.replace("(at)", "@")

    def get_recording_status_callback_url(self):
        url_path = "/api/method/telephony.twilio.api.update_recording_info"
        return get_public_url(url_path)

    def get_update_call_status_callback_url(self):
        url_path = "/api/method/telephony.twilio.api.update_call_status_info"
        return get_public_url(url_path)

    def get_incoming_call_agent_status_callback_url(self, agent: str):
        url_path = "/api/method/telephony.twilio.api.update_incoming_call_agent_status"
        return get_public_url(url_path) + "?" + urlencode({"agent": agent})

    def get_incoming_call_result_url(self):
        url_path = "/api/method/telephony.twilio.api.update_incoming_call_result"
        return get_public_url(url_path)

    def generate_twilio_dial_response(self, from_number: str, to_number: str):
        """Generates voice call instructions to forward the call to agents Phone."""
        resp = VoiceResponse()
        dial = Dial(
            caller_id=from_number,
            record=self.settings.record_calls,
            recording_status_callback=self.get_recording_status_callback_url(),
            recording_status_callback_event="completed",
        )
        dial.number(
            to_number,
            status_callback_event="initiated ringing answered completed",
            status_callback=self.get_update_call_status_callback_url(),
            status_callback_method="POST",
        )
        resp.append(dial)
        return resp

    def get_call_info(self, call_sid):
        return self.twilio_client.calls(call_sid).fetch()

    def generate_twilio_incoming_response(self, agents: list[dict], ring_tone="at"):
        """Generates voice call instructions to ring the phones and computers of all
        the agents at once. Twilio connects the first to answer and stops the rest."""
        resp = VoiceResponse()
        has_computer = any(a["call_receiving_device"] == "Computer" for a in agents)
        dial = Dial(
            action=self.get_incoming_call_result_url(),
            method="POST",
            ring_tone=ring_tone if has_computer else None,
            record=self.settings.record_calls,
            recording_status_callback=self.get_recording_status_callback_url(),
            recording_status_callback_event="completed",
        )
        for agent in agents:
            status_callback = {
                "status_callback_event": "answered completed",
                "status_callback": self.get_incoming_call_agent_status_callback_url(
                    agent["name"]
                ),
                "status_callback_method": "POST",
            }
            if agent["call_receiving_device"] == "Phone":
                dial.number(agent["mobile_no"], **status_callback)
            else:
                dial.client(self.safe_identity(agent["name"]), **status_callback)
        resp.append(dial)
        return resp

    @classmethod
    def get_twilio_client(self):
        twilio_settings = frappe.get_doc("TP Twilio Settings")
        if not twilio_settings.enabled:
            frappe.throw(_("Please enable twilio to proceed."))

        auth_token = get_decrypted_password(
            "TP Twilio Settings", "TP Twilio Settings", "auth_token"
        )
        client = TwilioClient(twilio_settings.account_sid, auth_token)

        return client


class IncomingCall:
    def __init__(self, from_number, to_number, meta=None):
        self.from_number = from_number
        self.to_number = to_number
        self.meta = meta
        self.attenders = get_call_attenders(get_twilio_number_owners(to_number))

    def get_receiver(self):
        """Returns the agent who gets the call, if that is known before it is answered."""
        return self.attenders[0]["name"] if len(self.attenders) == 1 else ""

    def process(self):
        """Process the incoming call
        * Figure out who can pick the call (call attenders)
        * Ring all of them, each on the device from their settings
        """
        if not self.attenders:
            return self.get_unavailable_response()

        return Twilio.connect().generate_twilio_incoming_response(self.attenders)

    @staticmethod
    def get_unavailable_response():
        resp = VoiceResponse()
        resp.say(
            _("Agent is unavailable to take the call, please call after some time.")
        )
        return resp


def get_twilio_number_owners(phone_number):
    """Get list of users who is using the phone_number.
    >>> get_twilio_number_owners("+11234567890")
    {
            'owner1': {'name': '..', 'mobile_no': '..', 'call_receiving_device': '...'},
            'owner2': {....}
    }
    """
    # remove special characters from phone number and get only digits also remove white spaces
    # keep + sign in the number at start of the number
    phone_number = "".join([c for c in phone_number if c.isdigit() or c == "+"])
    user_voice_settings = frappe.get_all(
        "TP Telephony Agent",
        filters={"twilio_number": phone_number},
        fields=["name", "call_receiving_device"],
    )
    user_wise_voice_settings = {user["name"]: user for user in user_voice_settings}

    user_general_settings = frappe.get_all(
        "User",
        filters=[["name", "IN", user_wise_voice_settings.keys()]],
        fields=["name", "mobile_no"],
    )
    user_wise_general_settings = {user["name"]: user for user in user_general_settings}

    return merge_dicts(user_wise_general_settings, user_wise_voice_settings)


def get_active_loggedin_users(users):
    """Filter the current loggedin users from the given users list"""
    rows = frappe.db.sql(
        """
		SELECT `user`
		FROM `tabSessions`
		WHERE `user` IN %(users)s
		""",
        {"users": users},
    )
    return [row[0] for row in set(rows)]


def get_call_attenders(owners):
    """Get details of the owners who can take a call now, at most as many as Twilio can ring"""
    if not owners:
        return []
    current_loggedin_users = get_active_loggedin_users(list(owners.keys()))

    attenders = [
        details
        for name, details in owners.items()
        if (details["call_receiving_device"] == "Phone" and details["mobile_no"])
        or (
            details["call_receiving_device"] == "Computer"
            and name in current_loggedin_users
        )
    ]
    if len(attenders) > MAX_SIMULTANEOUS_CALLS:
        # Pick anew for each call, so that nobody is always left out
        attenders = random.sample(attenders, MAX_SIMULTANEOUS_CALLS)
    return attenders


class TwilioCallDetails:
    def __init__(self, call_info, call_from=None, call_to=None, receiver=""):
        self.call_info = call_info
        self.receiver = receiver
        self.account_sid = call_info.get("AccountSid")
        self.application_sid = call_info.get("ApplicationSid")
        self.call_sid = call_info.get("CallSid")
        self.call_status = self.get_call_status(call_info.get("CallStatus"))
        self._call_from = call_from or call_info.get("From")
        self._call_to = call_to or call_info.get("To")

    def get_direction(self):
        if self.call_info.get("Caller").lower().startswith("client"):
            return "Outgoing"
        return "Incoming"

    def get_from_number(self):
        return self._call_from or self.call_info.get("From")

    def get_to_number(self):
        return self._call_to or self.call_info.get("To")

    @classmethod
    def get_call_status(cls, twilio_status):
        """Convert Twilio given status into system status."""
        twilio_status = twilio_status or ""
        return " ".join(twilio_status.split("-")).title()

    def to_dict(self):
        """Convert call details into dict."""
        direction = self.get_direction()
        from_number = self.get_from_number()
        to_number = self.get_to_number()
        caller = ""
        receiver = ""

        if direction == "Outgoing":
            caller = self.call_info.get("Caller")
            identity = caller.replace("client:", "").strip()
            caller = Twilio.emailid_from_identity(identity) if identity else ""
        else:
            receiver = self.receiver

        return {
            "type": direction,
            "status": self.call_status,
            "id": self.call_sid,
            "from": from_number,
            "to": to_number,
            "receiver": receiver,
            "caller": caller,
        }
