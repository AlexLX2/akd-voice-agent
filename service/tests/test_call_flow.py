"""A whole call: fake Asterisk (AudioSocket), fake ElevenLabs agent, fake Odoo JSON-2."""
import asyncio
import base64
import json
import re
import socket
import uuid as uuidlib

import aiohttp
import pytest
from aiohttp import web

from akd_voice import audiosocket as asock
from akd_voice.context import CallContext
from akd_voice.tools import Tools
from akd_voice.app import App
from akd_voice.config import Settings


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeOdoo:
    def __init__(self, pending=True, known=True):
        self.calls = []
        self.pending = pending
        self.known = known
        self.actions = True  # akd_voice_agent 1.2 installed
        self.tools = ["record_outcome", "create_task"]  # tools Odoo handles
        self.caller_lang = None  # akd_voice_agent before 1.5: Odoo does not remember languages
        self.fillers = None  # akd_voice_agent before 1.5.8: no {{filler}}

    def actions_called(self, method):
        return [body for model, name, body in self.calls if (model, name) == ("akd.voice.action", method)]

    async def handle(self, request):
        model, method = request.match_info["model"], request.match_info["method"]
        assert request.headers["Authorization"] == "bearer odoo-key"
        assert request.headers["X-Odoo-Database"] == "testdb"
        body = await request.json()
        self.calls.append((model, method, body))
        if method == "akd_lookup_phone":
            if not self.known:
                return web.json_response({"found": False, "pending_call": None})
            return web.json_response({
                "found": True, "partner_id": 7, "name": "Client SRL", "lang": "ro_RO",
                "email": False, "salesperson": "Ion Manager",
                "pending_call": {"id": 55, "callid": "c1", "purpose": "INV/2026/00012, 1250 MDL"} if self.pending else None,
            })
        if (model, method) == ("akd.pbx.call", "search_read"):
            return web.json_response([])
        if (model, method) == ("res.partner", "read"):
            return web.json_response([{"id": 7, "display_name": "Client SRL", "lang": "ro_RO",
                                       "user_id": [2, "Ion Manager"], "commercial_partner_id": [7, "Client SRL"]}])
        if (model, method) == ("account.move", "search_read"):
            return web.json_response([{"name": "INV/2026/00012", "invoice_date": "2026-10-01",
                                       "invoice_date_due": "2026-10-31", "amount_total": 1250.0,
                                       "amount_residual": 1250.0, "currency_id": [1, "MDL"]}])
        if model == "akd.voice.action":
            if not self.actions:
                return web.json_response({"message": "akd.voice.action not found"}, status=404)
            if method == "akd_api_version":
                return web.json_response({"version": 3, "actions": ["akd_create_task"], "tools": self.tools,
                                          "enabled": True, "timezone": "Europe/Chisinau",
                                          "languages": ["ro", "ru"],
                                          "caller_language": self.caller_lang is not None,
                                          **({"fillers": self.fillers} if self.fillers is not None else {})})
            if method == "akd_caller_language":
                return web.json_response({"ok": True, "lang": self.caller_lang or ""})
            if not body.get("partner_id") and not body.get("pbx_call_id"):
                if method == "akd_create_task":
                    return web.json_response({"ok": False, "error": "no_record", "message": "No customer."})
                return web.json_response({"ok": True, "saved": False})
            if method == "akd_create_task" and body.get("due") == "2020-01-01T10:00":
                return web.json_response({"ok": False, "error": "due_in_past", "message": "Already passed."})
            return web.json_response({"ok": True, "saved": True, "activity_id": 9, "call_id": 55})
        return web.json_response({"message": "unexpected"}, status=404)


