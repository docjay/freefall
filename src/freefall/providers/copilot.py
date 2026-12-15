"""GitHub Copilot provider: plans through the user's own Copilot CLI.

`copilot:` runs the Copilot CLI the user already installed and signed in with
(`copilot login`) as an Agent Client Protocol server (`copilot --acp`,
JSON-RPC 2.0 over stdio, one JSON object per line). People with a Copilot
plan can then run Freefall without an API key. It speaks the public ACP
protocol only: no vendor SDK, no Copilot token is read, exchanged or forwarded.

What Freefall does and does not do here:

- It finds `copilot` the same way the ChatGPT provider finds `codex`: the
  usual install folders, then absolute PATH folders, or an absolute
  `copilot_bin` / FREEFALL_COPILOT_BIN. The file and its folder must be owned
  by root, an admin or the user and not writable by others. It never installs
  or downloads it.
- Copilot runs locked down: no tools at all (the tool allow-list holds a
  single name no tool has), built-in MCP servers off, no custom instructions,
  no ask-user form, no auto-update, no session sync, no client telemetry, and
  a trimmed environment with none of the brain's API keys.
- Copilot runs with its own empty COPILOT_HOME (a private temporary folder
  removed when the process stops), so the user's plugins, hooks, skills,
  MCP servers, memories and instructions never load. Sign-in still comes from
  the system credential store that `copilot login` wrote to.
- Copilot records every session (including screenshots) under COPILOT_HOME;
  each Freefall turn closes its session and deletes that record at once.
- The model streams command lines as plain text, so they go through the same
  LineParser, safety gate and mode (dry-run, background, drive) as every other
  provider. A tool call or permission request is refused, the turn is
  cancelled and the step fails closed.

Each `stream()` call is one new session with one prompt: the brain sends a
fresh system prompt and context every turn, so no history is kept in Copilot.
One ACP server is shared per event loop and command line.
"""

from __future__ import annotations

import asyncio
import atexit
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Sequence

from .. import __version__
from .base import Frame, Message, ProviderError, StreamTiming, ToolSpec
from .chatgpt import ProcessTransport, Transport, child_env, find_trusted_cli, ownership_issue

ACP_PROTOCOL_VERSION = 1
# The tool allow-list must not be empty (an empty list means "no restriction"),
# so it names one tool that does not exist: Copilot then offers the model none.
NO_TOOLS = "freefall_no_tools"
DENIED_TOOLS = ("shell", "write", "read", "url", "memory")

PREAMBLE = (
    "You are running inside Freefall through the GitHub Copilot CLI. You have no tools. "
    "Answer only with Freefall command lines, one per line, in the grammar from the instructions below. "
    "Freefall checks every line with its safety gate before anything happens.\n\n"
)

SIGN_IN_HINT = "Run `copilot login` in Terminal and sign in with a GitHub account that has Copilot."
INSTALL_HINT = (
    "Freefall could not find a trusted GitHub Copilot CLI. Install it yourself (see gh.io/copilot-cli), "
    "run `copilot login`, or set copilot_bin / FREEFALL_COPILOT_BIN to its absolute path."
)


def find_copilot(config: Any = None, env: dict[str, str] | None = None, home: Path | None = None) -> str | None:
    """Absolute path to the user's Copilot CLI, or None. Looks only; never installs."""
    env = os.environ if env is None else env
    explicit = getattr(config, "copilot_bin", "") or env.get("FREEFALL_COPILOT_BIN") or ""
    return find_trusted_cli("copilot", explicit, env, home)


def launch_argv(copilot: str, model: str = "") -> list[str]:
    argv = [
        copilot,
        "--acp",
        f"--available-tools={NO_TOOLS}",
        *(f"--deny-tool={t}" for t in DENIED_TOOLS),
        "--disable-builtin-mcps",
        "--no-custom-instructions",
        "--no-ask-user",
        "--no-auto-update",
        "--sync-session=off",
        "--disable-client-telemetry",
        "--disallow-temp-dir",
    ]
    if model:
        argv.append(f"--model={model}")
    return argv


def copilot_env(copilot: str, copilot_home: str, env: dict[str, str] | None = None) -> dict[str, str]:
    """`child_env` for Copilot: no API keys, its own empty COPILOT_HOME. Only
    COPILOT_GITHUB_TOKEN (Copilot's own sign-in variable) is passed through."""
    env = os.environ if env is None else env
    out = child_env(copilot, env)
    out.pop("CODEX_HOME", None)
    if env.get("COPILOT_GITHUB_TOKEN"):
        out["COPILOT_GITHUB_TOKEN"] = env["COPILOT_GITHUB_TOKEN"]
    out["COPILOT_HOME"] = copilot_home
    out["COPILOT_AUTO_UPDATE"] = "false"
    out["COPILOT_DISABLE_LOGIN_SHELL_ENV"] = "1"
    out["COPILOT_DISABLE_DESKTOP_NOTIFICATIONS"] = "1"
    return out


