"""Client tools of the ElevenLabs agent (configure them on the agent: elevenlabs/agent-tools.json).

Each returns (text for the agent, is_error). Texts are short JSON or plain sentences:
the agent reads them, the customer never hears them verbatim.

Reads (who is calling, open invoices) are done here. Everything the call writes into Odoo
goes to the akd.voice.action methods of the akd_voice_agent module: the rules (which record,
who gets the task, duplicates, calendar, texts) live in Odoo, this only passes on what the
agent decided.
"""
import asyncio
import json
import logging
from datetime import date

from .odoo import OdooError

_logger = logging.getLogger(__name__)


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

    async def _action(self, method, **values):
        """Run an akd.voice.action method for this call; its answer goes to the agent as it is."""
        answer = await self.odoo.action(method, **values, **self.ctx.odoo_refs())
        self.ctx.remember_call(answer)
        if not answer.get("ok"):
            _logger.info("call %s: %s refused: %s", self.ctx.uuid, method, answer.get("error"))
        return _json(answer), not answer.get("ok")

    # ------------------------------------------------------------------ reads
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
            "now": ctx.now_text(),
        }), False

    async def tool_get_open_invoices(self):
        if not self.ctx.partner_id:
            return "The caller is not a known customer: there are no invoices to discuss.", False
        rows = await self.odoo.open_invoices(self.ctx.partner_id)
        return invoices_json(rows), False

    # ------------------------------------------------------------------ writes (in Odoo)
    async def tool_create_task(self, title="", due="", details="", kind="todo"):
        return await self._action("akd_create_task", title=title, due=due or False, details=details, kind=kind)

    async def tool_request_callback(self, reason="", preferred_time=""):
        """Before create_task: kept for agents not updated yet; a call-back task for today."""
        details = "; ".join(text for text in (reason, preferred_time) if text)
        return await self._action("akd_create_task", title="", due=False, details=details, kind="callback")

    async def tool_record_outcome(self, outcome, summary="", promise_date=None):
        answer, is_error = await self._action("akd_record_outcome", outcome=outcome, summary=summary,
                                              promise_date=promise_date or False)
        if not is_error:
            self.ctx.outcome_recorded = True
        return answer, is_error


def _clean(parameters):
    """Drop what the SDK or the platform adds that the tools do not take."""
    return {key: value for key, value in (parameters or {}).items() if key not in ("tool_call_id",)}
