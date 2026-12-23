"""Publish the active SSH tunnel address for the fixed judges' link on GitHub Pages."""
import json
import re
import subprocess
from pathlib import Path

import httpx

UNIT = "tomato-judges-tunnel.service"
REPOSITORY = "CordieCue/tomato-ai-platform"
PUBLISHED = Path(".runtime/published-demo-url")


def output(*args):
    return subprocess.check_output(args, text=True, timeout=20).strip()


def main():
    invocation = output("systemctl", "--user", "show", "-p", "InvocationID", "--value", UNIT)
    if not re.fullmatch(r"[0-9a-f]{32}", invocation):
        return
    result = subprocess.run(["journalctl", "--user", "_SYSTEMD_INVOCATION_ID=" + invocation, "-o", "cat",
                             "--grep=run.localhost.tunnel.registered", "-n", "1", "--quiet", "--no-pager"],
                            capture_output=True, text=True, timeout=10)
    if result.returncode == 1 and not result.stderr.strip():
        return  # The SSH connection has not registered an address yet.
    result.check_returncode()
    line = result.stdout.strip()
    if not line.startswith("{"):
        return
    event = json.loads(line)
    host = event["data"]["address"]
    if event["type"] != "run.localhost.tunnel.registered" or not re.fullmatch(r"[a-z0-9-]+\.app\.lhr\.life", host):
        raise ValueError("Unexpected tunnel registration")
    url = f"https://{host}/judges.html"
    if PUBLISHED.exists() and PUBLISHED.read_text().strip() == url:
        return
    with httpx.Client(base_url=f"https://{host}", timeout=15) as client:
        response = client.get("/healthz")
        response.raise_for_status()
        if response.json().get("status") != "ok":
            raise RuntimeError("Gateway unavailable")
        # Only change the locator once the new address serves this release.
        page = client.get("/judges.html")
        page.raise_for_status()
        if "<title>Tomato · Judge playground</title>" not in page.text:
            raise RuntimeError("Playground unavailable")
    output("gh", "api", "--method", "PATCH", f"repos/{REPOSITORY}", "-f", "homepage=" + url, "--silent")
    PUBLISHED.write_text(url)
    print("Updated judge demo address", url)


if __name__ == "__main__":
    main()