_HOMES: set[str] = set()


@atexit.register
def _remove_homes() -> None:
    for home in list(_HOMES):
        shutil.rmtree(home, ignore_errors=True)


def _new_home() -> str:
    home = tempfile.mkdtemp(prefix="freefall-copilot-")  # 0700
    _HOMES.add(home)
    return home


# ------------------------------------------------------------------ JSON-RPC client
class AcpClient:
    """JSON-RPC 2.0 client for an ACP agent. Routes `session/update`
    notifications and agent requests to the session they belong to; refuses
    every agent request (permissions, files, terminals)."""

    def __init__(self, transport: Transport, home: str | None = None):
        self.t = transport
        self.home = home
        self._next = 0
        self._pending: dict[Any, asyncio.Future] = {}
        self._sessions: dict[str, asyncio.Queue] = {}
        self._reader: asyncio.Task | None = None
        self.closed = False
        self.loop = asyncio.get_running_loop()
        self.can_close_sessions = False

    async def start(self) -> None:
        self._reader = asyncio.create_task(self._read_loop())
        init = await self.request(
            "initialize",
            {
                "protocolVersion": ACP_PROTOCOL_VERSION,
                "clientCapabilities": {"fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False},
                "clientInfo": {"name": "freefall", "title": "Freefall", "version": __version__},
            },
            timeout=30,
        )
        caps = (init or {}).get("agentCapabilities") or {}
        if not (caps.get("promptCapabilities") or {}).get("image"):
            raise ProviderError(
                "this Copilot CLI does not accept screenshots over ACP; update it with `copilot update`"
            )
        self.can_close_sessions = "close" in (caps.get("sessionCapabilities") or {})

    async def _read_loop(self) -> None:
        try:
            while (msg := await self.t.recv()) is not None:
                params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
                if "method" in msg:
                    q = self._sessions.get(str(params.get("sessionId") or ""))
                    if "id" in msg:
                        await self._refuse(msg)
                    if q is not None:
                        q.put_nowait(msg)
                elif "id" in msg:
                    fut = self._pending.pop(msg["id"], None)
                    if fut and not fut.done():
                        fut.set_result(msg)
        except ProviderError:
            pass
        finally:
            self.closed = True
            tail = self.t.stderr_tail()
            gone = ProviderError("the Copilot CLI stopped" + (f": {tail}" if tail else ""))
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(gone)
            self._pending.clear()
            for q in self._sessions.values():
                q.put_nowait(None)

    async def _refuse(self, msg: dict) -> None:
        if msg.get("method") == "session/request_permission":
            await self.reply(msg, {"outcome": {"outcome": "cancelled"}})
        else:
            await self.reply(msg, error={"code": -32601, "message": "not supported by Freefall"})

    async def request(self, method: str, params: dict, timeout: float = 60) -> Any:
        if self.closed:
            raise ProviderError("the Copilot CLI is not running")
        self._next += 1
        rid = self._next
        fut = asyncio.get_running_loop().create_future()
        self._pending[rid] = fut
        await self.t.send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params})
        try:
            msg = await asyncio.wait_for(fut, timeout)
        except asyncio.TimeoutError as exc:
            self._pending.pop(rid, None)
            raise ProviderError(f"the Copilot CLI did not answer {method} in {timeout:.0f} s") from exc
        if "error" in msg:
            err = msg["error"] if isinstance(msg["error"], dict) else {}
            text = str(err.get("message") or "error")[:200]
            if err.get("code") == -32000 or "auth" in text.lower() or "login" in text.lower():
                raise ProviderError(f"the Copilot CLI is not signed in ({text}). {SIGN_IN_HINT}")
            raise ProviderError(f"Copilot {method} failed: {text}")
        return msg.get("result")

    async def notify(self, method: str, params: dict) -> None:
        if not self.closed:
            await self.t.send({"jsonrpc": "2.0", "method": method, "params": params})

    async def reply(self, request: dict, result: Any = None, error: dict | None = None) -> None:
        body: dict[str, Any] = {"jsonrpc": "2.0", "id": request["id"]}
        body.update({"error": error} if error is not None else {"result": result})
        try:
            await self.t.send(body)
        except ProviderError:
            pass

    def subscribe(self, session_id: str) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue()
        self._sessions[session_id] = q
        if self.closed:
            q.put_nowait(None)
        return q

    def unsubscribe(self, session_id: str) -> None:
        self._sessions.pop(session_id, None)

    def forget(self, session_id: str) -> None:
        """Delete Copilot's record of a session (prompt text and screenshots)."""
        if self.home and session_id and "/" not in session_id and session_id not in (".", ".."):
            shutil.rmtree(os.path.join(self.home, "session-state", session_id), ignore_errors=True)

    async def close(self) -> None:
        self.closed = True
        await self.t.close()
        if self._reader:
            self._reader.cancel()
        if self.home:
            shutil.rmtree(self.home, ignore_errors=True)
            _HOMES.discard(self.home)


