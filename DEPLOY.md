# Развёртывание akd-voice-agent

Инструкция для того, кто ставит сервис на сервер (человек или агент).
Нужны данные от владельца: доступ к АТС Moldcell, Odoo, ElevenLabs.

## 1. Сервер

- Linux x86_64 с **публичным IPv4** (без NAT проще; за NAT — проброс портов ниже на этот сервер).
- Docker Engine с плагином compose.
- 1 vCPU / 1 GB RAM хватает на ~10 одновременных звонков (речь обрабатывает ElevenLabs).
- Входящие правила файрвола (лучше только с `79.170.228.0/27` — серверы Moldcell):

| Порт | Протокол | Зачем |
|---|---|---|
| 5060 (`SIP_PORT`) | UDP | SIP от АТС |
| 10000–10200 (`RTP_START`–`RTP_END`) | UDP | голос |

Порты 8080 и 9092 слушают только `127.0.0.1`, наружу их не открывать.
Исходящие: HTTPS к `api.elevenlabs.io` и к Odoo, UDP к `79.170.228.0/27`.

## 2. Данные

| Переменная | Откуда |
|---|---|
| `PBX_DOMAIN` | адрес АТС из кабинета Moldcell, без `https://` |
| `SIP_USER`, `SIP_PASSWORD` | сотрудник-робот в АТС: логин SIP-адреса до `@` и SIP-пароль |
| `PUBLIC_IP` | публичный IPv4 сервера |
| `ELEVENLABS_API_KEY`, `ELEVENLABS_AGENT_ID` | кабинет ElevenLabs; агент настроен по `elevenlabs/AGENT.md` |
| `ODOO_URL`, `ODOO_DB`, `ODOO_API_KEY` | Odoo 19/20 с `akd_moldcell_pbx` и `akd_voice_agent` 1.1+; API-ключ технического пользователя (его язык — язык заметок и задач) |
| `ROBOT_PBX_LOGIN` | логин робота в Odoo: Контакты → Настройка → PBX employees (галка Robot) |

## 3. Установка

```bash
git clone <repo> akd-voice-agent && cd akd-voice-agent
cp .env.example .env && chmod 600 .env
# заполнить .env
python3 elevenlabs/setup_agent.py   # если агента ещё нет: создаст и напечатает ELEVENLABS_AGENT_ID для .env;
                                    # затем в Odoo: агент → Подключение → этот ID → Опубликовать в рабочие звонки
docker compose build          # Asterisk собирается из исходников: 10–20 минут
docker compose up -d
```

## 4. Проверки

```bash
# сервис жив
curl -s http://127.0.0.1:8080/health
# модуль действий в Odoo найден: строка "Odoo: voice actions v1 ..."
docker compose logs voice | grep "voice actions"
# робот зарегистрирован на АТС: статус Registered
docker compose exec asterisk asterisk -rx "pjsip show registrations"
# звонок без АТС, прямо в агента (тон ~10 с; в логе сервиса должны быть Odoo и conversation)
docker compose exec asterisk asterisk -rx "channel originate Local/37369123456@akd-selftest application Milliwatt"
docker compose logs --tail 50 voice
```

Дальше — живые звонки:
1. позвонить на номер, маршрутизированный на робота: агент должен ответить;
2. в Odoo: `akd_make_call(<свой мобильный>, pbx_login=ROBOT_PBX_LOGIN, purpose="тест")` —
   АТС звонит роботу, затем на мобильный; после разговора на записи звонка в Odoo
   появляется расшифровка.

## 5. Если не работает

| Симптом | Где смотреть |
|---|---|
| Регистрация `Rejected` | неверный SIP-логин/пароль или ограничения по IP в АТС (поддержка Moldcell: добавить IP сервера) |
| Регистрация `Unregistered`/таймаут | UDP 5060 закрыт, неверный `PBX_DOMAIN` |
| Звонок соединяется, тишина в одну сторону | RTP-порты закрыты или неверный `PUBLIC_IP`; `docker compose exec asterisk asterisk -rx "rtp set debug on"` |
| Агент молчит, в логе `agent not reachable` | ключ/ID ElevenLabs, исходящий HTTPS |
| `Odoo context not loaded` | `ODOO_URL`, `ODOO_DB`, ключ; модуль `akd_moldcell_pbx` установлен и включён |
| `akd.voice.action not available` при старте | модуль `akd_voice_agent` не установлен или старше 1.1: задачи, итоги и расшифровки не сохраняются |
| Агент говорит «коллега перезвонит», задачи нет | в логе `akd_create_task refused: no_assignee`: у клиента нет менеджера и в агенте Odoo не задано «Задачи без менеджера» |
| Звук «ускоренный» или с треском | формат аудио агента не совпадает: смотрите строку `audio in … out …` в логе |

Логи: `docker compose logs -f voice`, `docker compose logs -f asterisk`.
Обновление: `git pull && docker compose build && docker compose up -d`.
