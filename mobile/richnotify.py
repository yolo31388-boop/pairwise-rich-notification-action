"""富媒体通知与操作按钮 —— 纯 Python 参考实现。

故障 -> 修复对照（Android 通知体系的领域建模）：

1. 展开后图片空白           -> 图片按附件下载  rnf_attachment_fetch
2. 稍后提醒按钮点了没反应   -> 动作按回调注册  rnf_action_callback
3. 切后台后操作按钮消失     -> 后台按常驻通知  rnf_foreground_service
4. 同会话五条消息占五行     -> 同类按分组折叠  rnf_group_collapse
5. 点通知打开首页而非聊天   -> 点击按深链路由  rnf_deeplink_route
6. 通道关闭仍强行发通知     -> 权限按通道校验  rnf_channel_check

其余 9 个函数构成通知的完整生命周期：
load -> build -> render -> validate -> metrics / audit，
以及 fallback、determinism、replay 三条质量保障线。

模块不依赖任何第三方库、不直接读写磁盘；真实 Android 工程接入时，
把 ``set_attachment_downloader`` 注入的下载器替换为基于
``OkHttp``/``WorkManager`` 的实现即可，其余流水线保持不变。
"""

from __future__ import annotations

import copy
import hashlib
import json
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, Optional

# ---------------------------------------------------------------------------
# 领域常量
# ---------------------------------------------------------------------------

# 通道重要性（对齐 NotificationManager.IMPORTANCE_*）
IMPORTANCE_NONE = 0
IMPORTANCE_MIN = 1
IMPORTANCE_LOW = 2
IMPORTANCE_DEFAULT = 3
IMPORTANCE_HIGH = 4

# 通知渠道注册表：channel_id -> 渠道描述
CHANNELS: Dict[str, Dict[str, Any]] = {
    "messages": {
        "name": "聊天消息",
        "importance": IMPORTANCE_HIGH,
        "bypass_dnd": False,
    },
    "service": {
        "name": "常驻服务",
        "importance": IMPORTANCE_LOW,
        "bypass_dnd": False,
    },
    "promo": {
        "name": "营销推广",
        "importance": IMPORTANCE_MIN,
        "bypass_dnd": False,
    },
}

# 运行期通知权限（对齐 POST_NOTIFICATIONS 授权状态）
PERMISSION_GRANTED = "granted"
PERMISSION_DENIED = "denied"

# 前台服务类型（对齐 ServiceInfo.FOREGROUND_SERVICE_TYPE_*）
FGS_TYPE_DATA_SYNC = "dataSync"
FGS_TYPE_REMOTE_MESSAGING = "remoteMessaging"

# 动作处理结果
ACTION_OK = "ok"
ACTION_DROPPED = "dropped"

# 通知投递结果
POST_ALLOWED = "allowed"
POST_BLOCKED = "blocked"

# 附件风格
STYLE_BIG_PICTURE = "BigPictureStyle"
STYLE_BIG_TEXT = "BigTextStyle"


# ---------------------------------------------------------------------------
# 模块级可变状态（注册表 / 审计 / 测试注入点）
# ---------------------------------------------------------------------------

_notification_permission: str = PERMISSION_GRANTED
_attachment_downloader: Optional[Callable[[str], Dict[str, Any]]] = None
_attachment_cache: Dict[str, Dict[str, Any]] = {}
_action_registry: Dict[str, Callable[..., Dict[str, Any]]] = {}
_audit_log: List[Dict[str, Any]] = []
_fgs_state: Dict[str, Any] = {}

# 可注入时钟：默认真实 UTC 时间，测试里可固定以保证产物可复现
_clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)

# 前台服务启动序号，单调递增，不随 stop 回退
_fgs_seq: int = 0


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------

def _canonical_json(data: Any) -> str:
    """以稳定键序序列化，保证指纹/审计跨进程可复现。"""
    return json.dumps(data, ensure_ascii=False, sort_keys=True, default=str)


def _as_list(event: Any) -> List[Dict[str, Any]]:
    """把单条事件或事件批统一成列表；标量输入视为空列表。"""
    if event is None:
        return []
    if isinstance(event, list):
        return [e for e in event if isinstance(e, dict)]
    if isinstance(event, dict):
        return [event]
    return []


def _now_iso() -> str:
    return _clock().isoformat()