_CLIENTS: dict[tuple[str, ...], AcpClient] = {}
_LOCKS: dict[tuple[str, ...], tuple[asyncio.AbstractEventLoop, asyncio.Lock]] = {}


async def shared_client(
    argv: list[str], cwd: str | None, transport_factory: Callable[[list[str], str | None], Transport] | None = None
) -> AcpClient:
    loop = asyncio.get_running_loop()
    key = tuple(argv)
    if key not in _LOCKS or _LOCKS[key][0] is not loop:
        _LOCKS[key] = (loop, asyncio.Lock())
    async with _LOCKS[key][1]:
        client = _CLIENTS.get(key)
        if client is not None and not client.closed and client.loop is loop:
            return client
        home: str | None = None
        if transport_factory is not None:
            transport = transport_factory(argv, cwd)
        else:
            home = _new_home()
            transport = ProcessTransport(argv, cwd, env=copilot_env(argv[0], home), label="Copilot CLI")
        if hasattr(transport, "start"):
            await transport.start()
        client = AcpClient(transport, home)
        try:
            await client.start()
        except BaseException:
            await client.close()
            raise
        _CLIENTS[key] = client
        return client


async def close_all() -> None:
    """Stop every ACP server this process started (tests, shutdown)."""
    for key, client in list(_CLIENTS.items()):
        _CLIENTS.pop(key, None)
        await client.close()
    _LOCKS.clear()


# ------------------------------------------------------------------------ provider
def build_prompt(messages: Sequence[Message], images: Sequence[Frame]) -> list[dict]:
    """ACP prompt blocks. ACP has no system role, so the instructions lead the
    text block. Images go inline as base64, never to disk."""
    system = "\n\n".join(m.content for m in messages if m.role == "system" and m.content)
    convo = [m for m in messages if m.role != "system" and m.content]
    if len(convo) == 1:
        text = convo[0].content
    else:
        text = "\n\n".join(f"[{m.role}]\n{m.content}" for m in convo)
    text = text or "Look at the screen and choose the next commands."
    blocks: list[dict] = [{"type": "text", "text": f"{PREAMBLE}{system}\n\n---\n\n{text}"}]
    blocks += [{"type": "image", "mimeType": f.mime, "data": f.b64()} for f in images]
    return blocks


