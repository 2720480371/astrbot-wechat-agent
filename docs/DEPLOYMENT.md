# 公开自部署说明

本文说明如何在一台由你控制的 Linux 主机上初始化本项目。这里的目标是得到可审查的配置和服务定义，不包含现成生产域名、登录凭据、备份快照或可直接启动的上游实例。初始化完成也不代表已完成微信收发、朋友圈或充值验收。

## 1. 适用范围

本项目假设：

- 已有可运行、可访问且能人工登录的 Selkies 微信桌面容器。
- Docker 网络、容器名和 API 地址可由部署者控制。
- AstrBot 镜像可拉取，并且与项目所用插件接口兼容。
- 微信客户端限定为实测版本，默认 `4.1.13.29`。
- 宿主机能够运行只读原生数据中继和无障碍中继。

以下情况应停止部署：

- 无法取得微信主程序真实 SHA-256。
- 无法确认微信数据库、进程和登录账号都来自同一个容器实例。
- 只准备了一个网络端口，却希望把管理面板、MCP、微信 API 和 Unix socket 暴露给不受控网络。
- 想直接使用当前仓库内的服务模板而不修改路径、用户、群组、账号和 socket。
- 希望无人值守处理真实充值，但没有站点写权限、幂等策略或人工停单机制。

## 2. 私有目录与环境

建议把运行数据放在仓库之外，例如部署者选定一个仅当前维护组可访问的目录。不要让模型密钥、微信 Basic Auth、MCP token 和订单数据进入 Git。

从发布版的 `.env.example` 复制并填写：

```dotenv
ASTRBOT_IMAGE=<required-pullable-image-reference>
WECHAT_NETWORK=wechat-selkies_default
WECHAT_API_URL=<wechat-desktop-api-url>
WECHAT_TARGET=<unique-authorized-target>
WECHAT_CONTAINER=<wechat-container-name>
WECHAT_ADAPTER_MODE=platform
WECHAT_SEND_TRANSPORT=ui
TZ=<IANA-timezone>
ASTRBOT_MEMORY=1g
ASTRBOT_CPUS=1.0
ASTRBOT_PIDS=256
```

| 变量 | 要求 |
| --- | --- |
| `ASTRBOT_IMAGE` | 必填。使用可拉取的 tag 或 digest；生产环境优先固定 digest |
| `WECHAT_NETWORK` | 已有微信桌面服务与 AstrBot 共用的 Docker 网络 |
| `WECHAT_API_URL` | 从 AstrBot 容器实际可达的微信桌面 API 地址 |
| `WECHAT_TARGET` | 明确授权且唯一的监听目标；同名时必须停止 |
| `WECHAT_CONTAINER` | 桌面中继操作的微信容器名 |
| `WECHAT_ADAPTER_MODE` | 使用 `platform` 创建微信桌面平台入口 |
| `WECHAT_SEND_TRANSPORT` | 默认 `ui`，通过桌面控件发送；`native` 还需要下述独立执行器制品 |
| `TZ` | 部署时区 |
| `ASTRBOT_MEMORY` / `ASTRBOT_CPUS` / `ASTRBOT_PIDS` | Compose 资源限制变量 |

客户端固定为 `4.1.13.29`，主程序 SHA-256、数据库偏移和密钥布局由代码固定；`.env` 不提供客户端版本或 SHA 覆盖入口。

文件应限制为仅部署用户可读。若使用 Docker secrets、systemd credentials 或其他密钥管理系统，应在服务中明确指定挂载和读取方式。

不要把下列内容写进 `.env.example` 或任何已跟踪文件：

- 微信昵称、联系人、群名、wxid、手机号或邮箱。
- Dashboard 密码、模型 key、微信 API 密码、MCP token、站点 admin token。
- 真实域名、服务器地址、反向代理私钥或证书私钥。
- 真实订单号、转账流水、截图、聊天记录和私有备份快照。

## 3. 模型配置

`/private/model.json` 必须包含两个 AstrBot 标准对象：

- `provider_source`：模型连接源。
- `provider`：具体模型，且 `provider.provider_source_id` 必须等于 `provider_source.id`。

最小关系示例如下；`api_base`、认证字段和其他键必须按你的 AstrBot 版本补齐。仓库中的 `examples/model.example.json` 可复制到仓库外的私有目录后再替换密钥和模型名。

```json
{
  "provider_source": {
    "id": "<source-id>",
    "type": "<AstrBot-supported-source-type>",
    "api_base": "https://model.example.invalid"
  },
  "provider": {
    "id": "<provider-id>",
    "provider_source_id": "<source-id>",
    "model": "<model-id>"
  }
}
```

