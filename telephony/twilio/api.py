import json

import frappe
from frappe import _
from frappe.utils import get_host_name_from_request
from twilio.request_validator import RequestValidator
from twilio.twiml.voice_response import VoiceResponse
from werkzeug.wrappers import Response

from telephony.utils import link_call_with_contact, link_call_with_doc

from .twilio_handler import IncomingCall, Twilio, TwilioCallDetails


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
    incoming_call = IncomingCall(args.From, args.To)
    call_details = TwilioCallDetails(args, receiver=incoming_call.get_receiver())
    create_call_log(call_details)

    resp = incoming_call.process()
    return Response(resp.to_xml(), mimetype="text/xml")


# nosemgrep: guest-whitelisted-method
@frappe.whitelist(allow_guest=True, methods=["POST"], rate_limit=None)
def update_incoming_call_agent_status(**kwargs):
    """This is a webhook called by twilio when one of the agents answers an incoming call,
    and when the call to that agent is over, answered or not."""
    validate_twilio_request()
    try:
        args = frappe._dict(kwargs)
        is_answered = args.CallStatus in ("in-progress", "completed")
        if not is_answered and not is_incoming_call_over(
            args.ParentCallSid, args.agent
        ):
            # The others can still answer, or one of them has
            return

        call_log = get_locked_call_log(args.ParentCallSid)
        if call_log.receiver and call_log.receiver != args.agent:
            # The first agent to answer has the call
            return

        if is_answered:
            call_log.receiver = args.agent
        # Callbacks can arrive in any order, so the call may be over already
        if args.CallStatus == "completed" or not call_log.end_time:
            call_log.status = TwilioCallDetails.get_call_status(args.CallStatus)
            if args.CallStatus != "in-progress":
                set_end_time(call_log)
        call_log.save(ignore_permissions=True)
    except Exception:
        frappe.db.rollback()
        frappe.log_error(title=_("Failed to update Twilio call status"))


# nosemgrep: guest-whitelisted-method
@frappe.whitelist(allow_guest=True, methods=["POST"], rate_limit=None)
def update_incoming_call_result(**kwargs):
    """This is a webhook called by twilio when the agent ends an incoming call, or when none
    of the agents took it. Twilio waits for further instructions. It may not be called when the
    caller hangs up first, see update_incoming_call_agent_status for that."""
    validate_twilio_request()
    args = frappe._dict(kwargs)
    try:
        call_log = get_locked_call_log(args.CallSid)
        call_log.status = TwilioCallDetails.get_call_status(args.DialCallStatus)
        set_end_time(call_log)
        call_log.save(ignore_permissions=True)
    except Exception:
        frappe.db.rollback()
        frappe.log_error(title=_("Failed to update Twilio call status"))

    if args.DialCallStatus == "completed":
        resp = VoiceResponse()
    else:
        resp = IncomingCall.get_unavailable_response()
    return Response(resp.to_xml(), mimetype="text/xml")


def is_incoming_call_over(call_sid, agent):
    """Tells if the whole call is over, now that this agent did not answer."""
    receiver = frappe.db.get_value("TP Call Log", call_sid, "receiver")
    if receiver:
        # Either only this agent was rung, or another one has the call
        return receiver == agent
    # The caller may have hung up
    call_details = Twilio.connect().get_call_info(call_sid)
    return call_details.status not in ("queued", "ringing", "in-progress")


def set_end_time(call_log):
    if call_log.end_time:
        return
    # Twilio may not have closed the call yet, so it has no end time and duration
    call_log.start_time = call_log.start_time or call_log.creation
    call_log.end_time = frappe.utils.now_datetime()
    call_log.duration = int(
        frappe.utils.time_diff_in_seconds(call_log.end_time, call_log.start_time)
    )


def get_locked_call_log(call_sid):
    # End the transaction first, so that the locked read is not tied to a snapshot
    # taken before another webhook of the same call saved the log.
    frappe.db.commit()  # nosemgrep
    return frappe.get_doc("TP Call Log", call_sid, for_update=True)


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

    # Retry logic for update conflict when multiple requests are made
    MAX_RETRIES = 3
    for i in range(MAX_RETRIES):
        try:
            call_details = twilio.get_call_info(call_sid)
            call_log = frappe.get_doc("TP Call Log", call_sid)

            call_log.status = TwilioCallDetails.get_call_status(
                status or call_details.status
            )
            call_log.duration = call_details.duration
            call_log.start_time = get_datetime_from_timestamp(call_details.start_time)
            call_log.end_time = get_datetime_from_timestamp(call_details.end_time)

            call_log.save(ignore_permissions=True)
            frappe.db.commit()  # nosemgrep
            return call_log

        except frappe.exceptions.TimestampMismatchError:
            frappe.clear_messages()
            if i == MAX_RETRIES - 1:
                frappe.log_error(
                    f"Failed to update call log {call_sid} after {MAX_RETRIES} retries",
                    "Call Log Update Error",
                )
                raise
            # Auto-retry will fetch fresh document on next iteration
            continue

        except Exception as e:
            frappe.log_error(
                f"Error while updating call record: {str(e)}\n{frappe.get_traceback()}",
                "Call Log Update Error",
            )
            frappe.db.commit()  # nosemgrep
            break
    return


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

        client = Twilio.get_twilio_client()
        client.calls(args.ParentCallSid).user_defined_messages.create(
            content=json.dumps(call_info)
        )
    except Exception:
        frappe.log_error(title=_("Failed to update Twilio call status"))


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
