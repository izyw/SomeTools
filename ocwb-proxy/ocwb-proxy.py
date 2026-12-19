#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ocwb-proxy —— OpenCode and WorkBuddy 本地代理的 Linux（VPS）版本。

定位：在 Ubuntu 24.04 等 Linux 服务器上常驻运行，替代桌面端 ocwb 的核心转发链路：

    客户端（WorkBuddy 等 OpenAI 兼容客户端）
        -> 本代理（默认 127.0.0.1:8765；本地经 SSH 隧道或公网端口接入）
        -> https://opencode.ai/inference/go + 原始路径

与 Windows 版（src_rs）对齐的行为：
  * 流式转发：收到多少立刻发多少，chunked 封装，绝不攒整包。
  * 首字超时：GET/其它 25s、POST 45s；OCWB_FIRST_BYTE_MS 显式设置时统一听它的（0 = 关闭）。
    非 POST 首字超时后重发一次（不产生 token，安全）；POST 超时直接 504，不重发（避免重复计费）。
  * 上游不可达 502；首字超时 504；请求体超 32MB 413；头部超 64KB 400。
  * 转发时过滤 hop-by-hop 头，User-Agent 重写为 my-coding-agent/1.0，
    缺 x-opencode-session 时补 ses_workbuddy_local_001。
  * 自动捕获 oc_sk_ 开头的 API key，落盘到状态目录 api_key（0600）。
  * 轻量用量统计（请求数/错误/字节/首字/耗时），按天写 usage-YYYY-MM-DD.json，
    通过 GET /__ocwb/stats 查看；GET /__ocwb/health 做健康检查。

零第三方依赖，只用 Python 标准库（Ubuntu 24.04 自带 Python 3.12）。

环境变量（systemd 下由 /etc/ocwb-proxy.env 提供）：
  OCWB_LISTEN_HOST       默认 127.0.0.1
  OCWB_LISTEN_PORT       默认 8765
  OCWB_UPSTREAM_SCHEME   默认 https
  OCWB_UPSTREAM_HOST     默认 opencode.ai
  OCWB_UPSTREAM_PORT     默认 443（http 时为 80）
  OCWB_UPSTREAM_PATH     默认 /inference/go
  OCWB_UPSTREAM_PROXY    可选，上游走的 HTTP 代理，如 http://127.0.0.1:10808
  OCWB_FIRST_BYTE_MS     可选，覆盖首字超时（毫秒，0 关闭）
  OCWB_PATH_TOKEN        可选，公网模式的路径令牌：客户端 base 用 /t/<token>/openai/v1
  OCWB_BODY_MAX          可选，请求体上限字节（默认 32MB）
  OCWB_STATE_DIR         默认 /var/lib/ocwb-proxy
  OCWB_QUIET=1           关闭访问日志（启动信息与错误仍打印）
  OCWB_SESSION_ID        覆盖默认 x-opencode-session 值
  OCWB_NO_AUTO_KEY=1     关闭自动捕获 API key
