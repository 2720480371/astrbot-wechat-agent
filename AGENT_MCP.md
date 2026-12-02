# Agent MCP 能力与验收边界

Agent MCP 与 AstrBot 微信桌面插件运行在同一进程，复用桌面锁、发送队列和插件运行时。默认支持 Linux 微信桌面 `4.1.13.29`、AstrBot `4.29.1` 和 MCP Python SDK `1.30.0` 的接口形态。客户端升级后需要重新验收。

## 工具矩阵

| 工具 | 作用 | 当前边界 |
| --- | --- | --- |
| `wechat_read_messages` | 读取原生消息 ID、发送者、方向、正文和重复消息 | 依赖当前账号的 `message_0.db` 结构与查询窗口 |
| `wechat_contacts` / `wechat_sessions` | 查询当前账号联系人和会话 | 同名目标返回歧义，不自动选择 |
| `wechat_read_moments` | 查询本机 SNS 缓存 | 缓存不等于完整服务端时间线 |
| `wechat_set_moment_like` | 设置指定朋友圈的点赞状态 | 已验证界面和本地缓存；不声称服务端 ACK |
| `wechat_sns_errors` | 返回 SNS 错误编号、类型、时间和已脱敏载荷 | 不返回二进制内容 |
| `wechat_security_notices` | 读取微信团队图文标题和摘要 | 只读；不对限制时间作推断 |
| `wechat_read_profile` | 查询当前登录账号自己的昵称和微信号 | 只读；没有资料修改能力 |
| `wechat_window_controls` | 按进程和物理窗口边界读取 AT-SPI 控件 | 无名弹窗需要唯一匹配 |
| `wechat_send_text` | 持久化 UUID、检查目标与草稿、发送并核对原生出站记录 | 相同 `request_id` 不重复发送 |
| `wechat_reconcile_send` | 只核对已提交发送 | 不重新输入或发送 |
| `wechat_cancel_unsubmitted` | 释放尚未提交的 armed 请求 | 保留人工草稿 |
| `wechat_outbox` | 查询发件状态 | 不返回正文 |
| `wechat_listener_control` / `wechat_status` | 控制或读取监听状态 | 网页管理员和认证 MCP 共用状态 |
| `wechat_open_moments` | 按控件树打开朋友圈 | 依赖当前客户端界面结构 |
| `wechat_publish_moment` | 按容器内图片路径、正文和读回状态发布 | 尚未完成成功验收，不应视为稳定能力 |
| `wechat_observe` / `wechat_action` | 读取窗口结构和执行单个低层动作 | 写操作不自动重试 |
| `wechat_screenshot` | 为图片理解提供截图 | 不用于文字方向或发送成功判断 |

朋友圈评论、自身昵称和头像修改尚无已验证的专用写调用。找不到操作入口只能说明当前版本尚未实现，不能推断微信客户端确定不支持。

## 传输和认证

默认 HTTP 端点为 `localhost:6190/mcp`，端口只绑定回环地址。插件从独立 secret 文件读取 Bearer token，所有请求都要求认证，并校验 Host/Origin。管理面板不在 QQ 群、网页提示词或其他平台中授予微信桌面操作权限。

通过受控主机的 SSH 转发示例：

```sh
ssh <ssh-target> \
  docker exec -i <astrbot-container> \
  python /AstrBot/data/plugins/astrbot_plugin_wechat_desktop/mcp_proxy.py
```

代理从容器内 secret 读取 token，再转发到插件同进程 MCP，不创建第二条桌面执行链。不要把 `6190`、Docker socket 或 secret 文件直接发布到公网。

## 发送语义

一次发送至少包含：

- 调用方生成的新 UUID `request_id`。
- 唯一可核验的 `target`。
- 非空 `text`。

发送前检查目标窗口、当前账号、输入框焦点、人工草稿、监听暂停状态和已有 pending。写操作不因超时自动重试；相同 `request_id` 重放只返回已有状态。模型生成不占用桌面锁，最终输入和发送在锁内再次检查。

原生确认要求新增己方消息、方向为 outgoing、正文与请求一致。`server_id` 以字符串形式返回，调用方应视为不透明 ID。它证明本地数据库记录了该外发消息，不证明对方已读或形成网络协议 ACK。

## 原生数据链路

宿主中继执行以下步骤：

1. 从 Docker 进程信息定位唯一登录账号。
2. 校验微信主程序 SHA-256，默认版本为 `4.1.13.29`。
3. 只读恢复并验证数据库密钥。
4. 对 ciphertext page 检查 HMAC-SHA512、AES 参数和页保留区。
5. 校验 WAL header、frame checksum、salt 和最后有效提交边界。
6. 仅在复制期间持有数据库/SHM 共享锁，复制后释放锁再解密和查询。

插件只通过私有目录中的 Unix socket 查询。AstrBot 容器不挂载微信数据库、密钥文件或 Docker socket。读取缓存记录 inode、时间、大小和 WAL 指纹；账号路径变化或连续读取失败时退出，交由部署者配置的服务重建。

## 朋友圈状态

- 图文发布和评论未完成成功验收。新设备限制、控件变化或未知错误可能使操作失败。
- 点赞已验证界面与本地缓存变化，但未取得服务端 ACK。
- UI 回读、本地 XML 或本地 SNS 表记录均不能单独等同于服务端成功。
- 新设备首次登录后的 24 小时限制没有提供精确解禁时刻。系统不得根据提醒到达时间猜测解禁，也不得自动重复提交。

## 已知限制

- 当前只读取 `message_0.db` 的已验证 schema，默认最多查询最近 100 条。
- 监听积压超出窗口、消息表变化、未知压缩格式或数据库密钥失效时显式暂停。
- 首轮只建立游标，不重放历史；pending 缺失或结果不明时不得猜测性重发。
- 同名联系人/群、多个候选窗口和人工草稿会阻断发送。
- 图片理解仍使用界面截图；原始附件解码尚未实现。
- 没有服务端消息 ACK、朋友圈发布 ACK 或统一的第三方上游幂等保证。
