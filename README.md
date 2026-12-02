# 微信桌面 Agent 与 AstrBot 集成

本项目面向已有 Linux 微信桌面环境，提供原生消息读取、界面自动化、AstrBot 平台适配、认证 MCP、朋友圈/资料查询和可选的 API 运维工具。它不是一个包含微信客户端、登录态或模型密钥的开箱即用发行包，也不能保证在任意微信版本、桌面镜像或系统权限下运行。

当前默认适配目标是 **Linux 微信桌面 4.1.13.29**。主程序和进程内存布局的 SHA-256、数据库偏移及控件假设由代码严格固定；外部配置不会覆盖这些值。升级微信后必须先完成只读比对和回归验证，再由维护者更新固定常量。

## 能力与边界

| 能力 | 状态 | 说明 |
| --- | --- | --- |
| 原生文字读取与发送 | 可用，受固定版本约束 | 读取本机 WCDB，逐页校验后在内存解密；发送需要在线桌面、明确目标和持久化 `request_id` |
| 联系人、会话、朋友圈缓存查询 | 可用 | 数据来自当前登录账号的本地数据库 |
| 朋友圈点赞 | 部分可用 | 已验证界面和本地缓存路径，未取得服务端 ACK |
| 朋友圈图文发布、评论 | 未验收 | 新设备限制和其他错误仍可能导致失败，不得把本地回读当作发布成功 |
| 头像、昵称修改 | 未实现 | 不宣称微信客户端不支持，只是本项目尚无已验证写调用 |
| 微信转账充值 | 实验性，资金链路未完整验收 | 真实充值全流程尚未完成持续、新单、端到端验收 |
| 低层窗口操作与截图 | 可用 | 写操作不自动重试；截图不等于服务端送达证明 |

文字发送成功以新增己方原生消息记录为准。带 `server_id` 只表示本地数据库记录了服务端标识，不表示对方已读。界面气泡、HTTP 成功、截图或本地缓存都不能单独证明朋友圈发布或资金入账成功。

## 体系结构

```text
微信 Selkies 桌面容器
  ├─ Pelorus HTTP / AT-SPI / 窗口结构
  └─ 本机 WCDB + WAL
          │ 只读
宿主机原生数据中继 ── Unix socket ── AstrBot 容器
                                         ├─ WeChatDesktopAdapter
                                         ├─ Agent MCP (localhost:6190)
                                         ├─ 微信桌面插件
                                         ├─ 流式模型适配
                                         └─ 可选 API 运维插件
```

原生数据中继在宿主机侧识别唯一登录账号、核验客户端和数据库，再通过私有目录中的 Unix socket 提供查询。AstrBot 容器不挂载微信数据库、密钥或 Docker socket。界面自动化通过已有的微信桌面 HTTP 接口和受控的宿主中继执行；所有发送共用持久化发件箱和桌面锁。

## 前置条件

- 一台能够运行 Docker Compose 的 Linux 主机，以及已经可访问、已登录的 Selkies 微信桌面容器。
- 可拉取的 AstrBot 镜像。推荐使用固定 digest，而不是浮动的 `latest`。
- 与代码固定规则严格一致的微信客户端版本。
- 具备读取微信进程和数据库所需的本机权限，以及明确允许执行界面操作的账号。
- 一个可用的模型 provider source 和 provider 配置。仓库不保存模型地址、密钥或真实连接材料。
- 由部署者维护的 HTTPS 反向代理、Dashboard 管理员密钥、MCP Bearer token 和 API 运维密钥。

本项目会读取微信本机数据和操作桌面，部署环境必须由部署者自行做网络隔离、访问控制、备份和审计。公开文档不提供可直接用于任何现有生产实例的域名、路径、账号、密码或备份快照。

## 初始化

克隆仓库后先在仓库外创建私有配置目录。下面只展示接口形态，所有尖括号和示例值都要替换：

