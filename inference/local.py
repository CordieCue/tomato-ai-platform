"""Install pinned CPU inference dependencies, or start one loopback-only service."""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent
LOCAL = ROOT / ".local"
OLLAMA_MODELS = LOCAL / "models"
LLAMA = LOCAL / "llama-b13636" / "llama-server"
OLLAMA = LOCAL / "usr" / "bin" / "ollama"
QWEN3 = LOCAL / "qwen3.gguf"


def fetch(url: str, path: Path, digest: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    pending = path.with_name(path.name + ".partial")
    if not path.exists():
        print("Downloading", path.name, flush=True)
        subprocess.run(
            ["curl", "-fsSL", "--retry", "3", "-C", "-", "-o", pending, url],
            check=True,
        )
    candidate = path if path.exists() else pending
    with candidate.open("rb") as file:
        if hashlib.file_digest(file, "sha256").hexdigest() != digest:
            raise SystemExit(f"Checksum mismatch. Remove {candidate} and retry installation.")
    if candidate == pending:
        pending.replace(path)


def install():
    # The two model downloads are pinned to exact upstream file digests.
    fetch(
        "https://github.com/ggml-org/llama.cpp/releases/download/b13636/"
        "llama-b13636-bin-ubuntu-x64.tar.gz",
        LOCAL / "llama.tar.gz",
        "7937daae920a2a00ad0d313b2e4c1d8f9679453b7a89c507f7c93990293ac9a0",
    )
    if not LLAMA.exists():
        subprocess.run(["tar", "xzf", "llama.tar.gz"], cwd=LOCAL, check=True)
    fetch(
        "https://archive.archlinux.org/packages/o/ollama/ollama-0.40.25-1-x86_64.pkg.tar.zst",
        LOCAL / "ollama-cpu.tar.zst",
        "ea302e6869be948a5c5e68062ae63960b717ae622845c58f4a462aac58ea8e4d",
    )
    if not OLLAMA.exists():
        subprocess.run(
            ["tar", "--zstd", "-xf", "ollama-cpu.tar.zst", "usr/bin/ollama", "usr/lib/ollama"],
            cwd=LOCAL,
            check=True,
        )
    fetch(
        "https://huggingface.co/unsloth/Qwen3-1.7B-GGUF/resolve/"
        "d7f544eead698dbd1f15126ef60b45a1e1933222/Qwen3-1.7B-Q4_K_M.gguf",
        QWEN3,
        "b139949c5bd74937ad8ed8c8cf3d9ffb1e99c866c823204dc42c0d91fa181897",
    )
    source = ROOT / "qwen25.manifest.json"
    manifest = json.loads(source.read_text())
    for layer in [manifest["config"], *manifest["layers"]]:
        digest = layer["digest"]
        fetch(
            "https://registry.ollama.ai/v2/library/qwen2.5/blobs/" + digest,
            OLLAMA_MODELS / "blobs" / digest.replace(":", "-"),
            digest.removeprefix("sha256:"),
        )
    target = OLLAMA_MODELS / "manifests" / "registry.ollama.ai" / "library" / "qwen2.5" / "1.5b"
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    print("Ready. Run llama and ollama in separate processes.")


def serve_llama():
    os.execl(
        LLAMA, "llama-server", "--model", str(QWEN3), "--alias", "qwen3-1.7b",
        "--host", "127.0.0.1", "--port", "11435", "--threads", os.getenv("TOMATO_MODEL_THREADS", "4"),
        "--cors-origins", "localhost",
        "--parallel", "2", "--ctx-size", "16384", "--jinja", "--reasoning", "off",
        "--chat-template-kwargs", '{"enable_thinking":false}', "--no-ui", "--no-slots",
    )


def serve_ollama():
    os.environ.update(
        OLLAMA_HOST="127.0.0.1:11436",
        OLLAMA_MODELS=str(OLLAMA_MODELS),
        OLLAMA_NO_CLOUD="1",
        OLLAMA_CONTEXT_LENGTH="8192",
        OLLAMA_NUM_PARALLEL="2",
        OLLAMA_KEEP_ALIVE="-1",
    )
    os.execl(OLLAMA, "ollama", "serve")


if __name__ == "__main__":
    actions = {"install": install, "llama": serve_llama, "ollama": serve_ollama}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=actions)
    actions[parser.parse_args().action]()
