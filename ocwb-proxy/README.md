# ocwb-proxy（Linux / VPS 版）

把桌面版 ocwb 的核心转发链路做成 Ubuntu 24.04 上的常驻服务，本地电脑通过它访问
`https://opencode.ai/inference/go`，请求路径与 Windows 版一致：

```
客户端（WorkBuddy 等） → 本代理（默认 0.0.0.0:8765） → https://opencode.ai/inference/go + 原始路径
```

零第三方依赖，只用系统自带的 Python 3.12 标准库。

## 文件

| 文件 | 作用 |
|---|---|
| `ocwb-proxy.py` | 代理服务本体（单文件，可直接 `python3 ocwb-proxy.py` 手动跑） |
| `install.sh` | 一键安装：程序 → `/opt/ocwb-proxy/`、配置 → `/etc/ocwb-proxy.env`、systemd 服务 `ocwb-proxy.service`、健康检查。同目录没有 `ocwb-proxy.py` 时自动远程下载（见「远程一键」） |
| `uninstall.sh` | 卸载（默认保留配置与状态；`--purge` 全删） |
| `selftest.py` | 本地端到端回归（假上游，不需要真 key、不需要外网），40 项断言 |

## 部署（Ubuntu 24.04 VPS）

### 方式 A：远程一键（推荐，不用把文件传到 VPS）

在本地电脑 SSH 登录 VPS 后，直接一条命令（默认监听 `0.0.0.0`、自动生成路径令牌，装完直接打印可复制的客户端接口地址；脚本同目录没有 `ocwb-proxy.py` 时会自动从仓库下载并校验，同时装好卸载脚本）：

```bash
curl -fsSL https://raw.githubusercontent.com/izyw/SomeTools/main/ocwb-proxy/install.sh | sudo bash
```

输出末尾会给出类似：

```
接口地址: http://<VPS_IP>:8765/t/<自动生成的令牌>/openai/v1
```

把这一行原样填进客户端「接口地址」，API Key 填你原本的 `oc_sk_...` 即可。脚本还会尝试放行本机 ufw/firewalld 并做一次公网可达性自检；云安全组（阿里云/腾讯云等控制台里的防火墙）需自行放行 TCP 8765。

要自定义参数，用 `-s --` 传：

```bash
curl -fsSL https://raw.githubusercontent.com/izyw/SomeTools/main/ocwb-proxy/install.sh | sudo bash -s -- --port 8766 --token <自定义令牌>
```

想改成只监听本机（走 SSH 隧道，不暴露公网端口）：

```bash
curl -fsSL https://raw.githubusercontent.com/izyw/SomeTools/main/ocwb-proxy/install.sh | sudo bash -s -- --listen 127.0.0.1
```

仓库改密/换分支/用镜像时，用环境变量 `OCWB_SOURCE_BASE` 指定 `install.sh` 所在目录的 URL：

```bash
curl -fsSL <源目录>/install.sh | sudo OCWB_SOURCE_BASE=<源目录> bash
```

### 方式 B：本地传整个目录

本地把整个目录传上去，然后在 VPS 上执行：

```bash
scp -r linux root@<VPS_IP>:/root/ocwb-proxy
ssh root@<VPS_IP>
cd /root/ocwb-proxy
chmod +x install.sh uninstall.sh ocwb-proxy.py selftest.py
sudo ./install.sh
```

装完会打印接入信息，并已做健康检查。常用管理命令：

```bash
systemctl status ocwb-proxy       # 状态
journalctl -u ocwb-proxy -f       # 访问日志（每请求一行）
systemctl restart ocwb-proxy      # 改完 /etc/ocwb-proxy.env 后重启
```

## 本地电脑接入

### 方式 A：公网直连（安装默认）

装完脚本会直接打印客户端接口地址，形如：

```
http://<VPS_IP>:8765/t/<自动生成的令牌>/openai/v1
```

原样填进客户端，API Key 填原本的 `oc_sk_...`。注意：

- 令牌只允许字母、数字、`.`、`_`、`-`；路径不带令牌或令牌不对一律 404。
- 初次安装若 8765 从外网连不上，先检查云控制台安全组是否放行 TCP 8765（本机 ufw/firewalld 脚本会自动放行）。
- 这是 http 明文（API key 和令牌都会明文过网）；建议用云防火墙把 8765 端口限定为本地电脑的出口 IP。
- 令牌保存在 `/etc/ocwb-proxy.env` 的 `OCWB_PATH_TOKEN`；换令牌改这里后 `systemctl restart ocwb-proxy`。
- 旧版默认（只监听 `127.0.0.1`）的机器直接重跑同一条安装命令即可，脚本会检测到并自动升级为公网 + 令牌模式，同时打印新地址。

### 方式 B：SSH 隧道（VPS 不暴露公网端口）

安装时显式指定 `--listen 127.0.0.1`：

```bash
curl -fsSL https://raw.githubusercontent.com/izyw/SomeTools/main/ocwb-proxy/install.sh | sudo bash -s -- --listen 127.0.0.1
```

然后在本地电脑执行（Windows PowerShell / CMD 自带 ssh）：

```bash
ssh -N -L 8765:127.0.0.1:8765 root@<VPS_IP>
```

客户端接口地址填：

```
http://127.0.0.1:8765/openai/v1
```

