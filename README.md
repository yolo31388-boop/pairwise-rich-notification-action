# pairwise-rich-notification-action

## 领域

应用开发

## 主题

富媒体通知与操作按钮

## 说明

图片按下载、动作按注册、点击按深链。

### 故障与修复对照

| # | 用户侧故障 | 修复手段 | 入口函数 |
|---|-----------|---------|---------|
| 1 | 带图通知展开后图片空白 | 图片按附件下载，远程 URL 先落本地再喂给 `BigPictureStyle`，失败降级纯文本 | `rnf_attachment_fetch` |
| 2 | “稍后提醒”按钮点击无反应 | 动作按回调注册，未注册回调的按钮直接丢弃而不是静默失败 | `rnf_action_callback` |
| 3 | 应用切后台后操作按钮消失 | 后台按常驻通知，挂前台服务（`ongoing` + 独立 service 通道）保留动作 | `rnf_foreground_service` |
| 4 | 同会话五条消息占五条通知 | 同类按分组折叠，按会话归组，仅最新一条提醒 | `rnf_group_collapse` |
| 5 | 点通知打开首页而非对应聊天 | 点击按深链路由，`myapp://chat/<id>` 解析到会话页，非法链接回退首页 | `rnf_deeplink_route` |
| 6 | 通道关闭仍强行发通知 | 权限按通道校验，运行期权限 + 渠道状态双重检查，拦截即走降级 | `rnf_channel_check` |

### 生命周期函数

- `load_richnotify`：原始载荷（dict / JSON 字符串）规范化为统一事件，透传流水线中间产物
- `build_richnotify`：按固定顺序编排六个修复步骤，产出带 SHA-256 指纹的通知规格
- `render_richnotify`：规格渲染为系统通知视图字段（样式、按钮、分组摘要、深链）
- `validate_richnotify`：结构与策略校验，返回 errors / warnings
- `metrics_richnotify`：批量汇总投递、图片、动作、分组指标
- `audit_richnotify`：追加带序号的不可变审计流水
- `fallback_richnotify`：生成最小可用的纯文本降级通知
- `determinism_richnotify`：同输入连建两次，固定时钟后指纹必须一致
- `replay_richnotify`：基于历史事件重放并比对指纹（支持前台服务规格）

### 测试与平台接入点

- 下载器可通过 `set_attachment_downloader` 注入；真实 Android 工程替换为
  `OkHttp`/`WorkManager` 实现，通知侧用 `Notification.Builder` + `RemoteInput`
- 运行期权限通过 `set_notification_permission` 模拟，时钟通过 `set_clock` 固定
- 模块仅用标准库、不直接读写磁盘，测试完全 hermetic

## 目录

- `mobile/__init__.py`
- `mobile/richnotify.py`：15 个函数的完整实现
- `tests/test_richnotify.py`：15 个契约用例
- `tests/test_richnotify_behavior.py`：六个修复对与生命周期的行为用例
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q
```
