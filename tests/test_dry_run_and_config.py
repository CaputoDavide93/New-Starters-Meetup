"""Dry run, config validation and the secret's region. Nothing here reaches AWS, Slack, Google or Graph."""
import datetime
from unittest import mock

import pytest

import worker_entry
from intro_common import azure_sync, config
from test_robustness import FakeTable, NEW, Service, _next_monday, _patches, _run_sync


def _payload(**extra):
    return {"emails": NEW, "start": "2026-10-01", "count": "1", "mode": "coffee",
            "channel": "CX", **extra}


# -- dry run ------------------------------------------------------------------
def test_dry_run_books_nothing_and_counts_nothing():
    create, post = mock.Mock(), mock.Mock()
    with _patches(Service(), create_event=create, post=post):
        worker_entry.book_all_intros("coffee", "C1", [NEW], _next_monday(), 1, dry_run=True)
        worker_entry.increment_user_weight.assert_not_called()
    create.assert_not_called()
    texts = [c.kwargs["text"] for c in post.call_args_list]
    assert any("Would book" in t for t in texts)
    assert any("Dry run complete: 1 would be booked" in t and "Nothing was booked" in t for t in texts)
    assert not any("Booking complete" in t for t in texts)


def test_live_run_still_books():
    create = mock.Mock(return_value="evt")
    with _patches(Service(), create_event=create):
        worker_entry.book_all_intros("coffee", "C1", [NEW], _next_monday(), 1)
        worker_entry.increment_user_weight.assert_called_once()
    create.assert_called_once()


def test_dry_run_is_passed_to_the_azure_sync():
    with _patches(Service()):
        worker_entry.book_all_intros("buddy", "C1", [NEW], _next_monday(), 1, dry_run=True)
        assert worker_entry.sync_azure_group.call_args.kwargs["dry_run"] is True


def test_payload_flag_turns_dry_run_on():
    with mock.patch.object(worker_entry, "book_all_intros") as book:
        worker_entry.lambda_handler(_payload(dry_run=True), None)
    assert book.call_args.kwargs["dry_run"] is True


def test_environment_variable_turns_dry_run_on(monkeypatch):
    monkeypatch.setenv("DRY_RUN", "1")
    with mock.patch.object(worker_entry, "book_all_intros") as book:
        worker_entry.lambda_handler(_payload(), None)
    assert book.call_args.kwargs["dry_run"] is True


@pytest.mark.parametrize("flag", [False, None, "true", 1])
def test_dry_run_is_off_unless_explicitly_true(monkeypatch, flag):
    monkeypatch.delenv("DRY_RUN", raising=False)
    with mock.patch.object(worker_entry, "book_all_intros") as book:
        worker_entry.lambda_handler(_payload(dry_run=flag), None)
    assert book.call_args.kwargs["dry_run"] is False


def test_sync_dry_run_refreshes_members_but_deletes_nobody():
    existing = [f"u{i}@example.com" for i in range(10)]
    table = FakeTable(existing)
    resp = mock.Mock()
    resp.json.return_value = {"value": [{"mail": m, "displayName": m} for m in existing[:9]]}
    session = mock.Mock()
    session.get.return_value = resp
    with mock.patch.object(azure_sync, "ClientSecretCredential"), \
         mock.patch.object(azure_sync, "_graph_session", return_value=session), \
         mock.patch.object(azure_sync.boto3, "resource") as res:
        res.return_value.Table.return_value = table
        removed = azure_sync.sync_azure_group("t", "c", "s", "g", "T", dry_run=True)
    assert removed == 0
    assert table.deleted == []
    assert table.put  # the member list is still refreshed


def test_sync_without_dry_run_still_deletes():
    existing = [f"u{i}@example.com" for i in range(10)]
    table = FakeTable(existing)
    assert _run_sync(existing[:9], table) == 1
    assert table.deleted == ["u9@example.com"]


# -- config validation --------------------------------------------------------
def test_complete_config_has_nothing_missing():
    assert worker_entry.missing_config("coffee") == []
    assert worker_entry.missing_config("buddy") == []


def test_missing_keys_are_named(monkeypatch):
    monkeypatch.setitem(worker_entry.azure_cfg, "group_id", "")
    monkeypatch.setattr(worker_entry, "google_calendar_id", "")
    assert worker_entry.missing_config("coffee") == ["google_calendar_id", "azure_group_id"]


def test_buddy_needs_its_own_group_and_table(monkeypatch):
    monkeypatch.setitem(worker_entry.buddy_azure_cfg, "group_id", "")
    monkeypatch.setattr(worker_entry, "buddy_dynamodb_table_name", "")
    assert worker_entry.missing_config("buddy") == ["buddy_azure_group_id", "buddy_dynamodb_table_name"]


def test_handler_reports_missing_config_before_touching_anything(monkeypatch):
    monkeypatch.setattr(worker_entry, "google_delegated_user", "")
    with mock.patch.object(worker_entry, "book_all_intros") as book, \
         mock.patch.object(worker_entry, "_safe_slack_post") as post:
        result = worker_entry.lambda_handler(_payload(), None)
    assert result["statusCode"] == 500
    book.assert_not_called()
    assert "google_delegated_user" in post.call_args.kwargs["text"]


def test_unknown_intro_type_is_refused():
    with mock.patch.object(worker_entry, "book_all_intros") as book:
        result = worker_entry.lambda_handler(_payload(mode="lunch"), None)
    assert result["statusCode"] == 500
    book.assert_not_called()


# -- the secret's region ------------------------------------------------------
@pytest.mark.parametrize("secret_id,expected", [
    ("arn:aws:secretsmanager:us-east-2:123456789012:secret:intro-config", "us-east-2"),
    ("arn:aws:secretsmanager:eu-west-1:123456789012:secret:intro-config", "eu-west-1"),
])
def test_region_comes_from_the_arn(secret_id, expected):
    assert config._secret_region(secret_id) == expected


def test_plain_secret_name_uses_the_lambda_region(monkeypatch):
    monkeypatch.setenv("AWS_REGION", "ap-southeast-2")
    assert config._secret_region("intro-config") == "ap-southeast-2"


def test_plain_secret_name_falls_back_to_eu_west_1(monkeypatch):
    monkeypatch.delenv("AWS_REGION", raising=False)
    monkeypatch.delenv("AWS_DEFAULT_REGION", raising=False)
    assert config._secret_region("intro-config") == "eu-west-1"


# -- the weighting and the cadence --------------------------------------------
def test_add_business_days_skips_weekends():
    friday = datetime.date(2026, 10, 2)
    assert worker_entry.add_business_days(friday, 2) == datetime.date(2026, 10, 6)
    assert worker_entry.add_business_days(friday, 0) == friday