"""

import datetime
import hmac
import http.client
import json
import os
import signal
import socket
import socketserver
import sys
import threading
import time
import urllib.parse

APP_NAME = "ocwb-proxy"
APP_VERSION = "1.0.0"

DEFAULT_SESSION_ID = "ses_workbuddy_local_001"
DEFAULT_USER_AGENT = "my-coding-agent/1.0"

IDLE_TIMEOUT = 15.0        # 等下一个请求（keep-alive 空闲）
BODY_TIMEOUT = 120.0       # 已经开始读一个请求之后的读超时
SEND_TIMEOUT = 120.0       # 向客户端写 / 向上游发的超时
READ_TIMEOUT = 120.0       # 上游响应体读取超时（对齐 Windows 版 120_000ms）
CONNECT_TIMEOUT = 15.0     # 上游建连超时
HEAD_LIMIT = 64 * 1024
DEFAULT_BODY_MAX = 32 * 1024 * 1024
TARGET_LIMIT = 8192
STREAM_CHUNK = 65536

# 对齐 Windows 版的默认首字超时（毫秒）
FB_GET_DEFAULT_MS = 25_000
FB_POST_DEFAULT_MS = 45_000


def _env(name, default=""):
    v = os.environ.get(name)
    if v is None or not v.strip():
        return default
    return v.strip()


def _env_int(name, default, minimum=None):
    raw = _env(name, "")
    if not raw:
        return default
    try:
        n = int(raw)
    except ValueError:
        sys.stderr.write(f"{APP_NAME}: 配置错误 {name}={raw!r} 不是整数\n")
        sys.exit(2)
    if minimum is not None and n < minimum:
        sys.stderr.write(f"{APP_NAME}: 配置错误 {name}={raw!r} 不能小于 {minimum}\n")
        sys.exit(2)
    return n


LISTEN_HOST = _env("OCWB_LISTEN_HOST", "127.0.0.1")
LISTEN_PORT = _env_int("OCWB_LISTEN_PORT", 8765, 1)
UPSTREAM_SCHEME = _env("OCWB_UPSTREAM_SCHEME", "https").lower()
UPSTREAM_HOST = _env("OCWB_UPSTREAM_HOST", "opencode.ai")
UPSTREAM_PORT = _env_int(
    "OCWB_UPSTREAM_PORT", 443 if UPSTREAM_SCHEME == "https" else 80, 1
)
UPSTREAM_PATH = _env("OCWB_UPSTREAM_PATH", "/inference/go")
UPSTREAM_PROXY = _env("OCWB_UPSTREAM_PROXY", "")
PATH_TOKEN = _env("OCWB_PATH_TOKEN", "")
BODY_MAX = _env_int("OCWB_BODY_MAX", DEFAULT_BODY_MAX, 0)
STATE_DIR = _env("OCWB_STATE_DIR", "/var/lib/ocwb-proxy")
QUIET = _env("OCWB_QUIET", "") == "1"
NO_AUTO_KEY = _env("OCWB_NO_AUTO_KEY", "") == "1"
SESSION_ID = _env("OCWB_SESSION_ID", DEFAULT_SESSION_ID)

_fb_raw = _env("OCWB_FIRST_BYTE_MS", "")
FB_OVERRIDE_MS = None
if _fb_raw:
    try:
        FB_OVERRIDE_MS = max(0, int(_fb_raw))
    except ValueError:
        sys.stderr.write(f"{APP_NAME}: 配置错误 OCWB_FIRST_BYTE_MS={_fb_raw!r} 不是整数\n")
        sys.exit(2)

STARTED_AT = time.monotonic()


def now_text():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def log(msg):
    """启动信息、错误、状态变更：总是输出（stderr），systemd 进 journal。"""
    try:
        sys.stderr.write(f"[{now_text()}] {msg}\n")
        sys.stderr.flush()
    except OSError:
        pass


def access_log(msg):
    if QUIET:
        return
    try:
        sys.stdout.write(f"[{now_text()}] {msg}\n")
        sys.stdout.flush()
    except OSError:
        pass


def first_byte_timeout_ms(method):
    if FB_OVERRIDE_MS is not None:
        return FB_OVERRIDE_MS
    if method.upper() == "POST":
        return FB_POST_DEFAULT_MS
    return FB_GET_DEFAULT_MS


# ---------------------------------------------------------------- 请求解析

class BadRequest(Exception):
    pass


class TooLarge(Exception):
    pass


class Req:
    __slots__ = ("method", "path", "headers", "body", "keep_alive")

    def __init__(self, method, path, headers, body, keep_alive):
        self.method = method
        self.path = path
        self.headers = headers
        self.body = body
        self.keep_alive = keep_alive


def hget(headers, name):
    lname = name.lower()
    for k, v in headers:
        if k.lower() == lname:
            return v
    return None


def read_chunked(rf):
    body = bytearray()
    while True:
        line = rf.readline(1024)
        if not line:
            raise EOFError()
        sz = line.split(b";", 1)[0].strip()
        if not sz:
            continue
        try:
            n = int(sz, 16)
        except ValueError:
            raise BadRequest("bad chunk size")
        if n < 0:
            raise BadRequest("bad chunk size")
        if n == 0:
            # 吃掉 trailer 直到空行
            while True:
                t = rf.readline(HEAD_LIMIT + 1)
                if not t or t in (b"\r\n", b"\n"):
                    return bytes(body)
        if n > BODY_MAX or len(body) + n > BODY_MAX:
            raise TooLarge()
        chunk = rf.read(n)
        if chunk is None or len(chunk) < n:
            raise EOFError()
        body += chunk
        rf.readline(8)  # chunk 结尾 CRLF


def read_request(sock, rf):
    """返回 Req；干净 EOF 返回 None；协议错误抛 BadRequest；超限抛 TooLarge。"""
    head = bytearray()
    while True:
        line = rf.readline(HEAD_LIMIT + 1)
        if not line:
            return None
        head += line
        if len(head) > HEAD_LIMIT:
            raise BadRequest("header too large")
        if head.endswith(b"\r\n\r\n") or head.endswith(b"\n\n"):
            break

    text = bytes(head).decode("latin-1")
    lines = text.replace("\r\n", "\n").split("\n")
    start = lines[0].split()
    if len(start) < 2:
        raise BadRequest("bad request line")
    method = start[0]
    target = start[1]
    version = start[2] if len(start) > 2 else "HTTP/1.1"
    if not method.isascii() or not method:
        raise BadRequest("bad method")

    # absolute-form（如代理式请求）转 origin-form
    if "://" in target and not target.startswith("/"):
        u = urllib.parse.urlsplit(target)
        target = urllib.parse.urlunsplit(("", "", u.path or "/", u.query, ""))
    if not target.startswith("/"):
        raise BadRequest("bad target")
    if len(target) > TARGET_LIMIT:
        raise BadRequest("target too long")

    headers = []
    for ln in lines[1:]:
        if not ln:
            break
        if ln[0] in " \t":
            continue  # 丢弃废弃的行折叠
        if ":" not in ln:
            continue
        k, v = ln.split(":", 1)
        k = k.strip()
        if not k:
            continue
        headers.append((k, v.strip()))

    ka = version.upper() == "HTTP/1.1"
    conn_hdr = hget(headers, "connection")
    if conn_hdr is not None:
        lc = conn_hdr.lower()
        if "close" in lc:
            ka = False
        elif "keep-alive" in lc:
            ka = True

    # 客户端可能带 Expect: 100-continue 在等我们放行 body
    expect = hget(headers, "expect")
    if expect is not None and expect.lower() == "100-continue":
        try:
            sock.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
        except OSError:
            return None

    # 头已经收齐：读 body 的时间放宽（对齐 Windows 版 BODY_READ_TIMEOUT）
    sock.settimeout(BODY_TIMEOUT)

    body = b""
    te = hget(headers, "transfer-encoding")
    if te is not None and "chunked" in te.lower():
        body = read_chunked(rf)
    else:
        cl = hget(headers, "content-length")
        if cl is not None:
            try:
                n = int(cl.strip())
            except ValueError:
                raise BadRequest("bad content-length")
            if n < 0:
                raise BadRequest("bad content-length")
            if n > BODY_MAX:
                raise TooLarge()
            if n:
                body = rf.read(n)
                if body is None or len(body) < n:
                    return None

    return Req(method, target, headers, body, ka)


# ---------------------------------------------------------------- 统计

def _empty_day(date_s):
    return {
        "date": date_s,
        "requests": 0,
        "errors": 0,
        "upstream_fail": 0,
        "bytes_in": 0,
        "bytes_out": 0,
        "ttft_last_ms": 0.0,
        "ttft_sum_ms": 0.0,
        "ttft_n": 0,
        "dur_sum_ms": 0.0,
        "by_status": {},
    }


class Stats:
    def __init__(self, state_dir):
        self.lock = threading.Lock()
        self.state_dir = state_dir
        self.day = datetime.date.today().isoformat()
        self.cur = _empty_day(self.day)
        self.total = {"requests": 0, "errors": 0, "upstream_fail": 0,
                      "bytes_in": 0, "bytes_out": 0}
        self._dirty = False
        self._load_today()
        self._stop = threading.Event()
        t = threading.Thread(target=self._loop, name="ocwb-stats", daemon=True)
        t.start()

    def _path(self, day):
        return os.path.join(self.state_dir, f"usage-{day}.json")

    def _load_today(self):
        try:
            with open(self._path(self.day), "r", encoding="utf-8") as f:
                obj = json.load(f)
            if isinstance(obj, dict) and obj.get("date") == self.day:
                base = _empty_day(self.day)
                for k in base:
                    if k in obj and isinstance(obj[k], type(base[k])):
                        base[k] = obj[k]
                self.cur = base
        except (OSError, ValueError):
            pass

    def _write(self, day, data):
        try:
            os.makedirs(self.state_dir, exist_ok=True)
            tmp = os.path.join(self.state_dir, f".usage-{day}.{os.getpid()}.tmp")
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, self._path(day))
            return True
        except OSError:
            return False

    def _roll_locked(self):
        today = datetime.date.today().isoformat()
        if today != self.day:
            self._write(self.day, self.cur)
            self.day = today
            self.cur = _empty_day(today)
            self._dirty = True

    def record(self, status, dur_ms, ttft_ms, bytes_in, bytes_out, upstream_fail=False):
        with self.lock:
            self._roll_locked()
            d = self.cur
            d["requests"] += 1
            if status is None or status >= 400:
                d["errors"] += 1
            if upstream_fail:
                d["upstream_fail"] += 1
            d["bytes_in"] += int(bytes_in)
            d["bytes_out"] += int(bytes_out)
            if ttft_ms is not None:
                d["ttft_last_ms"] = round(float(ttft_ms), 1)
                d["ttft_sum_ms"] += float(ttft_ms)
                d["ttft_n"] += 1
            d["dur_sum_ms"] += float(dur_ms)
            sk = str(status) if status is not None else "none"
            d["by_status"][sk] = d["by_status"].get(sk, 0) + 1
            self.total["requests"] += 1
            if status is None or status >= 400:
                self.total["errors"] += 1
            if upstream_fail:
                self.total["upstream_fail"] += 1
            self.total["bytes_in"] += int(bytes_in)
            self.total["bytes_out"] += int(bytes_out)
            self._dirty = True

    def flush(self, force=False):
        with self.lock:
            if self._dirty or force:
                if self._write(self.day, self.cur):
                    self._dirty = False

    def _loop(self):
        while not self._stop.wait(15.0):
            self.flush()

    def close(self):
        self._stop.set()
        self.flush(force=True)

    def snapshot(self):
        with self.lock:
            return {
                "ok": True,
                "name": APP_NAME,
                "version": APP_VERSION,
                "uptime_s": round(time.monotonic() - STARTED_AT, 1),
                "today": json.loads(json.dumps(self.cur)),
                "total": dict(self.total),
            }


STATS = None  # main() 里初始化


# ---------------------------------------------------------------- API key 捕获

_key_lock = threading.Lock()
_last_key = None


def _load_existing_key():
    global _last_key
    try:
        with open(os.path.join(STATE_DIR, "api_key"), "r", encoding="utf-8") as f:
            _last_key = f.read().strip() or None
    except OSError:
        _last_key = None


def maybe_capture_key(headers):
    """对齐 Windows 版：长度 >=20 且 oc_sk_ 开头的 Bearer key 才记，避免占位 key 冲掉真 key。"""
    global _last_key
    if NO_AUTO_KEY:
        return
    auth = hget(headers, "authorization")
    if auth is None or not auth.startswith("Bearer "):
        return
    k = auth[7:].strip()
    if len(k) < 20 or not k.startswith("oc_sk_"):
        return
    with _key_lock:
        if k == _last_key:
            return
        try:
            os.makedirs(STATE_DIR, exist_ok=True)
            tmp = os.path.join(STATE_DIR, f".api_key.{os.getpid()}.tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(k + "\n")
            os.replace(tmp, os.path.join(STATE_DIR, "api_key"))
            _last_key = k
            log(f"已捕获 API key -> {os.path.join(STATE_DIR, 'api_key')}")
        except OSError:
            # 状态目录不可写时不致命
            _last_key = k


# ---------------------------------------------------------------- 上游请求

class FirstByteTimeout(Exception):
    pass


class UpstreamNetError(Exception):
    pass


class UpstreamFailure(Exception):
    def __init__(self, code, message, etype):
        super().__init__(message)
        self.code = code
        self.message = message
        self.etype = etype


class UpstreamResponse:
    __slots__ = ("conn", "resp", "status", "reason", "headers", "net_ms", "wait_ms")

    def __init__(self, conn, resp, net_ms, wait_ms):
        self.conn = conn
        self.resp = resp
        self.status = resp.status
        self.reason = resp.reason or ""
        self.headers = resp.getheaders()
        self.net_ms = net_ms
        self.wait_ms = wait_ms

    def close(self):
        try:
            if self.resp is not None:
                self.resp.close()
        except Exception:
            pass
        try:
            if self.conn is not None:
                self.conn.close()
        except Exception:
            pass


def _new_upstream_conn():
    if UPSTREAM_PROXY:
        u = urllib.parse.urlsplit(UPSTREAM_PROXY)
        ph = u.hostname or "127.0.0.1"
        pp = u.port or (443 if u.scheme == "https" else 80)
        if UPSTREAM_SCHEME == "https":
            conn = http.client.HTTPSConnection(ph, pp, timeout=CONNECT_TIMEOUT)
        else:
            conn = http.client.HTTPConnection(ph, pp, timeout=CONNECT_TIMEOUT)
        conn.set_tunnel(UPSTREAM_HOST, UPSTREAM_PORT)
        return conn
    cls = http.client.HTTPSConnection if UPSTREAM_SCHEME == "https" else http.client.HTTPConnection
    return cls(UPSTREAM_HOST, UPSTREAM_PORT, timeout=CONNECT_TIMEOUT)


def _wire_target(target):
    try:
        target.encode("ascii")
        return target
    except UnicodeEncodeError:
        return urllib.parse.quote(target, safe="/?&=%:@!$'()*+,;~-._[]")


def request_once(method, target, headers, body, fb_ms):
    """发一次上游请求。成功返回 UpstreamResponse，失败抛 FirstByteTimeout / UpstreamNetError。"""
    t0 = time.monotonic()
    conn = _new_upstream_conn()
    try:
        conn.connect()
    except Exception as e:
        try:
            conn.close()
        except Exception:
            pass
        raise UpstreamNetError(f"connect: {e!r}")

    try:
        sock = conn.sock
        sock.settimeout(SEND_TIMEOUT)
        conn.putrequest(method, _wire_target(target), skip_accept_encoding=True)
        for k, v in headers:
            conn.putheader(k, v)
        if body:
            conn.putheader("Content-Length", str(len(body)))
        elif method.upper() in ("POST", "PUT", "PATCH"):
            conn.putheader("Content-Length", "0")
        conn.endheaders(body if body else None)
        net_ms = (time.monotonic() - t0) * 1000.0
    except Exception as e:
        try:
            conn.close()
        except Exception:
            pass
        raise UpstreamNetError(f"send: {e!r}")

    # 首字（响应头）超时：在 getresponse() 上生效
    sock.settimeout(fb_ms / 1000.0 if fb_ms > 0 else None)
    t_wait = time.monotonic()
    try:
        resp = conn.getresponse()
    except (socket.timeout, TimeoutError):
        try:
            conn.close()
        except Exception:
            pass
        raise FirstByteTimeout()
    except Exception as e:
        try:
            conn.close()
        except Exception:
            pass
        raise UpstreamNetError(f"recv_head: {e!r}")
    wait_ms = (time.monotonic() - t_wait) * 1000.0

    # 响应体读取超时放宽
    try:
        sock.settimeout(READ_TIMEOUT)
    except OSError:
        pass

    return UpstreamResponse(conn, resp, net_ms, wait_ms)


def call_upstream(method, target, headers, body):
    """带重试策略的上游调用，失败抛 UpstreamFailure(504/502)。"""
    is_post = method.upper() == "POST"
    fb_ms = first_byte_timeout_ms(method)
    fb_retried = False
    net_retried = False
    last_err = ""
    while True:
        try:
            return request_once(method, target, headers, body, fb_ms)
        except FirstByteTimeout:
            last_err = f"首字超时 {fb_ms}ms"
            if not is_post and not fb_retried:
                fb_retried = True
                log(f"首字超时 {fb_ms}ms，{method} {target} 重发一次")
                continue
            if is_post:
                log(f"首字超时 {fb_ms}ms，POST 不重发（避免重复计费） {target}")
            raise UpstreamFailure(504, "upstream did not respond in time", "proxy_timeout")
        except UpstreamNetError as e:
            last_err = str(e)
            if not net_retried:
                net_retried = True
                time.sleep(0.08)
                continue
            log(f"上游失败 {method} {target}: {last_err}")
            raise UpstreamFailure(502, "upstream unreachable", "proxy_error")


def _iter_body(up, size=STREAM_CHUNK):
    """逐块吐上游响应体（已去 chunked 编码）。对 chunked 用底层 fp 手动解码，
    避免 HTTPResponse.read(amt) 等凑满 amt 字节把 SSE 流攒住（对齐 Windows 版
    「流式读必须先 QueryDataAvailable」的教训）。"""
    resp = up.resp
    fp = resp.fp
    if fp is None:
        return
    if getattr(resp, "chunked", False):
        while True:
            line = fp.readline(HEAD_LIMIT + 1)
            if not line:
                raise IOError("上游 chunked 流提前结束")
            if len(line) > HEAD_LIMIT:
                raise IOError("上游 chunk 长度行过长")
            p = line.split(b";", 1)[0].strip()
            if not p:
                continue
            try:
                n = int(p, 16)
            except ValueError:
                raise IOError("上游 chunk 长度非法")
            if n < 0:
                raise IOError("上游 chunk 长度非法")
            if n == 0:
                while True:
                    t = fp.readline(HEAD_LIMIT + 1)
                    if not t or t in (b"\r\n", b"\n"):
                        return
            left = n
            while left > 0:
                data = fp.read1(min(left, size))
                if not data:
                    raise IOError("上游 chunk 数据提前结束")
                left -= len(data)
                yield data
            fp.readline(8)  # chunk 结尾 CRLF
    else:
        remaining = getattr(resp, "length", None)
        while True:
            if remaining is not None:
                if remaining <= 0:
                    return
                want = min(size, remaining)
            else:
                want = size
            data = fp.read1(want)
            if not data:
                if remaining is not None and remaining > 0:
                    raise IOError("上游响应体提前结束")
                return
            if remaining is not None:
                remaining -= len(data)
            yield data


# ---------------------------------------------------------------- 响应输出

HOP_REQ = {
    "host", "connection", "content-length", "accept-encoding",
    "transfer-encoding", "keep-alive", "proxy-connection", "te",
    "trailer", "upgrade", "expect", "proxy-authorization",
    "proxy-authenticate",
}

HOP_RESP = {
    "transfer-encoding", "connection", "keep-alive", "te", "trailer",
    "upgrade", "proxy-authorization", "proxy-authenticate",
}


def write_simple(sock, code, reason, body, keep, ctype="application/json; charset=utf-8"):
    head = (
        f"HTTP/1.1 {code} {reason}\r\n"
        f"Content-Type: {ctype}\r\n"
        f"Content-Length: {len(body)}\r\n"
        f"Connection: {'keep-alive' if keep else 'close'}\r\n\r\n"
    )
    sock.sendall(head.encode("latin-1", "replace") + body)


def _json_body(obj):
    return json.dumps(obj, ensure_ascii=False).encode("utf-8")


def _fail_json(code, up_failure_message, etype):
    return _json_body({"error": {"message": up_failure_message, "type": etype}})


def admin_response(req):
    p = req.path.split("?", 1)[0]
    if p == "/__ocwb/health":
        return 200, _json_body({
            "ok": True, "name": APP_NAME, "version": APP_VERSION,
            "uptime_s": round(time.monotonic() - STARTED_AT, 1),
        })
    if p == "/__ocwb/stats":
        return 200, _json_body(STATS.snapshot())
    return 404, _fail_json(404, "not found", "proxy_error")


def _strip_token_prefix(path):
    """校验并剥离 /t/<token> 前缀。路径合法返回剥离后的 path；不合法返回 None。"""
    prefix = "/t/" + PATH_TOKEN
    if len(path) < len(prefix):
        return None
    if not hmac.compare_digest(path[:len(prefix)], prefix):
        return None
    rest = path[len(prefix):]
    if rest == "":
        return "/"
    if rest[0] != "/":
        return None
    return rest


# ---------------------------------------------------------------- 转发主流程

def handle_one(sock, req):
    started = time.monotonic()
    method = req.method
    method_u = method.upper()
    keep = req.keep_alive

    if method_u == "CONNECT":
        try:
            write_simple(sock, 405, http.client.responses[405],
                         _fail_json(405, "CONNECT not supported", "proxy_error"), keep)
        except OSError:
            keep = False
        STATS.record(405, (time.monotonic() - started) * 1000.0, None, len(req.body), 0)
        access_log(f"{method} {req.path} -> 405 0.0ms")
        return keep

    maybe_capture_key(req.headers)

    # 管理端点（不转发上游、不走 token 前缀）
    if req.path.startswith("/__ocwb/"):
        code, body = admin_response(req)
        try:
            write_simple(sock, code, http.client.responses.get(code, ""), body, keep)
        except OSError:
            keep = False
        STATS.record(code, (time.monotonic() - started) * 1000.0, None, len(req.body), len(body))
        access_log(f"{method} {req.path.split('?', 1)[0]} -> {code} (admin)")
        return keep

    path = req.path
    if PATH_TOKEN:
        stripped = _strip_token_prefix(path)
        if stripped is None:
            try:
                write_simple(sock, 404, http.client.responses[404],
                             _fail_json(404, "not found", "proxy_error"), keep)
            except OSError:
                keep = False
            STATS.record(404, (time.monotonic() - started) * 1000.0, None, len(req.body), 0)
            access_log(f"{method} [bad-path] -> 404")
            return keep
        path = stripped

    target = UPSTREAM_PATH + path
    if len(target) > TARGET_LIMIT:
        try:
            write_simple(sock, 414, http.client.responses[414],
                         _fail_json(414, "request target too long", "proxy_error"), keep)
        except OSError:
            keep = False
        STATS.record(414, (time.monotonic() - started) * 1000.0, None, len(req.body), 0)
        return keep

    # 头：滤 hop-by-hop，重写 UA，补 session
    fwd = []
    for k, v in req.headers:
        lk = k.lower()
        if lk in HOP_REQ or lk == "user-agent":
            continue
        fwd.append((k, v))
    fwd.append(("User-Agent", DEFAULT_USER_AGENT))
    if hget(fwd, "x-opencode-session") is None:
        fwd.append(("x-opencode-session", SESSION_ID))

    try:
        up = call_upstream(method_u, target, fwd, req.body)
    except UpstreamFailure as uf:
        body = _fail_json(uf.code, uf.message, uf.etype)
        try:
            write_simple(sock, uf.code, http.client.responses.get(uf.code, ""), body, keep)
        except OSError:
            keep = False
        dur_ms = (time.monotonic() - started) * 1000.0
        STATS.record(uf.code, dur_ms, None, len(req.body), len(body), upstream_fail=True)
        access_log(
            f"{method} {path.split('?', 1)[0]} -> {uf.code} {dur_ms:.0f}ms "
            f"({uf.etype}: {uf.message})"
        )
        return keep

    code = up.status
    reason = up.reason or http.client.responses.get(code, "")
    no_body = method_u == "HEAD" or code in (204, 304) or (100 <= code < 200)

    lines = [f"HTTP/1.1 {code}" + (f" {reason}" if reason else "")]
    for k, v in up.headers:
        lk = k.lower()
        if lk in HOP_RESP:
            continue
        if lk == "content-length" and not no_body:
            continue
        lines.append(f"{k}: {v}")
    if not no_body:
        lines.append("Transfer-Encoding: chunked")
    lines.append("Connection: keep-alive" if keep else "Connection: close")
    head = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1", "replace")

    out_bytes = 0
    ttft_ms = None
    ok_stream = True
    err_msg = ""
    try:
        sock.sendall(head)
    except OSError as e:
        ok_stream = False
        keep = False
        err_msg = f"client write error: {e!r}"

    if ok_stream and not no_body:
        it = _iter_body(up)
        while True:
            try:
                data = next(it)
            except StopIteration:
                break
            except Exception as e:
                # 上游中途断：绝不补 0 终止块，直接关连接，让客户端知道流不完整
                ok_stream = False
                keep = False
                err_msg = f"upstream read error: {e!r}"
                break
            if ttft_ms is None:
                ttft_ms = (time.monotonic() - started) * 1000.0
            try:
                sock.sendall(b"%x\r\n" % len(data) + data + b"\r\n")
            except OSError as e:
                ok_stream = False
                keep = False
                err_msg = f"client write error: {e!r}"
                break
            out_bytes += len(data)
        if ok_stream:
            try:
                sock.sendall(b"0\r\n\r\n")
            except OSError as e:
                ok_stream = False
                keep = False
                err_msg = f"client write error: {e!r}"

    up.close()
    dur_ms = (time.monotonic() - started) * 1000.0
    STATS.record(code if ok_stream else None, dur_ms, ttft_ms,
                 len(req.body), out_bytes, upstream_fail=not ok_stream)
    if err_msg:
        log(f"{method} {path.split('?', 1)[0]} -> {code} 流中断: {err_msg}")
    ttft_txt = f"ttft={ttft_ms:.0f}ms" if ttft_ms is not None else "ttft=-"
    access_log(
        f"{method} {path.split('?', 1)[0]} -> {code} {dur_ms:.0f}ms {ttft_txt} "
        f"in={len(req.body)}B out={out_bytes}B"
    )
    return keep


# ---------------------------------------------------------------- 连接处理

def serve_connection(sock, rf):
    while True:
        try:
            sock.settimeout(IDLE_TIMEOUT)
            req = read_request(sock, rf)
        except TooLarge:
            try:
                sock.sendall(
                    b"HTTP/1.1 413 Payload Too Large\r\nContent-Length: 0\r\n"
                    b"Connection: close\r\n\r\n"
                )
            except OSError:
                pass
            STATS.record(413, 0.0, None, 0, 0)
            return
        except BadRequest as e:
            body = _fail_json(400, f"bad request: {e}", "proxy_error")
            try:
                write_simple(sock, 400, http.client.responses[400], body, False)
            except OSError:
                pass
            STATS.record(400, 0.0, None, 0, len(body))
            return
        except (EOFError, OSError):
            return
        if req is None:
            return
        try:
            keep = handle_one(sock, req)
        except OSError:
            return
        if not keep:
            return


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        sock = self.request
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        try:
            rf = sock.makefile("rb")
        except OSError:
            return
        try:
            serve_connection(sock, rf)
        except Exception as e:  # 单连接异常不影响其他连接
            log(f"连接处理异常: {e!r}")
        finally:
            try:
                rf.close()
            except OSError:
                pass


class ThreadedServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 256


def _make_server(host, port):
    if ":" in host:
        class V6Server(ThreadedServer):
            address_family = socket.AF_INET6
        return V6Server((host, port), Handler)
    return ThreadedServer((host, port), Handler)


# ---------------------------------------------------------------- 入口

def main():
    global STATS
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
    except OSError as e:
        log(f"警告：状态目录 {STATE_DIR} 不可用（{e}），统计与 key 捕获将不落盘")
    STATS = Stats(STATE_DIR)
    _load_existing_key()

    try:
        server = _make_server(LISTEN_HOST, LISTEN_PORT)
    except OSError as e:
        log(f"监听 {LISTEN_HOST}:{LISTEN_PORT} 失败: {e}")
        sys.exit(1)

    try:
        threading.stack_size(512 * 1024)
    except (ValueError, RuntimeError):
        pass

    def _stop(signum, frame):
        threading.Thread(target=server.shutdown, daemon=True).start()

    try:
        signal.signal(signal.SIGTERM, _stop)
        signal.signal(signal.SIGINT, _stop)
    except ValueError:
        pass  # 非主线程（测试环境）时不装信号

    log(
        f"{APP_NAME} {APP_VERSION} 启动：监听 {LISTEN_HOST}:{LISTEN_PORT} "
        f"-> {UPSTREAM_SCHEME}://{UPSTREAM_HOST}:{UPSTREAM_PORT}{UPSTREAM_PATH}"
        + (f" via {UPSTREAM_PROXY}" if UPSTREAM_PROXY else "")
        + (f"（路径令牌已启用）" if PATH_TOKEN else "")
    )
    try:
        server.serve_forever(poll_interval=0.5)
    finally:
        server.server_close()
        STATS.close()
        log(f"{APP_NAME} 已停止")


if __name__ == "__main__":
    main()
