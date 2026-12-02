"""Client tools of the ElevenLabs agent (configure them on the agent: elevenlabs/agent-tools.json).

Each returns (text for the agent, is_error). Texts are short JSON or plain sentences:
the agent reads them, the customer never hears them verbatim.
"""
import asyncio
import json
import logging
import re
from datetime import date

from markupsafe import escape

from .context import target_record
from .odoo import OdooError
from .texts import OUTCOMES, texts

_logger = logging.getLogger(__name__)

_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _json(data):
    return json.dumps(data, ensure_ascii=False, default=str)


def invoices_json(rows, today=None):
    """Open invoices as the agent reads them, from the tool and from {{open_invoices}}."""
    today = today or date.today().isoformat()
    invoices = [{
        "number": row["name"],
        "date": row.get("invoice_date") or None,
        "due_date": row.get("invoice_date_due") or None,
        "overdue": bool(row.get("invoice_date_due")) and row["invoice_date_due"] < today,
        "total": row.get("amount_total"),
        "left_to_pay": row.get("amount_residual"),
        "currency": row["currency_id"][1] if row.get("currency_id") else None,
    } for row in rows]
    return _json({"open_invoices": invoices, "count": len(invoices)})


async def prefetch_invoices(odoo, ctx, timeout=2.0):
    """Fill ctx.open_invoices for {{open_invoices}}; on any problem leave it empty and the agent
    falls back to the get_open_invoices tool."""
    if odoo is None or not ctx.partner_id:
        return
    try:
        ctx.open_invoices = invoices_json(await asyncio.wait_for(odoo.open_invoices(ctx.partner_id), timeout))
    except (OdooError, asyncio.TimeoutError) as err:
        _logger.warning("call %s: invoices not prefetched: %s", ctx.uuid, err)


class Tools:
    def __init__(self, odoo, ctx):
        self.odoo = odoo
        self.ctx = ctx

    async def __call__(self, name, parameters):
        handler = getattr(self, f"tool_{name}", None)
        if handler is None:
            return f"Unknown tool {name}", True
        if self.odoo is None:
            return "Odoo is not connected: tell the customer a colleague will call back.", True
        try:
            return await handler(**_clean(parameters))
        except TypeError as err:
            return f"Wrong parameters for {name}: {err}", True
        except OdooError as err:
            _logger.warning("call %s: tool %s: %s", self.ctx.uuid, name, err)
            return "The CRM did not answer. Do not invent data; offer a call back from a colleague.", True

    # ------------------------------------------------------------------ tools
    async def tool_get_customer(self):
        ctx = self.ctx
        return _json({
            "known": bool(ctx.partner_id),
            "name": ctx.partner_name or None,
            "phone": ctx.phone or ctx.caller,
            "language": ctx.lang or None,
            "salesperson": ctx.salesperson_name or None,
            "call_direction": ctx.direction,
            "call_purpose": ctx.purpose or None,
        }), False

    async def tool_get_open_invoices(self):
        if not self.ctx.partner_id:
            return "The caller is not a known customer: there are no invoices to discuss.", False
        rows = await self.odoo.open_invoices(self.ctx.partner_id)
        return invoices_json(rows), False

    async def tool_record_outcome(self, outcome, summary="", promise_date=None):
        t = texts()
        if outcome not in OUTCOMES:
            return f"outcome must be one of: {', '.join(OUTCOMES)}", True
        if promise_date and not _DATE.match(str(promise_date)):
            return "promise_date must be YYYY-MM-DD", True
        model, record_id = await target_record(self.odoo, self.ctx)
        if not model:
            return "Nothing in the CRM to attach the outcome to; it is kept in the transcript.", False
        lines = [f"<b>{escape(t['outcome_title'])}</b>: {escape(t['outcomes'][outcome])}"]
        if summary:
            lines.append(str(escape(summary)))
        if promise_date:
            lines.append(escape(t["promise"].format(date=promise_date)))
        await self.odoo.post_note(model, record_id, "<br/>".join(str(line) for line in lines))
        if promise_date:
            await self.odoo.schedule_activity(
                model, record_id, summary=t["promise"].format(date=promise_date), note=str(escape(summary or "")),
                date_deadline=promise_date, user_id=self.ctx.salesperson_id or None,
            )
        self.ctx.outcome_recorded = True
        return "Saved.", False

    async def tool_request_callback(self, reason="", preferred_time=""):
        t = texts()
        model, record_id = await target_record(self.odoo, self.ctx)
        if not model:
            return "No CRM record for this number; ask the customer to call the office.", True
        note = []
        if reason:
            note.append(f"{escape(t['reason'])}: {escape(reason)}")
        if preferred_time:
            note.append(f"{escape(t['when'])}: {escape(preferred_time)}")
        note.append(f"{escape(self.ctx.phone or self.ctx.caller)}")
        await self.odoo.schedule_activity(
            model, record_id, summary=t["callback"], note="<br/>".join(str(n) for n in note),
            date_deadline=date.today().isoformat(), user_id=self.ctx.salesperson_id or None,
            activity_xmlid="mail.mail_activity_data_call",
        )
        return "A colleague will call back; tell the customer so.", False


def _clean(parameters):
    """Drop what the SDK or the platform adds that the tools do not take."""
    return {key: value for key, value in (parameters or {}).items() if key not in ("tool_call_id",)}
