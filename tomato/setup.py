"""Generate a local service secret once. Never print credentials in logs."""
import os
import secrets
from pathlib import Path

if __name__ == "__main__":
    env = Path(".env")
    if all(os.getenv(key) for key in ("TOMATO_ADMIN_TOKEN", "TOMATO_INTERNAL_TOKEN")):
        print("Using tokens from the environment")
    elif not env.exists():
        fd = os.open(env, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as out:
            for key in ("TOMATO_ADMIN_TOKEN", "TOMATO_INTERNAL_TOKEN"):
                print(f"{key}={secrets.token_urlsafe(36)}", file=out)
            print("TOMATO_EVAL_ENABLED=true\nTOMATO_TRACE_PREVIEW=true", file=out)
        print("Created .env with new admin and service tokens.")
    else:
        print("Using existing .env")
