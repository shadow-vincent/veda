import asyncio
import base64
import getpass
import hashlib
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

import httpx2
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from veda_hosts import _verify_pair, start_pair
from veda_vault import bootstrap_vault, export_vault, vault_info


ROOT = Path(__file__).resolve().parents[1]
VEDA = [sys.executable, str(ROOT / "veda.py")]
LOOPBACK = "127.0.0.1"


def ports(count):
    with ExitStack() as stack:
        listeners = [stack.enter_context(socket.socket()) for _ in range(count)]
        for listener in listeners:
            listener.bind((LOOPBACK, 0))
        return [listener.getsockname()[1] for listener in listeners]


def listening(port):
    with socket.socket() as probe:
        probe.settimeout(.2)
        return probe.connect_ex((LOOPBACK, port)) == 0


def env(**changes):
    result = os.environ.copy()
    for variable in ("VEDA_VAULT", "VEDA_DATA_DIR", "VEDA_MCP_BEARER_TOKEN",
                     "VEDA_MCP_PROBE_TOKEN", "VEDA_REQUIRE_AUTH"):
        result.pop(variable, None)
    result.update(changes)
    return result


def serve_command(vault, web, mcp):
    return [*VEDA, "--vault", str(vault), "serve", "--web-port", str(web), "--mcp-port", str(mcp)]


def stop_process(child):
    if child.poll() is not None:
        return
    if os.name == "nt":
        # The venv redirector starts the real Python in a child process.
        subprocess.run(["taskkill", "/pid", str(child.pid), "/t", "/f"],
                       capture_output=True, timeout=8)
    else:
        child.terminate()
    try:
        child.wait(timeout=8)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()


@contextmanager
def running(command, log, ready, *, environment=None):
    with log.open("wb") as output:
        child = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=output, stderr=output,
                                 env=environment if environment is not None else env())
        try:
            deadline = time.monotonic() + 12
            while child.poll() is None and time.monotonic() < deadline:
                if ready():
                    break
                time.sleep(.04)
            else:
                raise RuntimeError(log.read_text(encoding="utf-8"))
            yield child
        finally:
            stop_process(child)


def wait_access(log):
    return "核查窗  " in log.read_text(encoding="utf-8", errors="replace")


@pytest.fixture
def open_ssh():
    sshd = shutil.which("sshd")
    if sshd is None and Path("/usr/sbin/sshd").is_file():
        sshd = "/usr/sbin/sshd"
    client = shutil.which("ssh")
    keygen = shutil.which("ssh-keygen")
    if os.name != "posix" or not (sshd and client and keygen):
        pytest.skip("本机缺少隔离 OpenSSH 测试所需的客户端、服务端或 Unix 套接字。")

    with tempfile.TemporaryDirectory(prefix="veda-test-sshd-", dir="/tmp") as directory:
        folder = Path(directory)
        ssh_port, extra_port = ports(2)
        login = getpass.getuser()
        alias = "veda-isolated-test"
        for kind in ("host", "client"):
            subprocess.run([keygen, "-q", "-t", "ed25519", "-N", "", "-f", str(folder / kind)],
                           check=True, timeout=5)

        authorized = folder / "authorized_keys"
        authorized.write_bytes((folder / "client.pub").read_bytes())
        authorized.chmod(0o600)
        daemon_config = folder / "sshd_config"
        daemon_config.write_text(
            f"ListenAddress {LOOPBACK}\nPort {ssh_port}\nHostKey {folder}/host\n"
            f"PidFile {folder}/sshd.pid\nAuthorizedKeysFile {authorized}\nAllowUsers {login}\n"
            "UsePAM no\nStrictModes no\nPasswordAuthentication no\nKbdInteractiveAuthentication no\n"
            "PermitRootLogin prohibit-password\nAllowAgentForwarding no\nAllowTcpForwarding local\n"
            "PermitTunnel no\nX11Forwarding no\nLogLevel ERROR\n", encoding="ascii",
        )
        known_hosts = folder / "known_hosts"
        public = " ".join((folder / "host.pub").read_text().split()[:2])
        known_hosts.write_text(f"{alias} {public}\n", encoding="ascii")
        config = folder / "ssh_config"
        config.write_text(
            f"Host {alias}\n HostName {LOOPBACK}\n Port {ssh_port}\n User {login}\n"
            f" IdentityFile {folder}/client\n HostKeyAlias {alias}\n UserKnownHostsFile {known_hosts}\n"
            f" GlobalKnownHostsFile {os.devnull}\n BatchMode yes\n IdentitiesOnly yes\n"
            f" LocalForward {LOOPBACK}:{extra_port} {LOOPBACK}:{ssh_port}\n"
            " GatewayPorts yes\n", encoding="ascii",
        )

        with ExitStack() as stack:
            try:
                stack.enter_context(running([sshd, "-D", "-e", "-f", str(daemon_config)],
                                            folder / "sshd.log", lambda: listening(ssh_port)))
            except RuntimeError as exc:
                pytest.skip(f"隔离 OpenSSH 服务未启动（{exc}）。")
            auth = subprocess.run([client, "-F", str(config), "-o", "ClearAllForwardings=yes",
                                   "-o", "StrictHostKeyChecking=yes", alias, "true"],
                                  stdin=subprocess.DEVNULL, capture_output=True, timeout=8)
            if auth.returncode:
                pytest.skip(f"本机策略不允许临时 OpenSSH 登录（{auth.stderr.decode(errors='replace')}）。")
            yield alias, config, known_hosts, extra_port


