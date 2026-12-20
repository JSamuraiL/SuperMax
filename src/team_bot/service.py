import json
import secrets
from datetime import timedelta

from sqlalchemy import select, delete, update, text
from sqlalchemy.dialects.postgresql import insert

from .context import invalidate, build_context
from .formatting import chunks
from .models import (Alias, Audit, Binding, ContextImport, Counter, Group, Job, Key, Message, Outbox, Pending, Reminder, Scope, Tombstone, UserZone, utcnow)
from .schedules import parse_schedule, zone, next_run
from .security import author, contains_secret, digest, is_admin, is_member


PRIVACY = """Бот сохраняет разрешённую переписку этой темы в PostgreSQL на вашем ПК.
При запросе ограниченная выборка передаётся настроенному LLM-сервису и провайдеру модели.
Темы и группы изолированы. Новые участники могут использовать память своей темы.
Старую историю Telegram бот не читает; удаления в Telegram не всегда известны боту.
Срок по умолчанию 30 дней. /context forget ответом удаляет свой источник, /data delete_me — свои данные.
Личный чат с ботом не E2E. Секретные ключи нельзя публиковать в группе.
ПК должен быть включён; во сне/без сети напоминания могут опоздать.
Для напоминаний сохраняется их собственное расписание до удаления. Копии БД имеют отдельный срок хранения.
"""

HELP = """Команды (в группе можно /команда@имя_бота):
/setup — начало настройки (администратор)
/privacy — хранение и внешние провайдеры
/status — состояние
/ask вопрос — вопрос в контексте этой темы
/summarize — сохранить краткий итог темы (администратор)
Ответьте на файл: @бот кратко перескажи / найди сроки / объясни таблицу.
/analyze вопрос — альтернативный способ ответом на фото/документ/видео
/jobs; /cancel ID — фоновые задачи
/files — сохранённые файлы темы; @бот сравни M123 и M124
/timezone Europe/Moscow — личная зона
/config set timezone Europe/Moscow — зона группы (администратор)
/config show; /config set role текст; /config set personality текст
/config topic role текст; /config topic personality текст; /config reset
/config set external_media on|off — разрешение передачи файлов моделям
/context status|enable|disable|forget|purge
/context import ЧИСЛО_ТЕМЫ — перенос В ТЕКУЩУЮ тему (подтверждение)
/context revoke ID — удалить импорт
/key connect|status|replace|disconnect — ключ группы
/reminders — список напоминаний текущей темы
Упомяните бота: «перенеси все напоминания на 9 утра»,
«удали напоминания №12 и №15», «удали все напоминания».
Изменения требуют подтверждения и не затрагивают другие темы/группы.
/data delete_me|delete_group — подтверждённое удаление
"""


