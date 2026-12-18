"""
Google Calendar utilities

Handles calendar slot finding and event creation.
"""

import logging
import datetime
import uuid
from typing import Any
import pytz

from google.oauth2 import service_account
from googleapiclient.discovery import build

from .emails import email_ref

LOG = logging.getLogger(__name__)

# Populated after each find_next_free_slot call with calendar IDs that had errors
last_errored_calendars: list[str] = []

# Google Calendar scopes
SCOPES = ["https://www.googleapis.com/auth/calendar"]


def get_calendar_service(sa_key: dict[str, Any], subject: str):
    """
    Build Google Calendar service with delegated user credentials.
    
    Args:
        sa_key: Service account key dictionary
        subject: User email to delegate permissions to
        
    Returns:
        Google Calendar service object
    """
    # Validate required fields
    required_fields = ["client_email", "token_uri", "private_key"]
    missing = [f for f in required_fields if f not in sa_key]
    if missing:
        raise ValueError(f"Service account key missing required fields: {missing}")
    
    credentials = service_account.Credentials.from_service_account_info(
        sa_key,
        scopes=SCOPES,
    )
    
    # Delegate credentials to user
    delegated_credentials = credentials.with_subject(subject)
    
    service = build(
        "calendar",
        "v3",
        credentials=delegated_credentials,
        static_discovery=False,
    )
    LOG.debug(f"Google Calendar service initialized for {email_ref(subject)}")
    return service


def find_next_free_slot(
    service: Any,
    calendar_ids: list[str],
    start_date: datetime.date,
    window_start: str = "11:00",
    window_end: str = "15:00",
    duration: int = 15,
    excluded_slots: list[datetime.datetime] | None = None,
) -> datetime.datetime | None:
    """
    Find next free slot across multiple calendars using FreeBusy API.

    Uses a single API call to check all calendars at once, avoiding rate limits.
    Any calendar that returns an error is recorded in the module-level
    ``last_errored_calendars`` list so callers can react (e.g. skip that partner).
    An error on the first two calendars (the team calendar and the new starter)
    makes the result unreliable, so no slot is returned for it. Errors on later
    calendars (partners) are left to the caller, which skips that partner.

    Args:
        service: Google Calendar service
        calendar_ids: List of calendar IDs to check (first is the team calendar)
        start_date: Date to search from
        window_start: Start of business hours (HH:MM)
        window_end: End of business hours (HH:MM)
        duration: Meeting duration in minutes
        excluded_slots: List of already-booked slot start times to skip

    Returns:
        First available datetime slot, or None
    """
    # Reset per-call error tracking
    global last_errored_calendars
    last_errored_calendars = []

    try:
        # Build time window
        start_hour, start_min = map(int, window_start.split(":"))
        end_hour, end_min = map(int, window_end.split(":"))

        # Create timezone-aware datetimes
        dublin_tz = pytz.timezone('Europe/Dublin')
        search_dt = dublin_tz.localize(datetime.datetime.combine(
            start_date,
            datetime.time(start_hour, start_min),
        ))
        search_dt_end = dublin_tz.localize(datetime.datetime.combine(
            start_date,
            datetime.time(end_hour, end_min),
        ))

        LOG.debug(f"Searching for {duration}-min slots on {start_date} between {window_start}-{window_end}")
        LOG.debug(f"Checking {len(calendar_ids)} calendars via FreeBusy API")

        # Use FreeBusy API - single call for all calendars
        freebusy_query = {
            "timeMin": search_dt.isoformat(),
            "timeMax": search_dt_end.isoformat(),
            "timeZone": "Europe/Dublin",
            "items": [{"id": cal_id} for cal_id in calendar_ids],
        }

        freebusy_result = service.freebusy().query(body=freebusy_query).execute()

        # Collect all busy periods across all calendars
        all_busy_periods = []
        blocking_error = False
        for cal_id in calendar_ids:
            cal_info = freebusy_result.get("calendars", {}).get(cal_id, {})
            if cal_info.get("errors"):
                LOG.warning(f"FreeBusy error for {email_ref(cal_id)}: {cal_info['errors']}")
                last_errored_calendars.append(cal_id)
                if cal_id in calendar_ids[:2]:
                    blocking_error = True
                continue
            for busy in cal_info.get("busy", []):
                busy_start = datetime.datetime.fromisoformat(busy["start"].replace("Z", "+00:00"))
                busy_end = datetime.datetime.fromisoformat(busy["end"].replace("Z", "+00:00"))
                all_busy_periods.append((busy_start, busy_end))
        
        if blocking_error:
            # Never treat an unreadable team or new-starter calendar as free
            LOG.error("FreeBusy error on the team or new-starter calendar, returning no slot")
            return None

        # Add excluded slots (already booked in this session) as busy periods
        if excluded_slots:
            for slot_start in excluded_slots:
                slot_end = slot_start + datetime.timedelta(minutes=duration)
                all_busy_periods.append((slot_start, slot_end))
            LOG.debug(f"Added {len(excluded_slots)} excluded slots from current session")
        
        LOG.debug(f"Found {len(all_busy_periods)} busy periods across all calendars")
        
        # Check slots in 15-minute increments
        current = search_dt
        
        # Define lunch break period (12:00 - 13:30)
        lunch_start = datetime.time(12, 0)
        lunch_end = datetime.time(13, 30)
        
        while current + datetime.timedelta(minutes=duration) <= search_dt_end:
            slot_end = current + datetime.timedelta(minutes=duration)
            
            # Skip lunch break (12:00 - 13:30)
            current_time = current.time()
            slot_end_time = slot_end.time()
            if current_time >= lunch_start and current_time < lunch_end:
                current += datetime.timedelta(minutes=15)
                continue
            if slot_end_time > lunch_start and current_time < lunch_start:
                # Slot would extend into lunch break
                current += datetime.timedelta(minutes=15)
                continue
            
            # Check if slot overlaps with any busy period
            is_free = True
            for busy_start, busy_end in all_busy_periods:
                # Slot overlaps if: slot_start < busy_end AND slot_end > busy_start
                if current < busy_end and slot_end > busy_start:
                    is_free = False
                    break
            
            if is_free:
                LOG.info(f"Found free slot: {current.strftime('%Y-%m-%d %H:%M')}")
                return current
            
            current += datetime.timedelta(minutes=15)
        
        LOG.debug(f"No free slot found on {start_date}")
        return None
        
    except Exception as e:
        LOG.error(f"Failed to find free slot: {e}", exc_info=True)
        return None


