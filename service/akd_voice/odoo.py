"""Odoo over the JSON-2 API (Odoo 19+): POST /json/2/<model>/<method>, bearer API key.

The database runs two modules of the AKDEV Moldova localization:
- akd_moldcell_pbx: akd.pbx.call.akd_lookup_phone gives the partner and the purpose of a
  call started from Odoo;
- akd_voice_agent (1.1+): akd.voice.action does what the agent decided (tasks, outcome,
  transcript) with the rules of the company: which record, who, duplicates, calendar.
"""
import logging
import time
from datetime import datetime, timedelta, timezone

import aiohttp

_logger = logging.getLogger(__name__)

RECHECK_SECS = 60  # how often an unknown tool name makes the service ask Odoo for its tools again


class OdooError(Exception):
    pass


class Odoo:
    def __init__(self, session, settings):
        self.http = session
        self.settings = settings
        self.base = settings.odoo_url
        self.passed_on = set()  # tools Odoo handles (akd_api_version)
        self.caller_language = False  # Odoo remembers the language a number spoke (akd_voice_agent 1.5)
        self._checked = float("-inf")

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

    # ------------------------------------------------------------------ actions (akd_voice_agent module)
    async def action(self, method, **kwargs):
        """A method of akd.voice.action: the rules of what a call writes live in Odoo.

        Answers a dict with "ok"; on a refused action also "error" and "message" for the agent.
        """
        return await self.call("akd.voice.action", method, **kwargs)

    async def api_version(self):
        info = await self.action("akd_api_version", agent_id=self.settings.elevenlabs_agent_id)
        self.passed_on = set(info.get("tools") or [])
        self.caller_language = bool(info.get("caller_language"))
        self._checked = time.monotonic()
        return info

    async def language_of(self, phone):
        """Language this number spoke last time ("ru"), "" if Odoo does not know it."""
        if not self.caller_language:
            return ""
        answer = await self.action("akd_caller_language", phone=phone)
        return (answer or {}).get("lang") or ""

    async def passes_on(self, name):
        """True when Odoo handles the tool ``name`` (method akd_<name> of akd.voice.action).

        The list comes from akd_api_version at start; a name not in it is looked up again (at most once a
        minute), so a tool added and published in Odoo works without restarting the service."""
        if name in self.passed_on:
            return True
        if time.monotonic() - self._checked > RECHECK_SECS:
            try:
                await self.api_version()
            except OdooError as err:
                _logger.warning("Odoo: tools not checked: %s", err)
                self._checked = time.monotonic()
        return name in self.passed_on
