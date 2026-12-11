import asyncio
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client


ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def isolated_launcher(tmp_path):
    new_home = tmp_path / "新家 目录"
    new_home.mkdir()
    environment = {
        **os.environ,
        "HOME": str(new_home),
        "USERPROFILE": str(new_home),
        "LOCALAPPDATA": str(new_home),
    }
    for name in ("VEDA_DATA_DIR", "VEDA_VAULT"):
        environment.pop(name, None)
    initial = tmp_path / "原始 资料"
    moved = tmp_path / "已移动 📚"

    def run(*arguments, launcher=ROOT / "veda.py", check=True):
        return subprocess.run(
            [sys.executable, str(launcher), *map(str, arguments)],
            cwd=tmp_path,
            env=environment,
            capture_output=True,
            encoding="utf-8",
            check=check,
            timeout=20,
        )

    run("init", initial)
    initial_info = json.loads(run("info", launcher=initial / "veda.py").stdout)
    initial.rename(moved)
    return moved, initial_info, environment, run


def test_moved_entrypoint_opens_same_vault(isolated_launcher):
    moved, initial_info, environment, run = isolated_launcher
    launch = moved / "veda.py"
    info = json.loads(run("info", launcher=launch).stdout)
    assert Path(info["path"]) == moved.resolve()
    assert info["vault_id"] == initial_info["vault_id"]
    assert info["vault_location"] != initial_info["vault_location"]
    assert not (moved / ".venv").exists()
    assert not (Path(environment["HOME"]) / "veda-data").exists()

    missing = moved / "不存在"
    failure = run("--vault", missing, "mcp", launcher=launch, check=False)
    assert failure.returncode != 0
    assert failure.stdout == ""
    assert not missing.exists()

    async def check_stdio():
        parameters = StdioServerParameters(
            command=sys.executable, args=[str(launch), "mcp"], cwd=moved.parent, env=environment
        )
        async with stdio_client(parameters) as (reader, writer):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                result = await session.call_tool("veda_vault_info", {})
                assert not result.is_error
                assert result.structured_content["vault_id"] == info["vault_id"]
                assert result.structured_content["vault_location"] == info["vault_location"]

    asyncio.run(check_stdio())


def test_config_uses_destination_paths_and_preserves_existing_file(isolated_launcher):
    moved, _, _, run = isolated_launcher
    launch = moved / "veda.py"
    assert json.loads(run("config", launcher=launch).stdout)["mcpServers"]["veda"] == {"url": "http://127.0.0.1:8767/mcp"}
    json_result = json.loads(run("config", "--transport", "stdio", launcher=launch).stdout)
    entry = json_result["mcpServers"]["veda"]
    assert Path(entry["command"]).is_file()
    assert entry["args"] == [str(launch), "--vault", str(moved), "mcp"]
    codex = run("config", "--transport", "stdio", "--client", "codex", launcher=launch).stdout
    assert "[mcp_servers.veda]" in codex
    assert json.loads(next(line[7:] for line in codex.splitlines() if line.startswith("args = "))) == entry["args"]
    assert not (moved / ".codex/config.toml").exists()

    output = moved.parent / "existing.json"
    output.write_text("original configuration", encoding="utf-8")
    assert run("config", "--output", output, launcher=launch, check=False).returncode != 0
    assert output.read_text(encoding="utf-8") == "original configuration"


@pytest.mark.parametrize(
    ("client", "expected"),
    [
        ("antigravity", {"serverUrl": "http://127.0.0.1:18767/mcp"}),
        ("claude", {"type": "http", "url": "http://127.0.0.1:18767/mcp"}),
    ],
)
def test_streamable_http_config_uses_client_transport_key(isolated_launcher, client, expected):
    moved, _, _, run = isolated_launcher
    rendered = run(
        "config", "--client", client, "--transport", "streamable-http",
        "--port", 18767, launcher=moved / "veda.py",
    ).stdout
    assert json.loads(rendered)["mcpServers"]["veda"] == expected
