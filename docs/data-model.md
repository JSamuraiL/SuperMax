# Модель данных PostgreSQL

Концептуальная схема, не SQL-реализация. Все объекты совместного контекста имеют `group_id` и `scope_id` напрямую либо через однозначную FK-цепочку. Репозитории требуют обязательный AccessScope; LLM не задаёт SQL-фильтры.

## Типы и соглашения

- Telegram ID: BIGINT; имена/username не ключи.
- Внутренние ID: UUID либо BIGINT, единообразно выбрать при реализации.
- Моменты: TIMESTAMPTZ; соединения/логика используют UTC. Зона повторения — отдельное IANA-имя.
- `created_at`, `updated_at`, `expires_at`, `version` по назначению.
- Структурированные параметры расписаний/политик могут быть JSONB, но проходят валидацию и имеют schema_version.
- Текст не хранить в произвольном JSON «на всякий случай».
- FK, CHECK и уникальность дополняют проверки приложения. Мягкое удаление не заменяет удаления содержимого по privacy-запросу.

## Основные таблицы

| Таблица | Поля и связи |
|---|---|
| groups | id, current_telegram_chat_id UNIQUE, type/title/status, timezone, retention, capture_policy, settings_version |
| chat_aliases | telegram_chat_id PK, group_id FK, valid_from/to; миграция обычной группы в супергруппу |
| scopes | id, group_id FK, kind main/topic, message_thread_id nullable, name, topic_status |
| users | telegram_user_id PK, current_name/username, observed_at, personal_timezone; минимальные глобальные атрибуты |
| group_users | group_id + user_id, observed_status, checked_at, consent/capture_policy; не единственный источник текущих прав |
| messages | id, group_id/scope_id, original_chat_id, message_id, sent_at/edit_at, author_kind, author_user_id?, sender_chat_id?, display_snapshot, text/caption, content_type, source_version, expires_at |
| reply_edges | source_message_fk, target_chat_id/message_id, target_scope_id?, edge_type reply/external; target может отсутствовать локально |
| attachments | id, message_fk, group_id/scope_id, kind, file_id, file_unique_id, filename, stated_size/MIME, actual_size/MIME, content_hash, temp_ref, status, expires_at |
| content_chunks | id, attachment_fk, group_id/scope_id, part_no, page/time_start/time_end, text, extraction_method, source_version, expires_at |
| summaries | id, group_id/scope_id, text, model, policy_version, validity, expires_at |
| summary_sources | summary_fk, message_fk/chunk_fk, source_version; ровно один тип источника на строку |
| scope_grants | source_scope, target_scope, transfer_type, granted_by, expires_at, revoked_at |
| context_imports | grant_fk, source/target scope, payload_ref, provenance, source_version, expires_at |
| scope_settings | scope_fk, role, personality, response_mode, allowed_overrides, version; отсутствие override означает наследование |
| group_secrets | group_id FK, provider, ciphertext, nonce, master_key_version, status, bound_by, checked_at; никаких plaintext |
| binding_sessions | token_hash UNIQUE, group_id, initiator_user_id, expires_at, state, attempts, consumed_at |
| pending_actions | id, initiator, group_id/scope_id, action_type, validated_payload, payload_version, expires_at, confirmed_at |
| reminders | id, group_id/scope_id, creator_user_id, ownership personal/shared, text, schedule_type/spec/schema_version, timezone, local_anchor, next_run_at, DST/misfire policy, status, schedule_version |
| reminder_occurrences | id, reminder_fk, schedule_version, scheduled_at, state, attempts, telegram_message_id?, safe_error, lease_until |
| jobs | id, group_id/scope_id, kind, input_refs, source_versions, state, attempts, run_after, lease_until, cancel_requested, safe_error |
| outbox | id, group_id/scope_id, destination_chat/thread/reply, content, dedup_key, state, attempts, run_after, lease_until, telegram_message_id?, safe_error |
| processed_updates | update_id UNIQUE, received_at, durable_state; без сырого текста/секретов |
| inbox_events | опционально: update_fk, minimal_redacted_payload, state, expires_at; ключи не попадают сюда |
| usage_counters | group_id/user_id, period/type, requests/tokens/heavy_jobs; данные локальные, не точная внешняя квота |
| audit_events | actor_user_id?, group_id/scope_id?, action, time, result, correlation_id; без содержимого переписки |
| deletion_tombstones | entity/subject, scope/group, deleted_at, privacy_request_ref; минимальные данные для повторного применения удаления |

