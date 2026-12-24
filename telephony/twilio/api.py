import json

import frappe
from frappe import _
from frappe.utils import get_host_name_from_request
from twilio.base.exceptions import TwilioRestException
from twilio.request_validator import RequestValidator
from werkzeug.wrappers import Response

from telephony.utils import link_call_with_contact, link_call_with_doc

from .twilio_handler import IncomingCall, Twilio, TwilioCallDetails

FINAL_CALL_STATUSES = ("Completed", "Busy", "Failed", "No Answer", "Canceled")

# https://www.twilio.com/docs/api/errors/21220
CALL_NOT_ACTIVE_ERROR = 21220


@frappe.whitelist()
def is_enabled():
    return frappe.db.get_single_value("TP Twilio Settings", "enabled")


def validate_twilio_request() -> None:
    """Rejects webhook requests that are not signed with the Twilio auth token."""
    settings = frappe.get_cached_doc("TP Twilio Settings")
    auth_token = settings.enabled and settings.get_password(
        "auth_token", raise_exception=False
    )
    if not auth_token:
        frappe.throw(_("Twilio is not configured"), frappe.PermissionError)

    signature = frappe.request.headers.get("X-Twilio-Signature", "")
    validator = RequestValidator(auth_token)
    if not validator.validate(get_request_url(), frappe.request.form, signature):
        frappe.throw(_("Invalid Twilio request signature"), frappe.PermissionError)


def get_request_url() -> str:
    """Returns the URL Twilio called, which is the one it signs."""
    url = get_host_name_from_request() + frappe.request.path
    query_string = frappe.request.query_string.decode()
    return f"{url}?{query_string}" if query_string else url


@frappe.whitelist()
def generate_access_token():
    """Returns access token that is required to authenticate Twilio Client SDK."""
    twilio = Twilio.connect()
    if not twilio:
        return {}

    from_number = frappe.db.get_value(
        "TP Telephony Agent",
        {"user": frappe.session.user},
        "twilio_number",
    )
    if not from_number:
        return {
            "ok": False,
            "error": "caller_phone_identity_missing",
            "detail": "Phone number is not mapped to the caller",
        }

    token = twilio.generate_voice_access_token(identity=frappe.session.user)
    return {"token": token}


# nosemgrep: guest-whitelisted-method
@frappe.whitelist(allow_guest=True, methods=["POST"], rate_limit=None)
def voice(**kwargs):
    """This is a webhook called by twilio to get instructions when the voice call request comes to twilio server."""
    validate_twilio_request()

    def _get_caller_number(caller):
        identity = caller.replace("client:", "").strip()
        user = Twilio.emailid_from_identity(identity)
        return frappe.db.get_value("TP Telephony Agent", user, "twilio_number")

    args = frappe._dict(kwargs)
    twilio = Twilio.connect()
    if not twilio:
        return

    assert args.AccountSid == twilio.account_sid
    assert args.ApplicationSid == twilio.application_sid

    # Generate TwiML instructions to make a call
    from_number = _get_caller_number(args.Caller)
    resp = twilio.generate_twilio_dial_response(from_number, args.To)

    call_details = TwilioCallDetails(args, call_from=from_number)
    create_call_log(
        call_details,
        link_doc={"doctype": args.link_doctype, "docname": args.link_docname},
    )
    return Response(resp.to_xml(), mimetype="text/xml")


# nosemgrep: guest-whitelisted-method
@frappe.whitelist(allow_guest=True, methods=["GET", "POST"], rate_limit=None)
def twilio_incoming_call_handler(**kwargs):
    validate_twilio_request()
    args = frappe._dict(kwargs)
    call_details = TwilioCallDetails(args)
    create_call_log(call_details)

    resp = IncomingCall(args.From, args.To).process()
    return Response(resp.to_xml(), mimetype="text/xml")


def create_call_log(call_details: TwilioCallDetails, link_doc=None):
    details = call_details.to_dict()

    call_log = frappe.get_doc(
        {**details, "doctype": "TP Call Log", "telephony_medium": "Twilio"}
    )

    contact_number = (
        details.get("from") if details.get("type") == "Incoming" else details.get("to")
    )
    link_call_with_contact(contact_number, call_log)

    if link_doc and link_doc["doctype"] and link_doc["docname"]:
        link_call_with_doc(call_log, link_doc["doctype"], link_doc["docname"])

    call_log.save(ignore_permissions=True)
    frappe.db.commit()  # nosemgrep
    return call_log


