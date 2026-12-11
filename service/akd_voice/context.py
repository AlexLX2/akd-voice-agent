"""Who is on the line and why: resolved from Odoo before the agent starts talking."""
import asyncio
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .odoo import OdooError

_logger = logging.getLogger(__name__)


def digits(number):
    return re.sub(r"\D", "", number or "")


def phone_key(number):
    """Same key as akd_moldcell_pbx: last 8 digits, nothing for extensions."""
    value = digits(number)
    return value[-8:] if len(value) >= 6 else ""


@dataclass
class CallContext:
    uuid: str = ""
    caller: str = ""          # number Asterisk got from the PBX
    exten: str = ""
    direction: str = "inbound"
    phone: str = ""           # customer number
    partner_id: int = 0
    partner_name: str = ""
    lang: str = ""
    spoken_lang: str = ""  # language the number spoke in its last call with the agent ("ru"), from Odoo
    start_lang: str = ""   # language the conversation was started in (override), "" for the agent's own
    salesperson_name: str = ""
    pbx_call_id: int = 0      # akd.pbx.call record, when known
    purpose: str = ""
    transcript: list = field(default_factory=list)
    outcome_recorded: bool = False
    open_invoices: str = ""   # JSON loaded before the agent starts, "" when not loaded
    timezone: str = "Europe/Chisinau"  # of the agent: "in two hours" is counted from {{now}} in it
    agent_id: str = ""        # ElevenLabs agent, so Odoo picks the settings of this agent

    def dynamic_variables(self):
        """Variables of the agent prompt ({{customer_name}} etc.); always all of them, as strings."""
        return {
            "customer_name": self.partner_name or "",
            "customer_known": "yes" if self.partner_id else "no",
            "customer_phone": self.phone or self.caller or "",
            "call_direction": self.direction,
            "call_purpose": self.purpose or "",
            "salesperson": self.salesperson_name or "",
            "open_invoices": self.open_invoices or "",
            "now": self.now_text(),
        }

    def now_text(self, days=14):
        """Local date, time and weekday, then the dates of the next days, for the prompt:
        "2026-12-05 07:40, Saturday. Next days: Sunday 2026-12-06, Monday 2026-12-07, ...".

        The model reads "Monday" off this list instead of counting dates itself (it got "Monday"
        a week wrong when it counted)."""
        try:
            zone = ZoneInfo(self.timezone or "UTC")
        except (ZoneInfoNotFoundError, ValueError):
            zone = ZoneInfo("UTC")
        now = datetime.now(zone)
        upcoming = ", ".join((now + timedelta(days=n)).strftime("%A %Y-%m-%d") for n in range(1, days + 1))
        return f"{now:%Y-%m-%d %H:%M, %A}. Next days: {upcoming}"

    def odoo_refs(self):
        """Who and which call, for the akd.voice.action methods; Odoo picks the record from them."""
        return {
            "partner_id": self.partner_id or False,
            "pbx_call_id": self.pbx_call_id or False,
            "phone": self.phone or self.caller or "",
            "agent_id": self.agent_id or "",
        }

    def remember_call(self, answer):
        """Odoo answers with the call record it wrote to: the next action goes to the same one."""
        if isinstance(answer, dict) and answer.get("call_id"):
            self.pbx_call_id = answer["call_id"]

    def language_code(self):
        """"ro_RO" -> "ro" for the ElevenLabs language override."""
        return (self.lang or "").split("_")[0] or ""

    def language_codes(self):
        """Languages to start the call in, best first: the one spoken last time, then the contact's."""
        return [code for code in dict.fromkeys((self.spoken_lang, self.language_code())) if code]


def _apply_lookup(ctx, info):
    if not info or not info.get("found"):
        return
    ctx.partner_id = info.get("partner_id") or 0
    ctx.partner_name = info.get("name") or ""
    ctx.lang = info.get("lang") or ""
    ctx.salesperson_name = info.get("salesperson") or ""


async def resolve(odoo, ctx, timeout=3.0):
    """Fill ctx from Odoo; on any Odoo problem the call goes on with what is known."""
    ctx.phone = ctx.caller
    if odoo is None:
        return ctx
    try:
        await asyncio.wait_for(_resolve(odoo, ctx), timeout)
    except (OdooError, asyncio.TimeoutError) as err:
        _logger.warning("call %s: Odoo context not loaded: %s", ctx.uuid, err)
    return ctx


async def _resolve(odoo, ctx):
    info = await odoo.lookup_phone(ctx.caller) if phone_key(ctx.caller) else {"found": False}
    pending = info.get("pending_call")
    if pending:
        ctx.direction = "outbound"
        ctx.pbx_call_id = pending.get("id") or 0
        ctx.purpose = pending.get("purpose") or ""
    elif not info.get("found"):
        # makecall leg where the PBX shows the company number (or nothing) to the robot
        robot_call = await odoo.pending_robot_call()
        if robot_call:
            ctx.direction = "outbound"
            ctx.pbx_call_id = robot_call["id"]
            ctx.purpose = robot_call.get("purpose") or ""
            ctx.phone = robot_call.get("phone") or ctx.caller
            info = await odoo.lookup_phone(ctx.phone)
    _apply_lookup(ctx, info)
    if phone_key(ctx.phone):
        # what the number really spoke last time: better than the contact's language, which is
        # often the database default for everyone
        ctx.spoken_lang = await odoo.language_of(ctx.phone)
    return ctx
