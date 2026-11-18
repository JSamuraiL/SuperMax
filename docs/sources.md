# Официальные источники и актуальность

Архитектурная проверка внешних условий проведена 09.11.2026 в предыдущем этапе проектирования. При сохранении документов новые тарифные проверки не проводились. Перед реализацией/запуском перепроверять текущие источники; отсутствие доступа означает «требует проверки», не основание выдумывать лимиты.

## Источники, доступные при проверке

| Источник | Что подтверждает |
|---|---|
| https://core.telegram.org/bots/api | Bot API, polling/webhook, хранение updates до 24 ч, Local Bot API |
| https://core.telegram.org/bots/faq | Privacy mode, сообщения других ботов, лимиты отправки/getFile |
| https://core.telegram.org/bots/api/types/update.md | edited_message, отсутствие общего deleted_message, business deletion отдельно |
| https://core.telegram.org/bots/api/types/message.md | message_thread_id, sender_chat/fake from, reply/external reply, миграция chat ID |
| https://core.telegram.org/bots/api/methods/getchatmember.md | Гарантия проверки других участников при статусе bot admin |
| https://core.telegram.org/bots/api/formatting.md | HTML-теги, экранирование и ограничения вложенности |
| https://openrouter.ai/docs/api/reference/limits | Квоты бесплатных вариантов, GET /api/v1/key, виды ограничений/ошибок |
| https://openrouter.ai/docs/faq | Free variants, общие условия и передача провайдерам |
| https://openrouter.ai/docs/guides/routing/provider-selection | require_parameters, max_price, fallback, data_collection/ZDR |
| https://openrouter.ai/docs/guides/overview/multimodal/overview | Зависимость модальностей от моделей/endpoint и платные варианты обработки |
| https://openrouter.ai/api/v1/models | Динамический каталог, цены, input modalities, context |
| https://docs.aiogram.dev/en/latest/ | Актуальная на проверке документация aiogram 3.31.0 |
| https://render.com/docs/free | Sleep 15 мин, эфемерный диск, отсутствие free worker/persistent disk, free Postgres 30 дней |
| https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm | Always Free, тома/backup, ограничения/idle reclamation/дефицит мощности |

Точные внешние лимиты, внесённые в requirements.md, относятся к этой дате. Рекомендованные ресурсы и значения TTL/token budget в остальных документах — проектные, не заявления официальной документации.

Oracle registration FAQ https://www.oracle.com/cloud/free/faq/ вернул 403. Карта, страна, регистрация и конкретная доступность требуют самостоятельной проверки; облако не выбрано для проекта.

## Дополнительно проверить при Docker-реализации

Ниже официальные отправные точки, содержимое которых в этом сеансе не проверялось:

- https://docs.docker.com/compose/ — актуальные Compose secrets, healthchecks, restart, networking и limits.
- https://docs.docker.com/desktop/setup/install/windows-install/ — требования Windows/WSL2 и запуск Docker Desktop.
- https://docs.docker.com/subscription/desktop-license/ — право бесплатного использования Docker Desktop.
- https://hub.docker.com/_/postgres — поддерживаемые теги, init/secrets, data paths и изменения major-версий официального образа.
- https://www.postgresql.org/docs/current/backup.html — dump/restore, консистентность, версии клиентов и восстановление.
- https://www.postgresql.org/docs/current/datatype-datetime.html — TIMESTAMPTZ и временные зоны.

Не публиковать в документации/логах реальные ключи, DB passwords и Telegram token URL даже как «пример диагностики».
