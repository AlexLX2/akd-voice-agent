#!/usr/bin/env python3
"""Create the ElevenLabs agent of akd-voice-agent, or update the part the deployment owns.

The agent's instructions, greeting, languages, model, voice, conversation and knowledge are managed
in Odoo only (module akd_voice_agent: Voice AI > the agent > Publish). This script owns the rest:
client tools (agent-tools.json), built-in tools, call variables, phone audio formats (pcm_8000),
access (signed URL) and the service tier. On an existing agent it never changes what Odoo publishes.

Reads ../.env (or the environment):
  ELEVENLABS_API_KEY      required
  ELEVENLABS_AGENT_ID     empty: a new agent is created and its ID printed; set: that agent is updated
  ELEVENLABS_BRANCH_ID    set: that branch of the agent is updated instead of main (empty: main, the default)
  ELEVENLABS_BASE_URL     default https://api.elevenlabs.io
  AGENT_SERVICE_TIER      default standard; fast: lower latency at a higher token price

Only when a new agent is created (Odoo replaces them at its first publication):
  AGENT_VOICE_ID, AGENT_COMPANY_NAME, AGENT_ASSISTANT, AGENT_LLM, AGENT_REASONING, AGENT_TIMEZONE,
  AGENT_STABILITY / AGENT_SIMILARITY / AGENT_SPEED, AGENT_TURN_EAGERNESS, AGENT_LANGUAGE, AGENT_FIRST_MESSAGE

    python3 elevenlabs/setup_agent.py            # create, or update tools / variables / audio / access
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

DYNAMIC_VARIABLES = ("customer_name", "customer_known", "customer_phone", "call_direction", "call_purpose",
                     "salesperson", "open_invoices", "now")
EXTRA_LANGUAGES = ("ru", "en")

# said while the LLM is still thinking; sounds alike in Romanian, Russian and English
FILLERS = ("Mhm…", "Hmm…", "Mm-hm.")
# the caller's "yes / aha" while the agent speaks is backchannelling, not an interruption
# ("nu", "нет", "stop" are left out on purpose: those must interrupt)
BACKCHANNEL = ("da", "da da", "aha", "mhm", "mm", "bine", "ok", "okay", "așa",
               "да", "ага", "угу", "ну да", "так", "yes", "yeah", "uh-huh")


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
            # optional per tool in agent-tools.json, e.g. "typing" while Odoo answers
            **({"tool_call_sound": tool["tool_call_sound"], "tool_call_sound_behavior": "always"}
               if tool.get("tool_call_sound") else {}),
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


# Odoo (module akd_voice_agent) owns these and publishes them: this script never sends them to an existing agent
ODOO_PROMPT_KEYS = ("prompt", "llm", "temperature", "reasoning_effort", "timezone", "knowledge_base", "rag")
# placeholder until Odoo publishes the real prompt (Voice AI > agent > Publish to live calls)
PROMPT_PLACEHOLDER = ("The instructions of this agent are managed in Odoo (Voice AI > the agent > Publish). "
                      "If you read this, the agent was not published from Odoo yet: say that the line is being "
                      "set up and end the call politely.")


def deployment_config(tool_ids, current_prompt=None):
    """What the deployment owns: tools, call variables, phone audio formats, speech recognition, access.

    ``current_prompt``: the agent's prompt object as read; the parts Odoo owns are sent back unchanged,
    so this never overwrites the prompt, the model or the knowledge published from Odoo.
    """
    prompt = {key: current_prompt[key] for key in ODOO_PROMPT_KEYS if key in (current_prompt or {})}
    prompt.update({
        "service_tier": setting("AGENT_SERVICE_TIER", "standard"),
        "tool_ids": tool_ids,
        "built_in_tools": {
            "end_call": system_tool("end_call"),
            "language_detection": system_tool("language_detection"),
        },
    })
    return {
        "conversation_config": {
            "agent": {
                "dynamic_variables": {"dynamic_variable_placeholders": {name: "" for name in DYNAMIC_VARIABLES}},
                "prompt": prompt,
            },
            # phone line: 8 kHz both ways, no resampling in the service (see AGENT.md)
            "asr": {"user_input_audio_format": "pcm_8000"},
            "tts": {"agent_output_audio_format": "pcm_8000"},
        },
        "platform_settings": {
            # private agent: the service connects with a signed URL
            "auth": {"enable_auth": True},
            # the service may send the partner's language (ELEVENLABS_LANGUAGE_OVERRIDE=true)
            "overrides": {"conversation_config_override": {"agent": {"language": True}}},
        },
    }


def new_agent_body(tool_ids):
    """A new agent: the deployment part plus starting values Odoo replaces at the first publication."""
    company = setting("AGENT_COMPANY_NAME", "AKDEV Solutions")
    assistant = setting("AGENT_ASSISTANT", "Avrora")
    language = setting("AGENT_LANGUAGE", "ro")
    body = deployment_config(tool_ids)
    config = body["conversation_config"]
    config["agent"].update({
        "first_message": setting("AGENT_FIRST_MESSAGE",
                                 f"Bună ziua! Sunt {assistant}, asistenta virtuală a companiei {company}."),
        "language": language,
    })
    config["agent"]["prompt"].update({
        "prompt": PROMPT_PLACEHOLDER,
        "llm": setting("AGENT_LLM", "claude-haiku-5-5"),
        "reasoning_effort": setting("AGENT_REASONING", "none"),
        "timezone": setting("AGENT_TIMEZONE", "Europe/Chisinau"),
        "temperature": 0.3,
    })
    config["tts"].update({
        "voice_id": setting("AGENT_VOICE_ID", "rBzHJKq73L8HR9Up1tvB"),
        "model_id": setting("AGENT_TTS_MODEL", "eleven_flash_v2_5"),
        "stability": float(setting("AGENT_STABILITY", "0.4")),
        "similarity_boost": float(setting("AGENT_SIMILARITY", "0.8")),
        "speed": float(setting("AGENT_SPEED", "1.03")),
    })
    config["turn"] = {
        # starts the answer during the caller's pause, before the turn is certain (latency)
        "speculative_turn": True,
        # "eager" answers sooner but may cut off a caller who pauses mid-sentence; "normal" waits longer
        "turn_eagerness": setting("AGENT_TURN_EAGERNESS", "eager"),
        "soft_timeout_config": {
            "timeout_seconds": 1.5,
            "message": FILLERS[0],
            "additional_soft_timeout_messages": list(FILLERS[1:]),
            "max_soft_timeouts_per_generation": len(FILLERS),  # the API keeps one per filler
            "randomize_fillers": True,
            "pause_after_filler": True,
            "disable_until_first_user_message": True,
        },
        "interruption_ignore_terms": list(BACKCHANNEL),
    }
    config["language_presets"] = {lang: {"overrides": {}} for lang in EXTRA_LANGUAGES if lang != language}
    body.update({"name": setting("AGENT_NAME", f"{company} voice agent"), "tags": ["akd-voice-agent"]})
    return body


def main():
    load_env()
    dry_run = "--print" in sys.argv
    if dry_run:
        print(json.dumps({"tools": tool_configs(), "update": deployment_config(["<tool ids>"], {"prompt": "<from Odoo>"}),
                          "create": new_agent_body(["<tool ids>"])}, ensure_ascii=False, indent=2))
        return
    key = setting("ELEVENLABS_API_KEY")
    if not key:
        raise SystemExit("ELEVENLABS_API_KEY is not set (.env)")
    api = Api(setting("ELEVENLABS_BASE_URL", "https://api.elevenlabs.io"), key)
    tool_ids = sync_tools(api)
    agent_id = setting("ELEVENLABS_AGENT_ID")
    branch_id = setting("ELEVENLABS_BRANCH_ID")
    query = {"branch_id": branch_id} if branch_id else None
    if agent_id:
        current = api("GET", f"/v1/convai/agents/{agent_id}", query=query)
        current_prompt = ((current.get("conversation_config") or {}).get("agent") or {}).get("prompt") or {}
        api("PATCH", f"/v1/convai/agents/{agent_id}", deployment_config(tool_ids, current_prompt), query=query)
        print(f"agent {agent_id}{' branch ' + branch_id if branch_id else ''}: tools, variables, audio and access "
              f"updated; prompt, model, voice and knowledge left as published from Odoo")
    else:
        agent_id = api("POST", "/v1/convai/agents/create", new_agent_body(tool_ids))["agent_id"]
        print(f"agent created: {agent_id}\nput it into .env: ELEVENLABS_AGENT_ID={agent_id}\n"
              f"then in Odoo: Voice AI > Agents > the agent, tab Connection: this ID; Publish to live calls "
              f"(until then the agent has a placeholder prompt)")


if __name__ == "__main__":
    main()
