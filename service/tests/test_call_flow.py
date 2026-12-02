"""A whole call: fake Asterisk (AudioSocket), fake ElevenLabs agent, fake Odoo JSON-2."""
import asyncio
import base64
import json
import socket
import uuid as uuidlib

import aiohttp
import pytest
from aiohttp import web

from akd_voice import audiosocket as asock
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
        if method in ("message_post", "activity_schedule"):
            return web.json_response(1)
        return web.json_response({"message": "unexpected"}, status=404)


class FakeAgent:
    """Plays a short scripted conversation, then closes like the end_call tool does."""

    def __init__(self):
        self.init = None
        self.user_audio = 0
        self.tool_results = {}
        self.pong = False
        self.signed_url_query = None

    async def signed_url(self, request):
        assert request.headers["xi-api-key"] == "el-key"
        assert request.query["agent_id"] == "agent_1"
        self.signed_url_query = dict(request.query)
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
            ("t4", "request_callback", {"reason": "vrea factura nouă", "preferred_time": "mâine"}),
            ("t5", "no_such_tool", {}),
        ):
            await ws.send_json({"type": "client_tool_call", "client_tool_call": {
                "tool_name": name, "tool_call_id": call_id, "parameters": params, "expects_response": True}})
        await asyncio.wait_for(collect(lambda: len(self.tool_results) == 5), 5)
        await ws.close()
        return ws


@pytest.fixture
async def stack():
    odoo, agent = FakeOdoo(), FakeAgent()
    fake = web.Application()
    fake.router.add_post("/json/2/{model}/{method}", odoo.handle)
    fake.router.add_get("/v1/convai/conversation/get-signed-url", agent.signed_url)
    fake.router.add_get("/ws", agent.ws)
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
    assert results["t3"] == {"type": "client_tool_result", "tool_call_id": "t3", "result": "Saved.", "is_error": False}
    assert results["t4"]["is_error"] is False
    assert results["t5"]["is_error"] is True
    await asyncio.sleep(0.2)  # transcript is saved after the socket closed
    posts = [body for model, method, body in odoo.calls if method == "message_post"]
    activities = [body for model, method, body in odoo.calls if method == "activity_schedule"]
    assert all(body["ids"] == [55] for body in posts + activities), "notes go on the call record"
    assert any("Va achita vineri" in body["body"] for body in posts)
    assert any("Bună ziua, sun de la AKDEV." in body["body"] for body in posts), "transcript saved"
    promise = next(body for body in activities if body.get("date_deadline") == "2026-12-05")
    assert promise["user_id"] == 2 and promise["act_type_xmlid"] == "mail.mail_activity_data_todo"
    callback = next(body for body in activities if body["act_type_xmlid"] == "mail.mail_activity_data_call")
    assert "mâine" in callback["note"]


async def test_inbound_unknown_number(stack):
    app, odoo, agent = stack
    odoo.known = False
    await _asterisk_call(app, caller="37360000000")
    variables = agent.init["dynamic_variables"]
    assert variables["customer_known"] == "no" and variables["call_direction"] == "inbound"
    assert variables["open_invoices"] == ""
    assert json.loads(agent.tool_results["t1"]["result"])["known"] is False
    assert "not a known customer" in agent.tool_results["t2"]["result"]
    # no call record and no partner: outcome is kept in the transcript only, nothing written
    assert agent.tool_results["t3"]["is_error"] is False
    assert not [c for c in odoo.calls if c[1] in ("message_post", "activity_schedule")]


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
