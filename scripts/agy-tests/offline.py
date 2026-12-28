"""Run inside the candidate; config, certificate, mock and suites share loopback."""
import ast
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

TESTS = Path('/tests')
Path(os.environ['ANTHROPIC_PROXY_DATA_DIR']).mkdir(parents=True)
subprocess.run([sys.executable, TESTS / 'setup_config.py'], check=True)


def suite(filename, label, count):
    path = TESTS / filename
    tree = ast.parse(path.read_text())
    names = [ast.literal_eval(node.args[0]) for node in ast.walk(tree)
             if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
             and node.func.id == 'check']
    if len(set(names)) != count or len(names) != count:
        raise SystemExit(f'{filename}: expected {count} distinct checks, review suite')
    result = subprocess.run([sys.executable, '-u', path], timeout=120,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    print(result.stdout, flush=True)
    result.check_returncode()
    lines = result.stdout.splitlines()
    passed = [s[5:] for s in lines if s.startswith('PASS ')]
    summaries = [s for s in lines if ' RESULT:' in s]
    if (sorted(passed) != sorted(names) or any(s.startswith('FAIL') for s in lines)
            or summaries != [f'{label} RESULT: {count} passed, 0 failed']):
        raise SystemExit(f'{filename}: missing or failed assertions')


with subprocess.Popen([sys.executable, TESTS / 'mock_loopback_servers.py']) as stub:
    try:
        deadline = time.monotonic() + 15
        for port in (18443, 18446):
            while True:
                if stub.poll() is not None:
                    raise SystemExit('loopback stub exited during startup')
                try:
                    socket.create_connection(('127.0.0.1', port), timeout=1).close()
                    break
                except ConnectionRefusedError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(0.05)
        suite('p0_envelope_suite.py', 'UNIT', 17)
        suite('p1_stability_suite.py', 'P1', 9)
        if stub.poll() is not None:
            raise SystemExit('loopback stub stopped unexpectedly')
    finally:
        stub.terminate()
