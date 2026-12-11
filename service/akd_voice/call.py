"""One phone call: Asterisk AudioSocket <-> ElevenLabs agent, with Odoo context and tools."""
import asyncio
import logging
import random

from . import audiosocket as asock
from .audio import AmbienceLoop, Converter
from .context import CallContext, resolve
from .elevenlabs import Conversation, Handlers
from .fallback import language_of
from .latency import LatencyMeter
from .odoo import OdooError
from .tools import Tools, prefetch_invoices

_logger = logging.getLogger(__name__)

# user audio is sent to the agent in 40 ms chunks: low latency without a message every 20 ms
UPLINK_BYTES = asock.FRAME_BYTES * 2


class CallSession(Handlers):
    def __init__(self, app, reader, writer):
        self.app = app
        self.settings = app.settings
        self.reader = reader
        self.writer = writer
        self.ctx = CallContext(timezone=getattr(app, "timezone", None) or self.settings.agent_timezone,
                               agent_id=self.settings.elevenlabs_agent_id)
        ambience = getattr(app, "ambience", None)
        self.pacer = asock.Pacer(writer, AmbienceLoop(ambience) if ambience is not None else None)
        self.converter = Converter(self.settings.elevenlabs_input_format, self.settings.elevenlabs_output_format)
        self.conversation = None
        self.tools = None
        self.latency = LatencyMeter()

    def log(self, level, message, *args):
        _logger.log(level, "call %s: " + message, self.ctx.uuid or "?", *args)

    # ------------------------------------------------------------------ main flow
    async def run(self):
        first = await asock.read_message(self.reader)
        if not first or first[0] != asock.KIND_UUID:
            self.log(logging.WARNING, "connection without UUID")
            return await self._close_socket()
        self.ctx.uuid = asock.parse_uuid(first[1])
        # the signed URL does not depend on the caller: fetch it while Odoo is asked who calls
        self.conversation = Conversation(self.app.http, self.settings, self)
        signed_url = asyncio.create_task(self.conversation.signed_url(), name="signed-url")
        meta = await self.app.registry.wait(self.ctx.uuid, timeout=2.0) or {}
        self.ctx.caller = (meta.get("caller") or "").strip()
        self.ctx.exten = (meta.get("exten") or "").strip()
        self.log(logging.INFO, "from %r", self.ctx.caller)

        await resolve(self.app.odoo, self.ctx)
        self.tools = Tools(self.app.odoo, self.ctx)
        self.log(logging.INFO, "%s, partner %s, purpose %r", self.ctx.direction,
                 self.ctx.partner_id or "unknown", self.ctx.purpose)

        # invoices load while the socket to the agent opens (TLS handshake)
        invoices = (asyncio.create_task(prefetch_invoices(self.app.odoo, self.ctx), name="invoices")
                    if self.settings.prefetch_invoices else None)
        try:
            await self.conversation.open(await signed_url)
            if invoices:
                await invoices
            await self.conversation.start(self._variables(), self._overrides())
        except Exception as err:
            self.log(logging.ERROR, "agent not reachable: %s", err)
            for task in (signed_url, invoices):
                if task and not task.done():
                    task.cancel()
            await self.conversation.close()
            self.pacer.start()
            await self._agent_failed(f"agent not reachable: {err}")
            await self.pacer.wait_drained(timeout=15)
            await self._hangup()
            await self.pacer.close()
            return await self._close_socket()

        self.pacer.start()
        receive = asyncio.create_task(self.conversation.run(), name="agent")
        uplink = asyncio.create_task(self._uplink(), name="uplink")
        done, pending = await asyncio.wait({receive, uplink}, timeout=self.settings.max_call_seconds,
                                           return_when=asyncio.FIRST_COMPLETED)
        if receive in done:
            # the agent ended the conversation: let the last phrase play, then hang up
            conversation = self.conversation
            self.log(logging.INFO, "agent closed the conversation: code %s %s", conversation.close_code,
                     conversation.close_reason)
            if conversation.failed:
                await self._agent_failed(f"code {conversation.close_code} {conversation.close_reason}".strip())
            await self.pacer.wait_drained(timeout=15)
            await self._hangup()
        elif not done:
            self.log(logging.WARNING, "longer than %ss, hanging up", self.settings.max_call_seconds)
            await self._hangup()
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        await self.conversation.close()
        await self.pacer.close()
        await self._close_socket()
        await self._save_transcript()
        summary = self.latency.summary()
        self.log(logging.INFO, "finished, conversation %s, response latency %s", self.conversation.conversation_id,
                 f"median {summary['median_ms']} ms, max {summary['max_ms']} ms over {summary['turns']} turns"
                 if summary else "not measured")

    async def _agent_failed(self, reason):
        """The agent broke the call off: say sorry in the language of the conversation and ask Odoo
        for a call back, at the same time; the caller is not left with silence and nobody to call."""
        fallback = getattr(self.app, "fallback", None)
        if fallback is None:
            return
        said = [text for who, text in self.ctx.transcript if who == "agent"]
        heard = [text for who, text in self.ctx.transcript if who == "user"]
        known = [code for code in self.ctx.language_codes() if code in (getattr(self.app, "languages", None) or ())]
        lang = (language_of(said) or language_of(heard) or self.ctx.start_lang or (known[0] if known else "")
                or fallback.language)
        self.log(logging.WARNING, "agent failed (%s): apology in %s, call back asked from Odoo", reason, lang)
        audio, _task = await asyncio.gather(fallback.audio_for(lang), self._ask_call_back(reason, lang))
        if audio:
            self.pacer.clear()
            self.pacer.feed(audio)
            self.ctx.transcript.append(("agent", fallback.text(lang)))

    async def _ask_call_back(self, reason, lang):
        odoo = self.app.odoo
        if odoo is None:
            return
        conversation = getattr(self.conversation, "conversation_id", None) or "-"
        details = (f"Голосовой агент прервал разговор из-за сбоя ({reason}); клиенту сказано, что мы перезвоним. "
                   f"Язык разговора: {lang}. Разговор ElevenLabs: {conversation}.")
        try:
            answer = await odoo.action("akd_create_task", title="Перезвонить: звонок прервался из-за сбоя",
                                       details=details, kind="callback", **self.ctx.odoo_refs())
        except OdooError as err:
            self.log(logging.ERROR, "call back not asked from Odoo: %s", err)
            return
        self.ctx.remember_call(answer)
        if not answer.get("ok"):
            self.log(logging.ERROR, "call back refused by Odoo: %s", answer.get("message") or answer.get("error"))

    def _variables(self):
        """Variables of the conversation; {{filler}}: the agent says one filler per answer, and each call
        gets one of the sounds set in Odoo (without it the agent's first sound)."""
        variables = self.ctx.dynamic_variables()
        fillers = getattr(self.app, "fillers", None)
        if fillers:
            variables["filler"] = random.choice(fillers)
        return variables

    def _overrides(self):
        """Start in the customer's language, only if the agent speaks it: the language the number spoke
        in its last call (Odoo remembers it), else the language of the Odoo contact.

        The agent's languages come from Odoo (akd_api_version); without them the agent's own language
        is kept: a contact left on the default English must not turn a Romanian/Russian line English."""
        codes = self.ctx.language_codes()
        if not (self.settings.elevenlabs_language_override and codes):
            return None
        languages = getattr(self.app, "languages", None) or set()
        for lang in codes:
            if lang in languages:
                self.ctx.start_lang = lang
                if lang == self.ctx.spoken_lang:
                    self.log(logging.INFO, "starts in %s: the language of the last call from this number", lang)
                return {"agent": {"language": lang}}
        if languages:
            self.log(logging.INFO, "language %s of the customer is not one of the agent's (%s): kept",
                     "/".join(codes), ", ".join(sorted(languages)))
        return None

    async def _uplink(self):
        """Caller audio to the agent until the caller hangs up."""
        chunk = bytearray()
        while True:
            message = await asock.read_message(self.reader)
            if message is None:
                return
            kind, payload = message
            if kind == asock.KIND_AUDIO:
                self.latency.caller_audio(payload)
                chunk.extend(payload)
                if len(chunk) >= UPLINK_BYTES:
                    await self.conversation.send_audio(self.converter.to_agent(bytes(chunk)))
                    chunk.clear()
            elif kind == asock.KIND_HANGUP:
                return
            elif kind == asock.KIND_ERROR:
                self.log(logging.WARNING, "Asterisk error %s", payload.hex())
                return
            elif kind == asock.KIND_DTMF:
                self.log(logging.INFO, "DTMF %s", payload.decode(errors="replace"))

    async def _hangup(self):
        try:
            self.writer.write(asock.pack(asock.KIND_HANGUP))
            await self.writer.drain()
        except (ConnectionError, RuntimeError):
            pass

    async def _close_socket(self):
        try:
            self.writer.close()
            await self.writer.wait_closed()
        except (ConnectionError, RuntimeError):
            pass

    async def _save_transcript(self):
        odoo = self.app.odoo
        if odoo is None or not self.settings.odoo_log_transcript or not self.ctx.transcript:
            return
        lines = [{"who": who, "text": text} for who, text in self.ctx.transcript]
        try:
            answer = await odoo.action("akd_log_transcript", lines=lines, **self.ctx.odoo_refs())
            if not answer.get("ok"):
                self.log(logging.WARNING, "transcript not saved: %s", answer.get("error"))
        except OdooError as err:
            self.log(logging.WARNING, "transcript not saved: %s", err)

    # ------------------------------------------------------------------ agent events
    async def on_metadata(self, conversation_id, input_format, output_format):
        self.log(logging.INFO, "conversation %s, audio in %s out %s", conversation_id, input_format, output_format)
        if (input_format, output_format) != (self.settings.elevenlabs_input_format,
                                             self.settings.elevenlabs_output_format):
            self.converter = Converter(input_format, output_format)

    def on_audio(self, data):
        latency = self.latency.agent_audio()
        if latency is not None:
            self.log(logging.INFO, "response latency %d ms (caller silent -> agent audio)", latency * 1000)
        self.pacer.feed(self.converter.from_agent(data))

    def on_interruption(self):
        self.pacer.clear()

    async def on_tool_call(self, name, tool_call_id, parameters):
        self.log(logging.INFO, "tool %s %s", name, parameters)
        return await self.tools(name, parameters)

    async def on_user_transcript(self, text):
        self.ctx.transcript.append(("user", text))

    async def on_agent_response(self, text):
        self.ctx.transcript.append(("agent", text))
