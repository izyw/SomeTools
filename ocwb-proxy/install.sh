#!/usr/bin/env bash
# ocwb-proxy 一键安装脚本 —— Ubuntu 24.04（VPS）
#
# 做的事：
#   1. 校验 root / python3 / 端口占用
#   2. 安装程序到 /opt/ocwb-proxy/ocwb-proxy.py
#   3. 创建系统用户 ocwb-proxy 与状态目录 /var/lib/ocwb-proxy
#   4. 生成配置 /etc/ocwb-proxy.env（已存在且本次未传配置参数时保留原配置）
#   5. 写入 systemd 单元 /etc/systemd/system/ocwb-proxy.service 并 enable --now
#   6. 健康检查 http://<监听地址>:<端口>/__ocwb/health
#
# 用法（默认）：sudo ./install.sh
#   默认监听 0.0.0.0、自动生成路径令牌，装完直接打印可复制到客户端的公网接口地址。
# 用法（仅本机 + SSH 隧道）：sudo ./install.sh --listen 127.0.0.1
#   脚本同目录没有 ocwb-proxy.py 时，会自动从
#   https://raw.githubusercontent.com/izyw/SomeTools/main/ocwb-proxy 下载（可用环境变量
#   OCWB_SOURCE_BASE 覆盖源目录 URL），并校验下载内容。
set -euo pipefail

SOURCE_BASE="${OCWB_SOURCE_BASE:-https://raw.githubusercontent.com/izyw/SomeTools/main/ocwb-proxy}"

SVC_NAME="ocwb-proxy"
SVC_USER="ocwb-proxy"
OPT_DIR="/opt/ocwb-proxy"
ENV_FILE="/etc/ocwb-proxy.env"
UNIT_FILE="/etc/systemd/system/${SVC_NAME}.service"
STATE_DIR="/var/lib/ocwb-proxy"

PORT="8765"
LISTEN="0.0.0.0"
TOKEN=""
UPSTREAM_PROXY=""
CONFIG_GIVEN=0

usage() {
    cat <<'EOF'
用法: sudo ./install.sh [选项]

默认行为: 监听 0.0.0.0、自动生成路径令牌，装完直接给出可复制的客户端接口地址。

选项:
  --port N              监听端口（默认 8765）
  --listen ADDR         监听地址（默认 0.0.0.0 公网直连；填 127.0.0.1 表示仅本机 + SSH 隧道）
  --token TOKEN         路径令牌（字符限 A-Z a-z 0-9 . _ -）；公网模式不传会自动生成
  --upstream-proxy URL  上游走 HTTP 代理，如 http://127.0.0.1:10808
  -h, --help            显示本帮助

说明:
  非回环监听必须带路径令牌（不传则自动生成），客户端接口地址为
  http://<VPS_IP>:<端口>/t/<TOKEN>/openai/v1
  本次未传任何配置参数且 /etc/ocwb-proxy.env 已存在时：
    - 原配置是公网模式 → 原样保留
    - 原配置是旧版默认的回环模式 → 自动升级为公网 + 令牌

远程一键安装:
  curl -fsSL https://raw.githubusercontent.com/izyw/SomeTools/main/ocwb-proxy/install.sh | sudo bash
  带参数: curl -fsSL ... | sudo bash -s -- --port 8766 --token <TOKEN>
  脚本同目录没有 ocwb-proxy.py 时自动从
  https://raw.githubusercontent.com/izyw/SomeTools/main/ocwb-proxy 下载；
  可用环境变量 OCWB_SOURCE_BASE 指向别的源目录（如镜像/fork）。
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --port)
            [ $# -ge 2 ] || { echo "错误: --port 缺少参数" >&2; exit 2; }
            PORT="$2"; CONFIG_GIVEN=1; shift 2 ;;
        --listen)
            [ $# -ge 2 ] || { echo "错误: --listen 缺少参数" >&2; exit 2; }
            LISTEN="$2"; CONFIG_GIVEN=1; shift 2 ;;
        --token)
            [ $# -ge 2 ] || { echo "错误: --token 缺少参数" >&2; exit 2; }
            TOKEN="$2"; CONFIG_GIVEN=1; shift 2 ;;
        --upstream-proxy)
            [ $# -ge 2 ] || { echo "错误: --upstream-proxy 缺少参数" >&2; exit 2; }
            UPSTREAM_PROXY="$2"; CONFIG_GIVEN=1; shift 2 ;;
        -h|--help)
            usage; exit 0 ;;
        *)
            echo "未知参数: $1" >&2; usage >&2; exit 2 ;;
    esac
