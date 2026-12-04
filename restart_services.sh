#!/usr/bin/env bash
# Restart only this checkout's Qlib, FastAPI and Vite services, with readiness checks.
# Usage: ./restart_services.sh [--check|--help]
set -euo pipefail
PROJECT_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
if [[ "${1:-}" == "--help" ]]; then
    echo "Usage: $0 [--check|--help]"
    echo "Default: graceful restart; --check: verify current services without restarting."
    echo "Timeouts: SERVICE_STOP_TIMEOUT=90 SERVICE_START_TIMEOUT=120 (seconds)."
    exit 0
fi
exec "$PROJECT_ROOT/backend/venv/bin/python" -B - "$PROJECT_ROOT" "$@" <<'PY'
import fcntl
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request

ROOT = Path(sys.argv[1])
CHECK_ONLY = sys.argv[2:] == ['--check']
if sys.argv[2:] not in ([], ['--check']):
    sys.exit('Usage: ./restart_services.sh [--check|--help]')
BACKEND = ROOT / 'backend'
RUN = BACKEND / 'run'
RUN.mkdir(exist_ok=True)
SERVICES = [
    ('Qlib', 8001, BACKEND, 'app.qlib_server:app', '/api/qlib/runtime-status',
     Path('/tmp/qlib_server.log'), RUN / 'qlib.pid'),
    ('FastAPI', 8000, BACKEND, 'app.main:app', '/api/scheduler/status',
     Path('/tmp/fastapi_backend.log'), RUN / 'legacy.pid'),
    ('Vite', 5173, ROOT / 'frontend', 'vite', '/',
     Path('/tmp/frontend_vite.log'), RUN / 'frontend.pid'),
]
# Ignore shell proxy configuration for loopback health checks.
HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def fail(message):
    raise RuntimeError(message)


def listeners(port):
    result = subprocess.run(['lsof', '-nP', '-t', f'-iTCP:{port}', '-sTCP:LISTEN'],
                            capture_output=True, text=True)
    if result.returncode not in (0, 1) or result.stderr.strip():
        fail(f'Cannot inspect port {port}: {result.stderr.strip()}')
    return sorted(set(int(p) for p in result.stdout.split()))


def owned(pid, service):
    name, port, cwd, marker, *_ = service
    paths = subprocess.run(['lsof', '-a', '-p', str(pid), '-d', 'cwd', '-Fn'],
                           capture_output=True, text=True, check=True).stdout.splitlines()
    command = subprocess.run(['ps', '-p', str(pid), '-o', 'command='],
                             capture_output=True, text=True, check=True).stdout
    if f'n{cwd}' not in paths or marker not in command:
        fail(f'Refusing to stop PID {pid} on {port}: not this checkout\'s {name}.')


def alive(pid):
    result = subprocess.run(['ps', '-p', str(pid), '-o', 'stat='],
                            capture_output=True, text=True, check=False)
    return result.returncode == 0 and bool(result.stdout.strip()) and not result.stdout.strip().startswith('Z')


def read_url(port, path):
    with HTTP.open(f'http://127.0.0.1:{port}{path}', timeout=4) as response:
        if response.status != 200:
            fail(f'HTTP {response.status} on {port}{path}')
        return response.read()


def healthy(service):
    name, port, _, _, path, *_ = service
    data = read_url(port, path)
    if name == 'Vite':
        if b'/@vite/client' not in data:
            fail('Vite did not serve the development application')
        read_url(port, '/src/main.jsx')
    else:
        payload = json.loads(data)
        if payload.get('status') != 'RUNNING':
            fail(f'{name} runtime is not RUNNING')
        if name == 'Qlib' and (payload.get('scheduler_status') != 'RUNNING' or not payload.get('qlib_installed')):
            fail('Qlib scheduler/runtime is unavailable')
        if name == 'FastAPI':
            if not payload.get('running'):
                fail('FastAPI scheduler is stopped')
            if json.loads(read_url(port, '/api/settings/simulation')).get('simulation_mode') is not True:
                fail('Paper-only simulation safeguard is not active; use the human UI to inspect it.')


