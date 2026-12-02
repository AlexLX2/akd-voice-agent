"""Texts the service writes into Odoo, in the language set by ODOO_TEXT_LANG (ru, ro, en)."""
import os

TEXTS = {
    "ru": {
        "transcript_title": "Разговор с ИИ-агентом",
        "customer": "Клиент",
        "agent": "Агент",
        "outcome_title": "Итог звонка ИИ-агента",
        "promise": "Обещал оплатить до {date}",
        "callback": "Перезвонить клиенту (просьба из разговора с ИИ-агентом)",
        "reason": "Причина",
        "when": "Когда удобно",
        "outcomes": {
            "promised_payment": "обещал оплатить",
            "already_paid": "говорит, что уже оплатил",
            "dispute": "спорит с суммой или счётом",
            "callback_requested": "просит перезвонить",
            "wrong_number": "ошибся номером",
            "resolved": "вопрос решён",
            "other": "другое",
        },
    },
    "ro": {
        "transcript_title": "Conversație cu agentul AI",
        "customer": "Client",
        "agent": "Agent",
        "outcome_title": "Rezultatul apelului agentului AI",
        "promise": "A promis să achite până la {date}",
        "callback": "Reapelați clientul (cerere din conversația cu agentul AI)",
        "reason": "Motiv",
        "when": "Când îi convine",
        "outcomes": {
            "promised_payment": "a promis să achite",
            "already_paid": "spune că a achitat deja",
            "dispute": "contestă suma sau factura",
            "callback_requested": "cere să fie reapelat",
            "wrong_number": "număr greșit",
            "resolved": "problemă rezolvată",
            "other": "altceva",
        },
    },
    "en": {
        "transcript_title": "Conversation with the AI agent",
        "customer": "Customer",
        "agent": "Agent",
        "outcome_title": "AI agent call outcome",
        "promise": "Promised to pay by {date}",
        "callback": "Call the customer back (asked during the AI agent call)",
        "reason": "Reason",
        "when": "Preferred time",
        "outcomes": {
            "promised_payment": "promised to pay",
            "already_paid": "says it is already paid",
            "dispute": "disputes the amount or the invoice",
            "callback_requested": "asks for a call back",
            "wrong_number": "wrong number",
            "resolved": "resolved",
            "other": "other",
        },
    },
}

OUTCOMES = tuple(TEXTS["en"]["outcomes"])


def texts():
    return TEXTS.get(os.environ.get("ODOO_TEXT_LANG", "ru"), TEXTS["ru"])