def update_call_log(call_sid, status=None):
    """Update call log status."""
    twilio = Twilio.connect()
    if not (twilio and frappe.db.exists("TP Call Log", call_sid)):
        return

    try:
        call_details = twilio.get_call_info(call_sid)

        # Twilio sends the callbacks of a call in parallel. End the transaction,
        # so that the locked read is not tied to a snapshot taken before another
        # callback saved the log. No lock is held while waiting for Twilio.
        frappe.db.commit()  # nosemgrep
        call_log = frappe.get_doc("TP Call Log", call_sid, for_update=True)

        call_log.status = get_next_call_status(
            call_log.status,
            TwilioCallDetails.get_call_status(status or call_details.status),
        )
        # These are empty until the call starts or ends. Keep what a later
        # callback has already saved.
        call_log.duration = call_details.duration or call_log.duration
        call_log.start_time = (
            get_datetime_from_timestamp(call_details.start_time) or call_log.start_time
        )
        call_log.end_time = (
            get_datetime_from_timestamp(call_details.end_time) or call_log.end_time
        )

        call_log.save(ignore_permissions=True)
        frappe.db.commit()  # nosemgrep
        return call_log

    except Exception as e:
        frappe.db.rollback()
        frappe.log_error(
            f"Error while updating call record: {str(e)}\n{frappe.get_traceback()}",
            "Call Log Update Error",
        )
        frappe.db.commit()  # nosemgrep


def get_next_call_status(current_status, new_status):
    """Returns the status to save. Twilio does not send callbacks in order, so a
    final status stays, and an answered call does not go back to ringing."""
    if current_status in FINAL_CALL_STATUSES:
        return current_status
    if current_status == "In Progress" and new_status not in FINAL_CALL_STATUSES:
        return current_status
    return new_status


# nosemgrep: guest-whitelisted-method
@frappe.whitelist(allow_guest=True, methods=["POST"], rate_limit=None)
def update_recording_info(**kwargs):
    validate_twilio_request()
    try:
        args = frappe._dict(kwargs)
        recording_url = args.RecordingUrl
        call_sid = args.CallSid
        update_call_log(call_sid)
        frappe.db.set_value("TP Call Log", call_sid, "recording_url", recording_url)
    except Exception:
        frappe.log_error(title=_("Failed to capture Twilio recording"))


# nosemgrep: guest-whitelisted-method
@frappe.whitelist(allow_guest=True, methods=["POST"], rate_limit=None)
def update_call_status_info(**kwargs):
    validate_twilio_request()
    try:
        args = frappe._dict(kwargs)
        parent_call_sid = args.ParentCallSid
        update_call_log(parent_call_sid, status=args.CallStatus)

        call_info = {
            "ParentCallSid": args.ParentCallSid,
            "CallSid": args.CallSid,
            "CallStatus": args.CallStatus,
            "CallDuration": args.CallDuration,
            "From": args.From,
            "To": args.To,
        }

        # Only the browser that started an outgoing call can receive messages. The
        # parent of an incoming call is the caller's phone.
        call_type = frappe.db.get_value("TP Call Log", parent_call_sid, "type")
        if call_type == "Outgoing":
            send_message_to_caller(parent_call_sid, call_info)
    except Exception:
        frappe.log_error(title=_("Failed to update Twilio call status"))


def send_message_to_caller(call_sid, message):
    client = Twilio.get_twilio_client()
    try:
        client.calls(call_sid).user_defined_messages.create(content=json.dumps(message))
    except TwilioRestException as e:
        # The caller may hang up before the last callback arrives.
        if e.code != CALL_NOT_ACTIVE_ERROR:
            raise


def get_datetime_from_timestamp(timestamp):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    if not timestamp:
        return None

    datetime_utc_tz_str = timestamp.strftime("%Y-%m-%d %H:%M:%S%z")
    datetime_utc_tz = datetime.strptime(datetime_utc_tz_str, "%Y-%m-%d %H:%M:%S%z")
    system_timezone = frappe.utils.get_system_timezone()
    converted_datetime = datetime_utc_tz.astimezone(ZoneInfo(system_timezone))
    return frappe.utils.format_datetime(converted_datetime, "yyyy-MM-dd HH:mm:ss")


@frappe.whitelist()
def fetch_applications():
    twilio = Twilio.get_twilio_client()
    applications = [app.friendly_name for app in twilio.applications.list()]
    frappe.db.set_single_value(
        "TP Twilio Settings",
        "twilio_apps",
        ",".join(applications),
    )
    return applications
