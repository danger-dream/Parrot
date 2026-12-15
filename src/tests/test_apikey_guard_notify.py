"""Real notification storage and inbox; isolated StateStore and fake Telegram receipts."""
from datetime import datetime, timedelta, timezone
import json
import time

import pytest

from src import notifications
from src.apikey_guard_notify import notify
from src.notifications import delivery, inbox, store
from src.notifications.catalog import settings_entries
from src.tests.test_notifications import env  # noqa: F401 - temporary DB and fake Telegram transport


pytestmark = pytest.mark.asyncio


def decision(event_id, level=0, **changes):
    now = int(time.time() * 1000)
    return {"id": event_id, "level": level, "permanent": level == 4,
            "reason": "请求参数错误", "triggeredAt": now,
            "until": now + 300_000 if 0 < level < 4 else None,
            "rule": "continuous", "count": 10 if level else 5, "total": 10 if level else 5,
            **changes}


def send_queued(env):
    for delivery_id in env[2]:
        delivery.deliver(delivery_id)
        assert store.get("deliveries", delivery_id)["state"] == "sent"
    assert all(method == "sendMessage" for method, _ in env[3])
    return [payload for _, payload in env[3]]


async def test_each_guard_decision_reaches_inbox_and_every_recipient_once(env):
    warning = decision("warn")
    pause = decision("first", 1, rule="repeated", count=20, total=40)
    pause["until"] = (pause["until"] // 1000) * 1000 + 123
    later = {**pause, "id": "second", "level": 2, "until": pause["triggeredAt"] + 1_800_000}
    for event, details in [("warning", warning), ("warning", warning),
                           ("warning", decision("next-window")), ("suspended", pause),
                           ("suspended", later), ("permanent", decision("last", 4))]:
        await notify("client-a", event, details)

    items, total, unread = inbox.listing("unread", 1, 20)
    assert total == unread == len(store.items("events")) == 5
    assert all(i["status"] is None and i["count"] == 1 for i in items)
    assert all(i["subject"] == "来源 Key：client-a" and "请求参数错误" in i["summary"] for i in items)
    assert sorted(i["tone"] for i in items) == ["critical", "error", "error", "warning", "warning"]
    messages = send_queued(env)
    assert len(messages) == 10
    for chat_id in (11, 22):
        texts = [m["text"] for m in messages if m["chat_id"] == chat_id]
        assert len(texts) == 5
        assert all("本次仅告警" in text and "连续错误：5 次" in text for text in texts[:2])
        assert "限制级别：1" in texts[2] and "限制级别：2" in texts[3]
        assert "已永久禁用" in texts[4] and "不会自动恢复" in texts[4] and "解禁时间" not in texts[4]
        first_pause = next(i for i in items if "限制级别：1" in i["lines"])
        for field, label in [("triggeredAt", "触发时间"), ("until", "解禁时间")]:
            ts = (pause[field] + 999) // 1000 if field == "until" else pause[field] / 1000
            beijing = datetime.fromtimestamp(ts, timezone(timedelta(hours=8)))
            line = f"{label}（北京时间）：{beijing:%Y-%m-%d %H:%M:%S}"
            assert line in texts[2] and line in first_pause["lines"]
        assert "40 次请求中，20 次" in texts[2]


async def test_existing_switches_and_web_only_installations(env):
    cfg, _, queue, _ = env
    flags = dict(settings_entries())
    assert [flags["apiKeyGuard" + name.title()] for name in ("warning", "suspended", "permanent")] == [
        "api_key.guard.warning", "api_key.guard.suspended", "api_key.guard.permanent"]
    cfg["notifications"] = {"enabled": False}
    await notify("client-a", "warning", decision("off"))
    assert not queue and inbox.listing("unread", 1, 10)[2] == 0
    cfg["notifications"] = {"events": {"api_key.guard.warning": False}}
    await notify("client-a", "warning", decision("muted"))
    await notify("client-a", "suspended", decision("pause", 1))
    assert len(queue) == 2 and inbox.listing("unread", 1, 10)[2] == 1
    # Changing a switch before the Telegram worker runs must still be respected.
    cfg["notifications"]["events"]["api_key.guard.suspended"] = False
    for delivery_id in queue:
        delivery.deliver(delivery_id)
    assert not env[3] and inbox.listing("unread", 1, 10)[2] == 0
    cfg["telegram"]["adminIds"] = []
    await notify("client-a", "permanent", decision("web", 4))
    items, _, unread = inbox.listing("unread", 1, 10)
    assert unread == 1 and items[0]["type"] == "api_key.guard.permanent" and len(queue) == 2


async def test_credentials_never_enter_storage_links_or_messages(env):
    secret = "custom-private-key"
    env[0]["apiKeys"] = {"client-a": {"key": secret}, "legacy": "legacy-private-key"}
    await notify("client-a", "warning", decision(secret, rule="repeated", count=20, total=41,
                 reason="模型 <a&b> 不支持此设置", body="private-body", token=secret, account="private-account"))
    await notify(secret, "warning", decision("redacted", reason="错误：legacy-private-key"))
    await notify("task-background", "warning", decision("literal", reason="错误：sk-not-for-display"))
    items, _, count = inbox.listing("unread", 1, 10)
    assert count == 3 and any(i["subject"] == "来源 Key：task-background" for i in items)
    messages = send_queued(env)
    assert "&lt;a&amp;b&gt;" in messages[0]["text"] and "41 次请求中，20 次" in messages[0]["text"]
    assert any("<a&b>" in i["summary"] for i in items)
    assert any(not i["links"] and "已隐藏" in i["summary"] for i in items)
    stored = [store.db().items(domain) for domain in store.DOMAINS]
    wire = json.dumps([stored, items, messages], ensure_ascii=False)
    for value in (secret, "legacy-private-key", "sk-not-for-display", "private-body", "private-account"):
        assert value not in wire


async def test_publish_failure_is_auxiliary_and_does_not_log_details(env, monkeypatch, capsys):
    def fail(event):
        raise RuntimeError("private-error")
    monkeypatch.setattr(notifications, "emit", fail)
    await notify("client-a", "warning", decision("failed"))
    assert not env[2] and "private-error" not in capsys.readouterr().out