done

# ---------- 1. 基本校验 ----------
if [ "$(id -u)" -ne 0 ]; then
    echo "错误: 请用 root 运行（sudo ./install.sh ...）" >&2
    exit 1
fi

if [ -r /etc/os-release ]; then
    # shellcheck disable=SC1091
    . /etc/os-release
    if [ "${ID:-}" != "ubuntu" ] || [ "${VERSION_ID:-}" != "24.04" ]; then
        echo "警告: 当前系统为 ${PRETTY_NAME:-未知}，本脚本按 Ubuntu 24.04 编写，继续执行。" >&2
    fi
fi

# 定位脚本所在目录：仅当通过真实文件运行时可能拿到；curl | bash 管道下为空，走远程下载
SCRIPT_DIR=""
if [ -n "${BASH_SOURCE[0]:-}" ] && [ -f "${BASH_SOURCE[0]}" ]; then
    SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
fi

if ! command -v python3 >/dev/null 2>&1; then
    echo "未找到 python3，尝试通过 apt 安装..."
    apt-get update -qq
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3 ca-certificates
fi
if ! python3 -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'; then
    echo "错误: 需要 python3 >= 3.10，当前版本: $(python3 --version 2>&1)" >&2
    exit 1
fi
if ! dpkg -s ca-certificates >/dev/null 2>&1; then
    apt-get update -qq
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq ca-certificates
fi

if ! command -v systemctl >/dev/null 2>&1; then
    echo "错误: 未找到 systemctl，本脚本要求 systemd 环境。" >&2
    exit 1
fi

# 已存在配置且本次未传任何配置参数：读取旧值；旧版默认的回环配置自动升级为公网 + 令牌
KEEP_ENV=0
if [ -f "$ENV_FILE" ] && [ "$CONFIG_GIVEN" -eq 0 ]; then
    _val="$(grep -E '^OCWB_LISTEN_HOST=' "$ENV_FILE" | tail -n 1 | cut -d= -f2- || true)"
    [ -n "${_val:-}" ] && LISTEN="$_val"
    _val="$(grep -E '^OCWB_LISTEN_PORT=' "$ENV_FILE" | tail -n 1 | cut -d= -f2- || true)"
    [ -n "${_val:-}" ] && PORT="$_val"
    _val="$(grep -E '^OCWB_PATH_TOKEN=' "$ENV_FILE" | tail -n 1 | cut -d= -f2- || true)"
    TOKEN="${_val:-}"
    _val="$(grep -E '^OCWB_UPSTREAM_PROXY=' "$ENV_FILE" | tail -n 1 | cut -d= -f2- || true)"
    [ -n "${_val:-}" ] && UPSTREAM_PROXY="$_val"
    case "$LISTEN" in
        127.0.0.1|localhost|::1)
            if grep -q '^#OCWB_KEEP_LOOPBACK=1' "$ENV_FILE"; then
                KEEP_ENV=1
                echo "保留已有配置: $ENV_FILE（仅本机 + SSH 隧道模式）"
            else
                echo "检测到旧配置仅监听本机（${LISTEN}），自动升级为公网直连 + 令牌模式"
                LISTEN="0.0.0.0"
                TOKEN=""
            fi
            ;;
        *)
            KEEP_ENV=1
            echo "保留已有配置: $ENV_FILE（${LISTEN}:${PORT}）"
            ;;
    esac
fi

case "$PORT" in
    ''|*[!0-9]*)
        echo "错误: 端口必须是整数: $PORT" >&2; exit 2 ;;
esac
if [ "$PORT" -lt 1024 ] || [ "$PORT" -gt 65535 ]; then
    echo "错误: 端口取值范围 1024-65535: $PORT" >&2; exit 2
fi

case "$LISTEN" in
    127.0.0.1|localhost|::1) IS_LOOPBACK=1 ;;
    *) IS_LOOPBACK=0 ;;
esac

if [ "$IS_LOOPBACK" -eq 0 ] && [ -z "$TOKEN" ]; then
    TOKEN="$(python3 -c 'import secrets; print(secrets.token_hex(12))')"
    echo "已自动生成路径令牌: $TOKEN"
fi
if [ -n "$TOKEN" ] && ! printf '%s' "$TOKEN" | grep -Eq '^[A-Za-z0-9._-]+$'; then
    echo "错误: 路径令牌只允许字母、数字、点、下划线、连字符" >&2
    exit 2