不要把真实 key 直接写入文档示例。若 provider 只接受流式响应，可使用 `provider_plugin/` 中的兼容适配；它不改变原 AstrBot 和网页聊天的全局模型设置。

## 4. 微信环境文件

`/private/wechat.env` 当前由初始化脚本读取 `CUSTOM_USER` 与 `PASSWORD`，用于微信桌面 API Basic Auth。容器名和监听目标放在根目录 `.env`。两类文件的字段来源必须与桌面容器、宿主中继和 AstrBot 挂载保持一致。

初始化程序只复制上述认证字段，不复制整个微信 `.env`。建议先检查：

```sh
test -n "$ASTRBOT_IMAGE"
test -n "$WECHAT_TARGET"
test -n "$WECHAT_CONTAINER"
docker network inspect "$WECHAT_NETWORK" >/dev/null
```

这些检查只说明基本输入存在，不能证明客户端二进制、登录账号或数据库结构匹配。客户端 SHA、偏移和数据库结构仍由代码与宿主中继按固定版本核验。

## 5. 执行初始化

先手动拉取所需镜像，再在空部署目录中运行：

```sh
docker pull "$ASTRBOT_IMAGE"
python3 prepare.py \
  --image "$ASTRBOT_IMAGE" \
  --model-config /private/model.json \
  --wechat-env /private/wechat.env
```

初始化应满足：

- `--image` 已由操作者拉取并可解析；初始化只检查本地镜像，不替你选择来源。
- 目标目录没有既有 `cmd_config.json`、Dashboard 凭据或运行数据库。
- 只把指定的 provider source/provider 复制进新配置，不复制旧 AstrBot 的插件、人格、会话或 MCP 配置。
- 生成新的 Dashboard 密码、JWT secret、MCP token 和必要的 secret 文件，权限默认只允许运行用户读取。
- 不修改其他 AstrBot、微信或 NapCat 实例。

如果初始化脚本仍要求访问某个既有 AstrBot 配置、固定镜像 ID 或固定 Dashboard 域名，说明它仍是旧部署专用脚本，应停止执行并更新脚本。`prepare.py --help` 应显示上述三个参数。

## 6. 编写自己的 Compose

初始化后，仓库中的 `compose.yaml` 只能作为结构参考；发布版应通过 `ASTRBOT_IMAGE` 等变量或部署者自己的 Compose 文件引用镜像。先写清以下关系，再启动：

- AstrBot 服务加入 `WECHAT_NETWORK`。
- `WECHAT_API_URL` 指向该网络内可访问的微信桌面 API。
- 插件目录只读挂载到 AstrBot 的插件目录。
- 部署者生成的 `data/` 可写挂载给 AstrBot。
- secret 文件只读挂载；日志、插件 SQLite、发件箱和 Unix socket 的宿主目录由一个专用组控制。
- Dashboard 和 MCP 先绑定回环地址，再由受认证的 HTTPS 反向代理发布需要的入口。

一个必要的环境片段如下，CPU、内存、端口、路径和 secret 名需要自行填写：

```yaml
services:
  astrbot-wechat:
    image: ${ASTRBOT_IMAGE:?set ASTRBOT_IMAGE}
    restart: unless-stopped
    environment:
      TZ: <IANA-timezone>
      WECHAT_ADAPTER_MODE: platform
      WECHAT_SEND_TRANSPORT: native
      WECHAT_API_URL: ${WECHAT_API_URL:?set WECHAT_API_URL}
      WECHAT_CREDENTIALS_FILE: /run/secrets/wechat_web_credentials
      WECHAT_NATIVE_SOCKET: /AstrBot/data/plugin_data/wechat_desktop/native.sock
      WECHAT_MCP_TOKEN_FILE: /run/secrets/agent-mcp-token
      API_OPS_SECRET_FILE: /run/secrets/api_ops.json
    volumes:
      - <host-data-dir>:/AstrBot/data
      - ./bridge_plugin:/AstrBot/data/plugins/astrbot_plugin_wechat_desktop:ro
      - ./provider_plugin:/AstrBot/data/plugins/xiaoye_stream_only_provider:ro
      - ./api_ops_plugin:/AstrBot/data/plugins/astrbot_plugin_api_ops:ro
      - <wechat-secret-file>:/run/secrets/wechat_web_credentials:ro
      - <mcp-token-file>:/run/secrets/agent-mcp-token:ro
      - <api-ops-secret-file>:/run/secrets/api_ops.json:ro
    networks:
      - wechat-desktop
    ports:
      - "<loopback-address>:<dashboard-port>:6185"
      - "<loopback-address>:<mcp-port>:6190"

networks:
  wechat-desktop:
    external: true
    name: ${WECHAT_NETWORK:-wechat-selkies_default}
```

