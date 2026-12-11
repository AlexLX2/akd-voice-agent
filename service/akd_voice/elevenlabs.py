"""ElevenLabs Agents conversation over WebSocket.

Protocol as implemented by the official SDK (elevenlabs.conversational_ai.conversation):
- open the signed URL (GET /v1/convai/conversation/get-signed-url?agent_id=...[&branch_id=...]);
- send {"type": "conversation_initiation_client_data", "dynamic_variables": {...}};
- stream {"user_audio_chunk": base64} in the agent's input format;
- receive "conversation_initiation_metadata", "audio" (audio_event.audio_base_64,
  event_id), "interruption" (interruption_event.event_id), "ping" (answer
  {"type": "pong", "event_id"}), "user_transcript", "agent_response",
  "client_tool_call" (answer {"type": "client_tool_result", "tool_call_id", "result", "is_error"}).
The agent closes the socket when the conversation ends (end_call tool or timeout) with code 1000;
another code (or a dropped socket) means the conversation broke off, e.g. "All LLMs have failed".
"""
import asyncio
import base64
import json
import logging

import aiohttp

_logger = logging.getLogger(__name__)


class ElevenLabsError(Exception):
    pass


class Handlers:
    """Callbacks of a conversation; override what is needed. Async except where noted."""

    async def on_metadata(self, conversation_id, input_format, output_format):
        pass

    def on_audio(self, data):  # sync: called for every chunk
        pass

    def on_interruption(self):  # sync
        pass

    async def on_tool_call(self, name, tool_call_id, parameters):
        """Return (result: str, is_error: bool)."""
        return f"Unknown tool {name}", True

    async def on_user_transcript(self, text):
        pass

    async def on_agent_response(self, text):
        pass


class Conversation:
    def __init__(self, session, settings, handlers):
        self.http = session
        self.settings = settings
        self.handlers = handlers
        self.ws = None
        self.conversation_id = None
        self._last_interrupt_id = 0
        self._send_lock = asyncio.Lock()
        self._tool_tasks = set()
        self.close_code = None
        self.close_reason = ""

    async def signed_url(self):
        """Does not depend on the call: start it while the caller is looked up in Odoo."""
        url = f"{self.settings.elevenlabs_base_url}/v1/convai/conversation/get-signed-url"
        headers = {"xi-api-key": self.settings.elevenlabs_api_key}
        params = {"agent_id": self.settings.elevenlabs_agent_id}
        if self.settings.elevenlabs_branch_id:
            params["branch_id"] = self.settings.elevenlabs_branch_id
        async with self.http.get(url, params=params, headers=headers,
                                 timeout=aiohttp.ClientTimeout(total=10)) as response:
            if response.status != 200:
                raise ElevenLabsError(f"signed URL: HTTP {response.status} {(await response.text())[:200]}")
            data = await response.json()
        return data["signed_url"]

    async def open(self, url=None):
        """Open the socket; the conversation starts with start(). Split so that the TLS handshake
        runs while the last Odoo data of the call is still loading."""
        url = url or await self.signed_url()
        self.ws = await self.http.ws_connect(url, heartbeat=None, max_msg_size=0, timeout=aiohttp.ClientWSTimeout(ws_close=5))

    async def start(self, dynamic_variables, overrides=None):
        message = {"type": "conversation_initiation_client_data", "dynamic_variables": dynamic_variables}
        if overrides:
            message["conversation_config_override"] = overrides
        await self._send(message)

    async def connect(self, dynamic_variables, overrides=None):
        await self.open()
        await self.start(dynamic_variables, overrides)

    async def _send(self, message):
        if self.ws is None or self.ws.closed:
            return
        async with self._send_lock:
            try:
                await self.ws.send_str(json.dumps(message))
            except (ConnectionError, RuntimeError) as err:
                _logger.debug("send after close: %s", err)

    async def send_audio(self, data):
        if data:
            await self._send({"user_audio_chunk": base64.b64encode(data).decode()})

    async def run(self):
        """Receive until the agent or the network closes the conversation."""
        while True:
            msg = await self.ws.receive()
            if msg.type == aiohttp.WSMsgType.TEXT:
                try:
                    message = json.loads(msg.data)
                except ValueError:
                    continue
                await self._dispatch(message)
            elif msg.type == aiohttp.WSMsgType.CLOSE:
                self.close_code, self.close_reason = msg.data, msg.extra or ""
                break
            elif msg.type == aiohttp.WSMsgType.ERROR:
                self.close_reason = f"{type(msg.data).__name__}: {msg.data}"
                break
            elif msg.type in (aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED):
                break
        if self.close_code is None:
            self.close_code = self.ws.close_code
        for task in list(self._tool_tasks):
            task.cancel()

    @property
    def failed(self):
        """The agent broke the conversation off instead of ending it (any close but 1000)."""
        return self.close_code != aiohttp.WSCloseCode.OK

    async def _dispatch(self, message):
        kind = message.get("type")
        if kind == "audio":
            event = message.get("audio_event") or {}
            if int(event.get("event_id") or 0) <= self._last_interrupt_id:
                return
            self.handlers.on_audio(base64.b64decode(event.get("audio_base_64") or ""))
        elif kind == "interruption":
            event = message.get("interruption_event") or {}
            self._last_interrupt_id = int(event.get("event_id") or 0)
            self.handlers.on_interruption()
        elif kind == "ping":
            event = message.get("ping_event") or {}
            await self._send({"type": "pong", "event_id": event.get("event_id")})
        elif kind == "conversation_initiation_metadata":
            event = message.get("conversation_initiation_metadata_event") or {}
            self.conversation_id = event.get("conversation_id")
            await self.handlers.on_metadata(
                self.conversation_id,
                event.get("user_input_audio_format") or self.settings.elevenlabs_input_format,
                event.get("agent_output_audio_format") or self.settings.elevenlabs_output_format,
            )
        elif kind == "user_transcript":
            text = (message.get("user_transcription_event") or {}).get("user_transcript", "").strip()
            if text:
                await self.handlers.on_user_transcript(text)
        elif kind == "agent_response":
            text = (message.get("agent_response_event") or {}).get("agent_response", "").strip()
            if text:
                await self.handlers.on_agent_response(text)
        elif kind == "error":
            _logger.warning("conversation %s: error event %s", self.conversation_id, str(message)[:300])
        elif kind == "client_tool_call":
            call = message.get("client_tool_call") or {}
            task = asyncio.create_task(self._run_tool(call))
            self._tool_tasks.add(task)
            task.add_done_callback(self._tool_tasks.discard)

    async def _run_tool(self, call):
        tool_call_id = call.get("tool_call_id")
        name = call.get("tool_name")
        try:
            result, is_error = await self.handlers.on_tool_call(name, tool_call_id, call.get("parameters") or {})
        except Exception as err:  # the agent must always get an answer
            _logger.exception("tool %s failed", name)
            result, is_error = f"{type(err).__name__}: {err}", True
        if call.get("expects_response", True):
            await self._send({"type": "client_tool_result", "tool_call_id": tool_call_id,
                              "result": result, "is_error": is_error})

    async def close(self):
        if self.ws is not None and not self.ws.closed:
            await self.ws.close()
