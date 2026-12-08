"""六个故障修复对与通知生命周期的行为测试。"""

import pytest

import mobile.richnotify as mod
from mobile.richnotify import (
    IMPORTANCE_NONE,
    PERMISSION_DENIED,
    POST_ALLOWED,
    POST_BLOCKED,
    STYLE_BIG_PICTURE,
    STYLE_BIG_TEXT,
    ACTION_DROPPED,
    CHANNELS,
)


@pytest.fixture(autouse=True)
def _reset():
    mod.reset_state()
    yield
    mod.reset_state()


def _message(**overrides):
    event = {
        "event_id": "e1",
        "conversation_id": "c42",
        "sender": "alice",
        "title": "Alice",
        "body": "看这张图",
        "timestamp": 100,
        "channel_id": "messages",
        "image_url": "https://cdn.example.com/a.jpg",
        "actions": [
            {"id": "snooze", "label": "稍后提醒", "payload": {"snooze_minutes": 15}},
            {"id": "reply", "label": "回复"},
        ],
        "deeplink": "myapp://chat/c42?event_id=e1",
    }
    event.update(overrides)
    return event


# --- 修复 1：图片按附件下载 -------------------------------------------------

def test_attachment_fetch_downloads_remote_image_to_local_uri():
    result = mod.rnf_attachment_fetch(_message())
    assert result["style"] == STYLE_BIG_PICTURE
    assert result["image_local_uri"].startswith("content://media/richnotify/")
    assert result["attachment"]["ok"] is True
    assert result["attachment"]["downloaded"] is True


def test_attachment_fetch_passes_through_local_uri():
    result = mod.rnf_attachment_fetch(_message(image_url="content://local/x.jpg"))
    assert result["style"] == STYLE_BIG_PICTURE
    assert result["image_local_uri"] == "content://local/x.jpg"
    assert result["attachment"]["downloaded"] is False


def test_attachment_fetch_failure_degrades_to_text_style():
    result = mod.rnf_attachment_fetch(_message(image_url="https://cdn.example.com/fail/x.jpg"))
    assert result["style"] == STYLE_BIG_TEXT
    assert result["image_local_uri"] is None
    assert result["attachment"]["ok"] is False
    assert result["data"]["attachment_error"] == "download_failed"


def test_attachment_fetch_is_cached_for_same_url():
    calls = []

    def counting_downloader(url):
        calls.append(url)
        return {"ok": True, "local_uri": "content://x/1", "mime": "image/png", "size": 10}

    mod.set_attachment_downloader(counting_downloader)
    url = "https://cdn.example.com/once.png"
    mod.rnf_attachment_fetch(_message(event_id="a", image_url=url))
    mod.rnf_attachment_fetch(_message(event_id="b", image_url=url))
    assert len(calls) == 1


# --- 修复 2：动作按回调注册 -------------------------------------------------

def test_action_callback_binds_registered_actions_and_dispatches():
    result = mod.rnf_action_callback(_message())
    bound = {a["id"]: a for a in result["bound_actions"]}
    assert set(bound) == {"snooze", "reply"}
    assert bound["snooze"]["registered"] is True

    dispatched = mod.dispatch_action("snooze", {"snooze_minutes": 15})
    assert dispatched["result"] == "ok"
    assert dispatched["scheduled_in_minutes"] == 15


def test_action_callback_drops_unregistered_action_instead_of_silent_fail():
    event = _message(actions=[{"id": "snooze", "label": "稍后提醒"},
                              {"id": "ghost", "label": "不存在的按钮"}])
    result = mod.rnf_action_callback(event)
    assert [a["id"] for a in result["bound_actions"]] == ["snooze"]
    assert result["dropped_actions"] == [
        {"action_id": "ghost", "reason": "callback_not_registered"}
    ]
    assert mod.dispatch_action("ghost")["result"] == ACTION_DROPPED


def test_custom_action_callback_can_be_registered():
    mod.register_action_callback("archive", lambda p: {"result": "ok", "archived": True})
    result = mod.rnf_action_callback(_message(actions=[{"id": "archive", "label": "归档"}]))
    assert result["bound_actions"][0]["callback"] == "<lambda>"
    assert mod.dispatch_action("archive")["archived"] is True


