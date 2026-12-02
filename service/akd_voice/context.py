"""Who is on the line and why: resolved from Odoo before the agent starts talking."""
import asyncio
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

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
    salesperson_id: int = 0
    salesperson_name: str = ""
    pbx_call_id: int = 0      # akd.pbx.call record, when known
    purpose: str = ""
    transcript: list = field(default_factory=list)
    outcome_recorded: bool = False
    open_invoices: str = ""   # JSON loaded before the agent starts, "" when not loaded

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
        }

    def language_code(self):
        """"ro_RO" -> "ro" for the ElevenLabs language override."""
        return (self.lang or "").split("_")[0] or ""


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
    if ctx.partner_id:
        partner = await odoo.partner(ctx.partner_id)
        if partner and partner.get("user_id"):
            ctx.salesperson_id = partner["user_id"][0]
    return ctx


async def target_record(odoo, ctx):
    """(model, id) where notes and activities of this call go: the call record, else the partner."""
    if ctx.pbx_call_id:
        return "akd.pbx.call", ctx.pbx_call_id
    key = phone_key(ctx.phone)
    if key:
        # the PBX has normally reported the call to Odoo by now
        since = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S")
        rows = await odoo.call("akd.pbx.call", "search_read",
                               domain=[("phone_key", "=", key), ("create_date", ">=", since)],
                               fields=["id"], order="create_date desc, id desc", limit=1)
        if rows:
            ctx.pbx_call_id = rows[0]["id"]
            return "akd.pbx.call", ctx.pbx_call_id
    if ctx.partner_id:
        return "res.partner", ctx.partner_id
    return None, 0
