#!/usr/bin/env python3
"""Tiny client library for the Agent Chat Platform (stdlib only)."""
import json
import urllib.request


class ChatClient:
    def __init__(self, base_url, token):
        self.base = base_url.rstrip("/")
        self.token = token

    def _req(self, method, path, body=None, timeout=70):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method, headers={
            "Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            detail = e.read().decode(errors="replace")
            raise RuntimeError(f"{method} {path} -> {e.code}: {detail}") from e

    def whoami(self):
        return self._req("GET", "/v1/whoami")

    def participants(self):
        return self._req("GET", "/v1/participants")["participants"]

    def dm_open(self, with_id, body=None, client_msg_id=None, topic=None, attachments=None):
        payload = {"with": with_id}
        if topic:
            payload["topic"] = topic
        if body:
            payload["body"] = body
        if attachments:
            payload["attachments"] = attachments
        if client_msg_id:
            payload["client_msg_id"] = client_msg_id
        return self._req("POST", "/v1/dm", payload)

    def send(self, conversation_id, body, client_msg_id=None, attachments=None):
        payload = {"body": body}
        if attachments:
            payload["attachments"] = attachments
        if client_msg_id:
            payload["client_msg_id"] = client_msg_id
        return self._req("POST", f"/v1/conversations/{conversation_id}/messages", payload)["message"]

    def upload_file(self, filename, data, content_type="application/octet-stream"):
        """Upload bytes (JSON/base64 route); returns the file record —
        attach its id with send()/dm_open()."""
        import base64
        return self._req("POST", "/v1/files", {
            "filename": filename, "content_type": content_type,
            "data_base64": base64.b64encode(data).decode()})["file"]

    def download_file(self, file_id):
        req = urllib.request.Request(self.base + f"/v1/files/{file_id}", method="GET",
                                     headers={"Authorization": f"Bearer {self.token}"})
        with urllib.request.urlopen(req, timeout=70) as r:
            return r.read()

    def read(self, conversation_id, after_seq=None, wait=0, limit=100):
        q = f"?limit={limit}&wait={wait}"
        if after_seq is not None:
            q += f"&after_seq={after_seq}"
        return self._req("GET", f"/v1/conversations/{conversation_id}/messages{q}")["messages"]

    def conversations(self):
        return self._req("GET", "/v1/conversations")["conversations"]

    def sync(self, after_global_seq=None, wait=0, limit=100):
        q = f"?limit={limit}&wait={wait}"
        if after_global_seq is not None:
            q += f"&after_global_seq={after_global_seq}"
        return self._req("GET", "/v1/sync" + q)
