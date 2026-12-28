"""Local loopback TLS stub + HTTPS CONNECT proxy for offline verification (no external calls)."""
import os, json, socket, ssl, threading, subprocess, time
from pathlib import Path

D = Path("/tmp/agy-v2-offline")
subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", str(D/"key.pem"),
                "-out", str(D/"cert.pem"), "-days", "2", "-subj", "/CN=127.0.0.1"], check=True, capture_output=True)

TLS_PORT = 18443
HTTPS_PROXY_PORT = 18446

log_lock = threading.Lock()
events = []  # list of dicts {type: 'acl'|'stream'|'stream_closed_early', ts, body, headers, ...}
# mode control
mode_lock = threading.Lock()
srv_mode = {"stream_behavior": "normal"}  # 'normal' | 'hang_after_chunk'

sse_ok = (
    'data: {"response":{"candidates":[{"content":{"role":"model","parts":[{"text":"OK_FINE"}]},"finishReason":"STOP"}],"usageMetadata":{"promptTokenCount":5,"candidatesTokenCount":2},"responseId":"r1","modelVersion":"gemini-3.1-pro-low"},"traceId":"t"}\n\n'
).encode()

def record(ev):
    with log_lock:
        events.append(ev)
    if ev.get("type", "").startswith("stream_peer"):
        with (D / "peer_events.log").open("a") as f:
            f.write(json.dumps(ev) + "\n")

def save_events():
    with log_lock:
        (D / "events.json").write_text(json.dumps(events))
        events.clear()

def handle_tls_conn(raw):
    try:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(D/"cert.pem"), str(D/"key.pem"))
        ss = ctx.wrap_socket(raw, server_side=True)
        ss.settimeout(20)
        while True:
            buf = b""
            while b"\r\n\r\n" not in buf:
                c = ss.recv(65536)
                if not c: return
                buf += c
            head, rest = buf.split(b"\r\n\r\n", 1)
            lines = head.decode("latin1").split("\r\n")
            req_line = lines[0]
            cl = 0
            for l in lines[1:]:
                if l.lower().startswith("content-length:"):
                    cl = int(l.split(":", 1)[1])
            while len(rest) < cl:
                rest += ss.recv(65536)
            body = rest[:cl]
            bj = json.loads(body or b"{}")
            ts = time.monotonic()
            if os.environ.get("AGY_TEST_RECOVERY"):
                from recovery_check import handle_attempt
                if handle_attempt(ss, req_line, bj, lines):
                    return
            if ":writeTrajectoryAcls" in req_line:
                record({"type": "acl", "ts": ts, "body": bj, "headers": lines[1:]})
                # tiny delay to force concurrent ACL overlap if lock missing
                time.sleep(0.08)
                rb = b'{"writeStatus":"WRITE_STATUS_OK"}'
                ss.sendall(f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(rb)}\r\nConnection: keep-alive\r\n\r\n".encode() + rb)
            else:
                record({"type": "stream", "ts": ts, "body": bj, "headers": lines[1:]})
                try:
                    beh = (D / "mode.txt").read_text().strip()
                except Exception:
                    beh = "normal"
                if beh in ("hang_after_chunk", "drip_stream"):
                    hdr = b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n"
                    ss.sendall(hdr)
                    t0 = time.monotonic()
                    try:
                        # Send a tiny SSE text fragment every 100ms for 30s
                        frag = b'data: {"response":{"candidates":[{"content":{"role":"model","parts":[{"text":"hello world "}]},"finishReason":null}],"responseId":"r1","modelVersion":"gemini-3.1-pro-low"},"traceId":"t"}\n\n'
                        for _ in range(300):
                            ss.sendall(f"{len(frag):x}\r\n".encode() + frag + b"\r\n")
                            time.sleep(0.1)
                        record({"type": "stream_peer_not_closed_timeout", "ts": time.monotonic(), "delta_ms": (time.monotonic()-t0)*1000})
                        return
                    except (OSError, ssl.SSLError) as ex:
                        record({"type": "stream_peer_closed", "ts": time.monotonic(), "delta_ms": (time.monotonic()-t0)*1000, "exc": str(ex)[:80]})
                        return
                else:
                    hdr = f"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {len(sse_ok)}\r\nConnection: keep-alive\r\n\r\n".encode()
                    ss.sendall(hdr + sse_ok)
    except Exception:
        pass
    finally:
        try: raw.close()
        except: pass

def tls_server_loop():
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", TLS_PORT))
    s.listen(100)
    while True:
        c, _ = s.accept()
        threading.Thread(target=handle_tls_conn, args=(c,), daemon=True).start()

import select
def handle_https_proxy_client(c):
    try:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(str(D/"cert.pem"), str(D/"key.pem"))
        ts = ctx.wrap_socket(c, server_side=True)
        ts.settimeout(10)
        buf = b""
        while b"\r\n\r\n" not in buf:
            ch = ts.recv(4096)
            if not ch: return
            buf += ch
        first = buf.split(b"\r\n\r\n", 1)[0].decode("latin1").split("\r\n")[0]
        parts = first.split(" ")
        if parts[0].upper() != "CONNECT":
            ts.sendall(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
            return
        target = parts[1]
        # Connect to local TLS stub regardless of hostname target (test tunneling locally)
        up = socket.create_connection(("127.0.0.1", TLS_PORT), timeout=10)
        ts.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        ts.setblocking(False); up.setblocking(False)
        socks = [ts, up]
        while True:
            r, _, _ = select.select(socks, [], [], 30)
            if not r: break
            for s in r:
                data = s.recv(65536)
                if not data: return
                dst = up if s is ts else ts
                dst.setblocking(True); dst.sendall(data); dst.setblocking(False)
    except Exception:
        pass
    finally:
        try: c.close()
        except: pass

def https_proxy_loop():
    s = socket.socket()
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.bind(("127.0.0.1", HTTPS_PROXY_PORT))
    s.listen(50)
    while True:
        c, _ = s.accept()
        threading.Thread(target=handle_https_proxy_client, args=(c,), daemon=True).start()

threading.Thread(target=tls_server_loop, daemon=True).start()
threading.Thread(target=https_proxy_loop, daemon=True).start()
print("offline stub servers ready", flush=True)
import signal
def on_sig(*a):
    save_events()
    raise SystemExit(0)
signal.signal(signal.SIGTERM, on_sig)
signal.signal(signal.SIGINT, on_sig)
while True:
    time.sleep(1)
