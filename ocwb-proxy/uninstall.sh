#!/usr/bin/env bash
# ocwb-proxy 卸载脚本
# 用法: sudo ./uninstall.sh [--purge]
#   默认  : 停服务、删 systemd 单元与 /opt/ocwb-proxy，保留配置、状态目录与系统用户
#   --purge: 一并删除 /etc/ocwb-proxy.env、/var/lib/ocwb-proxy 与系统用户 ocwb-proxy
set -euo pipefail

SVC_NAME="ocwb-proxy"
SVC_USER="ocwb-proxy"
OPT_DIR="/opt/ocwb-proxy"
ENV_FILE="/etc/ocwb-proxy.env"
UNIT_FILE="/etc/systemd/system/${SVC_NAME}.service"
STATE_DIR="/var/lib/ocwb-proxy"

if [ "$(id -u)" -ne 0 ]; then
    echo "错误: 请用 root 运行（sudo ./uninstall.sh）" >&2
    exit 1
fi

case "${1:-}" in
    ""|--purge) ;;
    -h|--help)
        echo "用法: sudo ./uninstall.sh [--purge]"
        exit 0 ;;
    *)
        echo "未知参数: $1（只支持 --purge）" >&2; exit 2 ;;
esac

systemctl disable --now "${SVC_NAME}.service" >/dev/null 2>&1 || true
rm -f "$UNIT_FILE"
systemctl daemon-reload 2>/dev/null || true
rm -rf "$OPT_DIR"

if [ "${1:-}" = "--purge" ]; then
    rm -rf "$STATE_DIR"
    rm -f "$ENV_FILE"
    userdel "$SVC_USER" 2>/dev/null || true
    echo "ocwb-proxy 已彻底卸载（服务、程序、配置、状态、系统用户全部删除）"
else
    echo "ocwb-proxy 已卸载（服务、程序）；保留 $ENV_FILE 与 $STATE_DIR"
    echo "要全部删除请执行: sudo ./uninstall.sh --purge"
fi
