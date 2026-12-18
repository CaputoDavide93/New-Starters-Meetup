from unittest import mock

from slack_sdk import WebClient

# Bolt calls auth.test when the App is created; stub it so import is offline
with mock.patch.object(WebClient, "auth_test", return_value={"ok": True, "user_id": "UBOT", "bot_id": "BBOT"}):
    import ui_entry


def _body(emails, count="2"):
    return {
        "view": {
            "private_metadata": "CCHAN",
            "state": {
                "values": {
                    "mode": {"mode_select": {"selected_option": {"value": "coffee"}}},
                    "emails": {"emails_input": {"value": emails}},
                    "start": {"date_picker": {"selected_date": "2026-10-01"}},
                    "count": {"meeting_count": {"value": count}},
                }
            },
        }
    }


def test_external_email_rejected_with_modal_error():
    ack, client, logger = mock.Mock(), mock.Mock(), mock.Mock()
    with mock.patch.object(ui_entry, "lambda_client") as lam:
        ui_entry.handle_submit(ack, _body("ok@example.com, bad@example.net"), client, logger)
    ack.assert_called_once()
    kwargs = ack.call_args.kwargs
    assert kwargs["response_action"] == "errors"
    assert "bad@example.net" in kwargs["errors"]["emails"]
    lam.invoke.assert_not_called()
    client.chat_postMessage.assert_not_called()


def test_allowed_domain_emails_invoke_worker_with_normalised_list():
    ack, client, logger = mock.Mock(), mock.Mock(), mock.Mock()
    with mock.patch.object(ui_entry, "lambda_client") as lam:
        ui_entry.handle_submit(ack, _body("A@Example.com,\n b@example.org"), client, logger)
    ack.assert_called_once_with(response_action="clear")
    payload = lam.invoke.call_args.kwargs["Payload"].decode()
    assert '"emails": "a@example.com,b@example.org"' in payload


import pytest  # noqa: E402


@pytest.mark.parametrize("bad", ["0", "6", "-1", "abc", "", "2.5", " "])
def test_bad_meeting_count_rejected_with_modal_error(bad):
    ack, client, logger = mock.Mock(), mock.Mock(), mock.Mock()
    with mock.patch.object(ui_entry, "lambda_client") as lam:
        ui_entry.handle_submit(ack, _body("a@example.com", count=bad), client, logger)
    kwargs = ack.call_args.kwargs
    assert kwargs["response_action"] == "errors"
    assert "count" in kwargs["errors"]
    lam.invoke.assert_not_called()


@pytest.mark.parametrize("good", ["1", "5", " 3 "])
def test_valid_meeting_count_accepted(good):
    ack, client, logger = mock.Mock(), mock.Mock(), mock.Mock()
    with mock.patch.object(ui_entry, "lambda_client") as lam:
        ui_entry.handle_submit(ack, _body("a@example.com", count=good), client, logger)
    ack.assert_called_once_with(response_action="clear")
    lam.invoke.assert_called_once()


def test_worker_invoked_even_if_status_post_fails():
    ack, client, logger = mock.Mock(), mock.Mock(), mock.Mock()
    client.chat_postMessage.side_effect = RuntimeError("slack down")
    with mock.patch.object(ui_entry, "lambda_client") as lam:
        ui_entry.handle_submit(ack, _body("a@example.com"), client, logger)
    lam.invoke.assert_called_once()


def test_status_post_comes_after_invoke():
    order = []
    ack, client, logger = mock.Mock(), mock.Mock(), mock.Mock()
    client.chat_postMessage.side_effect = lambda **k: order.append("post")
    with mock.patch.object(ui_entry, "lambda_client") as lam:
        lam.invoke.side_effect = lambda **k: order.append("invoke")
        ui_entry.handle_submit(ack, _body("a@example.com"), client, logger)
    assert order == ["invoke", "post"]


def test_failed_invoke_tells_the_channel():
    ack, client, logger = mock.Mock(), mock.Mock(), mock.Mock()
    with mock.patch.object(ui_entry, "lambda_client") as lam:
        lam.invoke.side_effect = RuntimeError("boom")
        ui_entry.handle_submit(ack, _body("a@example.com"), client, logger)
    assert "Failed to start booking" in client.chat_postMessage.call_args.kwargs["text"]


def _body_for(user, count="1"):
    body = _body("a@example.com", count=count)
    body["user"] = {"id": user}
    return body


def test_unset_allow_list_permits_everyone(monkeypatch):
    monkeypatch.delenv("ALLOWED_SLACK_USER_IDS", raising=False)
    monkeypatch.delenv("ALLOWED_SLACK_CHANNEL_IDS", raising=False)
    ack, client, logger = mock.Mock(), mock.Mock(), mock.Mock()
    with mock.patch.object(ui_entry, "lambda_client") as lam:
        ui_entry.handle_submit(ack, _body_for("UANY"), client, logger)
    lam.invoke.assert_called_once()


def test_user_allow_list_blocks_other_users(monkeypatch):
    monkeypatch.setenv("ALLOWED_SLACK_USER_IDS", "UOK, UTWO")
    ack, client, logger = mock.Mock(), mock.Mock(), mock.Mock()
    with mock.patch.object(ui_entry, "lambda_client") as lam:
        ui_entry.handle_submit(ack, _body_for("UBAD"), client, logger)
        lam.invoke.assert_not_called()
        assert ack.call_args.kwargs["response_action"] == "errors"
        ack2 = mock.Mock()
        ui_entry.handle_submit(ack2, _body_for("UOK"), client, logger)
        lam.invoke.assert_called_once()


def test_channel_allow_list_blocks_other_channels(monkeypatch):
    monkeypatch.setenv("ALLOWED_SLACK_CHANNEL_IDS", "COTHER")
    ack, client, logger = mock.Mock(), mock.Mock(), mock.Mock()
    with mock.patch.object(ui_entry, "lambda_client") as lam:
        ui_entry.handle_submit(ack, _body_for("UANY"), client, logger)  # channel is CCHAN
    lam.invoke.assert_not_called()


def test_slash_command_blocked_for_disallowed_user(monkeypatch):
    monkeypatch.setenv("ALLOWED_SLACK_USER_IDS", "UOK")
    ack, client, logger = mock.Mock(), mock.Mock(), mock.Mock()
    ui_entry.cmd_newintro(ack, {"user_id": "UBAD", "channel_id": "C1", "trigger_id": "T"}, client, logger)
    client.views_open.assert_not_called()
    assert ack.call_args.kwargs["response_type"] == "ephemeral"
