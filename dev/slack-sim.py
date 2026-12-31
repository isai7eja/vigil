"""Stand-in for Slack in dev: sends a signed Events API request to the deploy-impact api.

Nothing here talks to a real Slack workspace. The published message's channel and ts come from the
investigation's slack_message.json artifact.

    SLACK_SIGNING_SECRET=$(dev/slack-secret.sh --print) uv run python dev/slack-sim.py \
        --url http://localhost:18080 reply --channel '#team-podinfo' --thread-ts 1767225600.000100 \
        --text "Is it still leaking after the restart?"
    ... react --channel '#team-podinfo' --ts 1767225600.000100 --name +1
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.request
import uuid

from deploy_impact.slack.signature import sign


def _event(args: argparse.Namespace) -> dict[str, object]:
    if args.cmd == "reply":
        return {"type": "message", "channel": args.channel, "user": args.user, "text": args.text,
                "ts": f"{time.time():.6f}", "thread_ts": args.thread_ts}  # fmt: skip
    kind = "reaction_removed" if args.remove else "reaction_added"
    return {"type": kind, "user": args.user, "reaction": args.name,
            "item": {"type": "message", "channel": args.channel, "ts": args.ts}}  # fmt: skip


def main() -> int:
    """Parse arguments, sign the request like Slack does and print the api's answer."""
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--url", default="http://localhost:18080")
    p.add_argument("--user", default="U-DEV")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("reply", help="a reply in the thread of a published investigation")
    r.add_argument("--channel", required=True)
    r.add_argument("--thread-ts", required=True)
    r.add_argument("--text", required=True)
    e = sub.add_parser("react", help="an emoji reaction on a published investigation")
    e.add_argument("--channel", required=True)
    e.add_argument("--ts", required=True)
    e.add_argument("--name", required=True)
    e.add_argument("--remove", action="store_true")
    args = p.parse_args()
    secret = os.environ.get("SLACK_SIGNING_SECRET")
    if not secret:
        print("set SLACK_SIGNING_SECRET (dev/slack-secret.sh --print)", file=sys.stderr)
        return 2
    payload = {"type": "event_callback", "event_id": f"Ev{uuid.uuid4().hex[:12]}", "event": _event(args)}
    body = json.dumps(payload).encode()
    ts = str(int(time.time()))
    req = urllib.request.Request(f"{args.url}/slack/events", data=body, method="POST", headers={
        "Content-Type": "application/json", "X-Slack-Request-Timestamp": ts,
        "X-Slack-Signature": sign(secret, ts, body)})  # fmt: skip
    with urllib.request.urlopen(req, timeout=10) as resp:
        print(resp.status, resp.read().decode())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