fi
if [ -n "$UPSTREAM_PROXY" ] && ! printf '%s' "$UPSTREAM_PROXY" | grep -Eq '^https?://[^ ]+$'; then
    echo "错误: --upstream-proxy 需要形如 http://127.0.0.1:10808 的地址" >&2
    exit 2
fi

# 已安装且服务在跑时，端口是它自己占着，无需报错；否则检查端口冲突
PORT_BUSY=0
if command -v ss >/dev/null 2>&1 && [ -n "$(ss -ltn 2>/dev/null | awk 'NR>1{print $4}' | grep -E "[:.]${PORT}$" || true)" ]; then
    PORT_BUSY=1
fi
if [ "$PORT_BUSY" -eq 1 ] && ! systemctl is-active --quiet "${SVC_NAME}.service" 2>/dev/null; then
    echo "错误: 端口 ${PORT} 已被其他程序占用：" >&2
    ss -ltnp 2>/dev/null | grep -E "[:.]${PORT} " >&2 || true
    echo "请换端口：sudo ./install.sh --port 8766 ..." >&2
    exit 1
fi

# ---------- 2. 安装程序文件 ----------
install -d -m 0755 "$OPT_DIR"

TMP_DL=""
cleanup_tmp() { [ -z "$TMP_DL" ] || rm -f "$TMP_DL"; }
trap cleanup_tmp EXIT

# $1=文件名 $2=保存路径；从 SOURCE_BASE 下载，失败返回 1
download_file() {
    _name="$1"; _dest="$2"; _url="${SOURCE_BASE%/}/${_name}"
    if command -v curl >/dev/null 2>&1; then
        curl -fsSL --connect-timeout 10 --max-time 120 --retry 2 --retry-delay 1 -o "$_dest" "$_url" || return 1
    elif command -v wget >/dev/null 2>&1; then
        wget -q -T 15 -t 2 -O "$_dest" "$_url" || return 1
    else
        echo "错误: 需要 curl 或 wget 才能远程下载 ${_name}" >&2
        return 1
    fi
    [ -s "$_dest" ] || { echo "错误: 下载内容为空: $_url" >&2; return 1; }
    return 0
}

if [ -n "$SCRIPT_DIR" ] && [ -f "$SCRIPT_DIR/ocwb-proxy.py" ]; then
    install -m 0755 "$SCRIPT_DIR/ocwb-proxy.py" "$OPT_DIR/ocwb-proxy.py"
    echo "已安装程序: $OPT_DIR/ocwb-proxy.py（来自脚本同目录）"
else
    TMP_DL="$(mktemp)"
    if ! download_file "ocwb-proxy.py" "$TMP_DL"; then
        echo "错误: 脚本同目录没有 ocwb-proxy.py，远程下载也失败（源: ${SOURCE_BASE%/}/ocwb-proxy.py）。" >&2
        echo "      请检查本机网络，或用环境变量 OCWB_SOURCE_BASE 指向可访问的脚本源目录后重试。" >&2
        exit 1
    fi
    # 防止把 404/劫持页面当程序装上：必须能按 Python 解析，且包含本代理的 OCWB_ 字样
    if ! python3 - "$TMP_DL" <<'PY'
import ast, sys
src = open(sys.argv[1], encoding="utf-8").read()
ast.parse(src)
sys.exit(0 if "OCWB_" in src else 1)
PY
    then
        echo "错误: 下载到的 ocwb-proxy.py 校验失败（不是预期的代理程序），已中止。源: ${SOURCE_BASE%/}/ocwb-proxy.py" >&2
        exit 1
    fi
    install -m 0755 "$TMP_DL" "$OPT_DIR/ocwb-proxy.py"
    echo "已安装程序: $OPT_DIR/ocwb-proxy.py（远程下载: ${SOURCE_BASE%/}/ocwb-proxy.py）"
fi

# 顺带装一份卸载脚本到 /opt，装完以后不必再回仓库找
if [ -n "$SCRIPT_DIR" ] && [ -f "$SCRIPT_DIR/uninstall.sh" ]; then
    install -m 0755 "$SCRIPT_DIR/uninstall.sh" "$OPT_DIR/uninstall.sh"
else
    _tmp_un="$(mktemp)"
    if download_file "uninstall.sh" "$_tmp_un" && grep -q 'SVC_NAME="ocwb-proxy"' "$_tmp_un"; then
        install -m 0755 "$_tmp_un" "$OPT_DIR/uninstall.sh"
    else
        echo "警告: 未取到 uninstall.sh（不影响安装；需要卸载时从仓库手动下载即可）。" >&2
    fi
    rm -f "$_tmp_un"