def sources():
    paths = list((BACKEND / 'app').rglob('*.py'))
    paths += [p for p in (ROOT / 'frontend' / 'src').rglob('*') if p.is_file()]
    paths += [ROOT / 'frontend' / p for p in ('index.html', 'package.json', 'package-lock.json', 'vite.config.js')]
    paths += list((BACKEND / 'models').glob('*/champion_ensemble.pkl'))
    return {str(p.relative_to(ROOT)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(paths) if p.is_file()}


def main():
    for tool in ('lsof', 'ps', 'node'):
        if not shutil.which(tool):
            fail(f'Missing required command: {tool}')
    stop_timeout = int(os.environ.get('SERVICE_STOP_TIMEOUT', '90'))
    start_timeout = int(os.environ.get('SERVICE_START_TIMEOUT', '120'))
    if min(stop_timeout, start_timeout) <= 0:
        fail('Service timeouts must be positive integers')
    if not (ROOT / 'frontend/node_modules/vite/bin/vite.js').is_file():
        fail('Vite is not installed; install frontend dependencies first.')
    # Read-only safety check. Never write trading settings or call arm/disarm APIs.
    with sqlite3.connect((BACKEND / 'market_data.db').as_uri() + '?mode=ro', uri=True) as conn:
        row = conn.execute("SELECT value FROM app_settings WHERE key='simulation_mode'").fetchone()
        if row and row[0] == 'false':
            fail('Restart blocked: simulation_mode=false. Inspect trading mode in the human UI.')
    existing = {}
    for service in SERVICES:
        pids = listeners(service[1])
        for pid in pids:
            owned(pid, service)
        existing[service[0]] = pids
    if CHECK_ONLY:
        for service in SERVICES:
            if not existing[service[0]]:
                fail(f'{service[0]} has no listener')
            healthy(service)
            print(f'OK {service[0]} :{service[1]} PID {existing[service[0]]}', flush=True)
        return
    before = sources()
    # Compile source without importing apps, spawning daemons, or writing .pyc files.
    for path in (BACKEND / 'app').rglob('*.py'):
        compile(path.read_bytes(), str(path), 'exec')
    for service in reversed(SERVICES):
        name, port, _, _, _, _, pid_file = service
        pids = existing[name]
        for pid in pids:
            owned(pid, service)  # Recheck identity immediately before signaling.
            print(f'Stopping {name} PID {pid} gracefully (SIGTERM)...', flush=True)
            try:
                os.kill(pid, 15)
            except ProcessLookupError:
                pass
        deadline = time.monotonic() + stop_timeout
        while any(alive(pid) for pid in pids) or listeners(port):
            if time.monotonic() >= deadline:
                fail(f'{name} did not stop within {stop_timeout}s; no forced kill performed. Inspect {service[5]}')
            time.sleep(0.5)
        pid_file.unlink(missing_ok=True)
    children = []
    for service in SERVICES:
        name, port, cwd, module, _, log, pid_file = service
        if name == 'Vite':
            cmd = [shutil.which('node'), str(cwd / 'node_modules/vite/bin/vite.js'),
                   '--host', '0.0.0.0', '--port', str(port), '--strictPort']
        else:
            cmd = [str(BACKEND / 'venv/bin/python'), '-B', '-m', 'uvicorn', module,
                   '--host', '0.0.0.0', '--port', str(port)]
        env = dict(os.environ, PYTHONUNBUFFERED='1', MLFLOW_ALLOW_FILE_STORE='true',
                   MLFLOW_DISABLE_AGENT_HINT='1')
        with log.open('ab') as output, open(os.devnull, 'rb') as stdin:
            output.write(f'\n--- Restart {time.strftime("%Y-%m-%d %H:%M:%S %z")} {ROOT} ---\n'.encode())
            output.flush()
            proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=stdin, stdout=output,
                                    stderr=subprocess.STDOUT, start_new_session=True)
        children.append(proc)
        pid_file.write_text(str(proc.pid) + '\n')
        deadline = time.monotonic() + start_timeout
        last_error = 'not ready'
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                fail(f'{name} exited ({proc.returncode}); inspect {log}')
            try:
                healthy(service)
                if listeners(port) != [proc.pid]:
                    fail(f'{name} listener does not match new PID {proc.pid}')
                break
            except Exception as exc:
                last_error = str(exc)
                time.sleep(1)
        else:
            fail(f'{name} readiness timeout: {last_error}; inspect {log}')
        print(f'OK {name} :{port} new PID {proc.pid} | {log}', flush=True)
    after = sources()
    if before != after:
        fail('Source/model files changed during restart; run again after edits finish.')
    for service in SERVICES:
        healthy(service)
    (RUN / 'restart_sources.json').write_text(json.dumps({
        'verified_at': time.strftime('%Y-%m-%dT%H:%M:%S%z'), 'root': str(ROOT),
        'source_sha256': after,
    }, indent=2) + '\n')
    print(f'Verified {len(after)} current source/model files; manifest: {RUN / "restart_sources.json"}')
    print('Restart complete. Frontend: http://localhost:5173 | Paper simulation verified.', flush=True)


try:
    with (RUN / 'restart.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            fail('Another restart/check is already running for this checkout.')
        main()
except (Exception, KeyboardInterrupt) as exc:
    print(f'ERROR: {exc}. Restart not declared successful; inspect logs and rerun --check.', file=sys.stderr)
    sys.exit(1)
PY