def connect_command(ssh, remote, local, **expectations):
    alias, config, _, _ = ssh
    command = [*VEDA, "connect", alias, "--ssh-config", str(config),
               "--web-port", str(remote[0]), "--mcp-port", str(remote[1]),
               "--local-web-port", str(local[0]), "--local-mcp-port", str(local[1])]
    for field, value in expectations.items():
        command.extend(("--" + field.replace("_", "-"), value))
    return command


def test_serve_rejects_existing_mcp_even_for_same_vault(tmp_path):
    vault = bootstrap_vault(tmp_path / "vault", ROOT)
    web, mcp, other_web = ports(3)
    command = serve_command(vault, web, mcp)
    log = tmp_path / "serve.log"
    with running(command, log, lambda: wait_access(log)):
        expected = vault_info(vault, include_location=True)
        assert _verify_pair(web, mcp, None, expected) == expected
        duplicate = subprocess.run(serve_command(vault, other_web, mcp), capture_output=True, text=True,
                                   env=env(), timeout=8)
        assert duplicate.returncode != 0
        assert not duplicate.stdout
        assert not listening(other_web)
        assert _verify_pair(web, mcp, None, expected) == expected
    assert not listening(web)
    assert not listening(mcp)


def test_strict_gateway_boots_with_a_database_token_only(tmp_path, monkeypatch):
    from veda_auth import create_token
    from veda_hosts import _probe_token
    from veda_store import Store

    vault = bootstrap_vault(tmp_path / "vault", ROOT)
    token = create_token(Store(vault), actor_id="strict-probe", actor_type="human",
                         role="read", allowed_projects=["*"])["token"]
    web, mcp = ports(2)
    log = tmp_path / "strict.log"
    with running(serve_command(vault, web, mcp), log, lambda: wait_access(log),
                 environment=env(VEDA_REQUIRE_AUTH="1", VEDA_EMBED_URL="off")):
        expected = vault_info(vault, include_location=True)
        with pytest.raises(OSError, match="MCP 授权失败"):
            _verify_pair(web, mcp, None, expected)
        monkeypatch.setenv("VEDA_MCP_PROBE_TOKEN", token)
        assert _verify_pair(web, mcp, _probe_token(), expected) == expected