def set_clock(clock: Optional[Callable[[], datetime]]) -> None:
    """注入固定时钟（传 None 恢复真实 UTC 时间）。"""
    global _clock
    _clock = clock if clock is not None else lambda: datetime.now(timezone.utc)


def reset_state() -> None:
    """清空全部模块级状态并恢复内置回调，仅供测试夹具使用。"""
    global _notification_permission, _attachment_downloader, _fgs_state, _clock, _fgs_seq
    _notification_permission = PERMISSION_GRANTED
    _attachment_downloader = None
    _clock = lambda: datetime.now(timezone.utc)
    _fgs_seq = 0
    _attachment_cache.clear()
    _action_registry.clear()
    _audit_log.clear()
    _fgs_state.clear()
    _register_builtin_actions()


# ---------------------------------------------------------------------------
# load_richnotify：原始载荷 -> 规范事件
# ---------------------------------------------------------------------------

def load_richnotify(raw: Any) -> Dict[str, Any]:
    """解析上游推送（dict / JSON 字符串 / 标量）为统一事件结构。

    缺字段一律补默认值，保证下游每个函数拿到的形状一致；
    无法解析的载荷返回 ``valid=False`` 的空壳事件，交由 fallback 处理。
    """
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (ValueError, TypeError):
            return {
                "valid": False,
                "event_id": "",
                "conversation_id": "",
                "sender": "",
                "title": "",
                "body": "",
                "timestamp": 0,
                "channel_id": "messages",
                "image_url": None,
                "actions": [],
                "deeplink": None,
                "data": {},
            }

    if not isinstance(raw, dict):
        raw = {}

    actions = raw.get("actions") or []
    if not isinstance(actions, list):
        actions = []

    data = raw.get("data") or {}
    if not isinstance(data, dict):
        data = {}

    event = {
        "valid": True,
        "event_id": str(raw.get("event_id") or raw.get("id") or ""),
        "conversation_id": str(raw.get("conversation_id") or raw.get("thread_id") or ""),
        "sender": str(raw.get("sender") or ""),
        "title": str(raw.get("title") or ""),
        "body": str(raw.get("body") or raw.get("text") or ""),
        "timestamp": int(raw.get("timestamp") or 0),
        "channel_id": str(raw.get("channel_id") or "messages"),
        "image_url": raw.get("image_url") or raw.get("attachment_url"),
        "actions": [a for a in actions if isinstance(a, dict)],
        "deeplink": raw.get("deeplink") or raw.get("link"),
        "data": data,
    }

    # 透传流水线中间产物，避免多阶段处理时富字段被规范化抹掉
    for passthrough_key in (
        "style",
        "attachment",
        "image_local_uri",
        "bound_actions",
        "dropped_actions",
        "group",
        "route",
        "foreground_service",
        "ongoing",
    ):
        if passthrough_key in raw:
            event[passthrough_key] = copy.deepcopy(raw[passthrough_key])
    return event


# ---------------------------------------------------------------------------
# 修复 1：图片按附件下载
# ---------------------------------------------------------------------------

def _default_downloader(url: str) -> Dict[str, Any]:
    """内置内存下载器。

    真实设备上应替换为 HTTP 客户端 + 磁盘缓存；这里以确定性方式
    模拟下载产物，本地 ``file://`` 与 ``content://`` URI 直接透传。
    """
    if url.startswith(("file://", "content://")):
        return {
            "ok": True,
            "local_uri": url,
            "mime": "image/*",
            "size": 0,
            "downloaded": False,
        }
    if url.startswith(("http://", "https://")):
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
        # 约定：测试可通过 fail:// 或注入下载器模拟失败
        if url.startswith("http://fail") or "/fail/" in url:
            return {
                "ok": False,
                "local_uri": None,
                "mime": None,
                "size": 0,
                "error": "download_failed",
            }
        return {
            "ok": True,
            "local_uri": "content://media/richnotify/%s.img" % digest[:16],
            "mime": "image/jpeg",
            "size": 32 + (int(digest[:8], 16) % 4096),
            "downloaded": True,
        }
    return {
        "ok": False,
        "local_uri": None,
        "mime": None,
        "size": 0,
        "error": "unsupported_scheme",
    }


def set_attachment_downloader(downloader: Optional[Callable[[str], Dict[str, Any]]]) -> None:
    """注入自定义下载器（传 None 恢复内置实现）。"""
    global _attachment_downloader
    _attachment_downloader = downloader


