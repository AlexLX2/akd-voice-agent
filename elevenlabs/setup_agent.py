#!/usr/bin/env python3
"""Create or update the ElevenLabs agent of akd-voice-agent from code.

Reads ../.env (or the environment):
  ELEVENLABS_API_KEY      required
  ELEVENLABS_AGENT_ID     empty: a new agent is created and its ID printed; set: that agent is updated
  ELEVENLABS_BASE_URL     default https://api.elevenlabs.io
  AGENT_VOICE_ID          default 6gs4Nc3jAINHpczl2vtf
  AGENT_COMPANY_NAME      company the agent speaks for
  AGENT_LLM               default gemini-2.5-flash (fast; any LLM the agent platform offers)
  AGENT_LANGUAGE          default ro; ru and en are added with automatic language detection
  AGENT_FIRST_MESSAGE     greeting; default in Romanian

    python3 elevenlabs/setup_agent.py            # create or update
    python3 elevenlabs/setup_agent.py --print    # show what would be sent, change nothing

Client tools are created once as workspace tools (found again by name) and attached by ID.
Standard library only.
"""
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOOLS_FILE = HERE / "agent-tools.json"
PROMPT_FILE = HERE / "prompt.md"

DYNAMIC_VARIABLES = ("customer_name", "customer_known", "customer_phone", "call_direction", "call_purpose",
                     "salesperson")
EXTRA_LANGUAGES = ("ru", "en")


def load_env():
    env_file = HERE.parent / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                key, _, value = line.partition("=")
                os.environ.setdefault(key.strip(), value.strip())


def setting(name, default=""):
    return os.environ.get(name, "").strip() or default


class Api:
    def __init__(self, base, key):
        self.base = base.rstrip("/")
        self.key = key

    def __call__(self, method, path, body=None, query=None):
        url = f"{self.base}{path}"
        if query:
            url += "?" + urllib.parse.urlencode(query)
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(url, data=data, method=method, headers={
            "xi-api-key": self.key, "Content-Type": "application/json", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                payload = response.read()
        except urllib.error.HTTPError as err:
            raise SystemExit(f"{method} {path}: HTTP {err.code} {err.read().decode(errors='replace')[:800]}")
        return json.loads(payload) if payload else {}


def tool_configs():
    tools = json.loads(TOOLS_FILE.read_text(encoding="utf-8"))["tools"]
    configs = []
    for tool in tools:
        configs.append({
            "type": "client",
            "name": tool["name"],
            "description": tool["description"],
            "parameters": tool["parameters"],
            "expects_response": True,
            "response_timeout_secs": 10,
        })
    return configs


def existing_tools(api):
    found, cursor = {}, None
    while True:
        query = {"page_size": 100, "types": "client"}
        if cursor:
            query["cursor"] = cursor
        data = api("GET", "/v1/convai/tools", query=query)
        for tool in data.get("tools", []):
            config = tool.get("tool_config") or {}
            found.setdefault(config.get("name"), tool["id"])
        cursor = data.get("next_cursor")
        if not data.get("has_more") or not cursor:
            return found


def sync_tools(api):
    known = existing_tools(api)
    ids = []
    for config in tool_configs():
        tool_id = known.get(config["name"])
        if tool_id:
            api("PATCH", f"/v1/convai/tools/{tool_id}", {"tool_config": config})
            print(f"tool {config['name']}: updated {tool_id}")
        else:
            tool_id = api("POST", "/v1/convai/tools", {"tool_config": config})["id"]
            print(f"tool {config['name']}: created {tool_id}")
        ids.append(tool_id)
    return ids


def system_tool(name, **params):
    return {"type": "system", "name": name, "description": "", "params": {"system_tool_type": name, **params}}


def agent_body(tool_ids):
    company = setting("AGENT_COMPANY_NAME", "AKDEV Solutions")
    prompt = PROMPT_FILE.read_text(encoding="utf-8").replace("{{company}}", company)
    language = setting("AGENT_LANGUAGE", "ro")
    first_message = setting("AGENT_FIRST_MESSAGE", f"Bună ziua! Sunt asistentul virtual al companiei {company}.")
    return {
        "name": setting("AGENT_NAME", f"{company} voice agent"),
        "tags": ["akd-voice-agent"],
        "conversation_config": {
            "agent": {
                "first_message": first_message,
                "language": language,
                "dynamic_variables": {"dynamic_variable_placeholders": {name: "" for name in DYNAMIC_VARIABLES}},
                "prompt": {
                    "prompt": prompt,
                    "llm": setting("AGENT_LLM", "gemini-2.5-flash"),
                    "temperature": 0.3,
                    "tool_ids": tool_ids,
                    "built_in_tools": {
                        "end_call": system_tool("end_call"),
                        "language_detection": system_tool("language_detection"),
                    },
                },
            },
            # phone line: 8 kHz both ways, no resampling in the service (see AGENT.md)
            "asr": {"user_input_audio_format": "pcm_8000"},
            "tts": {
                "voice_id": setting("AGENT_VOICE_ID", "6gs4Nc3jAINHpczl2vtf"),
                "model_id": setting("AGENT_TTS_MODEL", "eleven_flash_v2_5"),
                "agent_output_audio_format": "pcm_8000",
            },
            "language_presets": {lang: {"overrides": {}} for lang in EXTRA_LANGUAGES if lang != language},
        },
        "platform_settings": {
            # private agent: the service connects with a signed URL
            "auth": {"enable_auth": True},
            # the service may send the partner's language (ELEVENLABS_LANGUAGE_OVERRIDE=true)
            "overrides": {"conversation_config_override": {"agent": {"language": True}}},
        },
    }


def main():
    load_env()
    dry_run = "--print" in sys.argv
    if dry_run:
        print(json.dumps({"tools": tool_configs(), "agent": agent_body(["<tool ids>"])}, ensure_ascii=False, indent=2))
        return
    key = setting("ELEVENLABS_API_KEY")
    if not key:
        raise SystemExit("ELEVENLABS_API_KEY is not set (.env)")
    api = Api(setting("ELEVENLABS_BASE_URL", "https://api.elevenlabs.io"), key)
    body = agent_body(sync_tools(api))
    agent_id = setting("ELEVENLABS_AGENT_ID")
    if agent_id:
        api("PATCH", f"/v1/convai/agents/{agent_id}", body)
        print(f"agent {agent_id}: updated")
    else:
        agent_id = api("POST", "/v1/convai/agents/create", body)["agent_id"]
        print(f"agent created: {agent_id}\nput it into .env: ELEVENLABS_AGENT_ID={agent_id}")


if __name__ == "__main__":
    main()