# --- 修复 3：后台按常驻通知 -------------------------------------------------

def test_foreground_service_retains_actions_when_app_backgrounded():
    result = mod.rnf_foreground_service(_message())
    fgs = result["foreground_service"]
    assert fgs["ongoing"] is True
    assert fgs["foreground"] is True
    assert fgs["actions_retained"] is True
    assert fgs["channel_id"] == "service"
    assert len(fgs["bound_actions"]) == 2
    assert result["ongoing"] is True


def test_foreground_service_can_be_stopped():
    result = mod.rnf_foreground_service(_message())
    sid = result["foreground_service"]["service_id"]
    assert mod.stop_foreground_service(sid)["stopped"] is True
    assert mod.stop_foreground_service(sid)["stopped"] is False


# --- 修复 4：同类按分组折叠 -------------------------------------------------

def test_group_collapse_merges_five_messages_in_one_notification():
    events = [
        _message(event_id="e%d" % i, timestamp=100 + i,
                 body="第%d条" % i)
        for i in range(5)
    ]
    result = mod.rnf_group_collapse(events)
    assert result["batch"] is True
    assert result["group_count"] == 1
    assert result["total_events"] == 5
    group = result["groups"][0]
    assert group["count"] == 5
    assert group["collapsed"] is True
    assert group["summary_text"] == "5 条新消息"
    assert group["alert_only_latest"] is True
    assert group["child_event_ids"] == ["e0", "e1", "e2", "e3", "e4"]


def test_group_collapse_keeps_single_message_uncollapsed():
    result = mod.rnf_group_collapse(_message())
    assert result["group"]["collapsed"] is False
    assert result["group"]["count"] == 1


def test_group_collapse_separates_different_conversations():
    events = [
        _message(event_id="e1", conversation_id="c1"),
        _message(event_id="e2", conversation_id="c1"),
        _message(event_id="e3", conversation_id="c2"),
    ]
    result = mod.rnf_group_collapse(events)
    assert result["group_count"] == 2


# --- 修复 5：点击按深链路由 -------------------------------------------------

def test_deeplink_route_opens_target_chat_not_home():
    result = mod.rnf_deeplink_route(_message())
    assert result["route"]["screen"] == "chat"
    assert result["route"]["conversation_id"] == "c42"
    assert result["route"]["fallback"] is False


def test_deeplink_route_falls_back_to_home_when_missing():
    result = mod.rnf_deeplink_route(_message(deeplink=None, conversation_id=""))
    assert result["route"]["screen"] == "home"
    assert result["deeplink"] == "myapp://home"


def test_deeplink_route_treats_unknown_host_as_fallback():
    result = mod.rnf_deeplink_route(_message(deeplink="myapp://mystery/x"))
    assert result["route"]["screen"] == "home"
    assert result["route"]["fallback"] is True
    assert result["route"]["reason"] == "unknown_host"


# --- 修复 6：权限按通道校验 -------------------------------------------------

def test_channel_check_allows_enabled_channel_with_permission():
    result = mod.rnf_channel_check(_message())
    check = result["channel_check"]
    assert check["allowed"] is True
    assert check["status"] == POST_ALLOWED
    assert check["channel"]["enabled"] is True


def test_channel_check_blocks_when_permission_denied():
    mod.set_notification_permission(PERMISSION_DENIED)
    result = mod.rnf_channel_check(_message())
    assert result["channel_check"]["allowed"] is False
    assert result["channel_check"]["status"] == POST_BLOCKED
    assert "notification_permission_denied" in result["channel_check"]["reasons"]


def test_channel_check_blocks_unknown_or_disabled_channel():
    result = mod.rnf_channel_check(_message(channel_id="nope"))
    assert result["channel_check"]["allowed"] is False
    assert "channel_not_found" in result["channel_check"]["reasons"]

    CHANNELS["dead"] = {"name": "死通道", "importance": IMPORTANCE_NONE, "bypass_dnd": False}
    try:
        result = mod.rnf_channel_check(_message(channel_id="dead"))
        assert result["channel_check"]["allowed"] is False
        assert "channel_disabled" in result["channel_check"]["reasons"]
    finally:
        del CHANNELS["dead"]


