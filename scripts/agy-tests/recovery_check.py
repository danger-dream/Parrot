"""Isolated full HTTP failover checks. Only synthetic accounts on a loopback-only container."""
import json
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
import httpx

D = Path('/tmp/agy-v2-offline')
EVENTS = D / 'attempts'
MODEL = 'gemini-3.1-pro-low'
CASES = ('auth', 'stale', 'denied', 'quota', 'challenge', 'content', 'partial', 'silent')


def record(value):
    with EVENTS.open('a') as f:
        print(value, file=f)


def handle_attempt(sock, line, obj, headers):
    if ':streamGenerateContent' not in line:
        return False
    who = obj['project']
    case, side = who.split('-', 1)
    renewed = any(h.lower() == 'authorization: bearer offline-renewed' for h in headers)
    record(who + ('-new' if renewed else ''))
    if side == 'b' or (case == 'auth' and renewed):
        return False
    if case == 'silent':
        if not sock.recv(1):
            record('closed')
        return True
    if case == 'partial':
        data = b'data: {"response":{"candidates":[{"content":{"role":"model","parts":[{"text":"committed text"}]}}],"responseId":"r1"}}\n\n'
        sock.sendall(b'HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n' + b'%x\r\n' % len(data) + data + b'\r\n')
        time.sleep(.25)  # connection drops after output started
        return True
    code, status, reason = {
        'auth': (401, 'UNAUTHENTICATED', None),
        'stale': (401, 'UNAUTHENTICATED', None),
        'denied': (403, 'PERMISSION_DENIED', None),
        'challenge': (403, 'PERMISSION_DENIED', 'VALIDATION_REQUIRED'),
        'quota': (429, 'RESOURCE_EXHAUSTED', 'QUOTA_EXHAUSTED'),
        'content': (429, 'RESOURCE_EXHAUSTED', None),
    }[case]
    details = [{'@type': 'type.googleapis.com/google.rpc.ErrorInfo', 'domain': 'cloudcode-pa.googleapis.com', 'reason': reason}] if reason else []
    if case == 'quota':
        details.append({'@type': 'type.googleapis.com/google.rpc.RetryInfo', 'retryDelay': '120s'})
    data = json.dumps({'error': dict(code=code, status=status, message=status, details=details)}).encode()
    sock.sendall(f'HTTP/1.1 {code} Error\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: {len(data)}\r\n\r\n'.encode() + data)
    return True


class Token(BaseHTTPRequestHandler):
    def do_POST(self):
        from urllib.parse import parse_qs
        fields = parse_qs(self.rfile.read(int(self.headers['content-length'])).decode())
        assert fields['grant_type'] == ['refresh_token'] and fields['refresh_token'][0] in ('refresh-auth-a', 'refresh-stale-a')
        record('refresh')
        data = b'{"access_token":"offline-renewed","expires_in":3600}'
        self.send_response(200)
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Content-Type', 'application/json')
        self.end_headers()
        self.wfile.write(data)


def configure():
    import setup_config as base
    cfg = base.cfg
    cfg.update(channelSelection='order', oauthAccounts=[], channels=[])
    cfg['antigravityOAuth'].update(clientId='offline', clientSecret='offline', tlsFingerprint=False)
    for case in CASES:
        for side in ('a', 'b'):
            ident = case + '-' + side
            mail = ident + '@example.invalid'
            cfg['oauthAccounts'].append(dict(base.base_acc, email=mail, generationId=ident, project_id=ident,
                request_base_url='https://127.0.0.1:18443', refresh_token='refresh-' + ident, models=[MODEL],
                token_endpoint='http://127.0.0.1:18448/token'))
            cfg['channels'].append(dict(name=ident, enabled=True, protocol='openai-responses', accountEmail=mail,
                customBackend='agy-acp-cli', toolsMode='client_only', models=[dict(real=MODEL, alias='agy/'+case)]))
            if case in ('quota', 'challenge'):
                # Each API alias has independent channel IDs but references the same two OAuth accounts.
                cfg['channels'].append(dict(cfg['channels'][-1], name='other-'+ident,
                                            models=[dict(real=MODEL, alias='other/'+case)]))
    base.p.write_text(json.dumps(cfg))


def main():
    configure()
    token = HTTPServer(('127.0.0.1', 18448), Token)
    threading.Thread(target=token.serve_forever, daemon=True).start()
    stub = subprocess.Popen([sys.executable, '/tests/mock_loopback_servers.py'], stdout=subprocess.PIPE)
    assert b'ready' in stub.stdout.readline()
    with (D/'server.log').open('w') as log:
        app = subprocess.Popen([sys.executable, '-m', 'uvicorn', 'server:app', '--host', '127.0.0.1', '--port', '22131'], stdout=log, stderr=log)
    addr = ('127.0.0.1', 22131)
    for _ in range(200):
        try:
            socket.create_connection(addr, timeout=.2).close()
            break
        except OSError:
            if app.poll() is not None:
                raise RuntimeError('Parrot startup failed')
            time.sleep(.05)
    def events():
        return EVENTS.read_text().splitlines() if EVENTS.exists() else []
    with httpx.Client(base_url='http://127.0.0.1:22131', timeout=15, headers={'Authorization':'Bearer sk-offline-key-A'}) as c:
        for case in CASES:
            start = len(events())
            body = dict(model='agy/'+case, messages=[dict(role='user',content=case)], stream=case in ('partial','silent'), max_tokens=128)
            if case == 'silent':
                conn = socket.create_connection(addr)
                payload = json.dumps(body).encode()
                conn.sendall(b'POST /v1/chat/completions HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\nAuthorization: Bearer sk-offline-key-A\r\nContent-Length: %d\r\n\r\n'%len(payload)+payload)
                for _ in range(200):
                    if 'silent-a' in events(): break
                    time.sleep(.01)
                conn.close()
                for _ in range(200):
                    if 'closed' in events(): break
                    time.sleep(.01)
                assert events()[start:] == ['silent-a','closed'], events()[start:]
                print('PASS silent upstream cancelled')
                continue
            r = c.post('/v1/chat/completions', json=body)
            actual = events()[start:]
            print(case, r.status_code, actual, flush=True)
            if case == 'partial':
                assert 'committed text' in r.text and actual == ['partial-a'] and 'OK_FINE' not in r.text
            elif case == 'content':
                assert r.status_code >= 400 and actual == ['content-a']
            else:
                assert r.is_success and 'OK_FINE' in r.text
                expect = ['auth-a','refresh','auth-a-new'] if case=='auth' else [case+'-a',case+'-b']
                if case == 'stale':
                    expect = ['stale-a','refresh','stale-a-new','stale-b']
                assert actual == expect, (case,actual,expect)
                if case in ('quota','challenge'):
                    # Different user, no matching affinity. A shared account pause must still hold.
                    start = len(events())
                    body['messages'][0]['content'] += '-another'
                    body['model'] = 'other/' + case
                    second = c.post('/v1/chat/completions',json=body, headers={'Authorization':'Bearer sk-offline-key-B'})
                    assert second.is_success and events()[start:] == [case+'-b'],events()[start:]
            print('PASS',case)


if __name__ == '__main__':
    main()