def test_launch_starts_and_reuses_the_matching_http_pair(tmp_path, monkeypatch, capsys):
    import veda_hosts

    vault = bootstrap_vault(tmp_path / "vault", ROOT)
    other_vault = bootstrap_vault(tmp_path / "other", ROOT)
    web, mcp, other_web = ports(3)
    children = []
    popen = subprocess.Popen

    def remember_child(*args, **kwargs):
        child = popen(*args, **kwargs)
        children.append(child)
        return child

    monkeypatch.setattr(veda_hosts.subprocess, "Popen", remember_child)
    monkeypatch.delenv("VEDA_MCP_BEARER_TOKEN", raising=False)
    try:
        start_pair(vault, ROOT, web, mcp, open_browser=False)
        assert len(children) == 1
        assert _verify_pair(web, mcp, None, vault_info(vault, include_location=True))["vault_id"]
        assert f"MCP  http://127.0.0.1:{mcp}/mcp" in capsys.readouterr().out
        start_pair(vault, ROOT, web, mcp, open_browser=False)
        assert len(children) == 1
        with pytest.raises(OSError, match="vault_id"):
            start_pair(other_vault, ROOT, web, mcp, open_browser=False)
        with pytest.raises(OSError, match="没有配对"):
            start_pair(vault, ROOT, other_web, mcp, open_browser=False)
        monkeypatch.setattr(veda_hosts, "APP_VERSION", "99.0.0")
        with pytest.raises(OSError, match="请先退出旧服务"):
            start_pair(vault, ROOT, web, mcp, open_browser=False)
        assert len(children) == 1 and children[0].poll() is None
    finally:
        for child in children:
            stop_process(child)


def test_ssh_connect_shares_web_writes_and_mcp_attachment_bytes(tmp_path, open_ssh):
    vault = bootstrap_vault(tmp_path / "共享测试库", ROOT)
    web, mcp, local_web, local_mcp = ports(4)
    identity = vault_info(vault, include_location=True)
    token = secrets.token_urlsafe(24)
    environment = env(VEDA_MCP_BEARER_TOKEN=token)
    host_log = tmp_path / "serve.log"
    tunnel_log = tmp_path / "connect.log"
    command = connect_command(open_ssh, (web, mcp), (local_web, local_mcp),
                              vault_id=identity["vault_id"], vault_location=identity["vault_location"])
    with running(serve_command(vault, web, mcp), host_log, lambda: wait_access(host_log), environment=environment):
        bad_token = subprocess.run(command, capture_output=True, text=True,
                                   env=env(VEDA_MCP_BEARER_TOKEN="mcp-wrong"), timeout=12)
        assert bad_token.returncode != 0
        assert "MCP 授权失败" in bad_token.stderr
        assert not listening(local_web)
        assert not listening(local_mcp)

        with running(command, tunnel_log, lambda: wait_access(tunnel_log), environment=environment):
            access = tunnel_log.read_text(encoding="utf-8")
            browser = f"http://{LOOPBACK}:{local_web}"
            url = f"http://{LOOPBACK}:{local_mcp}/mcp"
            assert f"{browser}/?mcpPort={local_mcp}" in access
            assert url in access
            assert token not in access
            assert not listening(open_ssh[3])
            with httpx2.Client(trust_env=False, timeout=5) as http:
                status = http.get(f"{browser}/api/deployment?mcpPort={local_mcp}")
                assert status.status_code == 200
                assert status.json()["vault_location"] == identity["vault_location"]
                assert url in status.json()["http"]["codex"]
                assert http.get(browser, headers={"Host": "untrusted.example"}).status_code == 403
                wrong_origin = http.post(f"{browser}/api/projects", headers={"Origin": f"http://{LOOPBACK}:{web}"},
                                         json={"name": "跨端口请求"})
                assert wrong_origin.status_code == 403
                created = http.post(f"{browser}/api/projects", headers={"Origin": browser},
                                    json={"name": "仅临时验证附件及共享记录"})
                assert created.status_code == 201
                project = created.json()
                original = b"veda-tunnel-bytes\x00\xff"

                async def upload_and_read():
                    async with httpx2.AsyncClient(trust_env=False, headers={"Authorization": f"Bearer {token}"}) as client:
                        async with streamable_http_client(url, http_client=client) as (read, write):
                            async with ClientSession(read, write, read_timeout_seconds=5) as session:
                                await session.initialize()
                                info = (await session.call_tool("veda_vault_info", {})).structured_content
                                assert info["capabilities"]["register_local_file"] is False
                                result = await session.call_tool("veda_get_context", {"project_id": project["id"]})
                                assert result.structured_content["project"]["name"] == project["name"]
                                result = await session.call_tool("veda_save_asset", {
                                    "project_id": project["id"], "expected_version": project["version"],
                                    "request_id": "via-ssh", "name": "固定验证原件.bin",
                                    "content_base64": base64.b64encode(original).decode("ascii"),
                                })
                                assert not result.is_error
                                asset = result.structured_content
                                page = await session.call_tool("veda_read_asset_bytes", {
                                    "project_id": project["id"], "asset_id": asset["id"],
                                })
                                assert base64.b64decode(page.structured_content["content_base64"]) == original
                                return asset

                asset = asyncio.run(upload_and_read())
                download = http.get(f"{browser}/api/projects/{project['id']}/assets/{asset['id']}/download")
                assert download.content == original
                assert hashlib.sha256(download.content).hexdigest() == asset["sha256"]
        assert not listening(local_web)
        assert not listening(local_mcp)
        assert _verify_pair(web, mcp, token, identity) == identity
    assert token not in host_log.read_text(encoding="utf-8")
    assert "固定验证原件.bin" not in host_log.read_text(encoding="utf-8")