class Service:
    def __init__(self, db, bot, router, vault, settings, me):
        self.db, self.bot, self.router, self.vault = db, bot, router, vault
        self.settings, self.me = settings, me

    async def resolve(self, session, chat_id, thread=0):
        # Serialize group/scope creation and migrations without global table locks.
        await session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": chat_id})
        alias = await session.get(Alias, chat_id)
        group = await session.get(Group, alias.group_id) if alias else await session.scalar(
            select(Group).where(Group.chat_id == chat_id))
        if group is None:
            group = Group(chat_id=chat_id)
            session.add(group)
            await session.flush()
            session.add(Alias(chat_id=chat_id, group_id=group.id))
        scope = await session.scalar(select(Scope).where(Scope.group_id == group.id, Scope.thread == thread))
        if scope is None:
            scope = Scope(group_id=group.id, thread=thread)
            session.add(scope)
            await session.flush()
        return group, scope

    async def enqueue(self, session, message, body, suffix="reply", buttons=None, group=None, scope=None):
        for index, part in enumerate(chunks(body)):
            dedup = f"u:{self.update_id}:{suffix}:{index}"
            await session.execute(insert(Outbox).values(
                group_id=group.id if group else None, scope_id=scope.id if scope else None,
                chat_id=message.chat.id, thread=message.message_thread_id or 0,
                reply_id=message.message_id, text=part, buttons=buttons if index == 0 and buttons else {},
                dedup=dedup, state="pending", attempts=0, run_after=utcnow(), created_at=utcnow()
            ).on_conflict_do_nothing(index_elements=[Outbox.dedup]))

    async def pending(self, session, message, group, scope, uid, kind, payload, description):
        identifier = secrets.token_hex(12)
        session.add(Pending(id=identifier, group_id=group.id, scope_id=scope.id, user_id=uid,
                            kind=kind, payload=payload, expires_at=utcnow() + timedelta(minutes=10)))
        await self.enqueue(session, message, description + "\nПодтвердить? Кнопка действует 10 минут.",
                           buttons={"action": identifier}, group=group, scope=scope)

    async def consume_quota(self, session, gid, uid):
        now = utcnow()
        keys = [(f"day:g:{gid}:{now.date()}", self.settings.group_daily),
                (f"day:u:{gid}:{uid}:{now.date()}", self.settings.user_daily),
                (f"minute:g:{gid}:{now:%Y%m%d%H%M}", 5),
                (f"day:global:{now.date()}", 500)]
        for key, limit in keys:
            stmt = insert(Counter).values(key=key, value=1, expires_at=now + timedelta(days=2))
            result = await session.scalar(stmt.on_conflict_do_update(
                index_elements=[Counter.key], set_={"value": Counter.value + 1},
                where=Counter.value < limit).returning(Counter.value))
            if result is None:
                return False
        return True

    async def save_message(self, session, message, group, scope, edited):
        if not group.capture:
            return
        raw = message.text or message.caption or ""
        if contains_secret(raw):
            return
        meta = {}
        if message.photo:
            photo = message.photo[-1]
            meta = {"kind": "photo", "file_id": photo.file_id, "size": photo.file_size,
                    "name": "photo.jpg"}
        elif message.document or message.video:
            file = message.document or message.video
            meta = {"kind": "document" if message.document else "video", "file_id": file.file_id,
                     "size": file.file_size, "name": file.file_name or "video.mp4"}
        if meta:
            meta['album'] = message.media_group_id
        if not raw and not meta:
            return
        row = await session.scalar(select(Message).where(Message.chat_id == message.chat.id,
                                                        Message.message_id == message.message_id))
        if edited:
            group.epoch += 1
            await invalidate(session, scope.id)
        values = dict(scope_id=scope.id, chat_id=message.chat.id, message_id=message.message_id,
                      **author(message), text=raw[:50000], sent_at=message.date,
                      edited_at=message.edit_date, expires_at=message.date + timedelta(
                          days=self.settings.retention_days), attachment=meta,
                      reply_id=message.reply_to_message.message_id if message.reply_to_message else None)
        if row:
            for key, value in values.items():
                setattr(row, key, value)
            row.version += 1
        else:
            row = Message(**values)
            session.add(row)
        await session.flush()
        if (meta and self.settings.media and not self.settings.media_lite and not edited
                and meta.get('size') and meta['size'] <= 10_000_000):
            queued = await session.scalar(select(Job.id).where(Job.group_id == group.id,
                Job.kind == 'index_file', Job.state.in_(['pending', 'running', 'waiting_media']))
                .offset(19).limit(1))
            if queued:
                return
            session.add(Job(id=secrets.token_hex(12), group_id=group.id, scope_id=scope.id,
                owner=values.get('user_id') or 0, kind='index_file', payload={
                    'file_id': meta['file_id'], 'file_size': meta['size'], 'media_kind': meta['kind'],
                    'source_id': row.id, 'source_version': row.version, 'source_message': row.message_id,
                    'epoch': group.epoch, 'config_version': group.version}))

    async def handle(self, session, update):
        self.update_id = update.update_id
        if update.callback_query:
            await self.callback(session, update.callback_query)
            return
        if update.my_chat_member:
            event = update.my_chat_member
            if event.chat.type not in ("group", "supergroup"):
                return
            group, _ = await self.resolve(session, event.chat.id)
            group.active = event.new_chat_member.status in ("member", "administrator", "creator")
            if not group.active:
                await session.execute(update_stmt_reminders(group.id))
            return
        message = update.message or update.edited_message
        if not message or not message.message_id or message.business_connection_id or message.guest_query_id:
            return
        if message.chat.type == "private":
            if not update.edited_message:
                await self.private(session, message)
            return
        if message.chat.type not in ("group", "supergroup"):
            return
        if message.migrate_to_chat_id or message.migrate_from_chat_id:
            old = message.chat.id if message.migrate_to_chat_id else message.migrate_from_chat_id
            new = message.migrate_to_chat_id or message.chat.id
            group, _ = await self.resolve(session, old)
            existing = await session.get(Alias, new)
            if existing and existing.group_id != group.id:
                # Never silently merge distinct tenant data.
                await self.enqueue(session, message, "Конфликт миграции группы. Требуется помощь оператора.")
                return
            group.chat_id = new
            if not existing:
                session.add(Alias(chat_id=new, group_id=group.id))
            return
        group, scope = await self.resolve(session, message.chat.id, message.message_thread_id or 0)
        raw = message.text or message.caption or ""
        if contains_secret(raw):
            previous = await session.scalar(select(Message).where(Message.chat_id == message.chat.id,
                                                                   Message.message_id == message.message_id))
            if previous:
                await session.delete(previous)
                group.epoch += 1
                await invalidate(session, scope.id)
            await self.enqueue(session, message,
                               "Похоже, опубликован секрет. Немедленно отзовите его и создайте новый. "
                               "Удаление сообщения не возвращает конфиденциальность.", group=group, scope=scope)
            return
        edited = bool(update.edited_message)
        if edited and raw.startswith("/"):
            # Editing a formerly conversational message into a command must remove old content.
            previous = await session.scalar(select(Message).where(Message.chat_id == message.chat.id,
                                                                   Message.message_id == message.message_id))
            if previous:
                await session.delete(previous)
                group.epoch += 1
                await invalidate(session, scope.id)
        # Edited conversational sources still update immediately; new messages are
        # classified below before deciding whether they belong in conversation.
        if edited and not raw.startswith("/"):
            await self.save_message(session, message, group, scope, edited)
        if edited:
            return
        if message.forum_topic_closed:
            await session.execute(update_stmt_reminders_scope(scope.id))
            return
        command = None
        args = ""
        if raw.startswith("/"):
            head, _, args = raw.partition(" ")
            name, _, target = head.partition("@")
            if target and target.lower() != self.me.username.lower():
                return
            command = name[1:].lower()
        else:
            mention = f"@{self.me.username}"
            replied = message.reply_to_message and message.reply_to_message.from_user and (
                message.reply_to_message.from_user.id == self.me.id)
            if mention.lower() in raw.lower() or replied:
                import re
                command, args = "ask", re.sub(re.escape(mention), "", raw, flags=re.I).strip()
        if command:
            from .routing import request_command
            command = request_command(command, args, message)
            await self.command(session, message, group, scope, command, args.strip())
        if not raw.startswith("/") and command not in ("manage_reminders", "lesson_plan"):
            await self.save_message(session, message, group, scope, False)

    async def private(self, session, message):
        uid = message.from_user.id
        raw = (message.text or "").strip()
        if raw.startswith("/timezone "):
            value = raw.split(maxsplit=1)[1]
            zone(value)
            await session.merge(UserZone(user_id=uid, timezone=value))
            await self.enqueue(session, message, "Личная зона сохранена: " + value)
            return
        if raw.startswith("/start "):
            token = raw.split(maxsplit=1)[1]
            binding = await session.get(Binding, digest(token), with_for_update=True)
            if not binding or binding.user_id != uid or binding.expires_at <= utcnow() or binding.ready:
                await self.enqueue(session, message, "Ссылка недействительна, использована или принадлежит другому человеку.")
                return
            group = await session.get(Group, binding.group_id)
            if not await is_admin(self.bot, group.chat_id, uid):
                await self.enqueue(session, message, "Не удалось подтвердить актуальные права администратора.")
                return
            await session.execute(delete(Binding).where(Binding.user_id == uid,
                                                        Binding.token_hash != binding.token_hash))
            binding.ready = True
            await self.enqueue(session, message,
                               f"Пришлите отдельным сообщением ключ {self.router.name}. "
                               + ("Внимание: запросы участников могут расходовать баланс ohmylama. "
                                  if self.settings.provider == "ohmylama" else "")
                               + "Этот чат НЕ E2E/Secret Chat: "
                               "ключ проходит через Telegram и сервер бота. Более защищённая альтернатива — "
                               "серверная привязка оператором. /cancel отменяет ввод. Сессия действует 10 минут.")
            return
        binding = await session.scalar(select(Binding).where(
            Binding.user_id == uid, Binding.ready.is_(True), Binding.expires_at > utcnow()).with_for_update())
        if raw == "/cancel":
            await session.execute(delete(Binding).where(Binding.user_id == uid))
            await self.enqueue(session, message, "Ввод отменён.")
        elif binding and not raw.startswith("/"):
            group = await session.get(Group, binding.group_id)
            if not await is_admin(self.bot, group.chat_id, uid):
                await session.delete(binding)
                await self.enqueue(session, message, "Права не подтверждены. Привязка отменена.")
                return
            if not raw.startswith(self.router.key_prefix) or len(raw) > 300:
                await self.enqueue(session, message,
                    f"Ожидается ключ {self.router.name} {self.router.key_prefix}…; значение не сохранено.")
                return
            from .openrouter import Unavailable
            try:
                await self.router.validate_key(raw)
            except Unavailable as exc:
                await self.enqueue(session, message, str(exc))
                return
            if not await is_admin(self.bot, group.chat_id, uid):
                await self.enqueue(session, message, "Права изменились; ключ не сохранён.")
                return
            await session.merge(Key(group_id=group.id, ciphertext=self.vault.encrypt(group.id, raw), bound_by=uid))
            await session.delete(binding)
            session.add(Audit(actor=uid, group_id=group.id, action="key_connected"))
            # Do not include the secret even in an outbox payload. Best-effort deletion only.
            try:
                await self.bot.delete_message(message.chat.id, message.message_id)
            except Exception:
                pass
            await self.enqueue(session, message, "Ключ проверен и сохранён зашифрованным. "
                               "Сообщение с ключом удалено по возможности; это не гарантия удаления всех копий.")
            await session.execute(insert(Outbox).values(
                group_id=group.id, chat_id=group.chat_id, thread=0, text=f"{self.router.name} подключён.",
                buttons={}, dedup=f"key:{self.update_id}", state="pending", attempts=0,
                run_after=utcnow(), created_at=utcnow()).on_conflict_do_nothing())
        else:
            await self.enqueue(session, message, "Я групповой помощник. Добавьте меня в группу администратором "
                               "и выполните /setup. Для ключа используйте /key connect в группе. "
                               "/timezone Europe/Moscow задаёт вашу личную зону.\n" + PRIVACY)

    async def command(self, session, message, group, scope, cmd, args):
        async def reply(body, buttons=None):
            await self.enqueue(session, message, body, buttons=buttons, group=group, scope=scope)

        uid = message.from_user.id if message.from_user and not message.sender_chat else None
        if cmd in ("help", "start"):
            await reply(HELP)
            return
        if cmd == "privacy":
            await reply(PRIVACY + f"\nСрок текущего развёртывания: {self.settings.retention_days} дней.")
            return
        if uid is None:
            await reply("Вызовите команду от своего аккаунта, не от имени чата/анонимного администратора.")
            return
        if not group.active or not await is_member(self.bot, group.chat_id, uid):
            await reply("Не удалось подтвердить членство/права. Бот должен быть администратором группы.")
            return
        admin = await is_admin(self.bot, group.chat_id, uid)
        from .message_cleanup import queue_delete
        admin_command = (cmd in ("setup", "config", "key", "manage_reminders")
                         or (cmd == "context" and args.split()[:1] != ["status"])
                         or (cmd == "data" and args == "delete_group"))
        # Never delete a source attachment, even if its caption contains a command.
        if admin and admin_command and not (message.document or message.photo or message.video):
            await queue_delete(session, message.chat.id, message.message_id, after=2)
        # One central gate for all chat configuration, including future subcommands.
        if cmd in ("setup", "config", "key") and not admin:
            await reply("Настройка бота и управление ключом доступны только администратору.")
            return
        effective = {**group.settings, **scope.settings}
        if cmd == "setup":
            if not admin:
                await reply("Настройка доступна администратору.")
                return
            await reply(PRIVACY + "\n1. /config set timezone Europe/Moscow\n"
                        "2. /context enable (после уведомления участников)\n"
                        "3. /key connect\n4. /ask Привет\nСохранение пока: " + str(group.capture))
        elif cmd == "status":
            key = await session.get(Key, group.id)
            await reply(f"Бот работает. Контекст: {'включён' if group.capture else 'выключен'}.\n"
                        f"Тема: {scope.thread}. Внутренний ID группы: {group.id}; ваш ID: {uid}. "
                        f"Зона группы: {group.timezone or 'не задана'}.\n"
                         f"LLM: {self.settings.provider}; {'ключ сохранён' if key else 'нет ключа'}.\n"
                        f"Медиа: {self.settings.media}; передача файлов: "
                        f"{bool(group.settings.get('external_media'))}. Квота группы/человека в сутки: "
                        f"{self.settings.group_daily}/{self.settings.user_daily}.\n"
                        "Фактическая квота OpenRouter может быть меньше. ПК должен быть включён.")
        elif cmd == "timezone":
            zone(args)
            await session.merge(UserZone(user_id=uid, timezone=args))
            await reply("Личная зона: " + args + ". Старые расписания не изменены.")
        elif cmd == "config":
            parts = args.split(maxsplit=2)
            if not parts or parts[0] == "show":
                await reply("Группа: " + json.dumps(group.settings, ensure_ascii=False)
                            + "\nТема: " + json.dumps(scope.settings, ensure_ascii=False)
                            + "\nЭффективно: " + json.dumps(effective, ensure_ascii=False)
                            + "\nЗона группы: " + str(group.timezone))
            elif not admin:
                await reply("Изменение настроек доступно администратору.")
            elif parts[0] == "reset":
                scope.settings = {}
                group.version += 1
                await reply("Переопределения темы сброшены к настройкам группы.")
            elif len(parts) == 3 and parts[0] in ("set", "topic"):
                target, field, value = parts
                if field in ("role", "personality"):
                    if len(value) > 500:
                        raise ValueError("Настройка не длиннее 500 символов.")
                    obj = scope if target == "topic" else group
                    obj.settings = {**obj.settings, field: value}
                elif field == "timezone" and target == "set":
                    zone(value)
                    group.timezone = value
                elif field == "external_media" and target == "set" and value in ("on", "off"):
                    group.settings = {**group.settings, field: value == "on"}
                else:
                    raise ValueError("Допустимы role, personality; у группы также timezone, external_media on|off.")
                group.version += 1
                session.add(Audit(actor=uid, group_id=group.id, action="config_changed"))
                await reply("Настройка сохранена. Старые напоминания не изменены.")
            else:
                await reply("/config show; /config set role текст; /config topic personality текст; /config reset")
        elif cmd == "key":
            if args == "status":
                await reply(f"{self.router.name}: ключ сохранён." if await session.get(Key, group.id) else "Ключ не подключён.")
            elif not admin:
                await reply("Ключом управляет администратор. Просмотра сохранённого ключа нет.")
            elif args in ("connect", "replace"):
                token = secrets.token_urlsafe(24)
                await session.execute(delete(Binding).where(Binding.user_id == uid))
                session.add(Binding(token_hash=digest(token), group_id=group.id, user_id=uid,
                                    expires_at=utcnow() + timedelta(minutes=10)))
                await reply(f"Провайдер: {self.settings.provider}. "
                            + ("Запросы ohmylama могут расходовать баланс, включая запросы участников. "
                               if self.settings.provider == "ohmylama" else "")
                            + "Откройте личный чат. Ссылка одноразовая и только для вашего аккаунта:\n"
                            f"https://t.me/{self.me.username}?start={token}\nНе вводите ключ в группе.")
            elif args == "disconnect":
                await session.execute(delete(Key).where(Key.group_id == group.id))
                await session.execute(delete(Binding).where(Binding.group_id == group.id))
                group.version += 1
                await reply("Подключение удалено. Для настоящего отзыва удалите ключ также у провайдера.")
            else:
                await reply("/key connect|status|replace|disconnect")
        elif cmd == "context":
            await self.context_command(session, message, group, scope, uid, admin, args, reply)
        elif cmd == 'files':
            rows = (await session.scalars(select(Message).where(Message.scope_id == scope.id,
                Message.expires_at > utcnow(), Message.attachment['file_id'].astext.is_not(None))
                .order_by(Message.sent_at.desc()).limit(50))).all()
            await reply('\n'.join(f"M{r.message_id}: {r.attachment.get('name', 'файл')} "
                                  f"({'в памяти' if r.attachment.get('indexed') else 'ожидает обработки'})"
                                  for r in rows) or 'Сохранённых файлов нет.')
        elif cmd in ("ask", "summarize", "analyze", "lesson_plan", "manage_reminders", "create_reminders"):
            import logging
            log = logging.getLogger('supermax')
            log.info('request update=%s kind=%s', self.update_id, cmd)
            if cmd in ('analyze', 'lesson_plan') and not self.settings.media:
                log.info('media_disabled update=%s', self.update_id)
                await reply('Обработка вложений отключена на сервере. Пришлите текст сообщением.')
                return
            if cmd == 'create_reminders':
                from .text_reminders import simple_relative
                simple = simple_relative(args)
                if simple:
                    await self.reminder_command(session, message, group, scope, uid, admin, 'remind', simple, reply)
                    return
                if not group.timezone:
                    await reply('Задайте зону группы: /config set timezone Europe/Moscow.')
                    return
            if cmd == "lesson_plan" and not admin:
                await reply("Общие напоминания по расписанию создаёт только администратор.")
                return
            if cmd == "lesson_plan" and not group.timezone:
                await reply("Сначала задайте зону группы: /config set timezone Europe/Moscow.")
                return
            # Scoped queue bound prevents flooding before rate limits/worker processing.
            outstanding = await session.scalar(select(Job.id).where(Job.group_id == group.id,
                Job.kind.in_(('analyze', 'lesson_plan')) if cmd in ('analyze', 'lesson_plan')
                else Job.kind.not_in(('index_file', 'analyze', 'lesson_plan')),
                Job.state.in_(["pending", "running", "waiting_media"])).offset(9).limit(1))
            if outstanding:
                await reply("Очередь группы заполнена (10 задач). Попробуйте позже.")
                return
            if cmd == "summarize" and not admin:
                await reply("Сохранённый итог создаёт администратор.")
                return
            if cmd == "summarize" and not group.capture:
                await reply("Сначала разрешите сохранение контекста: /context enable.")
                return
            if not args and cmd != "summarize":
                args = "Опиши содержимое и важные детали." if cmd == "analyze" else ""
            if not args and cmd == "ask":
                await reply("Напишите /ask и вопрос.")
                return
            if len(args) > 4000:
                raise ValueError("Вопрос не длиннее 4000 символов.")
            if not await session.get(Key, group.id):
                await reply("Нет ключа LLM-сервиса. Администратор: /key connect.")
                return
            if not await self.consume_quota(session, group.id, uid):
                await reply("Локальная квота исчерпана. Попробуйте позже.")
                return
            identifier = secrets.token_hex(12)
            log.info('request_job update=%s job=%s kind=%s', self.update_id, identifier, cmd)
            from .routing import attachment_source
            source = attachment_source(message)
            payload = {"question": args, "message_id": message.message_id,
                       "reply_id": source.message_id if source else None,
                       "epoch": group.epoch, "config_version": group.version}
            if cmd == 'create_reminders':
                payload['timezone'] = group.timezone
            if cmd == 'analyze':
                import re
                ids = list(dict.fromkeys(int(x) for x in re.findall(r'\bM(\d+)\b', args, re.I)))
                if ids:
                    if not self.settings.media or not group.settings.get('external_media'):
                        await reply('Нужны media-worker и разрешение external_media администратора.')
                        return
                    if len(ids) > 10:
                        await reply('Выберите не более 10 файлов.')
                        return
                    rows = (await session.scalars(select(Message).where(Message.scope_id == scope.id,
                        Message.message_id.in_(ids), Message.expires_at > utcnow()))).all()
                    if len(rows) != len(ids) or any(not r.attachment.get('file_id') or
                        not r.attachment.get('size') or r.attachment['size'] > 10_000_000 for r in rows):
                        await reply('Не все файлы найдены в текущей теме или превышен лимит. См. /files.')
                        return
                    payload['files'] = [dict(file_id=r.attachment['file_id'], file_size=r.attachment['size'],
                        media_kind=r.attachment['kind'], source_id=r.id, source_version=r.version,
                        source_message=r.message_id) for r in sorted(rows, key=lambda r: ids.index(r.message_id))]
                    payload.update(payload['files'][0], file_index=0)
                    session.add(Job(id=identifier, group_id=group.id, scope_id=scope.id, owner=uid,
                                    kind=cmd, payload=payload))
                    return
            if cmd == "lesson_plan" and not source:
                candidates = (await session.scalars(select(Message).where(
                    Message.scope_id == scope.id, Message.expires_at > utcnow(),
                    Message.attachment["file_id"].astext.is_not(None)
                ).order_by(Message.sent_at.desc()).limit(2))).all()
                if len(candidates) != 1:
                    await reply("Приложите расписание или ответьте на нужный файл/картинку в этой теме: "
                                "расписание отсутствует или найдено несколько файлов.")
                    return
                candidate = candidates[0]
                payload.update(file_id=candidate.attachment["file_id"],
                    file_size=candidate.attachment.get("size"), media_kind=candidate.attachment['kind'],
                    source_message=candidate.message_id, source_id=candidate.id,
                    source_version=candidate.version)
            if cmd in ("analyze", "lesson_plan"):
                if not self.settings.media:
                    await reply("Медиа-профиль выключен оператором. См. инструкцию запуска.")
                    return
                if not group.settings.get("external_media"):
                    await reply("Передача файлов модели запрещена. Администратор: /config set external_media on.")
                    return
                if source and (source.chat.id != message.chat.id or (
                    (source.message_thread_id or 0) != scope.thread
                ) or source.external_reply):
                    await reply("Ответьте /analyze на вложение в этой же теме.")
                    return
                file = (source.photo[-1] if source.photo else source.document or source.video) if source else None
                if cmd == "lesson_plan":
                    if source:
                        if not file or source.video:
                            await reply("Приложите документ или картинку с расписанием либо ответьте на них.")
                            return
                        payload.update(file_id=file.file_id, file_size=file.file_size,
                                        media_kind="photo" if source.photo else "document", source_message=source.message_id)
                        stored = await session.scalar(select(Message).where(
                            Message.scope_id == scope.id, Message.chat_id == message.chat.id,
                            Message.message_id == source.message_id))
                        if stored:
                            payload.update(source_id=stored.id, source_version=stored.version)
                    if not payload.get("file_size") or payload["file_size"] > 10_000_000:
                        await reply("Расписание должно быть не более 10 МБ с известным размером.")
                        return
                    payload["timezone"] = group.timezone
                    session.add(Job(id=identifier, group_id=group.id, scope_id=scope.id, owner=uid,
                                    kind=cmd, payload=payload))
                    return
                if not file:
                    await reply("Поддерживаются фото, выбранные документы и короткие видео.")
                    return
                kind = "photo" if source.photo else "video" if source.video else "document"
                max_size = 15_000_000 if kind == "video" else 10_000_000
                if not file.file_size or file.file_size > max_size:
                    await reply("Неизвестный или слишком большой размер файла. Лимит 10 МБ, видео 15 МБ.")
                    return
                active = await session.scalar(select(Job.id).where(Job.kind == "analyze",
                    Job.state.in_(["pending", "running", "waiting_media"])).limit(1))
                if active:
                    await reply("Уже обрабатывается тяжёлое вложение. Дождитесь завершения.")
                    return
                payload.update(file_id=file.file_id, file_size=file.file_size, media_kind=kind,
                               source_message=source.message_id)
                stored = await session.scalar(select(Message).where(Message.scope_id == scope.id,
                    Message.chat_id == message.chat.id, Message.message_id == source.message_id))
                if stored:
                    payload.update(source_id=stored.id, source_version=stored.version)
                if source.media_group_id:
                    album = (await session.scalars(select(Message).where(Message.scope_id == scope.id,
                        Message.expires_at > utcnow(),
                        Message.attachment['album'].astext == source.media_group_id)
                        .order_by(Message.message_id).limit(11))).all()
                    if len(album) > 10:
                        raise ValueError('Не более 10 файлов в одном вопросе.')
                    if len(album) > 1:
                        payload['files'] = [dict(file_id=r.attachment['file_id'],
                            file_size=r.attachment['size'], media_kind=r.attachment['kind'],
                            source_message=r.message_id, source_id=r.id, source_version=r.version)
                            for r in album]
                        payload['file_index'] = 0
                        payload.update(payload['files'][0])
            session.add(Job(id=identifier, group_id=group.id, scope_id=scope.id, owner=uid,
                            kind=cmd, payload=payload))
        elif cmd == "jobs":
            rows = (await session.scalars(select(Job).where(Job.scope_id == scope.id,
                Job.owner == uid).order_by(Job.created_at.desc()).limit(10))).all()
            await reply("\n".join(f"{r.id}: {r.kind}, {r.state}" for r in rows) or "Ваших задач нет.")
        elif cmd == "cancel":
            row = await session.get(Job, args)
            if row and row.scope_id == scope.id and (row.owner == uid or admin):
                row.state = "cancelled"
                await reply("Задача отменена. Уже отправленный провайдеру запрос отозвать не гарантируется.")
            else:
                await reply("Задача не найдена или нет прав.")
        elif cmd == "reminders":
            await self.reminder_command(session, message, group, scope, uid, admin, cmd, args, reply)
        elif cmd in ("remind", "reminder"):
            await reply("Используйте обычное сообщение с упоминанием бота. "
                        "Например: «удали напоминания №12 и №15» или «перенеси все напоминания на 9 утра». "
                        "Список текущей темы: /reminders.")
        elif cmd == "data":
            if args == "delete_me":
                await self.pending(session, message, group, scope, uid, "delete_me", {},
                                   "Удалить ваши сообщения, напоминания и задачи в этой группе? "
                                   "Производная память группы будет сброшена; копии БД живут по своей политике.")
            elif args == "delete_group" and admin:
                await self.pending(session, message, group, scope, uid, "delete_group", {},
                                   "Удалить данные группы, ключ, напоминания и отключить сохранение?")
            else:
                await reply("/data delete_me; /data delete_group (администратор).")
        else:
            await reply("Неизвестная команда. /help")

    async def context_command(self, session, message, group, scope, uid, admin, args, reply):
        parts = args.split()
        action = parts[0] if parts else "status"
        if action == "status":
            await reply(f"Сохранение: {group.capture}; тема: {scope.thread}; срок: "
                        f"{self.settings.retention_days} дней. Удаления Telegram не полностью наблюдаемы.")
        elif action == "forget":
            if not message.reply_to_message:
                raise ValueError("Ответьте на сообщение командой /context forget.")
            row = await session.scalar(select(Message).where(Message.scope_id == scope.id,
                Message.chat_id == message.chat.id, Message.message_id == message.reply_to_message.message_id))
            if not row or (row.user_id != uid and not admin):
                await reply("Источник не найден или нет прав.")
            else:
                await session.delete(row)
                await invalidate(session, scope.id)
                group.epoch += 1
                await self.tombstone(session, {"kind": "message", "scope": scope.id,
                                               "chat": row.chat_id, "message": row.message_id})
                await reply("Источник и зависимая память удалены.")
        elif not admin:
            await reply("Это действие доступно администратору.")
        elif action == 'remember':
            source = message.reply_to_message
            if not group.capture:
                await reply('Сначала включите сохранение: /context enable.')
                return
            if not source or source.chat.id != message.chat.id or source.external_reply or (
                (source.message_thread_id or 0) != scope.thread):
                await reply('Ответьте /context remember на сообщение в этой же теме. '
                            'Бот не может запросить старую историю Telegram; нужный текст можно '
                            'явно переслать или скопировать в эту тему и сохранить ответом.')
                return
            existing = await session.scalar(select(Message.id).where(Message.scope_id == scope.id,
                Message.message_id == source.message_id))
            if not existing:
                await self.save_message(session, source, group, scope, False)
            await reply('Источник уже сохранён или принят для памяти текущей темы. '
                        'Файлы требуют успешного извлечения. /context status')
        elif action == "enable":
            await self.pending(session, message, group, scope, uid, "capture", {},
                               PRIVACY + "\nПодтвердите, что участники уведомлены и сохранение разрешено.")
        elif action == "disable":
            group.capture = False
            group.epoch += 1
            await reply("Сохранение выключено. Старые данные удаляются по TTL или /context purge.")
        elif action == "purge":
            await self.pending(session, message, group, scope, uid, "purge", {},
                               "Очистить память текущей темы, производные данные и активные LLM-задачи?")
        elif action == "import" and len(parts) == 2:
            thread = int(parts[1])
            src = await session.scalar(select(Scope).where(Scope.group_id == group.id, Scope.thread == thread))
            if not src or src.id == scope.id:
                raise ValueError("Источник отсутствует или совпадает с текущей темой.")
            rows = await build_context(session, src.id, "", budget=5000)
            snapshot = json.dumps(rows, ensure_ascii=False)
            await self.pending(session, message, group, scope, uid, "import",
                               {"source": src.id, "epoch": group.epoch, "text": snapshot},
                               f"Перенести явную выборку из темы {thread} в {scope.thread}, "
                               f"примерно {len(snapshot)} символов? До {self.settings.retention_days} дней.")
        elif action == "revoke" and len(parts) == 2:
            row = await session.get(ContextImport, int(parts[1]))
            if row and row.target_scope == scope.id:
                await session.delete(row)
                group.epoch += 1
                await self.tombstone(session, {"kind": "import", "id": row.id})
                await reply("Импорт отозван.")
            else:
                await reply("Импорт не найден в текущей теме.")
        elif action == "imports":
            rows = (await session.scalars(select(ContextImport).where(
                ContextImport.target_scope == scope.id))).all()
            await reply("\n".join(f"ID {r.id}; источник scope {r.source_scope}; до {r.expires_at}"
                                  for r in rows) or "Импортов нет.")
        else:
            await reply("/context status|enable|disable|forget|purge|import THREAD|imports|revoke ID")

    async def reminder_command(self, session, message, group, scope, uid, admin, cmd, args, reply):
        if cmd == "reminders":
            rows = (await session.scalars(select(Reminder).where(Reminder.scope_id == scope.id,
                (Reminder.owner == uid) | Reminder.shared.is_(True)).order_by(Reminder.id).limit(200))).all()
            await reply("\n".join(f"#{r.id} [{r.status}] {r.text[:150]} — {r.next_at} UTC; "
                                  f"{r.spec.get('zone')}" for r in rows) or "Напоминаний нет.")
            return
        editing = None
        shared = False
        if cmd == "reminder":
            parts = args.split(maxsplit=2)
            if len(parts) < 2:
                raise ValueError("/reminder pause|resume|delete ID; edit ID расписание | текст")
            action, identifier = parts[:2]
            editing = await session.get(Reminder, int(identifier), with_for_update=True)
            if not editing or editing.scope_id != scope.id:
                raise ValueError("Напоминание не найдено в этой теме.")
            can_edit = admin if editing.shared else editing.owner == uid
            if not can_edit and not (admin and action in ("pause", "delete")):
                raise ValueError("Нет прав на это действие.")
            if action in ("pause", "delete", "resume"):
                if action == "delete":
                    await self.tombstone(session, {"kind": "reminder", "id": editing.id})
                    await session.delete(editing)
                elif action == "pause":
                    editing.active, editing.status = False, "paused"
                    editing.version += 1
                else:
                    upcoming = next_run(editing.spec, utcnow())
                    if upcoming is None:
                        raise ValueError("Разовое время прошло; измените расписание.")
                    editing.next_at, editing.active, editing.status = upcoming, True, "active"
                    editing.version += 1
                await reply("Напоминание обновлено.")
                return
            if action != "edit" or len(parts) != 3:
                raise ValueError("/reminder edit ID расписание | текст")
            args, shared = parts[2], editing.shared
        elif args.startswith("shared "):
            if not admin:
                raise ValueError("Общее напоминание создаёт администратор.")
            args, shared = args[7:], True
        personal = await session.get(UserZone, uid)
        timezone = group.timezone if shared else (personal.timezone if personal else group.timezone)
        if not timezone:
            raise ValueError("Сначала задайте /timezone Europe/Moscow или зону группы через /config.")
        spec, body, at = parse_schedule(args, timezone, message.date)
        await self.pending(session, message, group, scope, uid, "reminder",
                           {"spec": spec, "text": body, "shared": shared,
                            "edit": editing.id if editing else None,
                            "edit_version": editing.version if editing else None},
                           f"{'Общее' if shared else 'Ваше групповое'} напоминание: {body}\n"
                           f"Расписание: {json.dumps(spec, ensure_ascii=False)}\n"
                           f"Ближайшее: {at.astimezone(zone(timezone))}\nТема: {scope.thread}.\n"
                           "DST: gap — первое существующее время, fold — первое вхождение; "
                           "31-е в коротком месяце пропускается. При простое: разовое до 24 ч — "
                           "с опозданием, старше — пропуск; повторы объединяются.")

    async def tombstone(self, session, payload):
        session.add(Tombstone(id=secrets.token_hex(12), payload=payload))

    async def callback(self, session, query):
        try:
            await self.bot.answer_callback_query(query.id)
        except Exception:
            pass
        if not query.data or not query.data.startswith(("yes:", "no:")) or not query.message:
            return
        action, identifier = query.data.split(":", 1)
        pending = await session.get(Pending, identifier, with_for_update=True)
        if not pending:
            from .models import CleanupMessage
            card = await session.scalar(select(CleanupMessage.id).where(
                CleanupMessage.chat_id == query.message.chat.id,
                CleanupMessage.message_id == query.message.message_id,
                CleanupMessage.action_id == identifier))
            if card:
                from .message_cleanup import finish_card
                await finish_card(session, query.message.chat.id, query.message.message_id, identifier)
            return
        if pending.user_id != query.from_user.id:
            return
        group = await session.get(Group, pending.group_id)
        scope = await session.get(Scope, pending.scope_id)
        message = query.message
        if message.chat.id != group.chat_id or (message.message_thread_id or 0) != scope.thread:
            return
        from .message_cleanup import finish_card
        await finish_card(session, message.chat.id, message.message_id, identifier)
        await session.delete(pending)
        async def reply(body):
            await self.enqueue(session, message, body, group=group, scope=scope)
        if pending.expires_at <= utcnow():
            await reply("Подтверждение устарело. Повторите просьбу.")
            return
        if action == "no":
            await reply("Действие отменено.")
            return
        uid = query.from_user.id
        if not await is_member(self.bot, group.chat_id, uid):
            await reply("Членство не подтверждено.")
            return
        admin = await is_admin(self.bot, group.chat_id, uid)
        if pending.kind in ("capture", "purge", "import", "delete_group") and not admin:
            await reply("Актуальные права администратора не подтверждены.")
            return
        payload = pending.payload
        if pending.kind == "manage_reminders":
            from .reminder_management import edited_spec
            rows = (await session.scalars(select(Reminder).where(Reminder.scope_id == scope.id,
                Reminder.group_id == group.id, Reminder.id.in_([r['id'] for r in payload['rows']]))
                .order_by(Reminder.id).with_for_update())).all()
            versions = {r['id']: r['version'] for r in payload['rows']}
            action = payload['action']
            if len(rows) != len(versions) or any(r.version != versions[r.id] or not (
                (admin if r.shared else r.owner == uid) or (admin and action in ('delete', 'pause'))
            ) for r in rows):
                await reply("Напоминания изменились или нет прав. Повторите просьбу.")
                return
            changes = []
            for row in rows:
                spec = edited_spec(row, payload.get('send_time')) if action == 'edit' else row.spec
                at = next_run(spec, utcnow()) if action in ('edit', 'resume') else None
                if action in ('edit', 'resume') and at is None:
                    await reply("Некоторые даты уже прошли. Выберите будущие напоминания.")
                    return
                changes.append((row, spec, at))
            for row, spec, at in changes:
                if action == 'delete':
                    await self.tombstone(session, {'kind': 'reminder', 'id': row.id})
                    await session.delete(row)
                else:
                    row.version += 1
                    if action == 'pause':
                        row.active, row.status = False, 'paused'
                    else:
                        row.spec, row.next_at = spec, at
                        row.active, row.status = True, 'active'
                        if payload.get('text') is not None:
                            row.text = payload['text']
            await reply(f"Готово. Обновлено напоминаний: {len(rows)}.")
        elif pending.kind == 'create_reminders':
            if payload['epoch'] != group.epoch:
                await reply('Контекст изменился. Повторите просьбу.')
                return
            upcoming = [next_run(item['spec'], utcnow()) for item in payload['items']]
            if not all(upcoming):
                await reply('Некоторые даты уже прошли. Повторите просьбу.')
                return
            for item, at in zip(payload['items'], upcoming):
                session.add(Reminder(group_id=group.id, scope_id=scope.id, owner=uid, shared=False,
                                     text=item['text'], spec=item['spec'], next_at=at))
            await reply(f"Напоминания сохранены: {len(upcoming)}. /reminders")
        elif pending.kind == "capture":
            group.capture = True
            await reply("Сохранение разрешённого контекста включено. /privacy — правила для участников.")
        elif pending.kind == "reminder":
            if payload["shared"] and not admin:
                await reply("Нет прав на общее напоминание.")
                return
            at = next_run(payload["spec"], utcnow())
            if not at:
                await reply("Время прошло. Создайте новое расписание.")
                return
            if payload["edit"]:
                row = await session.get(Reminder, payload["edit"], with_for_update=True)
                if not row or row.scope_id != scope.id or row.version != payload["edit_version"] or (
                    row.owner != uid and not (row.shared and admin)):
                    await reply("Расписание изменилось или нет прав. Повторите команду.")
                    return
                row.spec, row.text, row.next_at = payload["spec"], payload["text"], at
                row.version += 1
                row.active, row.status = True, "active"
            else:
                row = Reminder(group_id=group.id, scope_id=scope.id, owner=uid, shared=payload["shared"],
                               text=payload["text"], spec=payload["spec"], next_at=at)
                session.add(row)
                await session.flush()
            await reply(f"Напоминание #{row.id} сохранено. /reminders")
        elif pending.kind == "import":
            if payload["epoch"] != group.epoch:
                await reply("Источники изменились. Повторите импорт.")
                return
            source = await session.get(Scope, payload["source"])
            if not source or source.group_id != group.id:
                return
            row = ContextImport(source_scope=source.id, target_scope=scope.id, text=payload["text"],
                                sources=[], created_by=uid, expires_at=min(
                                    (await session.scalar(select(Message.expires_at).where(
                                        Message.scope_id == source.id).order_by(Message.expires_at).limit(1)))
                                    or utcnow(), utcnow() + timedelta(days=self.settings.retention_days)))
            session.add(row)
            await session.flush()
            group.epoch += 1
            await reply(f"Импорт #{row.id} создан. Отзыв: /context revoke {row.id}")
        elif pending.kind in ("purge", "delete_me", "delete_group"):
            await self.delete_data(session, group, scope, uid, pending.kind)
            await reply("Данные удалены из активной БД. Уже переданные внешним провайдерам данные "
                        "и старые резервные копии подчиняются отдельной политике удаления.")
        session.add(Audit(actor=uid, group_id=group.id, action=pending.kind))

    async def delete_data(self, session, group, scope, uid, kind):
        scopes = list((await session.scalars(select(Scope.id).where(Scope.group_id == group.id))).all())
        targets = [scope.id] if kind == "purge" else scopes
        group.epoch += 1
        condition = Message.scope_id.in_(targets)
        if kind == "delete_me":
            condition &= Message.user_id == uid
        await session.execute(delete(Message).where(condition))
        for target in targets:
            await invalidate(session, target)
            await session.execute(delete(ContextImport).where(ContextImport.target_scope == target))
        # Queues may contain derived text from this author; conservatively purge all scope queues.
        await session.execute(delete(Outbox).where(Outbox.scope_id.in_(targets)))
        await session.execute(delete(Job).where(Job.scope_id.in_(targets)))
        await session.execute(delete(Pending).where(Pending.scope_id.in_(targets)))
        if kind == "delete_me":
            await session.execute(delete(Reminder).where(Reminder.group_id == group.id, Reminder.owner == uid))
            await session.execute(delete(Binding).where(Binding.group_id == group.id, Binding.user_id == uid))
        elif kind == "delete_group":
            await session.execute(delete(Reminder).where(Reminder.group_id == group.id))
            await session.execute(delete(Key).where(Key.group_id == group.id))
            await session.execute(delete(Binding).where(Binding.group_id == group.id))
            group.capture, group.settings, group.timezone = False, {}, None
            for item in (await session.scalars(select(Scope).where(Scope.group_id == group.id))).all():
                item.settings = {}
            group.version += 1
        await self.tombstone(session, {"kind": kind, "group": group.id, "scope": scope.id, "user": uid})


def update_stmt_reminders(group_id):
    return update(Reminder).where(Reminder.group_id == group_id).values(
        active=False, status="bot_removed", version=Reminder.version + 1)


def update_stmt_reminders_scope(scope_id):
    return update(Reminder).where(Reminder.scope_id == scope_id).values(
        active=False, status="topic_closed", version=Reminder.version + 1)