class CopilotProvider:
    """Plans with the user's GitHub Copilot plan through their own Copilot CLI."""

    supports_images = True
    supports_audio_in = False
    coordinate_space = "pixels"

    def __init__(
        self,
        model: str = "",
        *,
        copilot_bin: str | None = None,
        workdir: str | None = None,
        argv: list[str] | None = None,
        transport_factory: Callable[[list[str], str | None], Transport] | None = None,
        turn_timeout_s: float = 90.0,
    ):
        self.model = "" if model in ("", "default") else model
        self.name = f"copilot:{self.model or 'default'}"
        self.copilot_bin = copilot_bin
        self.workdir = workdir
        self._argv = argv
        self._factory = transport_factory
        self.turn_timeout_s = turn_timeout_s
        self.timing = StreamTiming()

    def _launch(self) -> list[str]:
        if self._argv is None:
            if not self.copilot_bin:
                raise ProviderError(ownership_issue() or INSTALL_HINT)
            self._argv = launch_argv(self.copilot_bin, self.model)
        return self._argv

    async def _client(self) -> AcpClient:
        argv = self._launch()
        if self.workdir:
            Path(self.workdir).mkdir(mode=0o700, parents=True, exist_ok=True)
        return await shared_client(argv, self.workdir, self._factory)

    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        self.timing = StreamTiming()
        client = await self._client()
        cwd = self.workdir or str(Path.home())
        created = await client.request("session/new", {"cwd": cwd, "mcpServers": []})
        session_id = str((created or {}).get("sessionId") or "")
        if not session_id:
            raise ProviderError("Copilot session/new returned no session id")
        queue = client.subscribe(session_id)
        prompt = asyncio.ensure_future(
            client.request(
                "session/prompt",
                {"sessionId": session_id, "prompt": build_prompt(messages, images)},
                timeout=self.turn_timeout_s + 5,
            )
        )
        finished = False
        getter: asyncio.Future | None = None
        try:
            self.timing.mark_headers()
            # A deadline per read, not asyncio.timeout(): that would span the
            # yields below and could cancel the brain's own task.
            deadline = asyncio.get_running_loop().time() + self.turn_timeout_s
            while True:
                left = deadline - asyncio.get_running_loop().time()
                if left <= 0:
                    raise TimeoutError
                getter = asyncio.ensure_future(queue.get())
                done, _ = await asyncio.wait({getter, prompt}, timeout=left, return_when=asyncio.FIRST_COMPLETED)
                if not done:
                    raise TimeoutError
                if getter not in done:
                    # The prompt answered: drain anything already queued, then stop.
                    while not queue.empty():
                        chunk = self._handle(queue.get_nowait(), client)
                        if chunk:
                            self.timing.mark_token()
                            yield chunk
                    result = prompt.result() or {}
                    finished = True
                    self._usage(result.get("usage") or {})
                    reason = result.get("stopReason")
                    if reason not in (None, "end_turn"):
                        raise ProviderError(f"the Copilot turn stopped early ({reason})")
                    break
                chunk = self._handle(getter.result(), client)
                if chunk:
                    self.timing.mark_token()
                    yield chunk
        except TimeoutError as exc:
            raise ProviderError(f"the Copilot turn took longer than {self.turn_timeout_s:.0f} s") from exc
        finally:
            if getter is not None and not getter.done():
                getter.cancel()
            client.unsubscribe(session_id)
            if not finished and not client.closed:
                # Stopped (Esc twice, a new utterance, an error): stop Copilot too.
                prompt.cancel()
                self._fire(client.notify("session/cancel", {"sessionId": session_id}))
            if client.can_close_sessions and not client.closed:
                self._fire(self._close_session(client, session_id))
            else:
                client.forget(session_id)
            self.timing.mark_done()

    @staticmethod
    async def _close_session(client: AcpClient, session_id: str) -> None:
        try:
            await client.request("session/close", {"sessionId": session_id}, timeout=5)
        finally:
            client.forget(session_id)

    @staticmethod
    def _fire(coro: Any) -> None:
        """Fire and forget, so cancellation is never held up."""
        try:
            task = asyncio.ensure_future(coro)
            task.add_done_callback(lambda t: t.cancelled() or t.exception())
        except RuntimeError:
            coro.close()  # the event loop is already shutting down

    def _usage(self, usage: dict) -> None:
        self.timing.input_tokens = usage.get("inputTokens", self.timing.input_tokens)
        self.timing.output_tokens = usage.get("outputTokens", self.timing.output_tokens)

    @staticmethod
    def _handle(msg: dict | None, client: AcpClient) -> str:
        """Text to yield for one routed message; raises to stop the step."""
        if msg is None:
            tail = client.t.stderr_tail()
            raise ProviderError("the Copilot CLI stopped mid-turn" + (f": {tail}" if tail else ""))
        method = msg.get("method")
        if "id" in msg:  # an agent request: already refused by the client
            raise ProviderError(
                f"Copilot asked for {method or 'a request'}, which Freefall does not allow; the step was stopped"
            )
        update = (msg.get("params") or {}).get("update") or {}
        kind = update.get("sessionUpdate")
        if kind in ("tool_call", "tool_call_update"):
            raise ProviderError("Copilot started a tool call, which Freefall does not allow; the step was stopped")
        # Only the model's own reply carries a messageId. The CLI also reports
        # notices (such as its tool allow-list warning) as message chunks
        # without one; those are never command lines.
        if kind == "agent_message_chunk" and update.get("messageId"):
            content = update.get("content") or {}
            if content.get("type") == "text":
                return str(content.get("text") or "")
        return ""


def create(model: str, config: Any) -> CopilotProvider:
    data_dir = Path(getattr(config, "data_dir", "") or Path.home() / ".freefall").expanduser()
    return CopilotProvider(model, copilot_bin=find_copilot(config), workdir=str(data_dir / "copilot-workdir"))