def test_connect_rejects_split_copies_with_identical_vault_id(tmp_path, open_ssh):
    first = bootstrap_vault(tmp_path / "first", ROOT)
    second = export_vault(first, tmp_path / "second", ROOT)
    web, mcp, other_web, other_mcp, local_web, local_mcp = ports(6)
    first_info = vault_info(first, include_location=True)
    second_info = vault_info(second, include_location=True)
    assert first_info["vault_id"] == second_info["vault_id"]
    assert first_info["vault_location"] != second_info["vault_location"]
    first_log = tmp_path / "first.log"
    second_log = tmp_path / "second.log"
    with running(serve_command(first, web, mcp), first_log, lambda: wait_access(first_log)):
        with running(serve_command(second, other_web, other_mcp), second_log, lambda: wait_access(second_log)):
            command = connect_command(open_ssh, (web, other_mcp), (local_web, local_mcp),
                                      vault_id=first_info["vault_id"])
            failure = subprocess.run(command, capture_output=True, text=True, env=env(), timeout=12)
            assert failure.returncode != 0
            assert not failure.stdout
            assert "库位置" in failure.stderr
    assert not listening(local_web)
    assert not listening(local_mcp)


def test_connect_requires_existing_ssh_host_key_and_own_forwarding_ports(open_ssh):
    remote_web, remote_mcp, local_web, local_mcp = ports(4)
    command = connect_command(open_ssh, (remote_web, remote_mcp), (local_web, local_mcp))
    known_hosts = open_ssh[2]
    original = known_hosts.read_bytes()
    try:
        known_hosts.write_bytes(b"")
        unknown = subprocess.run(command, capture_output=True, text=True, env=env(), timeout=12)
        assert unknown.returncode != 0
        assert not unknown.stdout
        assert "Host key verification failed" in unknown.stderr
    finally:
        known_hosts.write_bytes(original)
    with socket.socket() as occupied:
        occupied.bind((LOOPBACK, local_mcp))
        occupied.listen()
        failure = subprocess.run(command, capture_output=True, text=True, env=env(), timeout=12)
        assert failure.returncode != 0
        assert not failure.stdout
        assert "SSH 转发失败" in failure.stderr
        assert not listening(local_web)