```sh
python3 prepare.py \
  --image "$ASTRBOT_IMAGE" \
  --model-config /private/model.json \
  --wechat-env /private/wechat.env
```

`prepare.py` 是独立初始化入口，不是部署命令。它应在空目标目录上运行，已有运行配置时不得覆盖。`--image` 必须是可拉取的 AstrBot 镜像引用；模型文件中的 `provider.provider_source_id` 必须准确指向 `provider_source.id`。私有文件不要放进 Git。

仓库根目录提供可复制的 `.env.example`。至少包含以下变量：

```dotenv
ASTRBOT_IMAGE=registry.example.invalid/astrbot:<tag-or-digest>
WECHAT_NETWORK=wechat-selkies_default
WECHAT_API_URL=<微信桌面容器可访问的 API 地址>
WECHAT_TARGET=<明确授权的唯一监听目标>
WECHAT_CONTAINER=<微信桌面容器名>
WECHAT_ADAPTER_MODE=platform
WECHAT_SEND_TRANSPORT=ui
TZ=<IANA-timezone>
ASTRBOT_MEMORY=1g
ASTRBOT_CPUS=1.0
ASTRBOT_PIDS=256
```

`ASTRBOT_IMAGE`、`WECHAT_API_URL`、`WECHAT_TARGET` 和 `WECHAT_CONTAINER` 必须根据读者的环境填写。镜像需在主代码开始初始化前手动 `docker pull`；`prepare.py` 只检查该镜像是否已存在，不负责替你选择或拉取未知镜像。

模型配置的顶层结构如下。对象的其他字段应直接采用 AstrBot 当前标准 schema，并从自己的密钥系统注入；仓库中的 `examples/model.example.json` 给出了完整占位结构：

```json
{
  "provider_source": {
    "id": "<source-id>",
    "type": "<AstrBot source type>",
    "api_base": "https://model.example.invalid"
  },
  "provider": {
    "id": "<provider-id>",
    "provider_source_id": "<source-id>",
    "model": "<model-id>"
  }
}
```

传给 `--wechat-env` 的私有文件当前应包含 `CUSTOM_USER` 和 `PASSWORD`，供桌面 API Basic Auth 使用；根目录 `.env` 保存镜像、网络、API 地址、监听目标、容器名和资源限制。两类文件的权限与目录所有权必须与目标容器一致。

初始化会把 AstrBot 的 `platform` 保持为空，避免在未确认目标时自动监听。启动 AstrBot 后，必须在管理面板创建并启用 `wechat_desktop` 平台，明确填写 `WECHAT_TARGET` 对应的账号或会话，完成白名单设置后再开启监听。初始化完成不会自动启动微信收发服务；Compose/systemd 仍需部署者确认 `User`/`Group`、环境文件、secret 文件、Unix socket、端口和卷路径。

完整步骤、配置结构和验收清单见 [部署说明](docs/DEPLOYMENT.md)。

## 服务与隔离

AstrBot 容器至少需要以下只读挂载：

- `bridge_plugin/`：微信桌面平台适配、监听和 Agent MCP。
- `provider_plugin/`：仅流式模型 provider 的兼容适配。
- `api_ops_plugin/`：可选的 API 运维工具。
- 微信 Basic Auth secret、MCP token 和可选的 `api-ops.json`。
- 部署者创建的可写 `data/` 目录，用于插件状态、SQLite 和日志。

不要把 Docker socket 或原 AstrBot 数据目录挂进业务容器。宿主机原生数据中继是唯一读取微信进程和数据库的组件；无障碍中继只读 AT-SPI，并通过私有目录传递快照。健康检查、资源限额、日志轮转、回环端口和反代认证都应由部署者配置。

## 配置与运维接口

