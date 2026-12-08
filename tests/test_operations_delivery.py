from unittest.mock import Mock

import pytest

from src.health import publish_operations
from src.notifier import DeliveryUncertain


def report(ops, sender, failed=True, count=0, ack=0):
    diag = {"per_adapter_breakdown": {"One": {"status": "failed" if failed else "ok"}},
            "scheduler_gap_detected": False, "alert_failure_count": count, "alert_success_count": ack}
    publish_operations(sender, ops, diag, {}, lambda: None)


def test_groups_changes_and_requires_ack_before_delivery_recovery():
    ops, sender = {}, Mock()
    sender.send_operations.return_value = True
    report(ops, sender, count=3)
    report(ops, sender, count=1)
    assert sender.send_operations.call_count == 1
    report(ops, sender, failed=False)
    assert ops["reported"] == ["Job delivery requires attention"]
    report(ops, sender, failed=False, ack=1)
    assert ops["reported"] == []
    assert sender.send_operations.call_count == 3


def test_unknown_receipt_is_not_retried_every_scan():
    ops, sender = {}, Mock()
    sender.send_operations.side_effect = DeliveryUncertain()
    report(ops, sender)
    report(ops, sender)
    sender.send_operations.assert_called_once()
    assert ops["pending"] == ["One: failed or partial scan"]


def test_rejected_notice_can_be_retried():
    ops, sender = {}, Mock()
    sender.send_operations.side_effect = [False, True]
    report(ops, sender)
    report(ops, sender)
    assert sender.send_operations.call_count == 2
    assert "pending" not in ops


def test_execution_gap_notice_describes_the_checkpoint_it_measures():
    ops = {}
    sender = Mock()
    sender.send_operations.return_value = True

    publish_operations(sender, ops, {'per_adapter_breakdown': {}, 'scheduler_gap_detected': True,
                                    'alert_failure_count': 0, 'alert_success_count': 0}, {}, lambda: None)

    sender.send_operations.assert_called_once_with('Jobbie operations update', 'Gap since last scanner heartbeat')
    assert ops['reported'] == ['Scanner start delayed']


@pytest.mark.parametrize('state_key', ['reported', 'pending'])
def test_execution_gap_preserves_deduplication_of_existing_notices(state_key):
    ops = {state_key: ['Scanner start delayed']}
    sender, persist = Mock(), Mock()

    publish_operations(sender, ops, {'per_adapter_breakdown': {}, 'scheduler_gap_detected': True,
                                    'alert_failure_count': 0, 'alert_success_count': 0}, {}, persist)

    sender.send_operations.assert_not_called()
    persist.assert_not_called()
    assert ops == {state_key: ['Scanner start delayed']}


def test_scanner_sends_job_and_operational_messages_to_distinct_destinations(tmp_path, monkeypatch):
    import json
    from tests.test_delivery_uncertainty import setup_run

    main, path, _, jobs, args = setup_run(tmp_path, monkeypatch)
    ops = Mock()
    ops.send_operations.return_value = True
    ops_url = "https://discord.com/api/webhooks/2/test"
    monkeypatch.setenv("DISCORD_OPS_WEBHOOK_URL", ops_url)
    monkeypatch.setattr(main, "Notifier", lambda url: ops if url == ops_url else jobs)
    jobs.send_job_alert.side_effect = [False, True]
    assert main.do_run(args) == 0
    assert json.loads(path.read_text())["discord_operations"]["reported"] == ["Job delivery requires attention"]
    assert main.do_run(args) == 0
    assert json.loads(path.read_text())["discord_operations"]["reported"] == []
    assert ops.send_operations.call_count == 2
    assert jobs.send_job_alert.call_count == 2
    jobs.send_operations.assert_not_called()
    ops.send_job_alert.assert_not_called()
