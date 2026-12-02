# Linux 微信 AT-SPI 只读采集器

`container_probe.py` 在微信桌面容器内以目标桌面 UID 运行。它发现 AT-SPI 私有 socket，只读取微信应用、当前会话和消息列表所需的角色与文本，不执行 AT-SPI 动作、不解码原始图片、不写微信数据库。

`relay.py` 在宿主机运行。它通过受控的 `docker exec` 启动探针，校验每个 JSONL 帧，并原子替换 AstrBot 数据目录中的 `atspi.json`。文件权限建议保持 `0600`，目录仅允许 AstrBot 运行用户和宿主中继组访问。

> 仓库内现有 systemd 单元只是旧环境字段示例，包含固定路径、运行用户、容器名和目标。直接部署前必须按自己的路径、User/Group、凭据、容器和 socket 重写。

## 安全模型

- 探针只读取目标微信应用，不枚举无关桌面应用。
- 宿主中继只启动带唯一 `--relay-id` 标记的容器进程。
- 停止中继时按该标记终止对应探针，再关闭 `docker exec`；不会停止微信或整个容器。
- 输出大小、schema、PID、目标和消息顺序都必须校验。
- 无效、过期或歧义快照写为错误状态，插件随后回退视觉判断或拒绝发送。
- 中继不打开网络端口，AstrBot 容器不获得 Docker socket。

微信客户端升级可能改变控件树和 D-Bus 行为。当前客户端版本、主程序 SHA-256 和探针假设由代码固定；升级后必须重新验证，并由维护者同步更新这些常量。

## 先决条件

- Docker 中已有 Selkies 微信桌面。
- 目标桌面用户能在容器内访问 AT-SPI socket。
- 宿主机中继用户只能访问所需的 Docker 对象和本项目私有目录。
- AstrBot 和宿主中继对该输出目录有一致的所有权约定。

不要从 `.env` 猜测容器名和 UID。应从正在运行的容器、实际进程和目录所有者核实。

## 本地检查

在项目根目录运行：

```sh
python -m unittest discover -s linux_accessibility/tests -v
python -m py_compile linux_accessibility/container_probe.py linux_accessibility/relay.py
```

这些检查验证采集器、校验逻辑和清理逻辑，不会操作真实微信。

## 执行一次性只读探测

当前中继从受保护环境文件读取 `WECHAT_TARGET` 和 `WECHAT_CONTAINER`，命令行只提供 `--once`。先确认这两个变量指向自己的授权目标和容器：

```sh
python3 linux_accessibility/relay.py --help
WECHAT_TARGET='<authorized-target>' \
WECHAT_CONTAINER='<wechat-container>' \
python3 linux_accessibility/relay.py --once
```

只检查结果结构、时间、PID、目标、行数和错误状态，不要把消息正文写入公开日志或提交。输出目录和容器内 UID 仍由脚本固定，部署目录不同时应由维护者改为显式配置或独立服务包装，不要通过猜测参数绕过。

## 编写 systemd 单元

部署者应从自己的环境生成 unit，并在启用前核对：

1. `User` 和 `Group` 具有启动探针所需的最小 Docker 权限。
2. `WorkingDirectory` 和脚本路径不存在固定生产目录依赖。
3. `WECHAT_CONTAINER` 和 `WECHAT_TARGET` 由受保护 `EnvironmentFile` 传入；容器内 UID 与输出路径若仍需固定，必须与目标环境一致。
4. 输出目录与 AstrBot 的权限契约一致，文件权限不宽于 `0600`。
5. `Restart`、`TimeoutStopSec` 和清理逻辑不会留下容器内孤立探针。
6. `NoNewPrivileges`、`PrivateTmp` 和其他沙箱选项与 Docker 访问需求兼容。

建议先用 same-user 前台进程做一次/多次采集，观察快照时间和探针清理，再启用常驻服务。

## 使用边界

- 快照只对当前微信应用 PID 和短时间窗有效。
- 对象路径不能当作服务端消息 ID。
- 同名会话行、过期数据、主题未校准或截图比例不一致时必须停单。
- AT-SPI 只是界面证据，不能替代原生数据库字段或网络 ACK。
- 当前目标常量若仍硬编码在脚本中，部署前必须显式改为主人授权的唯一目标。