def rnf_attachment_fetch(event: Any) -> Dict[str, Any]:
    """按附件下载图片，返回带本地 URI 的事件。

    下载成功 -> ``BigPictureStyle`` 且 ``image_local_uri`` 可直接喂给
    Notification.Builder；下载失败 -> 降级为纯文本样式并记录原因，
    绝不把远程 URL 直接塞进通知导致展开空白。
    同一 URL 只下载一次，后续命中缓存。
    """
    loaded = load_richnotify(event)
    url = loaded.get("image_url")

    if not url:
        loaded["attachment"] = None
        loaded["style"] = STYLE_BIG_TEXT
        return loaded

    if url in _attachment_cache:
        result = copy.deepcopy(_attachment_cache[url])
    else:
        downloader = _attachment_downloader or _default_downloader
        result = downloader(url)
        if result.get("ok"):
            _attachment_cache[url] = copy.deepcopy(result)

    loaded["attachment"] = result
    if result.get("ok"):
        loaded["image_local_uri"] = result["local_uri"]
        loaded["style"] = STYLE_BIG_PICTURE
    else:
        loaded["image_local_uri"] = None
        loaded["style"] = STYLE_BIG_TEXT
        loaded.setdefault("data", {})["attachment_error"] = result.get("error", "download_failed")
    return loaded


# ---------------------------------------------------------------------------
# 修复 2：动作按回调注册
# ---------------------------------------------------------------------------

