#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ocwb-proxy 本地端到端自测：不需要真 key、不需要外网。

起一个假的 HTTP 上游（模拟 opencode.ai 的若干响应形态），再起真实代理子进程，
把网关上必须靠谱的行为逐条验掉：路径拼接、头改写、key 捕获、流式按块到达、
首字超时重发（GET）/不重发（POST）、502/504/413/400、keep-alive、HEAD/204、
chunked 请求体、上游中断不补终止块、路径令牌、管理端点。

用法：python3 selftest.py        （Windows / Linux 都可以）
"""

import http.client
import http.server
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse

HERE = os.path.dirname(os.path.abspath(__file__))
PROXY_PY = os.path.join(HERE, "ocwb-proxy.py")


# ---------------------------------------------------------------- 假上游

LOCK = threading.Lock()
STATE = {"records": [], "slow_get": 0, "slow_post": 0}


class FakeUpstream(http.server.ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def handle_error(self, request, client_address):
        # 客户端（代理）超时后主动断开，这边写入会 BrokenPipe：预期的，不刷屏
        pass


class FakeHandler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _read_body(self):
        cl = self.headers.get("Content-Length")
        if cl:
            try:
                return self.rfile.read(int(cl))
            except OSError:
                return b""
        return b""

    def _record(self, body):
        with LOCK:
            STATE["records"].append({
                "method": self.command,
                "path": self.path,
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "body": body,
            })

    def _send_json(self, code, obj):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            try:
                self.wfile.write(data)
            except OSError:
                pass

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        self._record(b"")
        if path == "/inference/go/openai/v1/models":
            self._send_json(200, {"data": [{"id": "test-model"}]})
        elif path == "/inference/go/openai/v1/test/slow-get":
            with LOCK:
                STATE["slow_get"] += 1
                n = STATE["slow_get"]
            if n == 1:
                time.sleep(1.5)  # 让代理的 600ms 首字超时先触发
            self._send_json(200, {"ok": True, "attempt": n})
        elif path == "/inference/go/openai/v1/test/204":
            self.send_response(204)
            self.end_headers()
        elif path == "/inference/go/openai/v1/test/broken":
            # 声明 chunked，发一块后直接断开、不写 0 终止块
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            try:
                self.wfile.write(b"8\r\ndata: x\n\r\n")
                self.wfile.flush()
            except OSError:
                pass
            self.close_connection = True
        else:
            self._send_json(404, {"error": "not found", "path": path})

    def do_HEAD(self):
        path = urllib.parse.urlsplit(self.path).path
        self._record(b"")
        if path == "/inference/go/openai/v1/test/head":
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", "9")
            self.end_headers()
        else:
            self._send_json(200, {"ok": True})

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        body = self._read_body()
        self._record(body)
        if path == "/inference/go/openai/v1/chat/completions":
            chunks = [
                b'data: {"choices":[{"delta":{"content":"A"}}]}\n\n',
                b'data: {"choices":[{"delta":{"content":"B"}}]}\n\n',
                b'data: {"choices":[{"delta":{"content":"C"}}]}\n\ndata: [DONE]\n\n',
            ]
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("X-Fake", "1")
            self.end_headers()
            try:
                for c in chunks:
                    self.wfile.write(b"%x\r\n" % len(c) + c + b"\r\n")
                    self.wfile.flush()
                    time.sleep(0.15)
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
            except OSError:
                pass
        elif path == "/inference/go/openai/v1/test/slow-post":
            with LOCK:
                STATE["slow_post"] += 1
                n = STATE["slow_post"]
            time.sleep(1.5)
            self._send_json(200, {"attempt": n})
        elif path == "/inference/go/openai/v1/test/echo":
            self._send_json(200, {
                "len": len(body),
                "path": self.path,
                "ua": self.headers.get("User-Agent"),
                "sess": self.headers.get("x-opencode-session"),
            })
        else:
            self._send_json(200, {"echo": len(body)})


# ---------------------------------------------------------------- 工具

def pick_free_port():
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def health_ok(port):
    try:
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=0.3)
        c.request("GET", "/__ocwb/health")
        r = c.getresponse()
        r.read()
        c.close()
        return r.status == 200
    except Exception:
        return False


def start_proxy(port, upstream_port, state_dir, extra=None):
    env = os.environ.copy()
    env.update({
        "OCWB_LISTEN_HOST": "127.0.0.1",
        "OCWB_LISTEN_PORT": str(port),
        "OCWB_UPSTREAM_SCHEME": "http",
        "OCWB_UPSTREAM_HOST": "127.0.0.1",
        "OCWB_UPSTREAM_PORT": str(upstream_port),
        "OCWB_UPSTREAM_PATH": "/inference/go",
        "OCWB_FIRST_BYTE_MS": "600",
        "OCWB_STATE_DIR": state_dir,
    })
    if extra:
        env.update(extra)
    p = subprocess.Popen(
        [sys.executable, "-u", PROXY_PY],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    )
    deadline = time.time() + 8
    while time.time() < deadline:
        if p.poll() is not None:
            out, err = p.communicate()
            raise RuntimeError("代理提前退出:\n" + err.decode("utf-8", "replace"))
        if health_ok(port):
            return p
        time.sleep(0.05)
    p.kill()
    out, err = p.communicate()
    raise RuntimeError("代理未就绪:\n" + err.decode("utf-8", "replace"))


def stop_proxy(p):
    if p.poll() is None:
        p.terminate()
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait(timeout=5)
    try:
        p.stdout.close()
        p.stderr.close()
    except Exception:
        pass


def http_json(port, method, path, headers=None, body=None, timeout=10):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    hdrs = dict(headers or {})
    if body is not None and isinstance(body, (bytes, str)):
        hdrs.setdefault("Content-Length", str(len(body)))
    c.request(method, path, body=body, headers=hdrs)
    r = c.getresponse()
    data = r.read()
    st = r.status
    hs = {k.lower(): v for k, v in r.getheaders()}
    c.close()
    return st, hs, data


def raw_exchange(port, payload, timeout=6.0):
    """裸 socket 发请求，返回 (时间戳分块列表, 全部字节)。"""
    s = socket.create_connection(("127.0.0.1", port), timeout=timeout)
    t0 = time.monotonic()
    s.sendall(payload)
    chunks = []
    s.settimeout(timeout)
    while True:
        try:
            d = s.recv(4096)
        except socket.timeout:
            break
        if not d:
            break
        chunks.append((time.monotonic() - t0, d))
    s.close()
    return chunks, b"".join(d for _, d in chunks)


def decode_chunked(data):
    out = bytearray()
    i = 0
    while True:
        j = data.find(b"\r\n", i)
        if j < 0:
            raise ValueError("缺 chunk 长度行")
        n = int(data[i:j].split(b";", 1)[0], 16)
        i = j + 2
        if n == 0:
            return bytes(out)
        out += data[i:i + n]
        i += n + 2


def last_record():
    with LOCK:
        return dict(STATE["records"][-1])


# ---------------------------------------------------------------- 用例

def main():
    base = os.path.join("E:/test/tmp") if os.path.isdir("E:/test/tmp") else None
    tmp_root = tempfile.mkdtemp(prefix="ocwb-linux-selftest-", dir=base)
    print("临时目录:", tmp_root)

    mock_port = pick_free_port()
    mock = FakeUpstream(("127.0.0.1", mock_port), FakeHandler)
    threading.Thread(target=mock.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True).start()

    procs = []
    failed = []
    passed = [0]

    def check(name, cond, detail=""):
        if cond:
            passed[0] += 1
            print("PASS ", name)
        else:
            failed.append((name, detail))
            print("FAIL ", name, "|", detail)

    try:
        state_a = os.path.join(tmp_root, "a")
        port_a = pick_free_port()
        a = start_proxy(port_a, mock_port, state_a)
        procs.append(a)

        # ---- T1 基础 GET + 头改写 + key 捕获
        key = "oc_sk_" + "Ab3dEf6hIj9kLm2nOp5qRs8tUv0wXy1z"
        st, hs, data = http_json(
            port_a, "GET", "/openai/v1/models",
            headers={"Authorization": "Bearer " + key, "X-Custom-Test": "yes"},
        )
        rec = last_record()
        check("T1.1 GET 200 且 body 来自上游",
              st == 200 and json.loads(data)["data"][0]["id"] == "test-model",
              f"st={st} data={data[:80]!r}")
        check("T1.2 上游路径拼接 /inference/go + 原路径",
              rec["path"] == "/inference/go/openai/v1/models", rec["path"])
        check("T1.3 User-Agent 重写",
              rec["headers"].get("user-agent") == "my-coding-agent/1.0",
              rec["headers"].get("user-agent"))
        check("T1.4 缺省补 x-opencode-session",
              rec["headers"].get("x-opencode-session") == "ses_workbuddy_local_001",
              rec["headers"].get("x-opencode-session"))
        check("T1.5 Authorization 透传",
              rec["headers"].get("authorization") == "Bearer " + key)
        check("T1.6 普通自定义头透传",
              rec["headers"].get("x-custom-test") == "yes")
        check("T1.7 未向上游发 Accept-Encoding",
              "accept-encoding" not in rec["headers"], rec["headers"].get("accept-encoding"))
        kp = os.path.join(state_a, "api_key")
        ok_key = os.path.isfile(kp) and open(kp, encoding="utf-8").read().strip() == key
        check("T1.8 oc_sk_ key 已落盘 api_key", ok_key, kp)
        check("T1.9 响应头 X-Custom 无关头不串，Transfer-Encoding 由代理重发",
              hs.get("transfer-encoding") == "chunked", hs)

        # 占位短 key 不能冲掉真 key
        http_json(port_a, "GET", "/openai/v1/models",
                  headers={"Authorization": "Bearer oc_sk_short"})
        ok_key = open(kp, encoding="utf-8").read().strip() == key
        check("T1.10 短 key 不覆盖已捕获的真 key", ok_key)

        # ---- T2 流式转发：边到边发
        payload = (b"POST /openai/v1/chat/completions HTTP/1.1\r\n"
                   b"Host: 127.0.0.1\r\nContent-Type: application/json\r\n"
                   b"Content-Length: 12\r\nConnection: close\r\n\r\n"
                   b'{"stream":1}')
        chunks, raw = raw_exchange(port_a, payload)
        hdr_end = raw.find(b"\r\n\r\n")
        body_raw = raw[hdr_end + 4:]
        text = decode_chunked(body_raw).decode("utf-8", "replace")
        # 首块到达时刻：累计字节首次越过响应头
        acc = 0
        t_first = None
        for t, d in chunks:
            acc += len(d)
            if acc > hdr_end + 4:
                t_first = t
                break
        t_last = chunks[-1][0]
        check("T2.1 流式 SSE 三块内容完整",
              "content\":\"A" in text and "content\":\"B" in text
              and "content\":\"C" in text and "[DONE]" in text, text[:120])
        check("T2.2 首块边到边发（不被攒包）",
              t_first is not None and t_first < 0.35, f"t_first={t_first}")
        check("T2.3 后续块按节奏到达",
              t_last - (t_first or 0) >= 0.2, f"t_first={t_first} t_last={t_last}")
        check("T2.4 分块到达次数 >= 2", len(chunks) >= 2, f"len={len(chunks)}")
        check("T2.5 响应头透传（Content-Type / X-Fake）",
              b"text/event-stream" in raw[:hdr_end] and b"X-Fake: 1" in raw[:hdr_end],
              raw[:hdr_end][:200])

        # ---- T3 GET 首字超时 -> 重发一次成功
        with LOCK:
            STATE["slow_get"] = 0
        t0 = time.monotonic()
        st, _, data = http_json(port_a, "GET", "/openai/v1/test/slow-get", timeout=10)
        el = time.monotonic() - t0
        time.sleep(0.1)
        with LOCK:
            n_get = STATE["slow_get"]
        check("T3.1 GET 首字超时后重发成功 200",
              st == 200 and json.loads(data).get("attempt") == 2, f"st={st} data={data!r}")
        check("T3.2 上游恰好收到 2 次（第一次超时 + 一次重发）", n_get == 2, f"n={n_get}")
        check("T3.3 没有干等第一次慢响应（<1.2s）", el < 1.2, f"elapsed={el:.2f}s")

        # ---- T4 POST 首字超时 -> 不重发，504
        with LOCK:
            STATE["slow_post"] = 0
        t0 = time.monotonic()
        st, hs, data = http_json(port_a, "POST", "/openai/v1/test/slow-post",
                                 body=b'{"x":1}', timeout=10)
        el = time.monotonic() - t0
        obj = json.loads(data)
        check("T4.1 POST 首字超时返回 504 + proxy_timeout",
              st == 504 and obj.get("error", {}).get("type") == "proxy_timeout",
              f"st={st} data={data!r}")
        check("T4.2 POST 超时不重发（上游只收到 1 次）",
              STATE["slow_post"] == 1, f"n={STATE['slow_post']}")
        check("T4.3 600ms 超时及时返回（<1.2s）", el < 1.2, f"elapsed={el:.2f}s")
        time.sleep(1.2)
        check("T4.4 等 1.2s 后上游仍只收到 1 次（确认无延迟重发）",
              STATE["slow_post"] == 1, f"n={STATE['slow_post']}")

        # ---- T7 keep-alive：同一连接连发两个请求
        try:
            c = http.client.HTTPConnection("127.0.0.1", port_a, timeout=10)
            c.request("GET", "/openai/v1/models")
            r1 = c.getresponse(); r1.read()
            c.request("GET", "/openai/v1/models")
            r2 = c.getresponse(); r2.read()
            ka_ok = r1.status == 200 and r2.status == 200
            c.close()
        except Exception as e:
            ka_ok = False
            r1 = r2 = None
            ka_err = repr(e)
        check("T7 keep-alive 同连接两次请求都 200", ka_ok,
              "" if ka_ok else (ka_err if not ka_ok else ""))

        # ---- T8 HEAD
        st, hs, data = http_json(port_a, "HEAD", "/openai/v1/test/head")
        check("T8.1 HEAD 200 且无 body", st == 200 and data == b"", f"st={st} len={len(data)}")
        check("T8.2 HEAD 保留上游 Content-Length 且不加 Transfer-Encoding",
              hs.get("content-length") == "9" and "transfer-encoding" not in hs,
              f"cl={hs.get('content-length')} te={hs.get('transfer-encoding')}")

        # ---- T9 204
        st, hs, data = http_json(port_a, "GET", "/openai/v1/test/204")
        check("T9 204 无 body 无 Transfer-Encoding",
              st == 204 and data == b"" and "transfer-encoding" not in hs,
              f"st={st} len={len(data)} te={hs.get('transfer-encoding')}")

        # ---- T12 chunked 请求体 -> 上游收到完整 body
        def gen_body():
            yield b"hello"
            yield b" world12345"
        c = http.client.HTTPConnection("127.0.0.1", port_a, timeout=10)
        c.request("POST", "/openai/v1/test/echo", body=gen_body())
        r = c.getresponse()
        echo = json.loads(r.read())
        c.close()
        check("T12 chunked 请求体完整转发（解块后 16 字节）",
              r.status == 200 and echo.get("len") == 16, f"echo={echo}")
        rec = last_record()
        check("T12.2 上游收到的是普通 body（含 UA/session）",
              rec["body"] == b"hello world12345" and rec["headers"].get("user-agent") == "my-coding-agent/1.0",
              f"body={rec['body']!r}")

        # ---- T13 上游中途断: 不补 0 终止块，客户端能感知不完整
        chunks, raw = raw_exchange(
            port_a,
            b"GET /openai/v1/test/broken HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n",
        )
        check("T13.1 已收到部分内容", b"data: x" in raw, raw[-80:])
        check("T13.2 不伪造 0 终止块（连接直接断）", not raw.endswith(b"0\r\n\r\n"), raw[-20:])

        # ---- T11 管理端点
        st, _, data = http_json(port_a, "GET", "/__ocwb/health")
        obj = json.loads(data)
        check("T11.1 /__ocwb/health 200", st == 200 and obj.get("ok") is True, data)
        st, _, data = http_json(port_a, "GET", "/__ocwb/stats")
        obj = json.loads(data)
        check("T11.2 /__ocwb/stats 累计计数 > 0",
              st == 200 and obj.get("today", {}).get("requests", 0) > 5
              and obj.get("today", {}).get("by_status", {}).get("200", 0) > 0
              and obj.get("today", {}).get("upstream_fail", 0) >= 2,
              data[:300])
        st, _, data = http_json(port_a, "GET", "/__ocwb/nope")
        check("T11.3 未知管理路径 404", st == 404, f"st={st}")

        # ---- T5 上游不可达 502 / T6 413
        dead_port = pick_free_port()  # 拿到的端口没人监听
        state_b = os.path.join(tmp_root, "b")
        port_b = pick_free_port()
        b = start_proxy(port_b, dead_port, state_b, extra={"OCWB_BODY_MAX": "1024"})
        procs.append(b)

        st, hs, data = http_json(port_b, "GET", "/openai/v1/models", timeout=10)
        obj = json.loads(data)
        check("T5.1 上游不可达返回 502 + proxy_error",
              st == 502 and obj.get("error", {}).get("type") == "proxy_error",
              f"st={st} data={data!r}")

        _, raw = raw_exchange(
            port_b,
            b"POST /openai/v1/chat/completions HTTP/1.1\r\nHost: x\r\n"
            b"Content-Length: 5000\r\n\r\n",
        )
        check("T6 请求体超限返回 413",
              raw.startswith(b"HTTP/1.1 413"), raw[:60])

        # ---- T10 路径令牌
        state_c = os.path.join(tmp_root, "c")
        port_c = pick_free_port()
        cproc = start_proxy(port_c, mock_port, state_c, extra={"OCWB_PATH_TOKEN": "secret123"})
        procs.append(cproc)
        st1, _, _ = http_json(port_c, "GET", "/openai/v1/models")
        st2, _, _ = http_json(port_c, "GET", "/t/wrong/openai/v1/models")
        st3, _, d3 = http_json(port_c, "GET", "/t/secret123/openai/v1/models")
        rec = last_record()
        check("T10.1 无令牌 404", st1 == 404, f"st={st1}")
        check("T10.2 错令牌 404", st2 == 404, f"st={st2}")
        check("T10.3 正确令牌 200 且前缀被剥掉",
              st3 == 200 and rec["path"] == "/inference/go/openai/v1/models",
              f"st={st3} path={rec['path']}")
        st4, _, _ = http_json(port_c, "GET", "/__ocwb/health")
        check("T10.4 管理端点不受令牌限制", st4 == 200, f"st={st4}")

        # ---- T14 并发：40 线程 × (2 GET + 1 流式)
        errs = []

        def worker(i):
            try:
                for _ in range(2):
                    stx, _, _ = http_json(port_a, "GET", "/openai/v1/models",
                                          headers={"Authorization": "Bearer " + key})
                    if stx != 200:
                        errs.append(f"GET {stx}")
                cc = http.client.HTTPConnection("127.0.0.1", port_a, timeout=10)
                cc.request("POST", "/openai/v1/chat/completions",
                           body=b'{"stream":true}')
                rr = cc.getresponse()
                bb = rr.read()
                cc.close()
                if rr.status != 200 or b"[DONE]" not in bb:
                    errs.append(f"stream {rr.status}")
            except Exception as e:
                errs.append(repr(e))

        ts = [threading.Thread(target=worker, args=(i,)) for i in range(40)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(20)
        check("T14 40 并发 × (2 GET + 1 流式) 无错误",
              not errs and all(not t.is_alive() for t in ts), str(errs[:5]))

    except Exception as e:
        import traceback
        traceback.print_exc()
        failed.append(("EXCEPTION", repr(e)))
    finally:
        for p in procs:
            stop_proxy(p)
        try:
            mock.shutdown()
            mock.server_close()
        except Exception:
            pass
        shutil.rmtree(tmp_root, ignore_errors=True)

    print()
    print(f"结果：{passed[0]} 项通过，{len(failed)} 项失败")
    for name, detail in failed:
        print("  FAIL:", name, "|", detail)
    return 0 if not failed else 1


if __name__ == "__main__":
    sys.exit(main())
