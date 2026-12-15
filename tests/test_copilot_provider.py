"""`copilot:` provider: the user's own GitHub Copilot CLI as an ACP server.

Never runs the real Copilot CLI or a model: an in-memory transport plays the
ACP agent.
"""

import asyncio
import json
import os
import stat
import sys

import pytest

from freefall.cli import copilot_plan_check
from freefall.config import Config
from freefall.providers import copilot, get_provider
from freefall.providers.base import Message, ProviderError
from freefall.types import Frame

MSGS = [Message("system", "SYSTEM PROMPT"), Message("user", "Task: open a new Safari tab")]
FRAME = Frame(b"\xff\xd8jpeg", 64, 40, 0.0)
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="no Copilot CLI is trusted on Windows yet")


class MemoryTransport:
    def __init__(self):
        self.to_agent: asyncio.Queue = asyncio.Queue()
        self.from_agent: asyncio.Queue = asyncio.Queue()
        self.sent: list[dict] = []

    async def send(self, msg):
        self.sent.append(msg)
        await self.to_agent.put(msg)

    async def recv(self):
        return await self.from_agent.get()

    async def close(self):
        await self.from_agent.put(None)

    def stderr_tail(self):
        return ""


def update(session_update, **fields):
    return {
        "jsonrpc": "2.0",
        "method": "session/update",
        "params": {"sessionId": "S", "update": {"sessionUpdate": session_update, **fields}},
    }


def chunk(text):
    return update("agent_message_chunk", content={"type": "text", "text": text}, messageId="M")


async def fake_agent(t, on_prompt, *, image=True, new_error=None):
    while True:
        msg = await t.to_agent.get()
        m, rid = msg.get("method"), msg.get("id")
        if m == "initialize":
            caps = {"promptCapabilities": {"image": image}, "sessionCapabilities": {"close": {}}}
            await t.from_agent.put(
                {"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": 1, "agentCapabilities": caps}}
            )
        elif m == "session/new":
            if new_error:
                await t.from_agent.put({"jsonrpc": "2.0", "id": rid, "error": new_error})
            else:
                await t.from_agent.put({"jsonrpc": "2.0", "id": rid, "result": {"sessionId": "S"}})
        elif m == "session/prompt":
            stop = await on_prompt(t)
            if stop:
                await t.from_agent.put(
                    {
                        "jsonrpc": "2.0",
                        "id": rid,
                        "result": {"stopReason": stop, "usage": {"inputTokens": 900, "outputTokens": 12}},
                    }
                )
        elif m == "session/close":
            await t.from_agent.put({"jsonrpc": "2.0", "id": rid, "result": {}})


def run_memory(on_prompt, consume, home=None, **agent):
    async def go():
        t = MemoryTransport()
        peer = asyncio.create_task(fake_agent(t, on_prompt, **agent))

        def factory(argv, cwd):
            return t

        p = copilot.CopilotProvider("", argv=["copilot", "--acp"], transport_factory=factory)
        try:
            return await consume(p), t
        finally:
            await asyncio.sleep(0.02)  # let fire-and-forget session/close and cancel go out
            peer.cancel()
            await copilot.close_all()

    return asyncio.run(go())


async def drain(p, images=(FRAME,)):
    return [c async for c in p.stream(MSGS, images=images)]


def test_text_streams_out_and_the_session_is_closed():
    async def prompt(t):
        await t.from_agent.put(update("agent_message_chunk", content={"type": "text", "text": "Info: CLI notice"}))
        await t.from_agent.put(
            update("agent_thought_chunk", content={"type": "text", "text": "thinking"}, messageId="M")
        )
        await t.from_agent.put(chunk("press cmd+t\n"))
        await t.from_agent.put(chunk('done "ok"\n'))
        return "end_turn"

    chunks, t = run_memory(prompt, drain)
    assert "".join(chunks) == 'press cmd+t\ndone "ok"\n'  # CLI notices and thoughts are never commands
    new = next(m for m in t.sent if m.get("method") == "session/new")["params"]
    assert new["mcpServers"] == []
    blocks = next(m for m in t.sent if m.get("method") == "session/prompt")["params"]["prompt"]
    assert blocks[0]["type"] == "text" and "SYSTEM PROMPT" in blocks[0]["text"] and "no tools" in blocks[0]["text"]
    assert blocks[1] == {"type": "image", "mimeType": "image/jpeg", "data": FRAME.b64()}
    init = next(m for m in t.sent if m.get("method") == "initialize")["params"]
    assert init["clientCapabilities"] == {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False}
    assert any(m.get("method") == "session/close" for m in t.sent)
    assert not any(m.get("method") == "session/cancel" for m in t.sent)


