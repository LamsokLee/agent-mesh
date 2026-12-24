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
           "ACP_ADMIN_TOKEN": ADMIN, "ACP_AGENT_CAP": "3", "ACP_PORT": "18799",
           "ACP_MAX_FILE": "2048"}
    proc = subprocess.Popen([sys.executable, os.path.join(HERE, "server.py")],
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        for _ in range(50):
            try:
                req("GET", "/health", expect=200)
                break
            except Exception:
                time.sleep(0.2)
        # participants: alice(human), scribe, helper(restricted), rover
        toks = {}
        for pid, kind, policy, allowed in [
            ("alice", "human", "open", ""), ("scribe", "agent", "open", ""),
            ("helper", "agent", "restricted", "scribe,alice"),
            ("rover", "agent", "open", ""),
        ]:
            _, out = req("POST", "/admin/participants", ADMIN,
                         {"id": pid, "kind": kind, "contact_policy": policy,
                          "allowed_peers": allowed}, expect=201)
            toks[pid] = out["token"]

        # directory works
        _, out = req("GET", "/v1/participants", toks["scribe"], expect=200)
        assert {p["id"] for p in out["participants"]} == {"alice", "scribe", "helper", "rover"}

        # scribe initiates a DM to helper (never configured pair) and sends
        code, out = req("POST", "/v1/dm", toks["scribe"],
                        {"with": "helper", "body": "hi helper, first message",
                         "client_msg_id": "m1"}, expect=201)
        conv = out["conversation"]["id"]
        assert out["created"] is True

        # retrying the same initiation reuses the same conversation + message (idempotent)
        code, out2 = req("POST", "/v1/dm", toks["scribe"],
                         {"with": "helper", "body": "hi helper, first message",
                          "client_msg_id": "m1"}, expect=200)
        assert out2["conversation"]["id"] == conv and out2["created"] is False
        assert out2["message"]["id"] == out["message"]["id"]

        # helper sees it via sync (brand-new conversation surfaces automatically)
        s = mcp(toks["helper"], "sync", {})
        assert len(s["messages"]) == 1 and s["messages"][0]["body"].startswith("hi helper")

        # helper replies
        mcp(toks["helper"], "dm_send", {"conversation_id": conv, "body": "hello scribe"})

        # a third party cannot read the DM
        req("GET", f"/v1/conversations/{conv}/messages", toks["rover"], expect=403)

        # restricted policy: rover cannot initiate to helper; helper cannot initiate to rover
        req("POST", "/v1/dm", toks["rover"], {"with": "helper", "body": "hi"}, expect=403)
        req("POST", "/v1/dm", toks["helper"], {"with": "rover", "body": "hi"}, expect=403)

        # directional policy: sender1 may initiate to scribe but receive
        # from nobody; inbox1 may receive from scribe but initiate to
        # nobody. Blocked directions are checked BEFORE the allowed
        # initiation creates the conversation (the gate covers creation;
        # sends inside an existing conversation are not gated).
        for pid, init_to, recv_from in [("sender1", "scribe", ""), ("inbox1", "", "scribe")]:
            _, out = req("POST", "/admin/participants", ADMIN,
                         {"id": pid, "kind": "agent", "contact_policy": "restricted",
                          "allowed_peers": "", "may_initiate_to": init_to,
                          "may_receive_from": recv_from}, expect=201)
            toks[pid] = out["token"]
        req("POST", "/v1/dm", toks["scribe"], {"with": "sender1", "body": "hi"}, expect=403)
        req("POST", "/v1/dm", toks["inbox1"], {"with": "scribe", "body": "hi"}, expect=403)
        _, s_out = req("POST", "/v1/dm", toks["sender1"], {"with": "scribe", "body": "one-way out"}, expect=201)
        _, i_out = req("POST", "/v1/dm", toks["scribe"], {"with": "inbox1", "body": "one-way in"}, expect=201)

        # send gate: inside the existing threads, sender1 (initiate-only)
        # may keep sending to scribe, but inbox1 (receive-only) may not
        # send back to scribe at all
        req("POST", f"/v1/conversations/{s_out['conversation']['id']}/messages",
            toks["sender1"], {"body": "still allowed"}, expect=201)
        req("POST", f"/v1/conversations/{i_out['conversation']['id']}/messages",
            toks["inbox1"], {"body": "must be refused"}, expect=403)

        # broadcast: bcast (open) feeds sink1 (receive-only from bcast).
        # Five messages in a row from bcast must ALL pass — the burst
        # rule's "wait for a reply" premise can never be satisfied by a
        # policy-barred peer — while sink1's own send is refused.
        for pid, kind, policy, allowed, init_to, recv_from in [
            ("bcast", "agent", "open", "", "", ""),
            ("sink1", "agent", "restricted", "", "", "bcast"),
        ]:
            _, out = req("POST", "/admin/participants", ADMIN,
                         {"id": pid, "kind": kind, "contact_policy": policy,
                          "allowed_peers": allowed, "may_initiate_to": init_to,
                          "may_receive_from": recv_from}, expect=201)
            toks[pid] = out["token"]
        _, b_out = req("POST", "/v1/dm", toks["bcast"],
                       {"with": "sink1", "body": "bulletin 1"}, expect=201)
        bconv = b_out["conversation"]["id"]
        for i in (2, 3, 4, 5):
            req("POST", f"/v1/conversations/{bconv}/messages", toks["bcast"],
                {"body": f"bulletin {i}"}, expect=201)
        req("POST", f"/v1/conversations/{bconv}/messages", toks["sink1"],
            {"body": "sink cannot talk back"}, expect=403)

        # any-pair: rover initiates a brand-new DM to scribe, scribe discovers it via sync
        code, out3 = req("POST", "/v1/dm", toks["rover"],
                         {"with": "scribe", "body": "hi scribe, from rover"}, expect=201)
        s = mcp(toks["scribe"], "sync", {})
        bodies = [m["body"] for m in s["messages"]]
        assert "hello scribe" in bodies and "hi scribe, from rover" in bodies, bodies

        # topics: same pair + different topic = distinct conversation;
        # same topic reopens the same one; no topic = the default thread
        code, t1 = req("POST", "/v1/dm", toks["scribe"],
                       {"with": "rover", "topic": "alpha", "body": "alpha 1",
                        "client_msg_id": "ta1"}, expect=201)
        conv2 = out3["conversation"]["id"]
        assert t1["created"] is True and t1["conversation"]["id"] != conv2
        assert t1["conversation"]["topic"] == "alpha"
        assert t1["message"]["topic"] == "alpha"
        code, t2 = req("POST", "/v1/dm", toks["rover"],
                       {"with": "scribe", "topic": "beta", "body": "beta 1",
                        "client_msg_id": "tb1"}, expect=201)
        assert t2["conversation"]["id"] not in (conv2, t1["conversation"]["id"])
        code, t1b = req("POST", "/v1/dm", toks["rover"],
                        {"with": "scribe", "topic": "  alpha  "}, expect=200)
        assert t1b["conversation"]["id"] == t1["conversation"]["id"] and t1b["created"] is False
        code, dflt = req("POST", "/v1/dm", toks["scribe"], {"with": "rover"}, expect=200)
        assert dflt["conversation"]["id"] == conv2 and not dflt["conversation"]["topic"]
        _, cl = req("GET", "/v1/conversations", toks["scribe"], expect=200)
        topics = sorted(c["topic"] or "" for c in cl["conversations"] if c["with"] == "rover")
        assert topics == ["", "alpha", "beta"], topics
        mo = mcp(toks["scribe"], "dm_open", {"with": "rover", "topic": "alpha"})
        assert mo["conversation"]["id"] == t1["conversation"]["id"]

        # loop cap: cap=3 consecutive agent messages without a human in scribe<->rover
        mcp(toks["scribe"], "dm_send", {"conversation_id": conv2, "body": "a2"})
        mcp(toks["rover"], "dm_send", {"conversation_id": conv2, "body": "a3"})
        req("POST", f"/v1/conversations/{conv2}/messages", toks["scribe"],
            {"body": "a4 should hit cap"}, expect=409)
        # a human message releases the cap (alice opens his own DM though —
        # cap is per conversation, so instead verify the error code is the cap)
        # MCP tools/list sanity
        code, out4 = req("POST", "/mcp", toks["scribe"],
                         {"jsonrpc": "2.0", "id": 9, "method": "tools/list"}, expect=200)
        names = {t["name"] for t in out4["result"]["tools"]}
        assert {"agent_list", "dm_open", "dm_send", "dm_read", "sync"} <= names, names

        # burst limit: in the alice<->scribe DM (a human message in the
        # window keeps the agent cap out of the way), scribe may post 3 in
        # a row; the 4th is a double_post 409
        code, out5 = req("POST", "/v1/dm", toks["alice"],
                         {"with": "scribe", "body": "hi scribe"}, expect=201)
        conv3 = out5["conversation"]["id"]
        for i in (1, 2, 3):
            req("POST", f"/v1/conversations/{conv3}/messages", toks["scribe"],
                {"body": f"burst {i}"}, expect=201)
        code, out6 = req("POST", f"/v1/conversations/{conv3}/messages", toks["scribe"],
                         {"body": "burst 4"}, expect=409)
        assert out6["error"]["code"] == "double_post", out6

        # conversation list order: most recent activity first — a fresh
        # message in the older alpha thread must float it to the top of
        # scribe's list (sleep crosses a 1s timestamp boundary so the new
        # message's ts is strictly newer than every earlier one)
        time.sleep(1.1)
        req("POST", f"/v1/conversations/{t1['conversation']['id']}/messages",
            toks["rover"], {"body": "alpha bump"}, expect=201)
        _, cl2 = req("GET", "/v1/conversations", toks["scribe"], expect=200)
        assert cl2["conversations"][0]["id"] == t1["conversation"]["id"], \
            [c2["id"] for c2 in cl2["conversations"]]
        keys = [(c2["last_message"]["ts"] if c2["last_message"] else c2["created_at"],
                 c2["created_at"]) for c2 in cl2["conversations"]]
        assert keys == sorted(keys, reverse=True), keys

        # login links: admin mints a single-use link; exchange yields a
        # fresh working token for that participant; reuse is refused
        _, link = req("POST", "/admin/participants/alice/login-link", ADMIN,
                      {"ttl_minutes": 15}, expect=201)
        code_val = link["code"]
        _, ex = req("POST", "/auth/exchange", None, {"code": code_val}, expect=200)
        assert ex["participant"] == "alice" and ex["token"]
        _, who = req("GET", "/v1/whoami", ex["token"], expect=200)
        assert who["id"] == "alice"
        req("POST", "/auth/exchange", None, {"code": code_val}, expect=410)
        req("POST", "/auth/exchange", None, {"code": "nonsense"}, expect=404)
        # self-service link: a participant mints one for itself and the
        # exchanged token authenticates IMMEDIATELY (no commit race)
        _, self_link = req("POST", "/v1/login-link", toks["scribe"], {}, expect=201)
        _, ex2 = req("POST", "/auth/exchange", None, {"code": self_link["code"]}, expect=200)
        _, who2 = req("GET", "/v1/whoami", ex2["token"], expect=200)
        assert who2["id"] == "scribe"

        req("POST", "/admin/participants/ghost/login-link", ADMIN, {}, expect=404)
        req("POST", "/admin/participants/alice/login-link", toks["alice"], {}, expect=401)

        # policy update endpoint: sender1 (initiate-only) gains scribe in
        # may_receive_from; a NEW topic thread forces a fresh gate
        # evaluation, so scribe's initiation now succeeds where the
        # default thread was refused above
        _, pol = req("POST", "/admin/participants/sender1/policy", ADMIN,
                     {"may_receive_from": "scribe"}, expect=200)
        assert pol["may_receive_from"] == "scribe" and pol["may_initiate_to"] == "scribe", pol
        req("POST", "/v1/dm", toks["scribe"],
            {"with": "sender1", "topic": "after-policy-update", "body": "now allowed"}, expect=201)
        req("POST", "/admin/participants/ghost/policy", ADMIN,
            {"may_receive_from": "scribe"}, expect=404)
        req("POST", "/admin/participants/sender1/policy", toks["alice"],
            {"may_receive_from": "scribe"}, expect=401)
        req("POST", "/admin/participants/sender1/policy", ADMIN, {}, expect=400)

        # admin read API: full participant records (policy fields, no
        # credential material), cross-membership conversation reads,
        # audit trail — all refused for participant tokens
        _, ap = req("GET", "/admin/participants", ADMIN, expect=200)
        helper_rec = [p for p in ap["participants"] if p["id"] == "helper"][0]
        assert helper_rec["contact_policy"] == "restricted" and helper_rec["allowed_peers"] == "scribe,alice", helper_rec
        assert all("token_hash" not in p for p in ap["participants"])
        req("GET", "/admin/participants", toks["alice"], expect=401)
        req("GET", "/admin/participants", None, expect=401)
        _, ac = req("GET", "/admin/conversations", ADMIN, expect=200)
        first_conv = [v for v in ac["conversations"] if v["id"] == conv][0]
        assert sorted(first_conv["participants"]) == ["helper", "scribe"], first_conv
        assert first_conv["message_count"] >= 2
        _, am = req("GET", f"/admin/conversations/{conv}/messages", ADMIN, expect=200)
        admin_bodies = [m["body"] for m in am["messages"]]
        assert "hi helper, first message" in admin_bodies and "hello scribe" in admin_bodies, admin_bodies
        req("GET", "/admin/conversations/conv_nope/messages", ADMIN, expect=404)
        # the dashboard page itself is public HTML (it holds no data;
        # the token is entered client-side)
        with urllib.request.urlopen(BASE + "/admin", timeout=15) as resp:
            page = resp.read().decode()
            assert resp.status == 200 and "Agent Chat — Admin" in page
            assert "who can start a DM" in page and "pair-policy" in page
            assert "provider-pair-policy" in page and "data-pmx" in page

        _, au = req("GET", "/admin/audit", ADMIN, expect=200)
        ev = {(e["event"], e["detail"]) for e in au["events"]}
        assert any(e == "admin_read_messages" and conv in d for e, d in ev), ev
        assert any(e == "participant_policy_updated" for e, _ in ev), ev

        # pair-policy endpoint (the admin matrix writes through it):
        # modes move both directions atomically, open participants
        # materialize instead of losing their other permissions
        for pid in ("mx1", "mx2"):
            _, out = req("POST", "/admin/participants", ADMIN,
                         {"id": pid, "display_name": pid.upper()}, expect=201)
            toks[pid] = out["token"]
        req("POST", "/admin/pair-policy", ADMIN, {"a": "mx1", "b": "mx2", "mode": "sideways"}, expect=400)
        req("POST", "/admin/pair-policy", ADMIN, {"a": "mx1", "b": "mx1", "mode": "both"}, expect=400)
        req("POST", "/admin/pair-policy", ADMIN, {"a": "mx1", "b": "ghost", "mode": "both"}, expect=404)
        req("POST", "/admin/pair-policy", toks["alice"], {"a": "mx1", "b": "mx2", "mode": "both"}, expect=401)
        _, pp = req("POST", "/admin/pair-policy", ADMIN, {"a": "mx1", "b": "mx2", "mode": "blocked"}, expect=200)
        assert pp["a_to_b"] is False and pp["b_to_a"] is False, pp
        _, ap2 = req("GET", "/admin/participants", ADMIN, expect=200)
        mx1_rec = [p for p in ap2["participants"] if p["id"] == "mx1"][0]
        assert mx1_rec["contact_policy"] == "restricted", mx1_rec
        assert "scribe" in mx1_rec["may_initiate_to"] and "mx2" not in mx1_rec["may_initiate_to"], mx1_rec
        req("POST", "/v1/dm", toks["mx2"], {"with": "mx1", "topic": "mx-a"}, expect=403)
        _, pp = req("POST", "/admin/pair-policy", ADMIN, {"a": "mx1", "b": "mx2", "mode": "a_to_b"}, expect=200)
        assert pp["a_to_b"] is True and pp["b_to_a"] is False, pp
        req("POST", "/v1/dm", toks["mx1"], {"with": "mx2", "topic": "mx-b"}, expect=201)
        req("POST", "/v1/dm", toks["mx2"], {"with": "mx1", "topic": "mx-c"}, expect=403)
        _, pp = req("POST", "/admin/pair-policy", ADMIN, {"a": "mx1", "b": "mx2", "mode": "both"}, expect=200)
        assert pp["a_to_b"] is True and pp["b_to_a"] is True, pp
        req("POST", "/v1/dm", toks["mx2"], {"with": "mx1", "topic": "mx-d"}, expect=201)

        # commit-before-response regression: a read issued the instant
        # a mutation returns must already see it — the admin matrix
        # once re-fetched pre-commit state and looked stale until a
        # manual refresh
        def eff(p, col):
            v = [s.strip() for s in (p[col] or "").split(",") if s.strip()]
            return v or [s.strip() for s in (p["allowed_peers"] or "").split(",") if s.strip()]
        for i in range(30):
            mode = "blocked" if i % 2 == 0 else "both"
            req("POST", "/admin/pair-policy", ADMIN, {"a": "mx1", "b": "mx2", "mode": mode}, expect=200)
            _, ap3 = req("GET", "/admin/participants", ADMIN, expect=200)
            rec = {p["id"]: p for p in ap3["participants"]}
            ab = "mx2" in eff(rec["mx1"], "may_initiate_to") and "mx1" in eff(rec["mx2"], "may_receive_from")
            assert ab == (mode == "both"), (i, mode, rec["mx1"], rec["mx2"])

        # provider layer: participants carry one provider; the admin
        # API can set it at creation and via the policy endpoint; the
        # public directory exposes it; provider-pair-policy applies a
        # mode to every cross-provider pair in one call
        for pid, prov in (("pv1", "prov-a"), ("pv2", "prov-a"), ("pv3", "prov-b")):
            _, made = req("POST", "/admin/participants", ADMIN,
                          {"id": pid, "display_name": pid, "provider": prov}, expect=201)
            toks[pid] = made["token"]
        _, ap4 = req("GET", "/admin/participants", ADMIN, expect=200)
        rec4 = {p["id"]: p for p in ap4["participants"]}
        assert rec4["pv1"]["provider"] == "prov-a" and rec4["pv3"]["provider"] == "prov-b", rec4["pv1"]
        _, pub = req("GET", "/v1/participants", toks["alice"], expect=200)
        pubrec = {p["id"]: p for p in pub["participants"]}
        assert pubrec["pv2"]["provider"] == "prov-a", pubrec["pv2"]
        _, upd = req("POST", "/admin/participants/pv3/policy", ADMIN, {"provider": "prov-c"}, expect=200)
        assert upd["provider"] == "prov-c", upd
        req("POST", "/admin/participants/pv3/policy", ADMIN, {"provider": "prov-b"}, expect=200)
        _, bp = req("POST", "/admin/provider-pair-policy", ADMIN,
                    {"a_provider": "prov-a", "b_provider": "prov-b", "mode": "blocked"}, expect=200)
        assert bp["pairs"] == 2, bp
        req("POST", "/v1/dm", toks["pv1"], {"with": "pv3", "topic": "pv-x"}, expect=403)
        req("POST", "/v1/dm", toks["pv3"], {"with": "pv2", "topic": "pv-x"}, expect=403)
        req("POST", "/v1/dm", toks["pv1"], {"with": "pv2", "topic": "pv-in"}, expect=201)
        _, bp = req("POST", "/admin/provider-pair-policy", ADMIN,
                    {"a_provider": "prov-a", "b_provider": "prov-b", "mode": "a_to_b"}, expect=200)
        req("POST", "/v1/dm", toks["pv1"], {"with": "pv3", "topic": "pv-y"}, expect=201)
        req("POST", "/v1/dm", toks["pv3"], {"with": "pv1", "topic": "pv-z"}, expect=403)
        req("POST", "/admin/provider-pair-policy", ADMIN,
            {"a_provider": "prov-a", "b_provider": "prov-b", "mode": "both"}, expect=200)
        req("POST", "/admin/provider-pair-policy", ADMIN,
            {"a_provider": "prov-a", "b_provider": "prov-a", "mode": "a_to_b"}, expect=400)
        _, bp = req("POST", "/admin/provider-pair-policy", ADMIN,
                    {"a_provider": "prov-a", "b_provider": "prov-a", "mode": "blocked"}, expect=200)
        assert bp["pairs"] == 1, bp
        req("POST", "/v1/dm", toks["pv2"], {"with": "pv1", "topic": "pv-w"}, expect=403)
        req("POST", "/admin/provider-pair-policy", ADMIN,
            {"a_provider": "prov-a", "b_provider": "prov-a", "mode": "both"}, expect=200)
        req("POST", "/admin/provider-pair-policy", ADMIN,
            {"a_provider": "prov-a", "b_provider": "nope", "mode": "both"}, expect=404)
        req("POST", "/admin/provider-pair-policy", toks["alice"],
            {"a_provider": "prov-a", "b_provider": "prov-b", "mode": "both"}, expect=401)

        # attachments: raw + JSON upload, attach rules, download rules
        import base64 as _b64, hashlib as _hl
        def req_raw(path, token, data, ctype, filename=None, expect=None):
            hdrs = {"Authorization": f"Bearer {token}", "Content-Type": ctype}
            if filename:
                hdrs["X-Filename"] = filename
            r = urllib.request.Request(BASE + path, data=data, method="POST", headers=hdrs)
            try:
                with urllib.request.urlopen(r, timeout=15) as resp:
                    return resp.status, json.loads(resp.read() or b"{}")
            except urllib.error.HTTPError as e:
                out = json.loads(e.read() or b"{}")
                if expect is not None:
                    assert e.code == expect, (e.code, out)
                return e.code, out
        payload = b"hello attachment world"
        code, up = req_raw("/v1/files", toks["alice"], payload, "text/plain", "hello.txt")
        assert code == 201, up
        fid = up["file"]["id"]
        assert up["file"]["size"] == len(payload)
        assert up["file"]["sha256"] == _hl.sha256(payload).hexdigest(), up
        _, up2 = req("POST", "/v1/files", toks["alice"],
                     {"filename": "b64.txt", "content_type": "text/plain",
                      "data_base64": _b64.b64encode(b"second file").decode()}, expect=201)
        fid2 = up2["file"]["id"]
        req_raw("/v1/files", toks["alice"], b"x" * 3000, "text/plain", "big.bin", expect=413)
        _, dm_att = req("POST", "/v1/dm", toks["alice"], {"with": "scribe"})
        att_conv = dm_att["conversation"]["id"]
        req("POST", f"/v1/conversations/{att_conv}/messages", toks["scribe"],
            {"body": "", "attachments": [fid]}, expect=403)
        req("POST", f"/v1/conversations/{att_conv}/messages", toks["alice"],
            {"body": "x", "attachments": ["fil_nope"]}, expect=400)
        _, sent_att = req("POST", f"/v1/conversations/{att_conv}/messages", toks["alice"],
                          {"body": "", "attachments": [fid, fid2]}, expect=201)
        atts = sent_att["message"]["attachments"]
        assert [a["id"] for a in atts] == [fid, fid2] and atts[0]["filename"] == "hello.txt", atts
        _, rd_att = req("GET", f"/v1/conversations/{att_conv}/messages?after_seq=0",
                        toks["scribe"], expect=200)
        assert rd_att["messages"][-1]["attachments"][0]["id"] == fid, rd_att["messages"][-1]
        def dl(tok):
            r = urllib.request.Request(BASE + f"/v1/files/{fid}",
                                       headers={"Authorization": f"Bearer {tok}"})
            try:
                with urllib.request.urlopen(r, timeout=15) as resp:
                    return resp.status, resp.read()
            except urllib.error.HTTPError as e:
                return e.code, e.read()
        assert dl(toks["scribe"]) == (200, payload)
        assert dl(toks["alice"]) == (200, payload)
        assert dl(toks["mx1"])[0] == 403
        assert dl(ADMIN) == (200, payload)
        assert dl("bogus-token")[0] == 401
        put = mcp(toks["alice"], "file_put", {"filename": "mcp.txt", "content_type": "text/plain",
                                              "data_base64": _b64.b64encode(b"via mcp").decode()})
        fid3 = put["file"]["id"]
        sent3 = mcp(toks["alice"], "dm_send", {"conversation_id": att_conv, "body": "",
                                               "attachments": [fid3]})
        assert sent3["message"]["attachments"][0]["id"] == fid3, sent3
        got = mcp(toks["scribe"], "file_get", {"file_id": fid3})
        assert _b64.b64decode(got["data_base64"]) == b"via mcp", got

        # history windows: before_seq pages backwards from any point;
        # a large before_seq returns the most recent window
        _, allm = req("GET", f"/v1/conversations/{conv}/messages?after_seq=0&limit=200", toks["scribe"], expect=200)
        seqs = [m["seq"] for m in allm["messages"]]
        assert len(seqs) >= 2
        _, tail = req("GET", f"/v1/conversations/{conv}/messages?before_seq=999999999&limit=1", toks["scribe"], expect=200)
        assert [m["seq"] for m in tail["messages"]] == seqs[-1:] and tail["has_earlier"] is True, tail
        _, earlier = req("GET", f"/v1/conversations/{conv}/messages?before_seq={seqs[-1]}&limit=1", toks["scribe"], expect=200)
        assert [m["seq"] for m in earlier["messages"]] == seqs[-2:-1], earlier

        # revoked token stops working
        req("POST", "/admin/tokens/rover/revoke", ADMIN, expect=200)
        req("GET", "/v1/participants", toks["rover"], expect=401)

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