Настройки группы могут храниться в отдельной `group_settings`, если разделение с groups улучшит схему. Итоговое физическое решение фиксируется миграцией и ADR.

## Авторы

author_kind: user/chat/anonymous_admin/bot/unknown. При sender_chat автором считается чат или анонимный администратор; технический fake `from` не становится человеком. Подпись и снимок имени сохраняются только для корректной атрибуции. Человек за анонимным сообщением неизвестен.

Пересылка сохраняет доступный origin как недоверенные метаданные, но не превращает origin в отправителя текущего сообщения и не даёт доступ к истории источника.

## Ограничения и индексы

- UNIQUE(original_chat_id, message_id) для обычных устойчивых сообщений. message_id=0/ephemeral/guest/business не принимать как обычные сообщения проекта.
- Scope: UNIQUE(group_id, message_thread_id) для непустого thread; partial UNIQUE(group_id) WHERE kind='main'. Отдельные CHECK не допускают противоречивый kind.
- messages(scope_id, sent_at, id), messages(group_id, author_user_id, sent_at), индексы expires_at.
- PostgreSQL FTS: tsvector + GIN, фильтр scope обязателен до выдачи результатов. Имена/идентификаторы дополнительно искать обычным способом; морфология не должна ломать технические термины.
- content_chunks(scope_id, attachment_id, part_no); уникальность части и версии.
- Индексы обратных зависимостей summary_sources и context_imports для удаления/редактирования.
- reminders(status, next_run_at), jobs(state, run_after), outbox(state, run_after); partial индексы активных записей.
- UNIQUE(reminder_id, schedule_version, scheduled_at), UNIQUE(outbox.dedup_key).
- CHECK автора, источников, положительных лимитов/attempts и допустимых состояний.

## Транзакции и версии

- Подтверждение действия атомарно потребляет pending_action и создаёт изменение.
- Наступление срока: occurrence и outbox создаются вместе; next_run_at обновляется атомарно.
- Claim задач использует короткую транзакцию и lease; сетевой запрос не внутри транзакции.
- Редактирование источника инвалидирует summary/chunks/cache/imports; результат старой задачи проверяется перед публикацией.
- Миграция chat ID подтверждается служебным update: aliases связывают одну логическую группу. Новая группа не создаётся по совпадению названия.
- Ссылки на исторические сообщения сохраняют исходный chat ID; текущая доставка использует актуальный ID группы. Миграция не предполагает слепого переноса всех message ID.

## Удаление и backup

Удаляется содержимое источников, производные тексты, кэши и разрешённые импорты. Завершённые jobs/outbox также содержат данные: применять их TTL, не оставлять переписку навечно в очередях. Активные напоминания имеют собственный жизненный цикл, явно объясняемый участникам; delete_me должен обработать принадлежащие пользователю задачи.

Tombstones хранить не меньше максимального срока backup. Для восстановления применять актуальный журнал удаления из защищённого независимого хранилища; старая копия БД сама по себе не знает о последующих удалениях. Если актуального журнала нет, восстановленные данные нельзя открывать до privacy-сверки. Это не гарантия немедленного физического стирания всех backup.

Полное дисковое шифрование ПК и шифрование backup защищают переписку at rest; AEAD дополнительно защищает ключи. Мастер-ключ не хранится в этой БД.
