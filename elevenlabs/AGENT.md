# Агент ElevenLabs: настройка

## Одной командой (рекомендуется)

```bash
python3 elevenlabs/setup_agent.py --print   # посмотреть, что будет отправлено
python3 elevenlabs/setup_agent.py           # создать агента (или обновить ELEVENLABS_AGENT_ID)
```

Скрипт берёт ключ из `.env`, создаёт 4 клиентских инструмента из `agent-tools.json`,
промпт из `prompt.md` и настраивает агента целиком: голос `AGENT_VOICE_ID`
(по умолчанию `rBzHJKq73L8HR9Up1tvB`, «Avrora AI» из Voice Design; агент представляется Авророй, `AGENT_ASSISTANT`), модель `eleven_flash_v2_5`, PCM 8000 Hz в обе стороны,
RO + RU/EN с автоопределением языка, `end_call`, переменные, закрытый доступ.
Новый агент печатает свой ID — его в `.env` как `ELEVENLABS_AGENT_ID`. Повторный запуск
обновляет того же агента: правьте `prompt.md` и запускайте снова.

## Изменения — через ветку

Агент на живых звонках меняют не напрямую, а в ветке (ElevenLabs: Agent → Branches):

1. создайте ветку в кабинете, её ID (`agtbrch_…`) — в `.env` как `ELEVENLABS_BRANCH_ID`;
2. `python3 elevenlabs/setup_agent.py` обновит ветку, а не main;
3. сервис с тем же `ELEVENLABS_BRANCH_ID` звонит через ветку — проверьте звонком;
4. понравилось — Merge в main в кабинете, `ELEVENLABS_BRANCH_ID` очистите.

Клиентские инструменты общие для всех веток: их правка (`agent-tools.json`) сразу действует и на main.

## Живость и задержка

| Настройка | Зачем |
|---|---|
| `AGENT_LLM=gemini-3.5-flash-lite`, `AGENT_REASONING=minimal` | быстрый первый токен; `gemini-2.5-flash` снят 30.11.2026 |
| `AGENT_SERVICE_TIER=fast` | ещё быстрее, дороже за токен |
| `speculative_turn` | агент начинает ответ в паузе клиента, не дожидаясь полной уверенности |
| `soft_timeout_config` | «Mhm…» через 1,5 с, если LLM ещё думает |
| `interruption_ignore_terms` | «да», «ага», «угу» клиента не обрывают агента |
| `tool_call_sound: typing` | звук клавиатуры, пока сервис ходит в Odoo |
| `AGENT_STABILITY=0.4`, `AGENT_SPEED=1.03` | живее интонация |
| `AGENT_TIMEZONE` | агент знает сегодняшнюю дату: «в пятницу» → `promise_date` |
| `{{open_invoices}}` + `PREFETCH_INVOICES=true` | счета уже в промпте: нет паузы на инструмент |
| `AMBIENCE_WAV` | офисный фон под голосом и в паузах, см. `sounds/README.md` |

`turn_eagerness` оставлен `normal`: `eager` отвечает раньше, но перебивает клиента на полуслове.

Ниже — то же самое для ручной настройки в кабинете.

Сервис подключается к агенту по `ELEVENLABS_AGENT_ID` через подписанный URL
(ключ `ELEVENLABS_API_KEY`), поэтому агент может быть приватным: включите
**Security → Enable authentication**.

## Обязательно

| Где | Что |
|---|---|
| Advanced → User input audio format | `PCM 8000 Hz` |
| Advanced → TTS output format | `PCM 8000 Hz` |
| Tools → System tools | включить `end_call` (без него звонок кладёт только клиент) |
| Tools → Client tools | 4 инструмента из `agent-tools.json`, у всех «Wait for response» |
| Agent → Language | основной язык; дополнительные RO/RU/EN — с автоопределением языка |

Формат `PCM 8000 Hz` в обе стороны — это телефонное качество без пересчёта частоты
в сервисе, то есть минимальная задержка. Другие форматы (`pcm_16000`, `ulaw_8000` …)
тоже работают: сервис берёт их из начала разговора и пересчитывает сам.

## Переменные в промпте

Сервис передаёт в начале каждого звонка (`dynamic_variables`), все строками:

| Переменная | Значение |
|---|---|
| `{{customer_name}}` | имя партнёра из Odoo или пусто |
| `{{customer_known}}` | `yes` / `no` |
| `{{customer_phone}}` | номер клиента |
| `{{call_direction}}` | `inbound` (звонит клиент) / `outbound` (звоним мы) |
| `{{call_purpose}}` | цель исходящего звонка из Odoo (`purpose` в `akd_make_call`) |
| `{{salesperson}}` | менеджер партнёра |
| `{{open_invoices}}` | JSON неоплаченных счетов, загруженный до старта (`PREFETCH_INVOICES`), или пусто |

Пропишите в агенте значения по умолчанию для всех семи (пустая строка), иначе
разговор не стартует при тесте из кабинета ElevenLabs.

## Пример системного промпта

```
Ты — голосовой помощник компании {{company}}. Говоришь коротко, вежливо, по делу,
на языке клиента (румынский, русский, английский).

Клиент: {{customer_name}} (известен: {{customer_known}}), номер {{customer_phone}}.
Направление звонка: {{call_direction}}. Цель звонка: {{call_purpose}}.

Если call_direction = outbound:
- представься, назови компанию и цель звонка;
- если речь о задолженности, вызови get_open_invoices и называй только суммы и даты оттуда;
- договорись о дате оплаты и запиши результат через record_outcome (promise_date — дата).
Если call_direction = inbound:
- узнай, чем помочь; для вопросов о счетах вызови get_open_invoices.

Никогда не придумывай суммы, даты и условия. Скидки, жалобы, особые условия, просьба
поговорить с человеком — request_callback и скажи, что менеджер перезвонит.
Перед завершением всегда вызови record_outcome, потом end_call.
```

`{{company}}` в примере — обычный текст: впишите название компании прямо в промпт.
