"""Service process: AudioSocket server for Asterisk and a small HTTP API.

HTTP (bound to localhost by default):
- POST /calls/{uuid}  caller, name, exten   (Asterisk dialplan, CURL, before AudioSocket)
- GET  /health        {"ok": true, "active_calls": n}
"""
import asyncio
import logging
import time
import wave

import aiohttp
from aiohttp import web

from . import audiosocket as asock
from .audio import load_ambience
from .call import CallSession
from .fallback import FallbackVoice
from .odoo import Odoo, OdooError

_logger = logging.getLogger(__name__)


class Registry:
    """Call metadata sent by the dialplan, waited for by the AudioSocket connection."""

    def __init__(self, ttl=120):
        self.ttl = ttl
        self._data = {}
        self._events = {}

    def put(self, uuid, data):
        self._purge()
        self._data[uuid] = (time.monotonic(), data)
        self._events.setdefault(uuid, asyncio.Event()).set()

    async def wait(self, uuid, timeout):
        if uuid not in self._data:
            event = self._events.setdefault(uuid, asyncio.Event())
            try:
                await asyncio.wait_for(event.wait(), timeout)
            except asyncio.TimeoutError:
                pass
        self._events.pop(uuid, None)
        entry = self._data.pop(uuid, None)
        return entry[1] if entry else None

    def _purge(self):
        limit = time.monotonic() - self.ttl
        for uuid in [u for u, (at, _d) in self._data.items() if at < limit]:
            self._data.pop(uuid, None)
            self._events.pop(uuid, None)


class App:
    def __init__(self, settings):
        self.settings = settings
        self.registry = Registry()
        self.http = None
        self.odoo = None
        self.ambience = None  # scaled samples of AMBIENCE_WAV, shared by all calls
        self.timezone = None  # of the agent, from Odoo (akd_api_version); None: AGENT_TIMEZONE
        self.languages = set()  # languages of the agent, from Odoo: the only ones a call may start in
        self.fallback = None  # apology played when the agent breaks a call off (FallbackVoice)
        self.fillers = []  # sounds of {{filler}}, one per call, from Odoo (akd_voice_agent 1.5.8)
        self.active = 0
        self._slots = asyncio.Semaphore(settings.max_calls)
        self._servers = []

    async def start(self):
        self.http = aiohttp.ClientSession()
        if self.settings.odoo_enabled:
            self.odoo = Odoo(self.http, self.settings)
            await self._check_odoo()
        else:
            _logger.warning("ODOO_URL / ODOO_API_KEY not set: calls run without CRM data")
        if self.settings.ambience_wav:
            try:
                self.ambience = load_ambience(self.settings.ambience_wav, self.settings.ambience_gain)
                _logger.info("ambience %s, %.1f s, gain %s", self.settings.ambience_wav,
                             len(self.ambience) / 8000, self.settings.ambience_gain)
            except (OSError, ValueError, EOFError, wave.Error) as err:
                _logger.error("ambience not loaded, calls go without it: %s", err)
        if self.settings.agent_failure_fallback:
            self.fallback = FallbackVoice(self.http, self.settings)
            self._prepare = asyncio.create_task(self.fallback.prepare(), name="fallback-phrase")
        audio_server = await asyncio.start_server(self._on_audiosocket, self.settings.audiosocket_host,
                                                  self.settings.audiosocket_port)
        self._servers.append(audio_server)
        runner = web.AppRunner(self.web_app())
        await runner.setup()
        site = web.TCPSite(runner, self.settings.http_host, self.settings.http_port)
        await site.start()
        self._runner = runner
        _logger.info("AudioSocket on %s:%s, HTTP on %s:%s", self.settings.audiosocket_host,
                     self.settings.audiosocket_port, self.settings.http_host, self.settings.http_port)

    async def _check_odoo(self):
        """The akd_voice_agent module (1.1+) does what calls write: say clearly when it is missing.
        Calls still run: the agent talks, reads the customer and the invoices; writes fail politely."""
        try:
            info = await self.odoo.api_version()
        except OdooError as err:
            _logger.error("Odoo: akd.voice.action not available (%s). Install or update the module "
                          "akd_voice_agent to 1.2 or later: tasks, outcomes and transcripts are not saved "
                          "until then.", err)
            return
        if not info.get("enabled", True):
            _logger.error("Odoo: the voice agent is switched off in the AKDEV Moldova Localization settings")
        self.timezone = info.get("timezone") or None
        self.languages = set(info.get("languages") or [])
        self.fillers = list(info.get("fillers") or [])
        if self.settings.elevenlabs_language_override and not self.languages:
            _logger.warning("Odoo does not report the agent's languages (akd_voice_agent older than 1.3): "
                            "calls start in the agent's own language")
        _logger.info("Odoo: voice actions v%s, tools passed on to Odoo: %s, time zone %s", info.get("version"),
                     ", ".join(sorted(self.odoo.passed_on)) or "-", self.timezone or self.settings.agent_timezone)
        if not self.odoo.passed_on:
            _logger.error("Odoo: no tools to pass on: update the module akd_voice_agent to 1.2 or later")

    async def stop(self):
        prepare = getattr(self, "_prepare", None)
        if prepare and not prepare.done():
            prepare.cancel()
        for server in self._servers:
            server.close()
            await server.wait_closed()
        await self._runner.cleanup()
        await self.http.close()

    # ------------------------------------------------------------------ AudioSocket
    async def _on_audiosocket(self, reader, writer):
        if self._slots.locked():
            _logger.warning("all %s call slots busy: call rejected", self.settings.max_calls)
            writer.write(asock.pack(asock.KIND_HANGUP))
            writer.close()
            return
        async with self._slots:
            self.active += 1
            try:
                await CallSession(self, reader, writer).run()
            except Exception:
                _logger.exception("call failed")
                try:
                    writer.close()
                except Exception:
                    pass
            finally:
                self.active -= 1

    # ------------------------------------------------------------------ HTTP
    def web_app(self):
        app = web.Application()
        app.router.add_post("/calls/{uuid}", self._post_call)
        app.router.add_get("/health", self._health)
        return app

    async def _post_call(self, request):
        data = dict(await request.post())
        self.registry.put(request.match_info["uuid"], data)
        return web.Response(text="ok")

    async def _health(self, request):
        return web.json_response({"ok": True, "active_calls": self.active, "max_calls": self.settings.max_calls})