不要把 Docker socket 挂入 AstrBot。若必须通过宿主机执行 `docker exec` 或 `docker top`，这些权限只应交给专用的宿主中继服务，并限制其可操作对象。

## 7. 配置宿主中继服务

`native_data/astrbot-wechat-native-data.service` 和
`linux_accessibility/astrbot-wechat-accessibility-relay.service` 是字段参考，包含固定路径、`root` 用户和 `/etc/astrbot-wechat.env` 环境文件。不要直接安装或启动。

部署者应创建自己的 unit，并逐项确认：

1. `User` 和 `Group` 是否真正拥有读取微信进程、配置目录和 Docker 元数据的最小权限。
2. `WorkingDirectory`、`EnvironmentFile`、脚本路径和输出路径是否与自己的部署目录一致。模板使用 `/etc/astrbot-wechat.env`，部署者需自行创建、限制权限并填充 `WECHAT_CONTAINER`、`WECHAT_TARGET` 等所需变量。
3. `WECHAT_NETWORK`、`WECHAT_CONTAINER` 和 `WECHAT_TARGET` 是否与 Compose 和实际桌面一致；客户端 SHA 与内存布局由代码固定，不从环境文件读取。
4. `ExecStartPre` 生成的密钥文件是否只允许宿主中继读取。
5. Unix socket 和输出 JSON 的所有者是否允许 AstrBot 容器运行用户访问，同时不允许无关用户读取。
6. `NoNewPrivileges`、`PrivateTmp`、`ProtectSystem` 等沙箱设置是否与 Docker 访问需求兼容。
7. 服务失败、登录切换或客户端升级时是否会退出或拒绝，而不是静默使用旧数据。

建议先以前台方式执行一次带明确参数的只读探测，确认账号唯一、客户端 SHA 匹配、saved model 可解密并通过 HMAC/WAL 校验，再启用 systemd。

## 8. 平台、人格与白名单

初始化只生成配置，并把平台列表保持为空。启动 AstrBot 后必须依次完成：

1. 在 Dashboard 创建 `wechat_desktop` 平台。
2. 填写与 `WECHAT_TARGET` 一致的账号或会话，先不要开启自动监听。
3. 明确设置允许的私聊、群聊或管理员白名单；不要使用通配范围。
4. 使用部署者管理的 Dashboard 凭据运行 `activate.py`，导入人格和工具权限。
5. 读取监听状态，确认白名单、游标和暂停状态符合预期后，再手动开启监听。

至少检查：

- 默认人格没有管理工具。
- 管理人格只对管理员开放。
- 公开人格只保留明确允许的公开查询工具。
- `wechat_*`、`api_ops_*` 工具不存在未列入权限矩阵的额外项目。
- 模型测试来源就是本次导入的 provider，不读取其他 AstrBot 的全局模型。

`activate.py` 从项目目录读取私有 Dashboard 凭据，并支持用 `ASTRBOT_API_URL` 指定 API 地址。初始化后平台停用属于安全默认值，不能为省一步而预先启用未知目标。

## 9. 登录与首次验收

先完成微信桌面人工登录，再启动 AstrBot。首次监听应只建立消息基线，不重放历史，也不发送测试消息。

按以下顺序验收：

1. 微信客户端版本、二进制 SHA-256、容器 UID 和登录账号一致。
2. 宿主中继只发现一个账号，socket 可读且权限正确。
3. 读取最近消息、联系人和会话，确认消息 ID、发送者、方向和正文。
4. 在明确授权目标上发送一条带新 UUID 的测试文字；确认新增己方本地记录。
5. 使用同一 `request_id` 重放，确认不会发出第二条。
6. 模拟草稿、同名目标、窗口失焦、登录切换和监听停机，确认系统停止而不是猜测发送。
7. 检查日志不包含 token、聊天正文、数据库路径细节或 secret 内容。

朋友圈发布、评论、点赞、资料修改和充值应分别验收，不能用文字收发结果代替。

`listener_verify.py` 只读取本地 `listener.json`、`state.json` 和 `status.json`，不会暂停、恢复、登录或发送消息。它返回的 `scope` 会明确说明登录和送达尚未由该命令验证。

## 10. API 运维配置

如不使用 API 运维能力，不要挂载 `api-ops.json`。启用时，`API_OPS_SECRET_FILE` 应指向私有 JSON：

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

`examples/api-ops.example.json` 使用同一 schema：顶层 `sub2api` 与 `newapi` 为必填对象，`read_key`、`admin_token` 和 `user_id` 必填；`write_key` 与 `public_models` 可选。`group_reply_enabled`、`recharge_enabled` 和 `activity_enabled` 默认 `false`，`recharge_rates` 默认留空；启用充值时保留样例中的确切站点键，只填写部署者自己的费率。所有上游 URL 必须使用 HTTPS。不要把真实 owner ID、token、user ID 或费率写入示例。

