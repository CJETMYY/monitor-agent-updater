# monitor-agent-updater

给[极简探针 Agent](https://github.com/monitor-probe/agent) 用的非官方、非驻留升级器。每台 Linux 节点自己检查 GitHub 正式版；无需管理机、跨节点 SSH、入站端口或共用机器人凭据。可选在 Hub 所在机器上汇总上报版本，复用已有 Telegram 通知配置。

## 安装

前提：已按[官方文档](https://monitor-document.pages.dev/install/agent)接入并运行 `monitor-agent.service`，二进制在 `/opt/monitor/monitor-agent`。需要 systemd、Python 3.11+（含 sqlite3）、OpenSSL 3+、CA 证书和 GitHub 网络访问。支持 x86_64 和 aarch64。首次安装命令需要 curl 和 sha256sum。以 root 登录可去掉 `sudo`。

先通过可信渠道确认下面的版本和 SHA-256，再执行。命令在临时目录下载固定版本，通过校验才安装，不会修改 Agent 的注册信息。

```sh
sudo sh -ec 'd=$(mktemp -d); trap "rm -rf -- $d" EXIT; cd "$d"; curl --proto "=https" --proto-redir "=https" -fsSL "https://github.com/CJETMYY/monitor-agent-updater/releases/download/v0.1.0/updater.py" -o updater.py; echo "246bc9b87850a8b89b9040c645491062d4e04c16179632d92f5163ab0563dc96  updater.py" | sha256sum -c -; /usr/bin/python3 -I updater.py install'
```

安装会启用 `monitor-agent-updater.timer`。每天 UTC 16:00–16:10（北京时间次日 00:00–00:10）运行，错过会补跑。失败后每 15 分钟重试，两小时内最多启动三次。已是新版时不替换、不重启。可在 `/etc/default/monitor-agent-updater` 配置本机 `HTTPS_PROXY`，不要把代理凭据提交到仓库。

```sh
systemctl list-timers 'monitor-agent-updater*'
sudo systemctl start monitor-agent-updater.service   # 立即执行，可能升级及重启 Agent
sudo journalctl -u monitor-agent-updater.service -n 30
```

## 可选：在一台 Hub 主机上汇总 Telegram 通知

要求这台机器也运行 Agent。在 Hub 后台先设好 Telegram 机器人和接收会话。完成上面安装后，在宿主机运行以下命令，将路径替换为实际的 SQLite 文件（不是容器内路径）：

```sh
sudo /usr/bin/python3 -I /usr/local/lib/monitor-agent-updater/updater.py install --hub-db /path/to/monitor.db
sudo /usr/bin/python3 -I /usr/local/lib/monitor-agent-updater/updater.py report --test  # 发送一条测试，不改变去重状态
```

- 每天 UTC 17:00–17:10 通过只读 SQLite 连接读取 `node` 的 ID、名称、版本、最后上报时间，以及 `setting` 的 `notify_telegram_token`、`notify_telegram_chat`。按 Hub 1.6.1 的内部结构实现；升级 Hub 后如果表结构改变，需检查日志。不要复制数据库，需能访问同目录的 WAL 文件。
- 通过 Telegram Bot API 发送纯文本。不会修改 Hub 或复制 token 到其他机器，不使用自定义消息模板。变更机器人或会话后下次发送即生效。只在本地保存数据库路径和去重状态。
- 首次运行全部匹配时静默建立基线。目标版本、待确认名单或异常状态变化时发一条，包括全部恢复时。超过 10 分钟没有新上报的节点单列，不当成升级失败。发送失败不推进去重状态。新节点自动纳入汇总，但仍需要安装升级器。
- 这是版本核对，不是每台升级任务的执行回执。网络故障、签名拒绝、回滚等具体原因看各机 journal。若 Hub 或 Telegram 不可用，无法从该渠道告警。查看 `journalctl -u monitor-agent-updater-report.service`。

## 信任边界

[官方不建议定时以 root 直接执行 Hub 下发的安装脚本](https://monitor-document.pages.dev/install/batch)。本项目不从 Hub 接收更新命令或脚本。自动更新仍意味着信任以下签名者：

- Agent：使用 GitHub Release 的 SHA-256 清单、ELF 架构和内置的官方 Ed25519 公钥验证二进制，核对实际版本，不降级。原子替换后要求服务稳定且新进程日志出现 `connected to `，否则恢复旧文件并尝试重启。意外中断时下次运行先恢复未完成的替换。
- 升级器：独立的 Ed25519 公钥验证 `updater.py.sig`，检查版本并试运行 `--version` 后原子替换，下次运行生效。只更新程序，不自动改写 systemd 单元。签名密钥泄露可能影响所有节点；初次安装的信任来自你核对的摘要，不是在线下载的同源公钥。

## 卸载

停止定时器，确认没有进行中的升级，再删除以下文件。普通节点可略过 `-report` 单元。不会卸载 Agent 或删除 Hub 数据。

```sh
sudo systemctl disable --now monitor-agent-updater.timer monitor-agent-updater-report.timer
systemctl is-active monitor-agent-updater.service monitor-agent-updater-report.service
# 确认两个服务都未在运行后再继续
sudo rm -f /etc/systemd/system/monitor-agent-updater.service /etc/systemd/system/monitor-agent-updater.timer
sudo rm -f /etc/systemd/system/monitor-agent-updater-report.service /etc/systemd/system/monitor-agent-updater-report.timer
sudo systemctl daemon-reload
sudo rm -rf /usr/local/lib/monitor-agent-updater /var/lib/monitor-agent-updater
```

## 维护

`python3 -m unittest` 执行离线测试。发布者调整 `VERSION` 后，执行 `python3 release.py /path/outside/repository/release.pem` 生成并验证 `dist/updater.py` 和 `dist/updater.py.sig`，更新安装命令，发布到对应的 `vX.Y.Z` 正式 Release。签名私钥不放入仓库、CI 或节点。自行分叉时应先替换 `REPO` 和 `RELEASE_KEY` 并建立自己的信任起点。