- 本地 8765 被桌面版 ocwb 占用时，把隧道本地端口换掉：
  `ssh -N -L 18765:127.0.0.1:8765 root@<VPS_IP>`，客户端地址改成 `http://127.0.0.1:18765/openai/v1`。
- 这条 ssh 命令要保持运行；断线重连即可。
- 该模式在 env 里写入 `#OCWB_KEEP_LOOPBACK=1`，以后不带参数重装会保持仅本机，不会被升级成公网。

## 验证

在 VPS 上（或通过隧道在本地）：

```bash
curl http://127.0.0.1:8765/__ocwb/health
# {"ok": true, "name": "ocwb-proxy", "version": "1.0.0", "uptime_s": ...}

curl http://127.0.0.1:8765/__ocwb/stats
# 今日/累计请求数、错误数、字节数、首字均值、按状态码分布

curl -s http://127.0.0.1:8765/openai/v1/models -H "Authorization: Bearer <你的 oc_sk_ key>"
# 应返回上游的模型列表 JSON
```

回归测试（任意带 Python 3.10+ 的机器，不联网）：

```bash
python3 selftest.py
```

## 与 Windows 版对齐的行为

- **流式转发**：上游来一块立刻发一块（chunked），不攒整包；SSE 首块按到达节奏吐出。
- **首字超时**：GET 默认 25s、POST 默认 45s。非 POST 超时后重发一次；POST 超时直接返回
  504 `proxy_timeout`、不重发（避免重复计费）。`OCWB_FIRST_BYTE_MS` 显式设置时统一按它（0 关闭）。
- **错误码**：上游不可达 502 `proxy_error`；上游中途断流不伪造 `0` 终止块，直接断连接；
  请求体超上限 413；请求头超 64KB 或请求行非法 400；`CONNECT` 405。
- **头处理**：过滤 hop-by-hop 头；不向上游发送 `Accept-Encoding`；`User-Agent` 重写为
  `my-coding-agent/1.0`；缺 `x-opencode-session` 时补 `ses_workbuddy_local_001`。
- **key 捕获**：长度 ≥ 20 且以 `oc_sk_` 开头的 Bearer key 落盘到
  `/var/lib/ocwb-proxy/api_key`（0600），短占位 key 不覆盖真 key。
- **统计**：按天写 `/var/lib/ocwb-proxy/usage-YYYY-MM-DD.json`，每 15 秒落一次盘，停止时再落一次。

去掉了 Windows 版的窗口/托盘/线路探测（VPS 不需要「直连 vs 本地代理」切换），换成
`/__ocwb/health` 与 `/__ocwb/stats` 两个只读管理端点（不受路径令牌限制）。

## 配置（`/etc/ocwb-proxy.env`）

改完执行 `systemctl restart ocwb-proxy`。

| 变量 | 默认 | 说明 |
|---|---|---|
| `OCWB_LISTEN_HOST` | `0.0.0.0`（`install.sh` 写入；手动直接跑 `ocwb-proxy.py` 时程序默认 `127.0.0.1`） | 监听地址 |
| `OCWB_LISTEN_PORT` | `8765` | 监听端口（1024–65535） |
| `OCWB_UPSTREAM_SCHEME` | `https` | 上游协议（自测时可设为 `http`） |
| `OCWB_UPSTREAM_HOST` | `opencode.ai` | 上游主机 |
| `OCWB_UPSTREAM_PORT` | `443` | 上游端口（http 时默认 80） |
| `OCWB_UPSTREAM_PATH` | `/inference/go` | 上游路径前缀 |
| `OCWB_UPSTREAM_PROXY` | 空 | 上游走 HTTP 代理，如 `http://127.0.0.1:10808`（支持 CONNECT 隧道） |
| `OCWB_PATH_TOKEN` | 空 | 路径令牌：客户端 base 用 `/t/<token>/...` |
| `OCWB_FIRST_BYTE_MS` | 空 | 首字超时毫秒；空=按方法默认（GET 25000 / POST 45000）；0=关闭 |
| `OCWB_BODY_MAX` | `33554432` | 请求体上限字节（32MB） |
| `OCWB_STATE_DIR` | `/var/lib/ocwb-proxy` | 状态目录（统计 JSON、api_key）。服务开了 `ProtectSystem=strict`，改到别处需同步改 unit 里的 `ReadWritePaths` |
| `OCWB_NO_AUTO_KEY` | 空 | `=1` 关闭 API key 自动捕获 |
| `OCWB_QUIET` | 空 | `=1` 关闭访问日志 |
| `OCWB_SESSION_ID` | `ses_workbuddy_local_001` | 缺省补的 `x-opencode-session` 值 |

## 排障

- 服务起不来：`journalctl -u ocwb-proxy -n 50 --no-pager`，常见原因是端口被占或
  `/etc/ocwb-proxy.env` 里有非法值（启动时会打印「配置错误」并退出）。
- 隧道通了但客户端报 502：VPS 到 `opencode.ai` 不通，可在 env 里配 `OCWB_UPSTREAM_PROXY` 或检查 VPS 出网/DNS。
- 客户端报 504 `proxy_timeout`：上游 25s/45s 内没给响应头；可调大 `OCWB_FIRST_BYTE_MS` 观察。
- 卸载：`sudo /opt/ocwb-proxy/uninstall.sh`（保留配置与统计），或 `sudo /opt/ocwb-proxy/uninstall.sh --purge`（全删）。安装时已自动在 `/opt/ocwb-proxy/` 放了一份，不用再回仓库找。
