"""Publish a working tunnel address for the fixed judges' link on GitHub Pages.

Two tunnels reach the same gateway. The first healthy one wins, so losing a tunnel moves the link by itself.
"""
import re
import subprocess
from pathlib import Path

import httpx

REPOSITORY = "CordieCue/tomato-ai-platform"
PUBLISHED = Path(".runtime/published-demo-url")
TUNNELS = [("tomato-judges-cloudflare.service", r"https://([a-z0-9-]+\.trycloudflare\.com)"),
           ("tomato-judges-tunnel.service", r'"address":"([a-z0-9-]+\.app\.lhr\.life)"')]


def output(*args):
    return subprocess.run(args, text=True, timeout=20, capture_output=True, check=True).stdout.strip()


def address(unit, pattern):
    """The newest address announced by the unit's current run."""
    if output("systemctl", "--user", "show", "-p", "ActiveState", "--value", unit) != "active":
        return None
    invocation = output("systemctl", "--user", "show", "-p", "InvocationID", "--value", unit)
    if not re.fullmatch(r"[0-9a-f]{32}", invocation):
        return None
    found = re.findall(pattern, output("journalctl", "--user", "_SYSTEMD_INVOCATION_ID=" + invocation, "-o", "cat",
                                       "--quiet", "--no-pager"))
    return found[-1] if found else None


def healthy(host):
    try:
        with httpx.Client(base_url=f"https://{host}", timeout=15) as client:
            page = client.get("/judges.html")
            return client.get("/healthz").json().get("status") == "ok" and "Judge playground</title>" in page.text
    except (httpx.HTTPError, ValueError):
        return False


def main():
    for unit, pattern in TUNNELS:
        host = address(unit, pattern)
        if not host or not healthy(host):
            continue
        url = f"https://{host}/judges.html"
        if not PUBLISHED.exists() or PUBLISHED.read_text().strip() != url:
            output("gh", "api", "--method", "PATCH", f"repos/{REPOSITORY}", "-f", "homepage=" + url, "--silent")
            PUBLISHED.write_text(url)
            print("Updated judge demo address", url)
        return
    raise SystemExit("No tunnel reaches the gateway")


if __name__ == "__main__":
    main()
