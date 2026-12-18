"""Failure reporting, timeout handling, calendar errors and the Azure sync guard."""
import datetime
from unittest import mock

import pytest

import worker_entry
from intro_common import azure_sync, calendar_utils

NEW = "new.starter@example.com"
PARTNER = "partner@example.com"
TEAM_CAL = worker_entry.google_calendar_id


def _next_monday():
    today = datetime.date.today()
    return today + datetime.timedelta(days=7 - today.weekday())


class Service:
    """FreeBusy fake: calendars in `errors` return an error, the rest are empty."""

    def __init__(self, errors=()):
        self.errors = set(errors)

    def freebusy(self):
        return self

    def query(self, body):
        self._ids = [i["id"] for i in body["items"]]
        return self

    def execute(self):
        return {"calendars": {
            c: ({"errors": [{"reason": "notFound"}]} if c in self.errors else {"busy": []})
            for c in self._ids
        }}


def _patches(service, create_event=None, post=None):
    return mock.patch.multiple(
        worker_entry,
        sync_azure_group=mock.Mock(return_value=0),
        get_calendar_service=mock.Mock(return_value=service),
        pick_one_intro_partner=mock.Mock(return_value=PARTNER),
        create_event=create_event or mock.Mock(return_value="evt"),
        increment_user_weight=mock.Mock(),
        get_display_name=mock.Mock(return_value="Name"),
        _safe_slack_post=post or mock.Mock(),
    )


# -- 1. failure is reported ---------------------------------------------------
def test_worker_failure_is_posted_to_the_channel():
    with mock.patch.object(worker_entry, "_safe_slack_post") as post, \
         mock.patch.object(worker_entry, "book_all_intros", side_effect=RuntimeError("graph down")):
        result = worker_entry.lambda_handler(
            {"emails": NEW, "start": "2026-10-01", "count": "1", "mode": "coffee", "channel": "CX"}, None)
    assert result["statusCode"] == 500
    assert post.call_args.kwargs["channel"] == "CX"
    assert "graph down" in post.call_args.kwargs["text"]


# -- 3. timeout guard inside the loops ----------------------------------------
def test_timeout_inside_meeting_loop_stops_and_posts_partial_summary():
    flag = {"late": False}

    def create(**kwargs):
        flag["late"] = True
        return "evt"

    post = mock.Mock()
    ce = mock.Mock(side_effect=create)
    with _patches(Service(), ce, post), \
         mock.patch.object(worker_entry, "_elapsed", side_effect=lambda s: 900 if flag["late"] else 0):
        worker_entry.book_all_intros("coffee", "CCHAN", [NEW], _next_monday(), 3)

    texts = [c.kwargs["text"] for c in post.call_args_list]
    assert ce.call_count == 1
    assert any("Stopped early" in t and "1 booked" in t for t in texts)
    assert not any("Booking complete" in t for t in texts)


def test_timeout_before_any_work_posts_partial_summary():
    post, ce = mock.Mock(), mock.Mock()
    with _patches(Service(), ce, post), mock.patch.object(worker_entry, "_elapsed", return_value=900):
        worker_entry.book_all_intros("coffee", "CCHAN", [NEW], _next_monday(), 2)
    ce.assert_not_called()
    assert any("Stopped early" in c.kwargs["text"] for c in post.call_args_list)


# -- 5. FreeBusy errors on team / new starter ---------------------------------
@pytest.mark.parametrize("bad", [TEAM_CAL, NEW])
def test_freebusy_error_on_team_or_new_starter_gives_no_slot(bad):
    slot = calendar_utils.find_next_free_slot(
        Service(errors=[bad]), [TEAM_CAL, NEW, PARTNER], _next_monday())
    assert slot is None
    assert bad in calendar_utils.last_errored_calendars


def test_worker_reports_unreadable_new_starter_calendar_and_books_nothing():
    post, ce = mock.Mock(), mock.Mock()
    with _patches(Service(errors=[NEW]), ce, post):
        worker_entry.book_all_intros("coffee", "CCHAN", [NEW], _next_monday(), 2)
    ce.assert_not_called()
    texts = [c.kwargs["text"] for c in post.call_args_list]
    assert any("Could not read the calendar" in t for t in texts)
    assert any("1 failed" in t for t in texts)


# -- 9. unique Meet request id ------------------------------------------------
def test_meet_request_ids_are_unique():
    ids = []

    class Svc:
        def events(self):
            return self

        def insert(self, calendarId, body, **kw):
            ids.append(body["conferenceData"]["createRequest"]["requestId"])
            return mock.Mock(execute=lambda: {"id": "x"})

    start = datetime.datetime(2026, 10, 5, 11, 0)
    for _ in range(2):
        calendar_utils.create_event(Svc(), "cal", "s", "d", start, 15, ["a@example.com"])
    assert ids[0] != ids[1]


# -- 7. Azure sync never wipes the table --------------------------------------
class FakeTable:
    def __init__(self, existing):
        self.existing = existing
        self.deleted = []
        self.put = []

    def put_item(self, Item):
        self.put.append(Item)

    def update_item(self, **kw):
        pass

    def scan(self, **kw):
        return {"Items": [{"email": e} for e in self.existing]}

    def delete_item(self, Key):
        self.deleted.append(Key["email"])


def _run_sync(graph_members, table):
    resp = mock.Mock()
    resp.json.return_value = {"value": [{"mail": m, "displayName": m} for m in graph_members]}
    session = mock.Mock()
    session.get.return_value = resp
    with mock.patch.object(azure_sync, "ClientSecretCredential"), \
         mock.patch.object(azure_sync, "_graph_session", return_value=session), \
         mock.patch.object(azure_sync.boto3, "resource") as res:
        res.return_value.Table.return_value = table
        return azure_sync.sync_azure_group("t", "c", "s", "g", "T")


def test_sync_with_zero_members_touches_nothing():
    table = FakeTable([f"u{i}@example.com" for i in range(5)])
    assert _run_sync([], table) == 0
    assert table.deleted == [] and table.put == []


def test_sync_refuses_to_delete_more_than_twenty_percent():
    existing = [f"u{i}@example.com" for i in range(10)]
    table = FakeTable(existing)
    assert _run_sync(existing[:5], table) == 0  # would remove 50%
    assert table.deleted == []


def test_sync_deletes_when_under_the_threshold():
    existing = [f"u{i}@example.com" for i in range(10)]
    table = FakeTable(existing)
    assert _run_sync(existing[:9], table) == 1
    assert table.deleted == ["u9@example.com"]