def _builtin_snooze(payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """内置“稍后提醒”：重新排程一条延迟通知。"""
    payload = payload or {}
    minutes = int(payload.get("snooze_minutes", 10))
    return {
        "result": ACTION_OK,
        "action": "snooze",
        "scheduled_in_minutes": minutes,
        "message": "notification_snoozed",
    }


def _builtin_reply(payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    payload = payload or {}
    return {
        "result": ACTION_OK,
        "action": "reply",
        "echo": str(payload.get("text", "")),
    }


def _builtin_mark_read(payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    return {"result": ACTION_OK, "action": "mark_read", "read": True}


def _register_builtin_actions() -> None:
    _action_registry["snooze"] = _builtin_snooze
    _action_registry["reply"] = _builtin_reply
    _action_registry["mark_read"] = _builtin_mark_read


_register_builtin_actions()


def register_action_callback(action_id: str, callback: Callable[..., Dict[str, Any]]) -> None:
    """显式注册/覆盖一个动作回调（对应 PendingIntent + BroadcastReceiver）。"""
    _action_registry[str(action_id)] = callback


def rnf_action_callback(event: Any) -> Dict[str, Any]:
    """把通知上的动作按钮与已注册回调逐一绑定。

    没有回调的动作直接丢弃并说明原因——这正是“稍后提醒点了没反应”的
    根因防线：未注册的按钮根本不会出现在通知上，而不是点了静默失败。
    """
    loaded = load_richnotify(event)
    bound: List[Dict[str, Any]] = []
    dropped: List[Dict[str, str]] = []

    for action in loaded.get("actions", []):
        action_id = str(action.get("id") or action.get("action_id") or "")
        if not action_id:
            dropped.append({"action": action, "reason": "missing_action_id"})
            continue
        if action_id not in _action_registry:
            dropped.append({"action_id": action_id, "reason": "callback_not_registered"})
            continue
        bound.append(
            {
                "id": action_id,
                "label": action.get("label", action_id),
                "registered": True,
                "callback": _action_registry[action_id].__name__,
                "payload": action.get("payload", {}),
            }
        )

    loaded["bound_actions"] = bound
    loaded["dropped_actions"] = dropped
    return loaded


def dispatch_action(action_id: str, payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """模拟用户点击动作按钮后的回调分发。"""
    callback = _action_registry.get(action_id)
    if callback is None:
        return {"result": ACTION_DROPPED, "action": action_id, "reason": "callback_not_registered"}
    return callback(payload or {})


# ---------------------------------------------------------------------------
# 修复 3：后台按常驻通知（前台服务）
# ---------------------------------------------------------------------------

def rnf_foreground_service(event: Any, service_id: Optional[int] = None) -> Dict[str, Any]:
    """把通知提升为前台服务常驻通知。

    Android 12+ 对后台启动的通知会隐藏交互式 RemoteInput/Action；
    挂到前台服务后，通知在应用切后台期间仍然保留且动作可用。
    """
    loaded = rnf_action_callback(event)

    if service_id is None:
        digest = hashlib.sha256(
            (loaded.get("conversation_id", "") + "|" + loaded.get("event_id", "")).encode("utf-8")
        ).hexdigest()
        service_id = 1000 + int(digest[:6], 16) % 9000

    global _fgs_seq
    _fgs_seq += 1
    spec = {
        "service_id": service_id,
        "service_type": FGS_TYPE_REMOTE_MESSAGING,
        "channel_id": "service",
        "ongoing": True,
        "sticky": True,
        "foreground": True,
        "actions_retained": True,
        "bound_actions": loaded.get("bound_actions", []),
        "service_seq": _fgs_seq,
    }
    loaded["foreground_service"] = spec
    loaded["ongoing"] = True

    _fgs_state[str(service_id)] = {
        "event_id": loaded.get("event_id"),
        "conversation_id": loaded.get("conversation_id"),
        "active": True,
        **spec,
    }
    return loaded


def stop_foreground_service(service_id: int) -> Dict[str, Any]:
    """停止常驻通知（对应 stopForeground / stopSelf）。"""
    key = str(service_id)
    if key in _fgs_state and _fgs_state[key].get("active"):
        _fgs_state[key]["active"] = False
        return {"stopped": True, "service_id": service_id}
    return {"stopped": False, "service_id": service_id, "reason": "not_found"}


# ---------------------------------------------------------------------------
# 修复 4：同类按分组折叠
# ---------------------------------------------------------------------------

def rnf_group_collapse(event: Any) -> Dict[str, Any]:
    """按会话折叠通知（NotificationManager.setGroup / GROUP_ALERT）。

    同一会话的多条消息只占一条通知槽，摘要体现未读数；
    组内仅最新一条提醒，避免五条消息响五次。
    """
    is_batch = isinstance(event, list)
    items = _as_list(event) or [load_richnotify(event)]
    groups: Dict[str, List[Dict[str, Any]]] = {}

    for item in items:
        loaded = load_richnotify(item)
        key = loaded.get("conversation_id") or loaded.get("sender") or "default"
        groups.setdefault(key, []).append(loaded)

    summaries: List[Dict[str, Any]] = []
    for conversation_id, members in sorted(groups.items()):
        members.sort(key=lambda m: m.get("timestamp", 0))
        latest = members[-1]
        count = len(members)
        summaries.append(
            {
                "group_key": "conv:%s" % conversation_id,
                "conversation_id": conversation_id,
                "count": count,
                "collapsed": count > 1,
                "summary_text": ("%d 条新消息" % count) if count > 1 else latest.get("body", ""),
                "latest_event_id": latest.get("event_id"),
                "latest_timestamp": latest.get("timestamp"),
                "child_event_ids": [m.get("event_id") for m in members],
                "alert_only_latest": True,
            }
        )

    if not is_batch and len(summaries) == 1:
        result = load_richnotify(event)
        result["group"] = summaries[0]
        return result

    return {
        "batch": True,
        "group_count": len(summaries),
        "total_events": len(items),
        "groups": summaries,
    }


# ---------------------------------------------------------------------------
# 修复 5：点击按深链路由
# ---------------------------------------------------------------------------

def _default_deeplink(loaded: Dict[str, Any]) -> str:
    conv = loaded.get("conversation_id", "")
    event_id = loaded.get("event_id", "")
    if not conv:
        return "myapp://home"
    link = "myapp://chat/%s" % conv
    if event_id:
        link += "?event_id=%s" % event_id
    return link


def rnf_deeplink_route(event: Any) -> Dict[str, Any]:
    """解析点击通知要走的深链并给出落地页路由。

    没有合法深链时回退首页；聊天深链必须路由到对应会话页，
    修复“点通知只打开首页”的问题。
    """
    loaded = load_richnotify(event)
    link = loaded.get("deeplink") or _default_deeplink(loaded)

    route: Dict[str, Any]
    if not isinstance(link, str) or "://" not in link:
        route = {
            "screen": "home",
            "params": {},
            "fallback": True,
            "reason": "invalid_deeplink",
        }
    else:
        scheme, rest = link.split("://", 1)
        path_part, _, query_part = rest.partition("?")
        segments = [s for s in path_part.split("/") if s]
        params: Dict[str, str] = {}
        for pair in query_part.split("&"):
            if "=" in pair:
                k, v = pair.split("=", 1)
                params[k] = v

        if not segments:
            route = {"screen": "home", "params": params, "fallback": False}
        elif segments[0] == "chat":
            route = {
                "screen": "chat",
                "conversation_id": segments[1] if len(segments) > 1 else loaded.get("conversation_id", ""),
                "params": params,
                "fallback": False,
            }
        elif segments[0] == "settings":
            route = {"screen": "settings", "params": params, "fallback": False}
        else:
            route = {
                "screen": "home",
                "params": params,
                "fallback": True,
                "reason": "unknown_host",
            }
        route["scheme"] = scheme

    loaded["deeplink"] = link
    loaded["route"] = route
    return loaded


# ---------------------------------------------------------------------------
# 修复 6：权限按通道校验
# ---------------------------------------------------------------------------

def set_notification_permission(state: str) -> None:
    """模拟用户在系统设置里切换 POST_NOTIFICATIONS 授权。"""
    global _notification_permission
    _notification_permission = state


def rnf_channel_check(event: Any) -> Dict[str, Any]:
    """发通知前校验运行期权限与目标渠道状态。

    权限被拒、渠道不存在或被用户关闭（importance == NONE）时一律拦截，
    调用方不得再调 notify()，避免在死通道上静默丢消息。
    """
    loaded = load_richnotify(event)
    channel_id = loaded.get("channel_id", "messages")
    reasons: List[str] = []
    allowed = True

    if _notification_permission != PERMISSION_GRANTED:
        reasons.append("notification_permission_denied")
        allowed = False

    channel = CHANNELS.get(channel_id)
    if channel is None:
        reasons.append("channel_not_found")
        channel_view = None
        allowed = False
    else:
        channel_view = {
            "channel_id": channel_id,
            "name": channel["name"],
            "importance": channel["importance"],
            "enabled": channel["importance"] != IMPORTANCE_NONE,
        }
        if not channel_view["enabled"]:
            reasons.append("channel_disabled")
            allowed = False

    loaded["channel_check"] = {
        "allowed": allowed,
        "status": POST_ALLOWED if allowed else POST_BLOCKED,
        "permission": _notification_permission,
        "channel": channel_view,
        "reasons": reasons,
    }
    return loaded


# ---------------------------------------------------------------------------
# build_richnotify：端到端组装
# ---------------------------------------------------------------------------

# 墙钟字段只用于观测，不参与指纹，保证同输入产物可复现
_NON_FINGERPRINT_KEYS = ("fingerprint", "built_at")


def _fingerprint(spec: Dict[str, Any]) -> str:
    payload = {k: v for k, v in spec.items() if k not in _NON_FINGERPRINT_KEYS}
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()[:16]


def build_richnotify(event: Any, *, foreground: bool = False) -> Dict[str, Any]:
    """按固定顺序跑完整流水线，产出可直接投递的通知规格。

    通道校验 -> 附件下载 -> 动作绑定 -> 分组折叠 -> 深链路由
    -> （可选）常驻通知 -> 指纹。任一步降级都在规格里留痕。
    """
    audit_richnotify({"event": "build_started", "event_id": load_richnotify(event).get("event_id")})

    checked = rnf_channel_check(event)
    permission = checked["channel_check"]
    if not permission["allowed"]:
        spec = fallback_richnotify(checked, reason=permission["status"])
        # 通道/权限拦截时不允许投递，覆盖降级规格默认的 allowed
        spec["post_status"] = POST_BLOCKED
        spec["fingerprint"] = _fingerprint(spec)
        audit_richnotify({"event": "build_blocked", "reasons": permission["reasons"]})
        return spec

    with_attachment = rnf_attachment_fetch(checked)
    with_actions = rnf_action_callback(with_attachment)
    with_group = rnf_group_collapse(with_actions)
    with_route = rnf_deeplink_route(with_group)

    if foreground:
        with_route = rnf_foreground_service(with_route)

    spec = {
        "event_id": with_route.get("event_id"),
        "channel_id": with_route.get("channel_id"),
        "title": with_route.get("title"),
        "text": with_route.get("body"),
        "style": with_route.get("style", STYLE_BIG_TEXT),
        "image_local_uri": with_route.get("image_local_uri"),
        "attachment": with_route.get("attachment"),
        "actions": with_route.get("bound_actions", []),
        "dropped_actions": with_route.get("dropped_actions", []),
        "group": with_route.get("group"),
        "route": with_route.get("route"),
        "deeplink": with_route.get("deeplink"),
        "ongoing": bool(with_route.get("ongoing")),
        "foreground": foreground,
        "foreground_service": with_route.get("foreground_service"),
        "post_status": POST_ALLOWED,
        "built_at": _now_iso(),
    }
    spec["fingerprint"] = _fingerprint(spec)
    audit_richnotify({"event": "build_completed", "event_id": spec["event_id"],
                      "fingerprint": spec["fingerprint"]})
    return spec


# ---------------------------------------------------------------------------
# render_richnotify：规格 -> 系统通知视图字段
# ---------------------------------------------------------------------------

def render_richnotify(spec: Any) -> Dict[str, Any]:
    """把内部规格渲染成系统 Notification.Builder 视角的视图字段。"""
    if not isinstance(spec, dict):
        spec = load_richnotify(spec)

    style = spec.get("style", STYLE_BIG_TEXT)
    view: Dict[str, Any] = {
        "small_icon": "ic_message",
        "content_title": spec.get("title", ""),
        "content_text": spec.get("body", spec.get("text", "")),
        "style": style,
        "channel_id": spec.get("channel_id", "messages"),
        "ongoing": bool(spec.get("ongoing")),
        "auto_cancel": not bool(spec.get("ongoing")),
        "content_intent_deeplink": spec.get("deeplink"),
        "action_buttons": [
            {"id": a.get("id"), "label": a.get("label")}
            for a in spec.get("actions", spec.get("bound_actions", []))
            if isinstance(a, dict)
        ],
    }

    if style == STYLE_BIG_PICTURE and spec.get("image_local_uri"):
        view["big_picture_uri"] = spec["image_local_uri"]
        view["large_icon_uri"] = spec["image_local_uri"]
    else:
        view["big_text"] = spec.get("body", spec.get("text", ""))

    group = spec.get("group")
    if isinstance(group, dict):
        view["group_key"] = group.get("group_key")
        view["group_summary"] = group.get("summary_text")
        view["is_group_summary"] = bool(group.get("collapsed"))

    fgs = spec.get("foreground_service")
    if isinstance(fgs, dict):
        view["foreground_service_id"] = fgs.get("service_id")
        view["ongoing"] = True

    return view


# ---------------------------------------------------------------------------
# validate_richnotify：结构与策略校验
# ---------------------------------------------------------------------------

def validate_richnotify(spec: Any) -> Dict[str, Any]:
    """校验通知规格是否满足投递前提，返回错误与告警。"""
    errors: List[str] = []
    warnings: List[str] = []

    if not isinstance(spec, dict):
        return {"valid": False, "errors": ["not_a_mapping"], "warnings": []}

    if not spec.get("title") and not spec.get("text") and not spec.get("body"):
        errors.append("empty_content")

    channel_id = spec.get("channel_id", "messages")
    if channel_id not in CHANNELS:
        errors.append("unknown_channel:%s" % channel_id)

    if spec.get("style") == STYLE_BIG_PICTURE and not spec.get("image_local_uri"):
        errors.append("big_picture_without_local_uri")

    if spec.get("image_url") and not spec.get("image_local_uri") and spec.get("style") != STYLE_BIG_PICTURE:
        warnings.append("remote_image_not_fetched")

    for action in spec.get("actions", []):
        if isinstance(action, dict) and not action.get("id"):
            errors.append("action_missing_id")

    route = spec.get("route")
    if isinstance(route, dict) and route.get("fallback"):
        warnings.append("deeplink_fallback_to_home:%s" % route.get("reason", "unknown"))

    if spec.get("post_status") == POST_BLOCKED:
        errors.append("post_blocked")

    return {"valid": not errors, "errors": errors, "warnings": warnings}


# ---------------------------------------------------------------------------
# metrics_richnotify：指标汇总
# ---------------------------------------------------------------------------

def metrics_richnotify(batch: Any) -> Dict[str, Any]:
    """对一批事件/规格汇总投递指标。"""
    specs = _as_list(batch)
    total = len(specs)
    allowed = 0
    blocked = 0
    with_image = 0
    image_failed = 0
    action_count = 0
    dropped_actions = 0
    grouped = 0

    for spec in specs:
        status = spec.get("post_status")
        check = spec.get("channel_check")
        if status == POST_BLOCKED or (isinstance(check, dict) and not check.get("allowed")):
            blocked += 1
        else:
            allowed += 1

        attachment = spec.get("attachment")
        if isinstance(attachment, dict):
            if attachment.get("ok"):
                with_image += 1
            else:
                image_failed += 1
        elif spec.get("style") == STYLE_BIG_PICTURE and spec.get("image_local_uri"):
            with_image += 1

        action_count += len(spec.get("actions", spec.get("bound_actions", [])) or [])
        dropped_actions += len(spec.get("dropped_actions", []) or [])

        group = spec.get("group")
        if isinstance(group, dict) and group.get("collapsed"):
            grouped += 1

    return {
        "total": total,
        "allowed": allowed,
        "blocked": blocked,
        "with_image": with_image,
        "image_failed": image_failed,
        "action_buttons": action_count,
        "dropped_actions": dropped_actions,
        "grouped_notifications": grouped,
    }


# ---------------------------------------------------------------------------
# audit_richnotify：审计流水
# ---------------------------------------------------------------------------

def audit_richnotify(entry: Any) -> Dict[str, Any]:
    """追加一条不可变审计记录，返回带序号的记录副本。"""
    if not isinstance(entry, dict):
        entry = {"event": str(entry)}
    record = {
        "seq": len(_audit_log) + 1,
        "at": _now_iso(),
        "entry": copy.deepcopy(entry),
    }
    _audit_log.append(record)
    return copy.deepcopy(record)


def get_audit_log() -> List[Dict[str, Any]]:
    return copy.deepcopy(_audit_log)


# ---------------------------------------------------------------------------
# fallback_richnotify：降级通知
# ---------------------------------------------------------------------------

def fallback_richnotify(event: Any, reason: str = "unspecified") -> Dict[str, Any]:
    """生成最小可用的降级通知规格（纯文本、无动作、走默认渠道）。"""
    loaded = load_richnotify(event)
    spec = {
        "event_id": loaded.get("event_id"),
        "channel_id": "messages",
        "title": loaded.get("title") or "新通知",
        "text": loaded.get("body") or "你有一条新消息",
        "style": STYLE_BIG_TEXT,
        "image_local_uri": None,
        "actions": [],
        "route": {"screen": "home", "params": {}, "fallback": True, "reason": reason},
        "deeplink": loaded.get("deeplink"),
        "ongoing": False,
        "post_status": POST_ALLOWED,
        "fallback": True,
        "fallback_reason": reason,
        "built_at": _now_iso(),
    }
    spec["fingerprint"] = _fingerprint(spec)
    return spec


# ---------------------------------------------------------------------------
# determinism_richnotify：确定性指纹
# ---------------------------------------------------------------------------

def determinism_richnotify(event: Any, *, foreground: bool = False) -> Dict[str, Any]:
    """对同一输入连建两次，验证产物指纹一致。"""
    global _fgs_seq
    # 固定时钟并归零服务序号，排除墙钟/计数器抖动对指纹的干扰
    frozen = datetime(2026, 1, 1, tzinfo=timezone.utc)
    previous_clock = _clock
    set_clock(lambda: frozen)
    try:
        _fgs_seq = 0
        first = build_richnotify(event, foreground=foreground)
        _fgs_seq = 0
        second = build_richnotify(event, foreground=foreground)
    finally:
        set_clock(previous_clock)
    return {
        "deterministic": first.get("fingerprint") == second.get("fingerprint"),
        "fingerprint": first.get("fingerprint"),
        "first_build": first,
        "second_build": second,
    }


# ---------------------------------------------------------------------------
# replay_richnotify：事件重放
# ---------------------------------------------------------------------------

def replay_richnotify(record: Any) -> Dict[str, Any]:
    """基于历史事件/规格重放，比对重放产物与原始指纹。"""
    global _fgs_seq
    if not isinstance(record, dict):
        record = load_richnotify(record)

    original_fingerprint = record.get("fingerprint")
    source_event = record.get("source_event") if "source_event" in record else record
    foreground = bool(record.get("foreground"))
    # 重放前归零服务序号，保证前台服务规格可逐字节复现
    _fgs_seq = 0
    rebuilt = build_richnotify(source_event, foreground=foreground)

    matched = (
        original_fingerprint is not None
        and rebuilt.get("fingerprint") == original_fingerprint
    )
    return {
        "replayed": True,
        "matched": matched,
        "original_fingerprint": original_fingerprint,
        "replayed_fingerprint": rebuilt.get("fingerprint"),
        "rebuilt": rebuilt,
    }
