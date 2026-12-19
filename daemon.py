#!/usr/bin/env python3
"""Standalone text responder. Run after init/pair and bind, with Muse hooks off.

Use --echo locally, or --llm with LLM_API_KEY, LLM_MODEL and optionally
LLM_BASE_URL. MERGE_WINDOW is an idle gap in seconds, 0 disables collection.
The LLM receives message text and attachment labels for one session at a time.
"""
import argparse
import contextlib
import json
import math
import os
import sys
import time

import bridge as b

MERGE_WINDOW = float(os.getenv("MERGE_WINDOW", "2"))
WORK = b.DATA / "standalone-burst.json"
MAX_BURST_BYTES = 200 * 1024
MAX_BUBBLE_BYTES = 16 * 1024
PERMANENT = {"HTTP_400", "HTTP_403", "HTTP_404", "HTTP_409", "HTTP_413",
             "KEY_BINDING_MISMATCH", "SEND_REJECTED", "BURST_TOO_LARGE"}


def serialized_size(obj):
    return len(json.dumps(obj, ensure_ascii=False).encode("utf-8"))


def collect_burst(first, window=None):
    """Use an in-memory cursor until every session in this burst succeeds."""
    window = MERGE_WINDOW if window is None else window
    seen = set()
    block = dict(cursor=0, seen_ids=[])
    msgs = []
    burst = dict(msgs=msgs, commit=block)
    page = first
    deadline = time.monotonic() + window
    for _ in range(20):  # bound memory and latency under continuous traffic
        end = page["commit"]["cursor"]
        previous = len(msgs)
        # A page itself may exceed the budget. Only acknowledge the prefix
        # we keep, so the remaining rows are polled again in the next burst.
        incoming = {m["message_id"]: m for m in page["msgs"]}
        size = serialized_size(burst) + len(str(end)) - len(str(block["cursor"]))
        for mid in page["commit"]["seen_ids"]:
            if mid in seen:
                continue
            msg = incoming.get(mid)
            size += serialized_size(mid) + (2 if seen else 0)
            if msg is not None:
                size += serialized_size(msg) + (2 if msgs else 0)
            if size > MAX_BURST_BYTES and msgs:
                return burst
            seen.add(mid)
            block["seen_ids"].append(mid)
            if msg is not None:
                msgs.append(msg)
                block["cursor"] = msg["seq"]
                if size > MAX_BURST_BYTES:
                    # An indivisible oversized row goes to quarantine alone.
                    return burst
        block["cursor"] = end
        if len(msgs) > previous:
            deadline = time.monotonic() + window
        left = deadline - time.monotonic()
        if not msgs or left <= 0 or len(msgs) >= 500 or _ == 19:
            break
        page = b.poll(start=end, timeout=min(30, math.ceil(left)))
        if page["commit"]["cursor"] <= end and not page["msgs"]:
            break
    return burst


def llm_reply(text):
    url = b.base_url(os.getenv("LLM_BASE_URL", "https://api.openai.com/v1"))
    token = os.getenv("LLM_API_KEY") or os.getenv("OPENAI_API_KEY")
    if not token:
        raise b.Error("NO_LLM_KEY")
    body = {"model": os.getenv("LLM_MODEL", "gpt-4o-mini"),
            "messages": [{"role": "user", "content": text}]}
    with b.request(url + "/chat/completions", token, body, timeout=90) as response:
        result = json.load(response)
    reply = result["choices"][0]["message"]["content"]
    if not isinstance(reply, str) or not reply.strip():
        raise b.Error("EMPTY_LLM_REPLY")
    return reply


def bubbles(answer):
    data = answer.encode("utf-8")
    start = 0
    while start < len(data):
        end = min(start + MAX_BUBBLE_BYTES, len(data))
        while end < len(data) and data[end] & 0xc0 == 0x80:
            end -= 1
        part = data[start:end].decode("utf-8")
        if end < len(data):
            # Avoid cutting just before a Markdown rule or a whitespace-only
            # tail, which would make an otherwise valid reply fail send().
            tail = data[end:end + MAX_BUBBLE_BYTES].lstrip()
            if not tail or tail.startswith(b"--"):
                prefix = part.rstrip()[:-1]
                if prefix.strip():
                    part = prefix
                    end = start + len(part.encode("utf-8"))
        yield part
        start = end