fi

# ---------- 3. 系统用户 + 状态目录 ----------
if ! id -u "$SVC_USER" >/dev/null 2>&1; then
    useradd --system --no-create-home --home-dir "$STATE_DIR" --shell /usr/sbin/nologin "$SVC_USER"
fi
install -d -m 0700 -o "$SVC_USER" -g "$SVC_USER" "$STATE_DIR"

# ---------- 4. 配置文件 ----------
if [ "$KEEP_ENV" -eq 0 ]; then
    {
        echo "# ocwb-proxy 配置（systemd EnvironmentFile，改完执行 systemctl restart ocwb-proxy）"
        echo "OCWB_LISTEN_HOST=${LISTEN}"
        echo "OCWB_LISTEN_PORT=${PORT}"
        if [ -n "$TOKEN" ]; then
            echo "OCWB_PATH_TOKEN=${TOKEN}"
        else
            echo "#OCWB_PATH_TOKEN="
        fi
        if [ -n "$UPSTREAM_PROXY" ]; then
            echo "OCWB_UPSTREAM_PROXY=${UPSTREAM_PROXY}"
        else
            echo "#OCWB_UPSTREAM_PROXY=http://127.0.0.1:10808"
        fi
        echo "# 首字超时（毫秒）。默认 GET 25000 / POST 45000；取消注释则统一按此值，0=关闭"
        echo "#OCWB_FIRST_BYTE_MS="
        echo "# 状态目录（统计 usage-*.json、api_key）"
        echo "#OCWB_STATE_DIR=/var/lib/ocwb-proxy"
        if [ "$IS_LOOPBACK" -eq 1 ]; then
            echo "# 标记：显式选择的仅本机模式，后续无参数重装保持不变"
            echo "#OCWB_KEEP_LOOPBACK=1"
        fi
    } > "$ENV_FILE"
    chown root:"$SVC_USER" "$ENV_FILE"
    chmod 0640 "$ENV_FILE"
    echo "已写入配置: $ENV_FILE"
fi

# ---------- 5. systemd 单元 ----------
PYBIN="$(command -v python3)"
cat > "$UNIT_FILE" <<EOF
[Unit]
Description=ocwb-proxy (OpenCode and WorkBuddy upstream relay)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=${SVC_USER}
Group=${SVC_USER}
EnvironmentFile=${ENV_FILE}
ExecStart=${PYBIN} -u ${OPT_DIR}/ocwb-proxy.py
Restart=always
RestartSec=2
TimeoutStopSec=10
StateDirectory=ocwb-proxy
StateDirectoryMode=0700
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=true
ProtectKernelTunables=true
ProtectKernelModules=true
ProtectControlGroups=true
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
LockPersonality=true
LimitNOFILE=65536

[Install]
WantedBy=multi-user.target
EOF
chmod 0644 "$UNIT_FILE"
echo "已写入服务单元: $UNIT_FILE"

systemctl daemon-reload
systemctl enable "${SVC_NAME}.service" >/dev/null
systemctl restart "${SVC_NAME}.service"

# ---------- 6. 健康检查 ----------
HEALTH_HOST="$LISTEN"
case "$LISTEN" in
    0.0.0.0) HEALTH_HOST="127.0.0.1" ;;
    ::) HEALTH_HOST="[::1]" ;;
    *:*) HEALTH_HOST="[$LISTEN]" ;;
esac
HEALTH_URL="http://${HEALTH_HOST}:${PORT}/__ocwb/health"

health_ok() {
    python3 - "$HEALTH_URL" <<'PY'
import sys, urllib.request
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
try:
    with opener.open(sys.argv[1], timeout=1) as r:
        sys.exit(0 if r.status == 200 else 1)
except Exception:
    sys.exit(1)
PY
}

echo -n "健康检查 ${HEALTH_URL} ... "
OK=0
for _ in $(seq 1 50); do
    if health_ok; then OK=1; break; fi
    sleep 0.2
done
if [ "$OK" -ne 1 ]; then
    echo "失败"
    echo "--- journalctl -u ${SVC_NAME} -n 40 ---" >&2
    journalctl -u "${SVC_NAME}" -n 40 --no-pager >&2 || true
    exit 1
fi
echo "通过"

# ---------- 输出接入信息 ----------
echo
echo "ocwb-proxy 已安装并启动（开机自启）"
echo "  监听: ${LISTEN}:${PORT}"
echo "  上游: https://opencode.ai/inference/go"
echo "  状态: systemctl status ${SVC_NAME}"
echo "  日志: journalctl -u ${SVC_NAME} -f"
echo "  卸载: sudo ${OPT_DIR}/uninstall.sh [--purge]"
echo

