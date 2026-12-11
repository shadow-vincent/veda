import asyncio
import hashlib
import json
import threading
from http.server import ThreadingHTTPServer

from veda_capture import capture

import httpx2
import pytest

from test_local_app import QuietHandler
from test_mcp import _http_server, _test_environment
from veda_auth import AuthError, authenticate, create_token, list_tokens, revoke_token
from veda_store import Store


def issue(store, name, role, scope, actor_type="agent"):
    return create_token(store, name=name, actor_type=actor_type, role=role, allowed_projects=scope)


def bearer(token):
    return {"Authorization": f"Bearer {token['token']}"}


def test_credentials_hash_expiry_and_activity(tmp_path):
    store = Store(tmp_path)
    credential = issue(store, "Reviewer", "read", ["*"])
    assert credential["last_used_at"] is None
    assert authenticate(store, bearer(credential)["Authorization"]).actor_id == credential["actor_id"]
    with store._transaction(write=True) as conn:
        row = conn.execute("SELECT * FROM api_tokens WHERE id = ?", (credential["id"],)).fetchone()
        assert row["token_hash"] == hashlib.sha256(credential["token"].encode("ascii")).hexdigest()
        assert row["last_used_at"]
        conn.execute("UPDATE api_tokens SET expires_at = ? WHERE id = ?",
                     ("2000-01-01T00:00:00.000000+00:00", credential["id"]))
    assert credential["token"] not in json.dumps(list_tokens(store))
    with pytest.raises(AuthError) as error:
        authenticate(store, bearer(credential)["Authorization"])
    assert error.value.status == 401


def test_rest_scopes_roles_revocation_and_actor_attribution(tmp_path):
    store = Store(tmp_path)
    first = store.create_project("Allowed")
    other = store.create_project("Private")
    first_id, other_id = first["id"], other["id"]
    reader = issue(store, "Reviewer", "read", [first_id])
    writer = issue(store, "Executor", "write", [first_id])
    admin = issue(store, "Administrator", "admin", ["*"], actor_type="human")
    capture = issue(store, "Shortcut", "write", ["*"], actor_type="capture")

    with ThreadingHTTPServer(("127.0.0.1", 0), QuietHandler) as server:
        server.store = store
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with httpx2.Client(base_url=f"http://127.0.0.1:{server.server_port}", trust_env=False) as client:
                endpoint = f"/api/projects/{first_id}"
                read_headers, write_headers = bearer(reader), bearer(writer)
                assert len(client.get("/api/projects").json()["projects"]) == 2
                visible = client.get("/api/projects", headers=read_headers).json()["projects"]
                assert [project["id"] for project in visible] == [first_id]
                assert client.get(f"/api/projects/{other_id}", headers=read_headers).status_code == 403
                assert client.get(f"/api/projects/{other_id}/assets/id/download",
                                  headers=read_headers).status_code == 403
                assert client.post(endpoint + "/task-context", headers=read_headers,
                                   json={"task": "Review"}).status_code == 200
                record = {"expected_version": first["version"], "request_id": "gw-write",
                          "actor_id": "forged", "record": {"title": "Accepted"}}
                assert client.post(endpoint + "/records", headers=read_headers, json=record).status_code == 403
                assert client.post(endpoint + "/records", headers=write_headers, json=record).status_code == 200
                assert client.post(endpoint + "/reuse", headers=write_headers,
                                   json={"source_project_id": other_id}).status_code == 403
                assert client.post("/api/projects", headers=write_headers, json={"name": "Denied"}).status_code == 403
                assert client.get("/api/projects", headers=bearer(capture)).status_code == 403
                assert client.get("/api/tokens", headers=write_headers).status_code == 403
                assert client.get("/api/projects", headers={"Authorization": "Bearer unknown"}).status_code == 401
                issued = client.post("/api/tokens", headers=bearer(admin), json={
                    "name": "Scoped REST", "actor_type": "agent", "role": "read", "allowed_projects": [first_id],
                })
                assert issued.status_code == 201
                assert issued.json()["token"] not in client.get("/api/tokens", headers=bearer(admin)).text
                assert client.post(f"/api/tokens/{writer['id']}/revoke", headers=bearer(admin)).status_code == 200
                assert client.get(endpoint, headers=write_headers).status_code == 401
                assert client.post("/api/tokens/policy", headers=bearer(admin),
                                   json={"require_auth": True}).json()["require_auth"]
                assert client.get(endpoint).status_code == 401
                assert client.get(endpoint, headers=read_headers).status_code == 200
        finally:
            server.shutdown()
            thread.join()

    history = store.context(first_id)["history"]
    assert [event["actor_id"] for event in history] == ["local_owner", writer["actor_id"]]


def test_mcp_http_scope_revocation_and_session_identity(tmp_path):
    store = Store(tmp_path)
    first = store.create_project("Allowed")
    other = store.create_project("Private")
    writer = issue(store, "Executor", "write", [first["id"]])
    reader = issue(store, "Reviewer", "read", [first["id"]])
    capture(store, source="grok", text="Private", idempotency_key="shared-key", project_id=other["id"])

    async def exercise():
        env = dict(_test_environment(tmp_path), VEDA_REQUIRE_AUTH="1")
        async with _http_server(env) as url, httpx2.AsyncClient(trust_env=False) as client:
            headers = {"Accept": "application/json, text/event-stream", **bearer(writer)}
            init = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
                "protocolVersion": "2025-11-25", "capabilities": {},
                "clientInfo": {"name": "gateway test", "version": "1"},
            }}
            assert (await client.post(url, json=init)).status_code == 401
            initialized = await client.post(url, headers=headers, json=init)
            assert initialized.status_code == 200, initialized.text
            headers["Mcp-Session-Id"] = initialized.headers["Mcp-Session-Id"]
            headers["MCP-Protocol-Version"] = initialized.json()["result"]["protocolVersion"]
            await client.post(url, headers=headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"})

            async def invoke(tool, arguments, request_headers=headers):
                return await client.post(url, headers=request_headers, json={
                    "jsonrpc": "2.0", "id": 3, "method": "tools/call",
                    "params": {"name": tool, "arguments": arguments},
                })

            allowed = await invoke("veda_list_projects", {})
            assert allowed.status_code == 200, allowed.text
            projects = allowed.json()["result"]["structuredContent"]["result"]
            assert [p["id"] for p in projects] == [first["id"]]
            denied = await invoke("veda_get_context", {"project_id": other["id"]})
            assert denied.status_code == 403, denied.text
            disputed_key = await invoke("veda_capture", {
                "source": "grok", "text": "Allowed", "idempotency_key": "shared-key", "project_id": first["id"],
            })
            assert disputed_key.status_code == 403
            # A different authenticated subject cannot reuse the writer's session.
            replaced = await invoke("veda_list_projects", {}, {**headers, **bearer(reader)})
            assert replaced.status_code == 404
            saved = await invoke("veda_save_record", {
                "project_id": first["id"], "expected_version": first["version"],
                "request_id": "mcp-gateway-write", "record": {"title": "Scoped change"},
            })
            assert saved.status_code == 200 and not saved.json()["result"].get("isError"), saved.text
            revoke_token(store, writer["id"])
            assert (await invoke("veda_list_projects", {})).status_code == 401

    asyncio.run(exercise())
    assert store.context(first["id"])["history"][-1]["actor_id"] == writer["actor_id"]
