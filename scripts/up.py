"""Run every Tomato service on one host and restart any that crash. Ctrl-C stops them.

python scripts/up.py              local models from providers.local.json
python scripts/up.py --no-models  hosted providers (set TOMATO_PROVIDERS and the provider keys)
"""
import argparse
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PY = sys.executable
LOGS = ROOT / ".runtime" / "logs"


def listening(port):
    with socket.socket() as s:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", port)) == 0


def services(args):
    redis = shutil.which("redis-server") or str(Path(PY).parent / "redis-server")
    web = [PY, "-m", "uvicorn", "--no-access-log", "--log-level", "warning"]
    if not os.getenv("TOMATO_REDIS_URL"):
        yield "redis", 6389, [redis, "--bind", "127.0.0.1", "--port", "6389", "--dir", str(ROOT / ".runtime/data"),
                              "--appendonly", "yes"]
    if not args.no_models:
        yield "llama", 11435, [PY, "inference/local.py", "llama"]
        yield "ollama", 11436, [PY, "inference/local.py", "ollama"]
    yield "control", 8732, [*web, "tomato.control:app", "--port", "8732"]
    yield "agent", 8733, [*web, "tomato.agent:app", "--port", "8733"]
    yield "traces", None, [PY, "-m", "tomato.tracing"]
    yield "evals", None, [PY, "-m", "tomato.evals"]
    yield "gateway", args.port, [*web, "tomato.gateway:app", "--host", args.host, "--port", str(args.port),
                                 "--workers", str(args.workers), "--timeout-graceful-shutdown", "20"]


def start(name, command):
    with (LOGS / f"{name}.log").open("ab") as log:
        return subprocess.Popen(command, cwd=ROOT, stdout=log, stderr=log, start_new_session=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--no-models", action="store_true")
    parser.add_argument("--host", default="127.0.0.1", help="use 0.0.0.0 only behind TLS")
    parser.add_argument("--port", type=int, default=8731)
    parser.add_argument("--workers", type=int, default=1)
    args = parser.parse_args()
    for folder in (LOGS, ROOT / ".runtime/data"):
        folder.mkdir(parents=True, exist_ok=True)
    os.chdir(ROOT)
    subprocess.run([PY, "-m", "tomato.setup"], check=True)
    if not Path(os.getenv("TOMATO_ENCODER_DIR", ".runtime/encoder"), "model_quantized.onnx").exists():
        subprocess.run([PY, "scripts/encoder.py"], check=True)

    running, signalled = {}, []
    for received in (signal.SIGINT, signal.SIGTERM):
        signal.signal(received, lambda *_: signalled.append(1))
    try:
        for name, port, command in services(args):
            if port and listening(port):
                print(f"{name:8} already listening on {port}")
                continue
            running[name] = (start(name, command), command)
            print(f"{name:8} started" + (f" on {port}" if port else ""))
            if name == "redis":
                time.sleep(0.5)
        for _ in range(120):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{args.port}/healthz", timeout=1) as reply:  # noqa: S310
                    print("ready", reply.read().decode(), f"\nopen  http://127.0.0.1:{args.port}", flush=True)
                    break
            except OSError:
                time.sleep(0.5)
        while not signalled:
            time.sleep(1)
            for name, (process, command) in list(running.items()):
                if process.poll() is not None and not signalled:
                    print(f"{name} exited with {process.returncode}, restarting. See .runtime/logs/{name}.log", flush=True)
                    time.sleep(1)
                    running[name] = (start(name, command), command)
    finally:
        for process, _ in reversed(list(running.values())):
            if process.poll() is None:
                process.terminate()
        for process, _ in running.values():
            try:
                process.wait(20)
            except subprocess.TimeoutExpired:
                process.kill()


if __name__ == "__main__":
    main()
