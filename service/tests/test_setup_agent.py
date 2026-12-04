"""elevenlabs/setup_agent.py against a fake ElevenLabs API: it never overwrites what Odoo publishes."""
import importlib.util
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "elevenlabs" / "setup_agent.py"

PUBLISHED_FROM_ODOO = {
    "prompt": "# Rol\nEști Avrora... (from Odoo)",
    "llm": "gemini-3.5-flash-lite",
    "temperature": 0.2,
    "reasoning_effort": "minimal",
    "timezone": "Europe/Chisinau",
    "knowledge_base": [{"type": "url", "name": "Site", "id": "kb_1", "usage_mode": "auto"}],
    "rag": {"enabled": True, "embedding_model": "e5_mistral_7b_instruct"},
    "tools": [{"name": "expanded tool, read only"}],
}


class FakeApi(BaseHTTPRequestHandler):
    requests = []

    def _send(self, data):
        body = json.dumps(data).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.requests.append(("GET", self.path, None))
        if self.path.startswith("/v1/convai/tools"):
            return self._send({"tools": [{"id": "tool_old", "tool_config": {"name": "get_customer"}}], "has_more": False})
        return self._send({"conversation_config": {"agent": {"prompt": dict(PUBLISHED_FROM_ODOO)}}})

    def _body(self):
        return json.loads(self.rfile.read(int(self.headers["Content-Length"])))

    def do_PATCH(self):
        self.requests.append(("PATCH", self.path, self._body()))
        self._send({})

    def do_POST(self):
        body = self._body()
        self.requests.append(("POST", self.path, body))
        self._send({"id": "tool_new"} if self.path == "/v1/convai/tools" else {"agent_id": "agent_new"})

    def log_message(self, *args):
        pass


@pytest.fixture
def api(monkeypatch):
    FakeApi.requests = []
    server = HTTPServer(("127.0.0.1", 0), FakeApi)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    spec = importlib.util.spec_from_file_location("setup_agent", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, "load_env", lambda: None)
    monkeypatch.setattr("sys.argv", ["setup_agent.py"])
    monkeypatch.setenv("ELEVENLABS_API_KEY", "key")
    monkeypatch.setenv("ELEVENLABS_BASE_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.delenv("ELEVENLABS_BRANCH_ID", raising=False)
    yield module
    server.shutdown()


def test_update_keeps_what_odoo_published(api, monkeypatch):
    monkeypatch.setenv("ELEVENLABS_AGENT_ID", "agent_1")
    api.main()
    patch = next(body for method, path, body in FakeApi.requests
                 if method == "PATCH" and path.startswith("/v1/convai/agents/"))
    config = patch["conversation_config"]
    prompt = config["agent"]["prompt"]
    for key in api.ODOO_PROMPT_KEYS:
        assert prompt[key] == PUBLISHED_FROM_ODOO[key], key
    assert "tools" not in prompt, "the read-only expanded tools are not sent back"
    assert prompt["tool_ids"] == ["tool_old", "tool_new", "tool_new", "tool_new"]
    assert "now" in config["agent"]["dynamic_variables"]["dynamic_variable_placeholders"]
    assert "first_message" not in config["agent"] and "language" not in config["agent"]
    assert config["tts"] == {"agent_output_audio_format": "pcm_8000"}, "voice stays as published from Odoo"
    assert "turn" not in config and "language_presets" not in config


def test_new_agent_gets_a_placeholder_prompt(api, monkeypatch):
    monkeypatch.delenv("ELEVENLABS_AGENT_ID", raising=False)
    api.main()
    body = next(body for method, path, body in FakeApi.requests if path == "/v1/convai/agents/create")
    prompt = body["conversation_config"]["agent"]["prompt"]
    assert "managed in Odoo" in prompt["prompt"]
    assert body["conversation_config"]["tts"]["voice_id"]
    assert not (SCRIPT.parent / "prompt.md").exists(), "the prompt lives in Odoo only"
