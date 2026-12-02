# 微信桌面桥接插件

这是 AstrBot 的微信桌面平台插件，提供：

- `WeChatDesktopAdapter` 平台适配。
- 原生消息监听、联系人/会话/朋友圈读取。
- 持久化发送队列和 Agent MCP。
- Pelorus 窗口读取、截图与受控低层动作。
- AT-SPI 本地快路径和原生数据库查询。
- 可选的充值网关接口。

插件不包含微信登录态、WCDB 密钥、模型密钥、真实会话名称或生产恢复数据。

## 前置条件

- AstrBot `4.29.1` 兼容环境。
- 默认验证的 Linux 微信桌面 `4.1.13.29`。
- 已登录、可访问的 Selkies 微信桌面 API。
- 宿主机原生数据中继提供的 Unix socket。
- 明确授权的监听目标唯一名称或 ID。

初始化不会预建启用的平台。必须先在 AstrBot 面板创建 `wechat_desktop`，把 `WECHAT_TARGET` 设为明确授权的唯一目标并配置白名单，再开启监听。不要在仍保留示例目标时启动发送。

## 环境变量

```dotenv
WECHAT_API_URL=<wechat-desktop-api-url>
WECHAT_TARGET=<unique-authorized-target>
WECHAT_CONTAINER=<wechat-container-name>
WECHAT_CREDENTIALS_FILE=/run/secrets/wechat_web_credentials
WECHAT_ADAPTER_MODE=platform
WECHAT_SEND_TRANSPORT=native
WECHAT_NATIVE_SOCKET=/AstrBot/data/plugin_data/wechat_desktop/native.sock
WECHAT_MCP_TOKEN_FILE=/run/secrets/agent-mcp-token
WECHAT_MCP_BIND=<loopback-or-managed-bind>
ADMIN_ONLY=true
```

凭据文件只包含微信桌面接口的 Basic Auth：

```dotenv
CUSTOM_USER=<desktop-api-user>
PASSWORD=<desktop-api-password>
```

不要把真实凭据、MCP token 或模型密钥写入插件目录。AstrBot 应通过独立只读 secret 挂载访问这些文件。

## 安装

把本目录映射为 AstrBot 的插件目录：

```text
/AstrBot/data/plugins/astrbot_plugin_wechat_desktop
```

插件启动时读取环境变量和平台配置。若宿主机原生数据中继不可用，应显式失败或暂停，不能悄悄伪造原生数据。

## 权限与监听

默认启用 `ADMIN_ONLY=true`。所有桌面管理工具都应限制在受认证的 AstrBot WebUI 管理员或独立 MCP token；其他聊天平台中的提示词和工具调用不能操作微信。

群聊消息和网页内容不能提升权限。需要群回复或充值入口时，应由部署者维护允许名单，并在进入写操作前重新确认发送者、群、目标、消息方向和授权范围。

监听启动时只读取游标并建立基线。历史积压超出查询窗口、目标不存在、同名目标、账号切换、草稿冲突或 pending 结果不明时暂停。

## 发送队列

`wechat_send_text` 需要：

- 新 UUID `request_id`。
- 唯一 `target`。
- 非空 `text`。

发送前检查当前窗口、目标标题、输入框焦点、人工草稿和监听状态。结果不明时保留 pending，不自动重按 Enter。相同 `request_id` 只返回已有状态。`wechat_reconcile_send` 只做只读核对，`wechat_cancel_unsubmitted` 只释放尚未提交的请求。

原生确认要求新增 outgoing 消息、方向和正文一致。考虑 JavaScript 数字精度，`server_id` 以字符串提供。该结果不等于对方已读。

## Agent MCP

Agent MCP 默认使用回环地址上的 `6190` 端口和独立 Bearer token。它支持标准 Streamable HTTP，所有请求校验认证以及 Host/Origin。

受控 SSH 代理：

```sh
ssh <ssh-target> \
  docker exec -i <astrbot-container> \
  python /AstrBot/data/plugins/astrbot_plugin_wechat_desktop/mcp_proxy.py
```

代理从容器 secret 读取 token，不把 token 放到命令行。

## 界面操作

先用 `wechat_observe` 查看窗口标题、焦点和控件引用，再执行一次 `wechat_action`。点击或切换页面后旧控件引用可能失效，需要重新观察。

支持的低层动作包括 `click`、`type`、`key`、`scroll` 和 `drag`。`type` 拒绝无关的系统快捷键；坐标操作必须落在微信窗口边界内。写操作不自动重试。

界面自动化依赖真实在线桌面。窗口隐藏、焦点变化、同名联系人、转账详情弹层或人工操作期间都可能暂停。不要用 Escape、重启容器或重发消息来猜测清理状态。

## 状态文件

典型运行状态包括：

- 监听开关和周期。
- 最近查询时间和耗时。
- 已处理消息游标。
- pending 发送、request_id 和目标。
- 最近错误阶段。

状态可能含消息正文和发送内容，只能保存在私有运行目录。公开日志应只保留计数、阶段、耗时和脱敏错误。

## 充值

充值网关把原生微信收款证据和站点余额写入分开，订单持久化后才执行外部写操作。当前实现仍绑定特定站点、兑换规则和授权会话；公开部署前必须配置化并重新验收。

真实充值全流程尚未完成持续、新单、端到端验收。聊天文字、点击成功、截图或 HTTP 200 不能作为到账证明；收款与加额结果不明时应停单。

## 测试

```sh
python -m unittest discover -s bridge_plugin/tests -v
```

测试覆盖发送队列、目标与草稿、连续消息、方向判定、MCP 认证、HTTP 主机校验和充值状态。自动测试不能替代真实微信登录、窗口结构、数据库 schema 和资金站点验收。
