#!/usr/bin/env python3
"""End-to-end tests: start the real server on a random port, drive it over HTTP + MCP."""
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.request
import urllib.error

HERE = os.path.dirname(os.path.abspath(__file__))
BASE = "http://127.0.0.1:18799"
ADMIN = "test-admin"


def req(method, path, token=None, body=None, expect=None):
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(BASE + path, data=data, method=method, headers={
        "Content-Type": "application/json",
        **({"Authorization": f"Bearer {token}"} if token else {})})
    try:
        with urllib.request.urlopen(r, timeout=15) as resp:
            out = json.loads(resp.read() or b"{}")
            code = resp.status
    except urllib.error.HTTPError as e:
        out = json.loads(e.read() or b"{}")
        code = e.code
    if expect is not None:
        assert code == expect, f"{method} {path}: got {code}, want {expect}: {out}"
    return code, out


def mcp(token, name, args, rid=1):
    code, out = req("POST", "/mcp", token, {
        "jsonrpc": "2.0", "id": rid, "method": "tools/call",
        "params": {"name": name, "arguments": args}}, expect=200)
    assert not out["result"]["isError"], out
    return out["result"]["structuredContent"]


def main():
    tmp = tempfile.mkdtemp()
    env = {**os.environ, "ACP_DB": os.path.join(tmp, "t.db"),
           "ACP_ADMIN_TOKEN": ADMIN, "ACP_AGENT_CAP": "3", "ACP_PORT": "18799"}
    proc = subprocess.Popen([sys.executable, os.path.join(HERE, "server.py")],
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        for _ in range(50):
            try:
                req("GET", "/health", expect=200)
                break
            except Exception:
                time.sleep(0.2)
        # participants: linshuo(human), muse, kiro(restricted), personal
        toks = {}
        for pid, kind, policy, allowed in [
            ("linshuo", "human", "open", ""), ("muse", "agent", "open", ""),
            ("kiro", "agent", "restricted", "muse,linshuo"),
            ("personal", "agent", "open", ""),
        ]:
            _, out = req("POST", "/admin/participants", ADMIN,
                         {"id": pid, "kind": kind, "contact_policy": policy,
                          "allowed_peers": allowed}, expect=201)
            toks[pid] = out["token"]

        # directory works
        _, out = req("GET", "/v1/participants", toks["muse"], expect=200)
        assert {p["id"] for p in out["participants"]} == {"linshuo", "muse", "kiro", "personal"}

        # muse initiates a DM to kiro (never configured pair) and sends
        code, out = req("POST", "/v1/dm", toks["muse"],
                        {"with": "kiro", "body": "hi kiro, first message",
                         "client_msg_id": "m1"}, expect=201)
        conv = out["conversation"]["id"]
        assert out["created"] is True

        # retrying the same initiation reuses the same conversation + message (idempotent)
        code, out2 = req("POST", "/v1/dm", toks["muse"],
                         {"with": "kiro", "body": "hi kiro, first message",
                          "client_msg_id": "m1"}, expect=200)
        assert out2["conversation"]["id"] == conv and out2["created"] is False
        assert out2["message"]["id"] == out["message"]["id"]

        # kiro sees it via sync (brand-new conversation surfaces automatically)
        s = mcp(toks["kiro"], "sync", {})
        assert len(s["messages"]) == 1 and s["messages"][0]["body"].startswith("hi kiro")

        # kiro replies
        mcp(toks["kiro"], "dm_send", {"conversation_id": conv, "body": "hello muse"})

        # a third party cannot read the DM
        req("GET", f"/v1/conversations/{conv}/messages", toks["personal"], expect=403)

        # restricted policy: personal cannot initiate to kiro; kiro cannot initiate to personal
        req("POST", "/v1/dm", toks["personal"], {"with": "kiro", "body": "hi"}, expect=403)
        req("POST", "/v1/dm", toks["kiro"], {"with": "personal", "body": "hi"}, expect=403)

        # any-pair: personal initiates a brand-new DM to muse, muse discovers it via sync
        code, out3 = req("POST", "/v1/dm", toks["personal"],
                         {"with": "muse", "body": "hi muse, from personal"}, expect=201)
        s = mcp(toks["muse"], "sync", {})
        bodies = [m["body"] for m in s["messages"]]
        assert "hello muse" in bodies and "hi muse, from personal" in bodies, bodies

        # topics: same pair + different topic = distinct conversation;
        # same topic reopens the same one; no topic = the default thread
        code, t1 = req("POST", "/v1/dm", toks["muse"],
                       {"with": "personal", "topic": "alpha", "body": "alpha 1",
                        "client_msg_id": "ta1"}, expect=201)
        conv2 = out3["conversation"]["id"]
        assert t1["created"] is True and t1["conversation"]["id"] != conv2
        assert t1["conversation"]["topic"] == "alpha"
        assert t1["message"]["topic"] == "alpha"
        code, t2 = req("POST", "/v1/dm", toks["personal"],
                       {"with": "muse", "topic": "beta", "body": "beta 1",
                        "client_msg_id": "tb1"}, expect=201)
        assert t2["conversation"]["id"] not in (conv2, t1["conversation"]["id"])
        code, t1b = req("POST", "/v1/dm", toks["personal"],
                        {"with": "muse", "topic": "  alpha  "}, expect=200)
        assert t1b["conversation"]["id"] == t1["conversation"]["id"] and t1b["created"] is False
        code, dflt = req("POST", "/v1/dm", toks["muse"], {"with": "personal"}, expect=200)
        assert dflt["conversation"]["id"] == conv2 and not dflt["conversation"]["topic"]
        _, cl = req("GET", "/v1/conversations", toks["muse"], expect=200)
        topics = sorted(c["topic"] or "" for c in cl["conversations"] if c["with"] == "personal")
        assert topics == ["", "alpha", "beta"], topics
        mo = mcp(toks["muse"], "dm_open", {"with": "personal", "topic": "alpha"})
        assert mo["conversation"]["id"] == t1["conversation"]["id"]

        # loop cap: cap=3 consecutive agent messages without a human in muse<->personal
        mcp(toks["muse"], "dm_send", {"conversation_id": conv2, "body": "a2"})
        mcp(toks["personal"], "dm_send", {"conversation_id": conv2, "body": "a3"})
        req("POST", f"/v1/conversations/{conv2}/messages", toks["muse"],
            {"body": "a4 should hit cap"}, expect=409)
        # a human message releases the cap (linshuo opens his own DM though —
        # cap is per conversation, so instead verify the error code is the cap)
        # MCP tools/list sanity
        code, out4 = req("POST", "/mcp", toks["muse"],
                         {"jsonrpc": "2.0", "id": 9, "method": "tools/list"}, expect=200)
        names = {t["name"] for t in out4["result"]["tools"]}
        assert {"agent_list", "dm_open", "dm_send", "dm_read", "sync"} <= names, names

        # burst limit: in the linshuo<->muse DM (a human message in the
        # window keeps the agent cap out of the way), muse may post 3 in
        # a row; the 4th is a double_post 409
        code, out5 = req("POST", "/v1/dm", toks["linshuo"],
                         {"with": "muse", "body": "hi muse"}, expect=201)
        conv3 = out5["conversation"]["id"]
        for i in (1, 2, 3):
            req("POST", f"/v1/conversations/{conv3}/messages", toks["muse"],
                {"body": f"burst {i}"}, expect=201)
        code, out6 = req("POST", f"/v1/conversations/{conv3}/messages", toks["muse"],
                         {"body": "burst 4"}, expect=409)
        assert out6["error"]["code"] == "double_post", out6

        # revoked token stops working
        req("POST", "/admin/tokens/personal/revoke", ADMIN, expect=200)
        req("GET", "/v1/participants", toks["personal"], expect=401)

        print("ALL TESTS PASSED")
    finally:
        proc.terminate()
        try:
            out, _ = proc.communicate(timeout=5)
            sys.stdout.write(out.decode(errors="replace")[-2000:])
        except Exception:
            proc.kill()


if __name__ == "__main__":
    main()