class FakeAgent:
    """Plays a short scripted conversation, then closes like the end_call tool does."""

    def __init__(self):
        self.init = None
        self.user_audio = 0
        self.tool_results = {}
        self.pong = False
        self.signed_url_query = None
        self.fail = False  # break the conversation off like "All LLMs have failed"
        self.down = False  # signed URL refused: ElevenLabs agents unreachable
        self.tts = []      # text-to-speech requests (the apology)

    async def agent(self, request):
        assert request.headers["xi-api-key"] == "el-key"
        return web.json_response({"conversation_config": {
            "agent": {"language": "ro"}, "tts": {"voice_id": "voice_ro"},
            "language_presets": {"ru": {"overrides": {"tts": {"voice_id": "voice_ru"}}}}}})

    async def speech(self, request):
        body = await request.json()
        self.tts.append((request.match_info["voice"], request.query["output_format"], body))
        return web.Response(body=b"\x01\x00" * 8000)  # 1 s at 8 kHz

    async def signed_url(self, request):
        assert request.headers["xi-api-key"] == "el-key"
        assert request.query["agent_id"] == "agent_1"
        self.signed_url_query = dict(request.query)
        if self.down:
            return web.json_response({"detail": "unavailable"}, status=503)
        return web.json_response({"signed_url": f"ws://{request.host}/ws"})

    async def ws(self, request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.init = json.loads((await ws.receive()).data)
        await ws.send_json({"type": "conversation_initiation_metadata", "conversation_initiation_metadata_event": {
            "conversation_id": "conv_1", "user_input_audio_format": "pcm_16000",
            "agent_output_audio_format": "pcm_16000"}})
        await ws.send_json({"type": "ping", "ping_event": {"event_id": 1, "ping_ms": 10}})
        # wait for some caller audio
        async def collect(until):
            while True:
                msg = json.loads((await ws.receive()).data)
                if "user_audio_chunk" in msg:
                    self.user_audio += len(base64.b64decode(msg["user_audio_chunk"]))
                elif msg.get("type") == "pong":
                    self.pong = True
                elif msg.get("type") == "client_tool_result":
                    self.tool_results[msg["tool_call_id"]] = msg
                if until():
                    return
        await asyncio.wait_for(collect(lambda: self.user_audio >= 16000 and self.pong), 5)
        await ws.send_json({"type": "user_transcript", "user_transcription_event": {"user_transcript": "Bună ziua"}})
        if self.fail:
            await ws.send_json({"type": "agent_response",
                                "agent_response_event": {"agent_response": "Здравствуйте, чем могу помочь?"}})
            await ws.close(code=1011, message=b"All LLMs have failed")
            return ws
        greeting = b"\x10\x00" * 16000 * 1  # 1 s at 16 kHz
        await ws.send_json({"type": "audio", "audio_event": {"audio_base_64": base64.b64encode(greeting).decode(),
                                                             "event_id": 2}})
        await ws.send_json({"type": "agent_response",
                            "agent_response_event": {"agent_response": "Bună ziua, sun de la AKDEV."}})
        for call_id, name, params in (
            ("t1", "get_customer", {}),
            ("t2", "get_open_invoices", {}),
            ("t3", "record_outcome", {"outcome": "promised_payment", "summary": "Va achita vineri",
                                      "promise_date": "2026-12-05"}),
            ("t4", "create_task", {"title": "Reapelați despre factură", "due": "2026-12-05T14:00",
                                   "details": "vrea factura nouă", "kind": "callback"}),
            ("t5", "no_such_tool", {}),
            ("t6", "request_callback", {"reason": "vrea un om", "preferred_time": "mâine"}),
            ("t7", "create_task", {"title": "x", "due": "2020-01-01T10:00"}),
        ):
            await ws.send_json({"type": "client_tool_call", "client_tool_call": {
                "tool_name": name, "tool_call_id": call_id, "parameters": params, "expects_response": True}})
        await asyncio.wait_for(collect(lambda: len(self.tool_results) == 7), 5)
        await ws.close()
        return ws


@pytest.fixture
async def stack():
    odoo, agent = FakeOdoo(), FakeAgent()
    fake = web.Application()
    fake.router.add_post("/json/2/{model}/{method}", odoo.handle)
    fake.router.add_get("/v1/convai/conversation/get-signed-url", agent.signed_url)
    fake.router.add_get("/ws", agent.ws)
    fake.router.add_get("/v1/convai/agents/{agent_id}", agent.agent)
    fake.router.add_post("/v1/text-to-speech/{voice}", agent.speech)
    runner = web.AppRunner(fake)
    await runner.setup()
    fake_port = _free_port()
    await web.TCPSite(runner, "127.0.0.1", fake_port).start()
    settings = Settings(
        audiosocket_port=_free_port(), http_port=_free_port(),
        elevenlabs_api_key="el-key", elevenlabs_agent_id="agent_1",
        elevenlabs_base_url=f"http://127.0.0.1:{fake_port}",
        odoo_url=f"http://127.0.0.1:{fake_port}", odoo_db="testdb", odoo_api_key="odoo-key",
    )
    app = App(settings)
    await app.start()
    await app._prepare  # the apology is synthesized at start
    yield app, odoo, agent
    await app.stop()
    await runner.cleanup()


async def _asterisk_call(app, caller="37369123456"):
    """Do what the dialplan does: CURL the metadata, then AudioSocket with audio."""
    call_uuid = uuidlib.uuid4()
    async with aiohttp.ClientSession() as http:
        async with http.post(f"http://127.0.0.1:{app.settings.http_port}/calls/{call_uuid}",
                             data={"caller": caller, "name": "", "exten": "inbound"}) as r:
            assert r.status == 200
    reader, writer = await asyncio.open_connection("127.0.0.1", app.settings.audiosocket_port)
    writer.write(asock.pack(asock.KIND_UUID, call_uuid.bytes))
    received = {"audio": 0, "hangup": False}

    async def listen():
        while True:
            msg = await asock.read_message(reader)
            if msg is None:
                return
            if msg[0] == asock.KIND_AUDIO:
                received["audio"] += len(msg[1])
            elif msg[0] == asock.KIND_HANGUP:
                received["hangup"] = True

    listener = asyncio.create_task(listen())
    for _ in range(100):  # 2 s of caller audio, in real time
        writer.write(asock.pack(asock.KIND_AUDIO, b"\x00\x01" * 160))
        await asyncio.sleep(0.02)
        if listener.done():
            break
    await asyncio.wait_for(listener, 20)
    writer.close()
    return received


async def test_outbound_call_with_odoo_context_tools_and_transcript(stack):
    app, odoo, agent = stack
    received = await _asterisk_call(app)
    # the agent got the Odoo context as dynamic variables
    variables = agent.init["dynamic_variables"]
    assert variables["customer_name"] == "Client SRL"
    assert re.match(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}, [A-Z][a-z]+day\. Next days: ", variables["now"]), variables["now"]
    assert variables["now"].count("day 20") == 14, "two weeks of dates: the agent reads Monday off the list"
    assert app.timezone == "Europe/Chisinau", "time zone of the agent from Odoo"
    assert variables["call_direction"] == "outbound"
    assert variables["call_purpose"] == "INV/2026/00012, 1250 MDL"
    # open invoices were loaded before the agent started: no tool call needed to talk about the debt
    prefetched = json.loads(variables["open_invoices"])
    assert prefetched["count"] == 1 and prefetched["open_invoices"][0]["left_to_pay"] == 1250.0
    assert "branch_id" not in agent.signed_url_query
    # caller audio reached the agent resampled to 16 kHz; the agent's 1 s reached the caller at 8 kHz
    assert agent.user_audio >= 16000
    assert 15000 <= received["audio"] <= 17000
    assert received["hangup"], "the service hangs up after the agent ends the conversation"
    # tools
    results = agent.tool_results
    assert json.loads(results["t1"]["result"])["name"] == "Client SRL"
    invoices = json.loads(results["t2"]["result"])
    assert invoices["count"] == 1 and invoices["open_invoices"][0]["overdue"] is True
    assert results["t3"]["is_error"] is False and json.loads(results["t3"]["result"])["ok"] is True
    assert results["t4"]["is_error"] is False and json.loads(results["t4"]["result"])["activity_id"] == 9
    assert results["t5"]["is_error"] is True
    assert results["t6"]["is_error"] is True and "Unknown tool" in results["t6"]["result"], \
        "a tool Odoo does not declare is not passed on"
    refused = json.loads(results["t7"]["result"])
    assert results["t7"]["is_error"] is True and refused["error"] == "due_in_past", "Odoo's refusal reaches the agent"
    await asyncio.sleep(0.2)  # transcript is saved after the socket closed
    # the service only passes on what the agent decided, with who and which call
    outcome = odoo.actions_called("akd_record_outcome")[0]
    assert outcome == {"outcome": "promised_payment", "summary": "Va achita vineri", "promise_date": "2026-12-05",
                       "partner_id": 7, "pbx_call_id": 55, "phone": "37369123456", "agent_id": "agent_1"}
    task, _past = odoo.actions_called("akd_create_task")
    assert task == {"title": "Reapelați despre factură", "due": "2026-12-05T14:00", "details": "vrea factura nouă",
                    "kind": "callback", "partner_id": 7, "pbx_call_id": 55, "phone": "37369123456",
                    "agent_id": "agent_1"}, "parameters of the agent passed on as they are"
    assert not odoo.actions_called("akd_request_callback")
    transcript = odoo.actions_called("akd_log_transcript")[0]
    assert transcript["pbx_call_id"] == 55
    assert {"who": "agent", "text": "Bună ziua, sun de la AKDEV."} in transcript["lines"], "transcript saved"
    assert not [c for c in odoo.calls if c[1] in ("message_post", "activity_schedule")], "no direct writes"


async def test_inbound_unknown_number(stack):
    app, odoo, agent = stack
    odoo.known = False
    await _asterisk_call(app, caller="37360000000")
    variables = agent.init["dynamic_variables"]
    assert variables["customer_known"] == "no" and variables["call_direction"] == "inbound"
    assert variables["open_invoices"] == ""
    assert json.loads(agent.tool_results["t1"]["result"])["known"] is False
    assert "not a known customer" in agent.tool_results["t2"]["result"]
    # no call record and no partner: Odoo keeps nothing, the agent is told how to go on
    assert agent.tool_results["t3"]["is_error"] is False
    assert json.loads(agent.tool_results["t3"]["result"])["saved"] is False
    assert json.loads(agent.tool_results["t4"]["result"])["error"] == "no_record"
    assert odoo.actions_called("akd_create_task")[0]["partner_id"] is False


async def test_busy_when_all_slots_taken(stack):
    app, odoo, agent = stack
    app._slots = asyncio.Semaphore(0)
    reader, writer = await asyncio.open_connection("127.0.0.1", app.settings.audiosocket_port)
    assert await asock.read_message(reader) == (asock.KIND_HANGUP, b"")
    writer.close()


async def test_health(stack):
    app, odoo, agent = stack
    async with aiohttp.ClientSession() as http:
        async with http.get(f"http://127.0.0.1:{app.settings.http_port}/health") as r:
            assert (await r.json())["ok"] is True


async def test_branch_and_no_prefetch(stack):
    app, odoo, agent = stack
    app.settings.elevenlabs_branch_id = "agtbrch_test"
    app.settings.prefetch_invoices = False
    await _asterisk_call(app)
    assert agent.signed_url_query["branch_id"] == "agtbrch_test"
    assert agent.init["dynamic_variables"]["open_invoices"] == ""


async def test_odoo_without_the_actions_module(stack):
    """akd_voice_agent not updated: calls go on, writes fail politely and the agent is told."""
    app, odoo, agent = stack
    odoo.actions = False
    await app._check_odoo()
    await _asterisk_call(app)
    assert agent.tool_results["t4"]["is_error"] is True
    assert "did not answer" in agent.tool_results["t4"]["result"]
    assert json.loads(agent.tool_results["t2"]["result"])["count"] == 1, "reads still work"


async def test_tool_added_in_odoo_works_without_restart(stack):
    """A new tool published from Odoo: the service asks Odoo again and passes it on."""
    app, odoo, agent = stack
    odoo.tools = ["record_outcome", "create_task", "send_act"]
    app.odoo._checked = float("-inf")  # the minute since the last check has passed
    tools = Tools(app.odoo, CallContext(uuid="x", partner_id=7, agent_id="agent_1"))
    text, is_error = await tools("send_act", {"period": "2026"})
    assert is_error is False and json.loads(text)["ok"] is True
    assert odoo.actions_called("akd_send_act")[0]["period"] == "2026"
    text, is_error = await tools("drop_database", {})
    assert is_error is True and "Unknown tool" in text


def test_next_days_name_the_right_dates():
    """Saturday 5 December 2026: the next Monday is the 7th, not the 14th."""
    from datetime import datetime as real
    from unittest.mock import patch
    import akd_voice.context as context_module

    class Frozen(real):
        @classmethod
        def now(cls, tz=None):
            return real(2026, 12, 5, 7, 40, tzinfo=tz)

    with patch.object(context_module, "datetime", Frozen):
        text = CallContext(timezone="Europe/Chisinau").now_text()
    assert text.startswith("2026-12-05 07:40, Saturday. Next days: Sunday 2026-12-06, Monday 2026-12-07,")
    assert "Monday 2026-12-14" in text and text.index("Monday 2026-12-07") < text.index("Monday 2026-12-14")


def test_call_starts_in_customer_language_only_if_the_agent_speaks_it():
    """Override from the contact's language: ru on an ro/ru agent, never en (the Odoo default)."""
    from types import SimpleNamespace
    from akd_voice.call import CallSession

    def session(lang, languages):
        call = CallSession.__new__(CallSession)
        call.app = SimpleNamespace(languages=set(languages))
        call.settings = SimpleNamespace(elevenlabs_language_override=True)
        call.ctx = CallContext(lang=lang)
        call.log = lambda *args: None
        return call

    assert session("ru_RU", {"ro", "ru"})._overrides() == {"agent": {"language": "ru"}}
    assert session("en_US", {"ro", "ru"})._overrides() is None, "English contact: the line stays Romanian"
    assert session("ru_RU", set())._overrides() is None, "languages unknown (old module): no override"


def test_call_starts_in_the_language_the_number_spoke_last_time():
    """No contact, or a contact on the database default: the language of the last call wins."""
    from types import SimpleNamespace
    from akd_voice.call import CallSession

    def session(lang, spoken):
        call = CallSession.__new__(CallSession)
        call.app = SimpleNamespace(languages={"ro", "ru"})
        call.settings = SimpleNamespace(elevenlabs_language_override=True)
        call.ctx = CallContext(lang=lang, spoken_lang=spoken)
        call.log = lambda *args: None
        return call

    assert session("", "ru")._overrides() == {"agent": {"language": "ru"}}, "unknown number spoke Russian"
    assert session("ro_RO", "ru")._overrides() == {"agent": {"language": "ru"}}, "spoken beats the contact"
    assert session("ru_RU", "")._overrides() == {"agent": {"language": "ru"}}, "contact when never heard"
    assert session("en_US", "en")._overrides() is None, "not a language of the agent"


async def test_unknown_number_gets_its_last_language_from_odoo(stack):
    app, odoo, agent = stack
    odoo.known = False
    odoo.caller_lang = "ru"
    await app.odoo.api_version()
    await _asterisk_call(app, caller="37360000000")
    assert odoo.actions_called("akd_caller_language")[0]["phone"].endswith("60000000")


async def test_normal_end_plays_no_apology(stack):
    app, odoo, agent = stack
    await _asterisk_call(app)
    assert [tts[0] for tts in agent.tts] == ["voice_ro", "voice_ru"], "made once at start, voice per language"
    assert agent.tts[1][1] == "pcm_8000" and agent.tts[1][2]["language_code"] == "ru"
    await asyncio.sleep(0.2)
    assert not [t for t in odoo.actions_called("akd_create_task") if "сбоя" in t["title"]], "closed with 1000"


async def test_agent_failure_apologises_and_asks_for_a_call_back(stack):
    """07.12.2026 16:24: "All LLMs have failed" - the caller got three fillers and a hang-up."""
    app, odoo, agent = stack
    agent.fail = True
    received = await _asterisk_call(app)
    assert received["hangup"]
    assert received["audio"] >= 15000, "the apology (1 s) reached the caller"
    await asyncio.sleep(0.2)
    task, = odoo.actions_called("akd_create_task")
    assert task["kind"] == "callback" and "сбоя" in task["title"]
    assert "1011 All LLMs have failed" in task["details"] and "Язык разговора: ru" in task["details"], \
        "the language the agent last spoke, not the start language"
    assert task["pbx_call_id"] == 55 and task["partner_id"] == 7
    lines = odoo.actions_called("akd_log_transcript")[0]["lines"]
    assert lines[-1] == {"who": "agent", "text": "Извините, техническая неполадка. Мы вам перезвоним в ближайшее "
                                                 "время. До свидания!"}


async def test_agent_unreachable_apologises_in_the_callers_language(stack):
    app, odoo, agent = stack
    agent.down = True
    received = await _asterisk_call(app)
    assert received["hangup"] and received["audio"] >= 15000
    task, = odoo.actions_called("akd_create_task")
    assert "signed URL: HTTP 503" in task["details"] and "Язык разговора: ro" in task["details"]


def test_language_of_the_conversation():
    from akd_voice.fallback import language_of
    assert language_of(["Bună ziua", "Да, конечно"]) == "ru"
    assert language_of(["Да, конечно", "Vă rog, mulțumesc"]) == "ro"
    assert language_of(["Да", "ok"], "ro") == "ro", "too few letters: the default"


async def test_each_call_gets_one_of_the_fillers(stack):
    app, odoo, agent = stack
    assert "filler" not in (await _call_variables(app, agent)), "older module: the agent's own filler"
    odoo.fillers = ["Мм…", "Хм…", "Ага…"]
    await app._check_odoo()
    assert (await _call_variables(app, agent))["filler"] in odoo.fillers


async def _call_variables(app, agent):
    await _asterisk_call(app)
    return agent.init["dynamic_variables"]
