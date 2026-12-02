"""Odoo over the JSON-2 API (Odoo 19+): POST /json/2/<model>/<method>, bearer API key.

The database runs the akd_moldcell_pbx module of the AKDEV Moldova localization:
akd.pbx.call.akd_lookup_phone gives the partner and the purpose of a call started
from Odoo; the call record (akd.pbx.call) has a chatter for notes and activities.
"""
import logging
from datetime import datetime, timedelta, timezone

import aiohttp

_logger = logging.getLogger(__name__)


class OdooError(Exception):
    pass


class Odoo:
    def __init__(self, session, settings):
        self.http = session
        self.settings = settings
        self.base = settings.odoo_url

    async def call(self, model, method, ids=None, **kwargs):
        body = dict(kwargs)
        if ids is not None:
            body["ids"] = list(ids)
        headers = {"Authorization": f"bearer {self.settings.odoo_api_key}", "Content-Type": "application/json"}
        if self.settings.odoo_db:
            headers["X-Odoo-Database"] = self.settings.odoo_db
        url = f"{self.base}/json/2/{model}/{method}"
        try:
            async with self.http.post(url, json=body, headers=headers,
                                      timeout=aiohttp.ClientTimeout(total=self.settings.odoo_timeout)) as response:
                if response.status != 200:
                    detail = await response.text()
                    try:
                        detail = (await response.json(content_type=None)).get("message") or detail
                    except ValueError:
                        pass
                    raise OdooError(f"{model}.{method}: HTTP {response.status} {str(detail)[:300]}")
                return await response.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise OdooError(f"{model}.{method}: {type(err).__name__} {err}") from err

    # ------------------------------------------------------------------ reads
    async def lookup_phone(self, phone):
        return await self.call("akd.pbx.call", "akd_lookup_phone", phone=phone)

    async def pending_robot_call(self):
        """Oldest outgoing call of the robot requested from Odoo a moment ago and not finished.

        With makecall the PBX rings the robot first; depending on the PBX the robot sees the
        customer's number or the company number, so this finds the call either way.
        """
        since = datetime.now(timezone.utc) - timedelta(seconds=self.settings.pending_call_window)
        rows = await self.call(
            "akd.pbx.call", "search_read",
            domain=[
                ("is_robot", "=", True),
                ("direction", "=", "out"),
                ("state", "in", ["requested", "ringing"]),
                ("create_date", ">=", since.strftime("%Y-%m-%d %H:%M:%S")),
                ("pbx_user_id.login", "=", self.settings.robot_pbx_login),
            ],
            fields=["id", "phone", "partner_id", "purpose", "callid"],
            order="create_date asc, id asc",
            limit=1,
        )
        return rows[0] if rows else None

    async def partner(self, partner_id):
        rows = await self.call("res.partner", "read", ids=[partner_id],
                               fields=["id", "display_name", "lang", "user_id", "commercial_partner_id"])
        return rows[0] if rows else None

    async def open_invoices(self, partner_id, limit=10):
        partner = await self.partner(partner_id)
        commercial = partner["commercial_partner_id"][0] if partner and partner.get("commercial_partner_id") else partner_id
        return await self.call(
            "account.move", "search_read",
            domain=[
                ("commercial_partner_id", "=", commercial),
                ("move_type", "=", "out_invoice"),
                ("state", "=", "posted"),
                ("payment_state", "in", ["not_paid", "partial"]),
            ],
            fields=["name", "invoice_date", "invoice_date_due", "amount_total", "amount_residual", "currency_id"],
            order="invoice_date_due asc",
            limit=limit,
        )

    # ------------------------------------------------------------------ writes
    async def post_note(self, model, record_id, html):
        return await self.call(model, "message_post", ids=[record_id], body=html, body_is_html=True,
                               message_type="comment", subtype_xmlid="mail.mt_note")

    async def schedule_activity(self, model, record_id, summary, note="", date_deadline=None, user_id=None,
                                activity_xmlid="mail.mail_activity_data_todo"):
        values = {"act_type_xmlid": activity_xmlid, "summary": summary, "note": note}
        if date_deadline:
            values["date_deadline"] = date_deadline
        if user_id:
            values["user_id"] = user_id
        return await self.call(model, "activity_schedule", ids=[record_id], **values)