Agent MCP 默认只监听回环地址的 `6190` 端口，并使用独立 Bearer token。官方 SDK 支持 initialize、tools/list、tools/call、SSE 和 DELETE 会话；`bridge_plugin/mcp_proxy.py` 可从受控主机经 SSH 转发到同一进程，不另建桌面控制链。

可选 API 运维配置由 `API_OPS_SECRET_FILE` 指向。`examples/api-ops.example.json` 应保持现有 schema；如果没有该样例，可按下面的结构创建私有文件：

```json
{
  "owner_wxids": [],
  "group_reply_enabled": false,
  "recharge_enabled": false,
  "activity_enabled": false,
  "recharge_rates": {},
  "sub2api": {
    "base_url": "https://sub2api.example.invalid",
    "read_key": "<read-key>",
    "write_key": "<optional-write-key>",
    "public_models": []
  },
  "newapi": {
    "base_url": "https://newapi.example.invalid",
    "admin_token": "<admin-token>",
    "user_id": "<user-id>",
    "public_models": []
  }
}
```

所有上游地址必须使用 HTTPS。群回复、充值、活动和所有管理写动作默认关闭，只有在完成权限、白名单和测试后才逐项启用。不应把示例密钥、owner wxid 或真实用户 ID 提交到仓库。

## 验证

先在仓库根目录运行定向测试：

```sh
python -m unittest discover -s bridge_plugin/tests -v
python -m unittest discover -s native_data/tests -v
python -m unittest discover -s api_ops_plugin/tests -v
python -m unittest discover -s linux_accessibility/tests -v
```

部署到自己的环境后，至少检查：

1. AstrBot 镜像 digest、源码版本和发布记录一致。
2. 微信客户端版本与 SHA-256、登录账号 UID、容器网络和 API 可达性一致。
3. 原生中继能发现唯一账号，Unix socket 只对 AstrBot 运行用户可访问。
4. Dashboard 和 MCP 未认证请求被拒绝，Agent MCP 未向公网直接发布。
5. 监听首轮只建立基线，不重放历史；暂停、恢复和未知发送核对均保持状态。
6. 朋友圈、充值和任何真实发送先在人工批准的可控样本中验证。

## 已知局限

- 原生读取目前适配 `message_0.db` 的已知结构，查询窗口有限；积压超出窗口必须暂停核对。
- 微信升级、账号切换、未知压缩格式、同名联系人和多窗口歧义都会拒绝操作。
- 图片理解使用桌面截图，尚未解码原始附件；朋友圈读取缓存不等于完整服务端时间线。
- 没有服务端消息 ACK、朋友圈发布 ACK 或统一的上游幂等保证。资金写操作结果不明时只能停单并人工核对。
- 当前充值实现绑定特定站点标识和兑换规则；部署到其他环境前必须由维护者配置站点、用户字段、写权限、幂等策略和消息适配。

## 目录

| 路径 | 内容 |
| --- | --- |
| `bridge_plugin/` | AstrBot 微信平台适配、桌面监听、Agent MCP、发送队列和充值网关 |
| `native_data/` | 宿主机只读数据库中继、密钥发现和 Unix socket |
| `linux_accessibility/` | AT-SPI 只读采集器与宿主中继 |
| `api_ops_plugin/` | 可选 API 运维工具、权限和审计 |
| `provider_plugin/` | AstrBot 流式 provider 兼容层 |
| `docs/DEPLOYMENT.md` | 部署、权限、配置和验收细节 |
| `AGENT_MCP.md` | MCP 工具能力矩阵与验收边界 |
| `RECHARGE_OPTIMIZATION.md` | 资金链路设计、优化和限制 |

默认使用 `WECHAT_SEND_TRANSPORT=ui`，通过桌面控件发送并以原生消息记录核对结果。可选 `native` RPC 发送另需已核验的执行器共享库，该制品及构建源码不在本仓库，详见[部署说明](docs/DEPLOYMENT.md#原生发送的额外制品)。缺少该制品不会影响采用 `ui` 的部署方案。