def create_event(
    service: Any,
    calendar_id: str,
    summary: str,
    description: str,
    start_dt: datetime.datetime,
    duration: int,
    attendees: list[str],
) -> str | None:
    """
    Create calendar event.
    
    Args:
        service: Google Calendar service
        calendar_id: Calendar to create event in
        summary: Event title
        description: Event description
        start_dt: Event start datetime
        duration: Event duration in minutes
        attendees: List of attendee emails
        
    Returns:
        Event ID, or None if failed
    """
    try:
        # Ensure start_dt is timezone-aware, localize if naive
        if start_dt.tzinfo is None:
            dublin_tz = pytz.timezone('Europe/Dublin')
            start_dt = dublin_tz.localize(start_dt)
        
        end_dt = start_dt + datetime.timedelta(minutes=duration)
        
        # Format datetime in RFC 3339 without timezone suffix (Google Calendar handles timeZone parameter)
        start_str = start_dt.replace(tzinfo=None).isoformat()
        end_str = end_dt.replace(tzinfo=None).isoformat()
        
        event = {
            "summary": summary,
            "description": description,
            "start": {"dateTime": start_str, "timeZone": "Europe/Dublin"},
            "end": {"dateTime": end_str, "timeZone": "Europe/Dublin"},
            "attendees": [{"email": attendee} for attendee in attendees],
            "conferenceData": {
                "createRequest": {
                    "requestId": f"{calendar_id}-{start_dt.timestamp()}-{uuid.uuid4().hex}",
                    "conferenceSolutionKey": {"type": "hangoutsMeet"},
                }
            },
        }
        
        result = service.events().insert(
            calendarId=calendar_id,
            body=event,
            sendUpdates="all",
            conferenceDataVersion=1,
        ).execute()
        
        LOG.info(f"Created event: {result['id']}")
        return result["id"]
        
    except Exception as e:
        LOG.error(f"Failed to create calendar event: {e}", exc_info=True)
        raise