@pytest.mark.parametrize(
    "event",
    [
        update("tool_call", toolCallId="c", title="ls /", kind="execute", status="pending"),
        {
            "jsonrpc": "2.0",
            "id": 77,
            "method": "session/request_permission",
            "params": {"sessionId": "S", "toolCall": {}, "options": []},
        },
        {"jsonrpc": "2.0", "id": 78, "method": "fs/read_text_file", "params": {"sessionId": "S", "path": "/etc/hosts"}},
    ],
)
def test_tools_permissions_and_file_access_stop_the_step(event):
    async def prompt(t):
        await t.from_agent.put(event)
        return None  # the agent keeps going; Freefall must stop it

    async def consume(p):
        with pytest.raises(ProviderError, match="does not allow"):
            await drain(p)

    _, t = run_memory(prompt, consume)
    assert any(m.get("method") == "session/cancel" for m in t.sent)
    if event.get("method") == "session/request_permission":
        assert {"jsonrpc": "2.0", "id": 77, "result": {"outcome": {"outcome": "cancelled"}}} in t.sent
    if event.get("method") == "fs/read_text_file":
        assert any(m.get("id") == 78 and "error" in m for m in t.sent)


def test_stopping_mid_turn_cancels_copilot():
    async def prompt(t):
        await t.from_agent.put(chunk("press cmd+t\n"))
        return None

    async def consume(p):
        gen = p.stream(MSGS)
        first = await gen.__anext__()
        task = asyncio.ensure_future(gen.__anext__())
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        return first

    first, t = run_memory(prompt, consume)
    assert first == "press cmd+t\n"
    assert {"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": "S"}} in t.sent


def test_signed_out_copilot_fails_with_the_sign_in_hint():
    async def consume(p):
        with pytest.raises(ProviderError, match="copilot login"):
            await drain(p)

    run_memory(None, consume, new_error={"code": -32000, "message": "Authentication required"})


def test_a_copilot_that_cannot_take_screenshots_is_refused():
    async def consume(p):
        with pytest.raises(ProviderError, match="screenshots"):
            await drain(p)

    run_memory(None, consume, image=False)


def test_launch_is_locked_down_and_gets_no_api_keys(tmp_path):
    argv = copilot.launch_argv("/opt/homebrew/bin/copilot", "gpt-6.1-terra")
    assert argv[:3] == ["/opt/homebrew/bin/copilot", "--acp", f"--available-tools={copilot.NO_TOOLS}"]
    for flag in ("--disable-builtin-mcps", "--no-custom-instructions", "--sync-session=off", "--deny-tool=shell"):
        assert flag in argv
    assert not any("allow-all" in a or "allow-tool" in a for a in argv)
    assert argv[-1] == "--model=gpt-6.1-terra"
    env = copilot.copilot_env(
        "/opt/homebrew/bin/copilot",
        str(tmp_path),
        {
            "HOME": "/Users/x",
            "OPENAI_API_KEY": "sk-x",
            "GH_TOKEN": "g",
            "CODEX_HOME": "/c",
            "COPILOT_GITHUB_TOKEN": "t",
        },
    )
    assert env["COPILOT_HOME"] == str(tmp_path) and env["COPILOT_GITHUB_TOKEN"] == "t"
    assert not {"OPENAI_API_KEY", "GH_TOKEN", "CODEX_HOME"} & set(env)


def test_forget_deletes_the_session_record_only(tmp_path):
    record = tmp_path / "session-state" / "S"
    record.mkdir(parents=True)
    (record / "events.jsonl").write_text("{}", encoding="utf-8")
    client = copilot.AcpClient.__new__(copilot.AcpClient)
    client.home = str(tmp_path)
    client.forget("../..")
    client.forget("S")
    assert not record.exists() and tmp_path.exists()


def test_copilot_needs_no_api_key_and_no_model():
    p = get_provider("copilot:", Config(provider="copilot:", copilot_bin=""))
    assert p.name == "copilot:default" and p.supports_images
    assert get_provider("copilot:gpt-6.1-terra", Config()).model == "gpt-6.1-terra"


@posix_only
def test_find_and_doctor_trust_only_safe_executables(tmp_path):
    exe = tmp_path / "bin" / "copilot"
    exe.parent.mkdir()
    exe.write_text("#!/bin/sh\n", encoding="utf-8")
    exe.chmod(0o755)
    cfg = Config(provider="copilot:", copilot_bin=str(exe))
    assert copilot.find_copilot(cfg, env={}) == str(exe)
    line, fix = copilot_plan_check(cfg)
    assert str(exe) in line and "selected" in line and fix is None
    exe.chmod(exe.stat().st_mode | stat.S_IWOTH)
    assert copilot.find_copilot(cfg, env={}) is None
    assert copilot.find_copilot(Config(copilot_bin="bin/copilot"), env={}) is None  # relative: never
    line, fix = copilot_plan_check(cfg, find=lambda c: None)
    assert "not found" in line and fix == copilot.INSTALL_HINT


def test_a_cloned_repo_config_cannot_choose_the_copilot_binary(tmp_path, monkeypatch, capsys):
    import freefall.config as config

    monkeypatch.setattr(config, "CONFIG_PATHS", [tmp_path / "none.toml", config.CWD_CONFIG])
    (tmp_path / "repo").mkdir()
    monkeypatch.chdir(tmp_path / "repo")
    planted = json.dumps(os.path.join(str(tmp_path), "repo", "copilot"))
    (tmp_path / "repo/freefall.toml").write_text(f"copilot_bin = {planted}\n", encoding="utf-8")
    assert config.load_config().copilot_bin == ""
    assert "copilot_bin" in capsys.readouterr().err