所有 API 运维动作默认关闭。即使密钥文件可读，也要在插件配置或角色权限中逐项启用所需动作，并先以只读状态、模型列表和健康检查验证身份。

## 11. 可选域名和反向代理

`domain.py` 用于首次配置 Cloudflare DNS 和 Nginx，不是日常启动命令。`preflight`、`certificate`、`publish` 都必须显式提供域名、Cloudflare zone 和源站 IPv4；API token 只从进程环境 `CLOUDFLARE_API_TOKEN` 读取。

```sh
python3 domain.py preflight \
  --domain <public-domain> \
  --zone <dns-zone> \
  --origin <public-ipv4>

python3 domain.py certificate \
  --domain <public-domain> \
  --zone <dns-zone> \
  --origin <public-ipv4>

python3 domain.py publish \
  --domain <public-domain> \
  --zone <dns-zone> \
  --origin <public-ipv4>
```

运行前应由密钥管理器设置 `CLOUDFLARE_API_TOKEN`，不要把 token 放进命令参数、`.env.example` 或 shell 历史。脚本会拒绝与参数不一致的已有 DNS/Nginx 配置；已有站点应先人工核对。域名只用于你自己的新实例，不应复用到作者环境。

## 12. 微信充值

充值功能默认不是普通消息插件。启用前必须由维护者完成以下配置：

- 将硬编码站点标识、显示名、兑换规则和意图命令改为部署者可配置。
- 配置微信收款账号、允许的群或私聊、付款人身份和精确授权流程。
- 确认每个站点的只读账号查询方式和写权限。
- 确认上游写接口的幂等语义；没有幂等承诺时不得自动重试。
- 保存订单、原生收款凭证、站点结果和阶段耗时，结果不明时停单。
- 使用人工批准的小额真实付款完成新单端到端验收，再考虑扩大范围。

当前真实充值全流程尚未完成持续、新单、端到端验收。即使历史人工恢复曾成功，也不能证明新环境、新权限或新站点组合可自动完成。

## 13. 升级与备份

升级前记录：

- AstrBot 镜像 digest、源码 Commit 和插件版本。
- 微信客户端版本与 SHA-256。
- 服务运行用户、组、挂载、socket 权限和 secret 文件名。
- 当前数据库一致性备份、WAL 和发件箱状态。
- 当前迁移记录与未完成订单。

备份只针对本项目实例。不要为了升级本项目而停止或重建无关数据库、微信桌面、原 AstrBot 或其他机器人。恢复 SQLite 时必须同时保留 WAL；不能只恢复主文件。

微信客户端升级后，数据库布局、进程内存布局、AT-SPI 控件和发送确认都可能变化。必须先完成只读比对和测试环境回放，再替换运行实例。

## 14. 发布检查

公开提交前运行：

```sh
git diff --check
python -m unittest discover -s bridge_plugin/tests -v
python -m unittest discover -s native_data/tests -v
python -m unittest discover -s api_ops_plugin/tests -v
python -m unittest discover -s linux_accessibility/tests -v
```

再用独立搜索确认没有域名、IP、邮箱、本机路径、账号昵称、群名、真实订单、真实流水、私有备份快照和密钥。测试结果只能说明相应代码路径；真实微信版本、宿主权限、资金站点和网络必须另行验收。

## 原生发送的额外制品

公开默认 `WECHAT_SEND_TRANSPORT=ui`：文字仍从原生数据库读取，发送通过桌面控件完成，继续核对目标、草稿、消息记录和持久化 request_id。

`native_data/native_sender.py` 的原生 RPC 发送路径还依赖 Frida 和经过资格核验的 `libpelorus-executor-probe.so`，该共享库及其构建源码未包含在本仓库。不能仅凭 clone 启用 `native` 发送。部署者有匹配制品时，可在宿主服务环境中配置 `WECHAT_FRIDA_PATH` 和 `WECHAT_EXECUTOR_PROBE_SO`；代码仍要求精确匹配探针 SHA-256、微信 ELF SHA-256 及函数 prologue。缺少制品时保留 `ui`，不要移除哈希校验或用其他 `.so` 冒充。此公开版本未重新验收真实微信登录、收发或充值。

可选支付通知读取通过宿主服务环境 `WECHAT_PAYMENT_SOURCES` 选择，值为逗号分隔的、由部署者核实的公众号 username，默认仅 `notifymessage`；它只控制消息来源筛选，不能取代真实收款凭证校验。示例：`WECHAT_PAYMENT_SOURCES=gh_example_source_a,notifymessage`。