if [ "$IS_LOOPBACK" -eq 1 ]; then
    echo "当前为「仅本机 + SSH 隧道」模式（VPS 不暴露公网端口）。在本地电脑执行:"
    echo "  ssh -N -L ${PORT}:127.0.0.1:${PORT} root@<VPS_IP>"
    if [ -n "$TOKEN" ]; then
        echo "然后客户端接口地址填（已启用路径令牌）:"
        echo "  http://127.0.0.1:${PORT}/t/${TOKEN}/openai/v1"
    else
        echo "然后客户端接口地址填:"
        echo "  http://127.0.0.1:${PORT}/openai/v1"
    fi
    echo
    echo "如需改为公网直连，重装时去掉 --listen 127.0.0.1 即可:"
    echo "  curl -fsSL ${SOURCE_BASE%/}/install.sh | sudo bash"
    exit 0
fi

# --- 公网模式：尝试放行本机防火墙（云安全组需在控制台另行放行） ---
if command -v ufw >/dev/null 2>&1 && ufw status 2>/dev/null | grep -q "Status: active"; then
    if ufw allow "${PORT}/tcp" >/dev/null 2>&1; then
        echo "防火墙: ufw 已放行 ${PORT}/tcp"
    fi
elif command -v firewall-cmd >/dev/null 2>&1 && firewall-cmd --state >/dev/null 2>&1; then
    if firewall-cmd --permanent --add-port="${PORT}/tcp" >/dev/null 2>&1 && firewall-cmd --reload >/dev/null 2>&1; then
        echo "防火墙: firewalld 已放行 ${PORT}/tcp"
    fi
fi

# --- 探测公网 IP ---
PUBLIC_IP=""
for _u in "https://api.ipify.org" "https://ifconfig.me/ip" "https://ipv4.icanhazip.com"; do
    if command -v curl >/dev/null 2>&1; then
        _ip="$(curl -fsS --max-time 4 "$_u" 2>/dev/null | tr -d '[:space:]' || true)"
    else
        _ip="$(python3 - "$_u" 2>/dev/null <<'PY' || true
import sys, urllib.request
try:
    print(urllib.request.urlopen(sys.argv[1], timeout=4).read().decode().strip())
except Exception:
    pass
PY
)"
    fi
    case "$_ip" in
        *.*.*.*)
            if printf '%s' "$_ip" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$'; then
                PUBLIC_IP="$_ip"; break
            fi ;;
    esac
done
if [ -z "$PUBLIC_IP" ] && command -v hostname >/dev/null 2>&1; then
    PUBLIC_IP="$(hostname -I 2>/dev/null | awk '{for(i=1;i<=NF;i++) if ($i ~ /^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$/) {print $i; exit}}' || true)"
fi
[ -n "$PUBLIC_IP" ] || PUBLIC_IP="<VPS_IP>"

CLIENT_URL="http://${PUBLIC_IP}:${PORT}/t/${TOKEN}/openai/v1"
echo
echo "================================================================"
echo " 客户端接入（直接复制，不用 SSH 隧道）"
echo "   接口地址: ${CLIENT_URL}"
echo "   API Key : 填你原本的 oc_sk_... 密钥，无需改动"
echo "================================================================"

# --- 公网可达性自检（部分云厂商不支持从本机访问自身公网 IP，失败只提示不报错） ---
PUB_OK=0
if python3 - "$PUBLIC_IP" "$PORT" <<'PY'
import sys, urllib.request
opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
try:
    with opener.open(f"http://{sys.argv[1]}:{sys.argv[2]}/__ocwb/health", timeout=4) as r:
        sys.exit(0 if r.status == 200 else 1)
except Exception:
    sys.exit(1)
PY
then
    PUB_OK=1
fi
echo
if [ "$PUB_OK" -eq 1 ]; then
    echo "公网自检: ${PUBLIC_IP}:${PORT} 可访问，现在就能在客户端点「测试连接」。"
else
    echo "公网自检: 从本机访问 ${PUBLIC_IP}:${PORT} 未通。若客户端仍连不上，请到云控制台安全组/防火墙放行 TCP ${PORT} 端口。"
    echo "  验证命令（在本地电脑执行）: curl -sS http://${PUBLIC_IP}:${PORT}/__ocwb/health"
fi
echo "提示: 公网模式为 http 明文传输，建议在云安全组把来源 IP 限制为你自己的出口 IP。"
