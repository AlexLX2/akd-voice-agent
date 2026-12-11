"""Settings from environment variables (see .env.example)."""
import os
from dataclasses import dataclass, field


def _env(name, default=None, required=False):
    value = os.environ.get(name, default)
    if required and not value:
        raise RuntimeError(f"Environment variable {name} is required")
    return value


def _bool(name, default=False):
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in ("1", "true", "yes", "on")


def _int(name, default):
    value = os.environ.get(name)
    return int(value) if value else default


@dataclass
class Settings:
    # where Asterisk reaches the service
    audiosocket_host: str = "127.0.0.1"
    audiosocket_port: int = 9092
    http_host: str = "127.0.0.1"
    http_port: int = 8080
    max_calls: int = 10
    max_call_seconds: int = 900

    # ElevenLabs Agents
    elevenlabs_api_key: str = ""
    elevenlabs_agent_id: str = ""
    elevenlabs_base_url: str = "https://api.elevenlabs.io"
    # agent branch to talk to (agtbrch_...); empty: the main branch
    elevenlabs_branch_id: str = ""
    # audio formats configured on the agent (pcm_8000 both ways: no resampling, lowest latency);
    # the metadata event of the conversation overrides them
    elevenlabs_input_format: str = "pcm_8000"
    elevenlabs_output_format: str = "pcm_8000"
    # send the partner's language as an override (needs "Language" override allowed on the agent)
    elevenlabs_language_override: bool = False

    # Odoo (JSON-2 API, Odoo 19+) with the akd_moldcell_pbx module
    odoo_url: str = ""
    odoo_db: str = ""
    odoo_api_key: str = ""
    odoo_timeout: float = 4.0
    # PBX login of the robot employee in Odoo (PBX employees), for calls started with makecall
    robot_pbx_login: str = "robot"
    # a makecall to the robot is expected to reach Asterisk within this many seconds
    pending_call_window: int = 90
    # post the transcript of each call to Odoo
    odoo_log_transcript: bool = True
    # time zone of {{now}} ("call me in two hours"); the agent settings in Odoo override it
    agent_timezone: str = "Europe/Chisinau"
    # load the partner's open invoices before the agent starts ({{open_invoices}} in the prompt):
    # the agent talks about debts without a tool call, which is the longest pause of a call
    prefetch_invoices: bool = True

    # background ambience the caller hears under the agent and in its pauses:
    # a seamless loop, WAV, 8 kHz mono 16-bit; empty: none
    ambience_wav: str = ""
    # loudness of the ambience: 0.05 is about -26 dB under full scale
    ambience_gain: float = 0.05

    # when the agent breaks off a call with an error: an apology in the caller's language (texts per
    # language, empty: the default ones) and a call-back task in Odoo
    agent_failure_fallback: bool = True
    fallback_texts: dict = field(default_factory=dict)

    log_level: str = "INFO"
    extra: dict = field(default_factory=dict)

    @property
    def odoo_enabled(self):
        return bool(self.odoo_url and self.odoo_api_key)

    @classmethod
    def from_env(cls):
        return cls(
            audiosocket_host=_env("AUDIOSOCKET_HOST", "127.0.0.1"),
            audiosocket_port=_int("AUDIOSOCKET_PORT", 9092),
            http_host=_env("HTTP_HOST", "127.0.0.1"),
            http_port=_int("HTTP_PORT", 8080),
            max_calls=_int("MAX_CALLS", 10),
            max_call_seconds=_int("MAX_CALL_SECONDS", 900),
            elevenlabs_api_key=_env("ELEVENLABS_API_KEY", required=True),
            elevenlabs_agent_id=_env("ELEVENLABS_AGENT_ID", required=True),
            elevenlabs_base_url=_env("ELEVENLABS_BASE_URL", "https://api.elevenlabs.io").rstrip("/"),
            elevenlabs_branch_id=_env("ELEVENLABS_BRANCH_ID", "") or "",
            elevenlabs_input_format=_env("ELEVENLABS_INPUT_FORMAT", "pcm_8000"),
            elevenlabs_output_format=_env("ELEVENLABS_OUTPUT_FORMAT", "pcm_8000"),
            elevenlabs_language_override=_bool("ELEVENLABS_LANGUAGE_OVERRIDE", False),
            odoo_url=(_env("ODOO_URL", "") or "").rstrip("/"),
            odoo_db=_env("ODOO_DB", ""),
            odoo_api_key=_env("ODOO_API_KEY", ""),
            odoo_timeout=float(_env("ODOO_TIMEOUT", "4")),
            robot_pbx_login=_env("ROBOT_PBX_LOGIN", "robot"),
            pending_call_window=_int("PENDING_CALL_WINDOW", 90),
            odoo_log_transcript=_bool("ODOO_LOG_TRANSCRIPT", True),
            agent_timezone=_env("AGENT_TIMEZONE", "Europe/Chisinau") or "Europe/Chisinau",
            prefetch_invoices=_bool("PREFETCH_INVOICES", True),
            ambience_wav=_env("AMBIENCE_WAV", "") or "",
            ambience_gain=float(_env("AMBIENCE_GAIN", "0.05")),
            agent_failure_fallback=_bool("AGENT_FAILURE_FALLBACK", True),
            fallback_texts={"ro": _env("FALLBACK_TEXT_RO", "") or "", "ru": _env("FALLBACK_TEXT_RU", "") or ""},
            log_level=_env("LOG_LEVEL", "INFO"),
        )