def handle_burst(burst, llm):
    if serialized_size({"msgs": burst["msgs"], "commit": burst["commit"]}) > MAX_BURST_BYTES:
        raise b.Error("BURST_TOO_LARGE")
    groups = {}
    for msg in burst["msgs"]:
        groups.setdefault((msg["from_user_id"], msg["session_id"]), []).append(msg)
    replies = burst.setdefault("replies", {})
    for (uid, sid), rows in groups.items():
        mid = rows[-1]["message_id"]
        key = "standalone-" + mid
        with contextlib.suppress(*b.FAILURES):
            b.typing(uid, "start", sid)
        try:
            if key in replies and key in b.load(b.LEDGER, {}):
                # Pre-upgrade bursts used one unnumbered key. The relay may
                # already have accepted it, even if the local send was interrupted.
                b.send(uid, sid, replies[key], key=key, reply=mid)
                continue
            if key not in replies:
                text = "\n".join(m.get("text") or "[" + m.get("kind", "message") + "]" for m in rows)
                answer = llm_reply(text) if llm else "Echo: " + text
                if answer.lstrip().startswith("--"):
                    raise b.Error("SEND_REJECTED")
                # Freeze nondeterministic LLM output before the first send attempt.
                replies[key] = answer
                b.save(WORK, burst)
            for index, part in enumerate(bubbles(replies[key]), 1):
                b.send(uid, sid, part, key=f"{key}-{index}", reply=mid)
        finally:
            with contextlib.suppress(*b.FAILURES):
                b.typing(uid, "stop", sid)


def run_once(llm=False):
    b.commit()
    burst = b.load(WORK)
    if burst is None:
        burst = collect_burst(b.poll())
        if not burst["msgs"] and not burst["commit"]["seen_ids"]:
            if burst["commit"]["cursor"] == b.session()["cursor"]:
                return True
        b.save(WORK, burst)
    if "failure" not in burst:
        try:
            handle_burst(burst, llm)
        except b.Error as exc:
            if str(exc) not in PERMANENT:
                raise
            # Persist the decision before advancing the cursor. An interrupted
            # commit must never cause this burst to be transmitted again.
            burst["failure"] = str(exc)
            b.save(WORK, burst)
    b.commit(burst["commit"])
    if "failure" in burst:
        failed = WORK.with_name(f"standalone-burst.failed-{time.time_ns()}.json")
        os.replace(WORK, failed)
        b.sync_dir(b.DATA)
        print(f"BURST_QUARANTINED {burst['failure']} {failed}", file=sys.stderr, flush=True)
        return False
    WORK.unlink()
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--echo", action="store_true")
    mode.add_argument("--llm", action="store_true")
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args(argv)
    try:
        with b.lock(b.DRIVER, False):
            if b.age(b.HEART) < float(os.getenv("MUSE_WEB_DRIVER_HEARTBEAT_STALE_SECS", "120")):
                raise b.Busy("HOOK_ACTIVE")
            if b.PENDING.exists() or b.PROCESSING.exists():
                raise b.Busy("HOOK_QUEUE_NOT_EMPTY")
            while True:
                try:
                    ok = run_once(args.llm)
                except b.FAILURES as exc:
                    print(b.problem(exc), file=sys.stderr, flush=True)
                    if args.once or str(exc) in PERMANENT or str(exc) in (
                            "NO_TOKEN", "TOKEN_EXPIRED", "OWNER_CONFIG_ERROR", "NO_LLM_KEY"):
                        return 1
                    time.sleep(5)
                if args.once:
                    return int(not ok)
    except b.Busy as exc:
        print(exc, file=sys.stderr)
        return 5
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())