# --- 生命周期：build / render / validate / metrics / audit -----------------

def test_build_pipeline_wires_all_six_fixes_together():
    spec = mod.build_richnotify(_message())
    assert spec["post_status"] == POST_ALLOWED
    assert spec["style"] == STYLE_BIG_PICTURE
    assert spec["image_local_uri"].startswith("content://")
    assert {a["id"] for a in spec["actions"]} == {"snooze", "reply"}
    assert spec["group"]["count"] == 1
    assert spec["route"]["screen"] == "chat"
    assert len(spec["fingerprint"]) == 16


def test_build_is_blocked_on_dead_channel_and_uses_fallback():
    mod.set_notification_permission(PERMISSION_DENIED)
    spec = mod.build_richnotify(_message())
    assert spec["post_status"] == POST_BLOCKED
    assert spec["fallback"] is True
    assert spec["actions"] == []


def test_render_produces_system_view_fields():
    spec = mod.build_richnotify(_message())
    view = mod.render_richnotify(spec)
    assert view["content_title"] == "Alice"
    assert view["big_picture_uri"] == spec["image_local_uri"]
    assert view["content_intent_deeplink"] == "myapp://chat/c42?event_id=e1"
    assert {b["id"] for b in view["action_buttons"]} == {"snooze", "reply"}


def test_validate_flags_broken_specs():
    good = mod.validate_richnotify(mod.build_richnotify(_message()))
    assert good["valid"] is True

    broken = mod.validate_richnotify({"title": "", "channel_id": "nope",
                                      "style": STYLE_BIG_PICTURE})
    assert broken["valid"] is False
    assert "empty_content" in broken["errors"]
    assert "unknown_channel:nope" in broken["errors"]
    assert "big_picture_without_local_uri" in broken["errors"]


def test_metrics_aggregates_batch():
    specs = [mod.build_richnotify(_message(event_id="e%d" % i)) for i in range(3)]
    specs.append(mod.build_richnotify(_message(event_id="e4",
                                               image_url="https://x/fail/y.jpg")))
    metrics = mod.metrics_richnotify(specs)
    assert metrics["total"] == 4
    assert metrics["allowed"] == 4
    assert metrics["with_image"] == 3
    assert metrics["image_failed"] == 1
    assert metrics["action_buttons"] == 8


def test_audit_log_records_build_lifecycle():
    mod.build_richnotify(_message())
    events = [r["entry"]["event"] for r in mod.get_audit_log()]
    assert "build_started" in events
    assert "build_completed" in events


def test_fallback_spec_is_plain_text_and_routable():
    spec = mod.fallback_richnotify(_message(), reason="downloader_down")
    assert spec["fallback"] is True
    assert spec["style"] == STYLE_BIG_TEXT
    assert spec["route"]["screen"] == "home"
    assert mod.validate_richnotify(spec)["valid"] is True


def test_determinism_same_input_same_fingerprint():
    report = mod.determinism_richnotify(_message())
    assert report["deterministic"] is True
    assert report["fingerprint"] == report["first_build"]["fingerprint"]


def test_replay_matches_original_fingerprint():
    spec = mod.build_richnotify(_message())
    record = {"fingerprint": spec["fingerprint"], "source_event": _message()}
    report = mod.replay_richnotify(record)
    assert report["replayed"] is True
    assert report["matched"] is True


def test_replay_and_determinism_hold_for_foreground_service():
    spec = mod.build_richnotify(_message(), foreground=True)
    report = mod.replay_richnotify(
        {
            "fingerprint": spec["fingerprint"],
            "foreground": True,
            "source_event": _message(),
        }
    )
    assert report["matched"] is True

    det = mod.determinism_richnotify(_message(), foreground=True)
    assert det["deterministic"] is True


def test_load_accepts_json_string_and_fills_defaults():
    loaded = mod.load_richnotify('{"event_id": "j1", "body": "hi"}')
    assert loaded["valid"] is True
    assert loaded["event_id"] == "j1"
    assert loaded["channel_id"] == "messages"
    assert loaded["actions"] == []

    broken = mod.load_richnotify("not-json")
    assert broken["valid"] is False
