import asyncio
import io
import logging
import secrets
from datetime import timedelta

from aiogram.exceptions import (TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter,
                                TelegramNetworkError, TelegramServerError)
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton, ReplyParameters
from sqlalchemy import select, update, delete, or_
from sqlalchemy.dialects.postgresql import insert

from .context import build_context, retention_cleanup
from .formatting import chunks, plain
from .models import (Group, Job, Key, MediaTask, Message, Occurrence, Outbox, Reminder,
                     Scope, Summary, utcnow)
from .openrouter import Unavailable
from .schedules import next_run
from .security import is_member, is_admin, redact
from .diagnostics import failure


logger = logging.getLogger("supermax")


async def schedule_tick(db):
    async with db.transaction() as session:
        now = utcnow()
        rows = (await session.scalars(select(Reminder).where(
            Reminder.active.is_(True), Reminder.next_at <= now).with_for_update(skip_locked=True).limit(20))).all()
        for row in rows:
            group, scope = await session.get(Group, row.group_id), await session.get(Scope, row.scope_id)
            if not group.active:
                row.active, row.status = False, "bot_removed"
                continue
            scheduled = row.next_at
            late = now - scheduled
            if row.spec["kind"] == "once" and late > timedelta(hours=24):
                row.active, row.status, row.next_at = False, "missed", None
                continue
            exists = await session.scalar(select(Occurrence.id).where(
                Occurrence.reminder_id == row.id, Occurrence.version == row.version,
                Occurrence.scheduled_at == scheduled))
            if not exists:
                session.add(Occurrence(reminder_id=row.id, version=row.version, scheduled_at=scheduled))
                note = "\n(С опозданием после простоя; пропуски объединены.)" if late > timedelta(minutes=1) else ""
                body = f"Напоминание #{row.id}: {row.text}{note}"
                await session.execute(insert(Outbox).values(
                    group_id=group.id, scope_id=scope.id, chat_id=group.chat_id, thread=scope.thread,
                    text=chunks(body)[0], buttons={}, dedup=f"rem:{row.id}:{row.version}:{scheduled.isoformat()}",
                    state="pending", attempts=0, run_after=now, created_at=now,
                    reminder_id=row.id, reminder_version=row.version).on_conflict_do_nothing())
            row.next_at = next_run(row.spec, now)
            # One-shot is still sendable until its outbox has been delivered.
            if row.next_at is None:
                row.status = "queued"


async def send_tick(db, bot, last_sent):
    async with db.transaction() as session:
        now = utcnow()
        row = await session.scalar(select(Outbox).where(
            Outbox.state.in_(["pending", "sending"]), Outbox.run_after <= now,
            or_(Outbox.lease_until.is_(None), Outbox.lease_until < now)
        ).order_by(Outbox.reminder_id.is_(None), Outbox.id).with_for_update(skip_locked=True).limit(1))
        if not row:
            return
        if row.attempts >= 4:
            logger.error('delivery_exhausted outbox=%s', row.id)
            row.state, row.text, row.buttons = "failed", "", {}
            return
        if row.reminder_id:
            reminder = await session.get(Reminder, row.reminder_id)
            if not reminder or not reminder.active or reminder.version != row.reminder_version:
                row.state, row.text = "cancelled", ""
                return
        if row.group_id:
            group = await session.get(Group, row.group_id)
            if not group.active:
                row.state, row.text = "paused", ""
                return
            row.chat_id = group.chat_id
        # Conservative per-group limit: one message every 3.2 seconds.
        delay = 3.2 if row.chat_id < 0 else 1.1
        remaining = last_sent.get(row.chat_id, 0) + delay - asyncio.get_running_loop().time()
        if remaining > 0:
            row.run_after = now + timedelta(seconds=remaining)
            return
        row.state, row.lease_until = "sending", now + timedelta(minutes=2)
        row.attempts += 1
        identifier = row.id
        values = dict(chat_id=row.chat_id, text=row.text, message_thread_id=row.thread or None,
                      parse_mode="HTML", link_preview_options={"is_disabled": True},
                      reply_parameters=ReplyParameters(message_id=row.reply_id, allow_sending_without_reply=True)
                      if row.reply_id else None)
        if row.buttons.get("action"):
            action = row.buttons["action"]
            values["reply_markup"] = InlineKeyboardMarkup(inline_keyboard=[[
                InlineKeyboardButton(text="Подтвердить", callback_data="yes:" + action),
                InlineKeyboardButton(text="Отмена", callback_data="no:" + action)]])
    try:
        # Revalidate/cancel with a row lock, to serialize local disable/delete with send.
        async with db.transaction() as session:
            current = await session.get(Outbox, identifier, with_for_update=True)
            if not current or current.state != "sending":
                return
            if current.reminder_id:
                reminder = await session.get(Reminder, current.reminder_id, with_for_update=True)
                if not reminder or not reminder.active or reminder.version != current.reminder_version:
                    current.state, current.text = "cancelled", ""
                    return
            elif current.dedup.startswith("job:") and current.group_id:
                group = await session.get(Group, current.group_id, with_for_update=True)
                if current.buttons.get("epoch") != group.epoch or (
                    current.buttons.get("config_version") != group.version):
                    current.state, current.text = "stale", ""
                    return
                if not await is_member(bot, group.chat_id, current.buttons.get("owner", 0)):
                    current.state, current.text = "access_denied", ""
                    return
            try:
                sent = await bot.send_message(**values)
            except TelegramBadRequest as exc:
                # Only parsing errors permit a plain-text retry. Never expose raw HTML.
                if "parse" not in exc.message.lower() and "entit" not in exc.message.lower():
                    raise
                values.update(text=plain(values["text"]), parse_mode=None)
                sent = await bot.send_message(**values)
            current.state, current.lease_until, current.sent_message_id = "sent", None, sent.message_id
            logger.info('telegram_sent outbox=%s reminder=%s', identifier, bool(current.reminder_id))
            if current.buttons.get('action'):
                from .message_cleanup import queue_delete
                from .models import Pending
                pending = await session.get(Pending, current.buttons['action'])
                delay = max(0, (pending.expires_at - utcnow()).total_seconds()) if pending else 0
                await queue_delete(session, sent.chat.id, sent.message_id, after=delay,
                                   action_id=current.buttons['action'])
            last_sent[values["chat_id"]] = asyncio.get_running_loop().time()
            # Save only bot conversational outputs, not operational status/secret-link messages.
            if current.dedup.startswith("job:") and current.scope_id and not current.buttons.get('action'):
                group = await session.get(Group, current.group_id)
                if group.capture:
                    session.add(Message(scope_id=current.scope_id, chat_id=sent.chat.id,
                        message_id=sent.message_id, author_kind="bot", name="Бот", text=plain(current.text),
                        sent_at=utcnow(), expires_at=utcnow() + timedelta(
                            days=current.buttons.get("retention_days", 30)), attachment={}))
            if current.reminder_id:
                reminder = await session.get(Reminder, current.reminder_id)
                if reminder and reminder.next_at is None:
                    reminder.active, reminder.status = False, "completed"
            current.text, current.buttons = "", {}
    except TelegramRetryAfter as exc:
        logger.warning('delivery_rate_limit outbox=%s seconds=%s', identifier, exc.retry_after)
        async with db.transaction() as session:
            await session.execute(update(Outbox).where(Outbox.id == identifier).values(
                state="pending", lease_until=None, run_after=utcnow() + timedelta(seconds=exc.retry_after + 1)))
    except (TelegramForbiddenError, TelegramBadRequest) as exc:
        failure('delivery_rejected', exc, outbox=identifier)
        async with db.transaction() as session:
            current = await session.get(Outbox, identifier)
            if current:
                current.state, current.text, current.buttons = "failed_destination", "", {}
                if current.reminder_id:
                    reminder = await session.get(Reminder, current.reminder_id)
                    if reminder:
                        reminder.active, reminder.status = False, "destination_unavailable"
    except (TelegramNetworkError, TelegramServerError, asyncio.TimeoutError):
        async with db.transaction() as session:
            await session.execute(update(Outbox).where(Outbox.id == identifier).values(
                state="pending", lease_until=None, run_after=utcnow() + timedelta(seconds=15)))
        logger.warning("telegram_delivery_unknown id=%s", identifier)


async def add_job_output(session, job, group, scope, body, retention_days=30):
    for i, part in enumerate(chunks(body)):
        await session.execute(insert(Outbox).values(
            group_id=group.id, scope_id=scope.id, chat_id=group.chat_id, thread=scope.thread,
            reply_id=job.payload.get("message_id"), text=part,
            buttons={"epoch": group.epoch, "config_version": group.version,
                     "owner": job.owner, "retention_days": retention_days},
            dedup=f"job:{job.id}:{i}", state="pending", attempts=0, run_after=utcnow(), created_at=utcnow()
        ).on_conflict_do_nothing())


MEDIA_KINDS = ('index_file', 'analyze', 'lesson_plan')


async def run_job(db, bot, router, vault, settings, *, media_lane=False):
    trace = {}
    start = asyncio.get_running_loop().time()
    try:
        await asyncio.wait_for(_run_job(db, bot, router, vault, settings, media_lane, trace),
                               timeout=600 if media_lane else 150)
    except Exception as exc:
        failure('job_failed', exc, **trace)
        if 'job' not in trace:
            return
        # An exception before the lease commit used to leave the oldest job
        # permanently first. Do not repeat a possibly billed provider call.
        async with db.transaction() as session:
            job = await session.get(Job, trace['job'], with_for_update=True)
            if job and job.state in ('pending', 'running', 'waiting_media'):
                group = await session.get(Group, job.group_id)
                scope = await session.get(Scope, job.scope_id)
                if (job.kind != 'index_file' and group and scope and group.active
                        and job.payload.get('epoch') == group.epoch
                        and job.payload.get('config_version') == group.version):
                    await add_job_output(session, job, group, scope,
                        'Не удалось завершить запрос. Проверьте журнал бота. Автоповтора нет.')
                job.state, job.payload, job.lease_until = 'failed', {}, None
        return
    if trace and trace.get('stage') != 'waiting':
        logger.info('job_tick job=%s kind=%s stage=%s elapsed_ms=%d', trace['job'], trace['kind'],
                    trace['stage'], (asyncio.get_running_loop().time() - start) * 1000)


async def _run_job(db, bot, router, vault, settings, media_lane, trace):
    async with db.transaction() as session:
        now = utcnow()
        job = await session.scalar(select(Job).where(Job.state.in_(["pending", "running", "waiting_media"]),
            Job.kind.in_(MEDIA_KINDS) if media_lane else Job.kind.not_in(MEDIA_KINDS),
            or_(Job.lease_until.is_(None), Job.lease_until < now)).order_by(Job.created_at)
            .with_for_update(skip_locked=True).limit(1))
        if not job:
            return
        trace.update(job=job.id, kind=job.kind, stage='claim')
        if job.attempts >= 3:
            job.state, job.payload = "failed", {}
            return
        group, scope = await session.get(Group, job.group_id), await session.get(Scope, job.scope_id)
        key = await session.get(Key, group.id)
        indexing = job.kind == 'index_file'
        if not group.active or (not key and not indexing) or job.payload.get("epoch") != group.epoch or (
            job.payload.get("config_version") != group.version):
            job.state, job.payload = "stale", {}
            return
        trace['stage'] = 'membership'
        if not indexing and not await is_member(bot, group.chat_id, job.owner):
            logger.warning('job_access_denied job=%s', job.id)
            job.state, job.payload = "access_denied", {}
            return
        payload = dict(job.payload)
        if media_lane and not settings.media:
            trace['stage'] = 'media_disabled'
            if not indexing:
                await add_job_output(session, job, group, scope, 'Обработка вложений отключена на сервере.')
            job.state, job.payload = 'failed', {}
            return
        if job.state == "waiting_media":
            trace['stage'] = 'media_result'
            media = await session.get(MediaTask, job.id)
            if media and media.state in ('pending', 'running') and now - media.created_at < timedelta(minutes=12):
                trace['stage'] = 'waiting'
                job.lease_until = now + timedelta(seconds=3)
                return
            if not media or media.state != "done":
                logger.warning('media_failed job=%s worker_state=%s', job.id, media.state if media else 'absent')
                if not indexing:
                    await add_job_output(session, job, group, scope,
                        "Не удалось безопасно обработать вложение: формат, лимит, таймаут или worker недоступен.")
                job.state, job.payload = "failed", {}
                return
            payload["extracted"] = media.result
            await session.delete(media)
            source = await session.get(Message, payload.get('source_id')) if payload.get('source_id') else None
            if source and source.scope_id == scope.id and source.version == payload.get('source_version'):
                extracted_text = '\n'.join(media.result.get('chunks', []))[:48000]
                from .security import contains_secret
                if group.capture and source.expires_at > now and not contains_secret(extracted_text):
                    source.attachment = {**source.attachment, 'extracted': extracted_text,
                                         'indexed': True, 'notice': media.result.get('notice', '')}
                    # Include extracted material in scoped PostgreSQL FTS.
                    source.text = source.text.split('\n[Содержимое файла]\n')[0] + '\n[Содержимое файла]\n' + extracted_text
            if payload.get('files'):
                previous = payload.get('combined', {'chunks': [], 'images': [], 'notice': ''})
                previous['chunks'].extend(f"[Файл M{payload['source_message']}]\n{x}"
                                          for x in media.result.get('chunks', []))
                previous['images'] = (previous['images'] + media.result.get('images', []))[:4]
                previous['notice'] += media.result.get('notice', '')
                index = payload.get('file_index', 0) + 1
                if index < len(payload['files']):
                    payload.update(payload['files'][index])
                    payload.pop('extracted', None)
                    payload.update(combined=previous, file_index=index)
                    job.payload, job.state, job.lease_until = payload, 'pending', None
                    job.attempts = 0
                    return
                payload['extracted'] = previous
            if indexing:
                job.state, job.payload, job.lease_until = 'done', {}, None
                return
        job.state, job.lease_until = "running", now + timedelta(minutes=12)
        job.attempts += 1
        identifier, job_kind = job.id, job.kind
        trace['stage'] = 'decrypt'
        key_text = vault.decrypt(group.id, key.ciphertext) if key and not indexing else ''
        trace['stage'] = 'context'
        effective = {**group.settings, **scope.settings}
        records = await build_context(session, scope.id, payload.get("question", ""),
                                      budget=max(1000, settings.input_chars - 5000),
                                      reply_id=payload.get("reply_id"), timezone=group.timezone) if not media_lane else []
        from .temporal_context import clock_context
        calendar = clock_context(group.timezone, now)
        summary_sources = list((await session.scalars(select(Message.id).where(
            Message.scope_id == scope.id, Message.expires_at > now))).all()) if job_kind == 'summarize' else []
    trace['stage'] = 'download' if media_lane and 'extracted' not in payload else 'provider'
    logger.info('job_start job=%s kind=%s stage=%s', identifier, job_kind, trace['stage'])
    plan_items = None
    management = None
    creation = None
    if job_kind in ("analyze", "lesson_plan", "index_file") and "extracted" not in payload:
        path = settings.media_dir / identifier
        try:
            if settings.media_lite and (payload['media_kind'] == 'video' or not 0 < (payload.get('file_size') or 0) <= 3_000_000):
                raise ValueError('lite_limit')
            # BytesIO is capped on every write; Telegram metadata is not trusted as a size limit.
            class LimitedBuffer(io.BytesIO):
                def write(self, value):
                    if self.tell() + len(value) > payload["file_size"] or self.tell() + len(value) > 15_000_000:
                        raise ValueError("download_limit")
                    return super().write(value)
            buffer = LimitedBuffer()
            info = await bot.get_file(payload["file_id"])
            await asyncio.wait_for(bot.download_file(info.file_path, destination=buffer), timeout=60)
            def write_input():
                with path.open('xb') as stream:
                    stream.write(buffer.getbuffer())
                path.chmod(0o640 if settings.media_lite else 0o666)
            await asyncio.to_thread(write_input)
            async with db.transaction() as session:
                current = await session.get(Job, identifier, with_for_update=True)
                if current and current.state == "running":
                    session.add(MediaTask(id=identifier, path=identifier, kind=payload["media_kind"]))
                    current.state, current.lease_until = "waiting_media", utcnow() + timedelta(seconds=3)
                else:
                    path.unlink(missing_ok=True)
            return
        except Exception as exc:
            failure('download_failed', exc, job=identifier)
            path.unlink(missing_ok=True)
            answer = "Не удалось скачать вложение в безопасных пределах. Попробуйте меньший файл."
            if job_kind == 'index_file':
                async with db.transaction() as session:
                    await session.execute(update(Job).where(Job.id == identifier).values(state='failed', payload={}))
                return
    else:
        images = None
        question = payload.get("question") or (
            "Составь краткий итог: решения, авторы позиций, открытые вопросы. Не добавляй новых фактов.")
        if job_kind == 'create_reminders':
            from .text_reminders import propose
            try:
                creation = await propose(router, key_text, records, question, payload['timezone'],
                                         utcnow())
                answer = ''
            except (ValueError, Unavailable) as exc:
                answer = str(exc) if type(exc) is ValueError or isinstance(exc, Unavailable) else (
                    'Не удалось разобрать напоминания. Уточните даты, время и текст.')
        elif job_kind == "manage_reminders":
            from .reminder_management import propose
            try:
                async with db.transaction() as session:
                    admin = await is_admin(bot, group.chat_id, job.owner)
                    available = (await session.scalars(select(Reminder).where(
                        Reminder.group_id == group.id, Reminder.scope_id == scope.id,
                        (Reminder.owner == job.owner) | Reminder.shared.is_(True)
                    ).order_by(Reminder.id).limit(201))).all()
                    available = [r for r in available if admin or (not r.shared and r.owner == job.owner)]
                if not available:
                    raise ValueError("В этой теме нет напоминаний, которыми вы можете управлять.")
                if len(available) > 200:
                    raise ValueError("Слишком много напоминаний. Выберите меньшую группу по номерам.")
                change = await propose(router, key_text, payload['question'], available)
                selected = [r for r in available if r.id in change.ids]
                from .reminder_management import edited_spec
                for row in selected:
                    if change.action == 'edit':
                        edited_spec(row, change.send_time.isoformat() if change.send_time else None)
                management = (change, selected)
                answer = ""
            except (ValueError, Unavailable) as exc:
                answer = str(exc) if type(exc) is ValueError or isinstance(exc, Unavailable) else (
                    "Не удалось разобрать изменение. Укажите действие и номера из /reminders.")
        elif job_kind == "lesson_plan":
            from .lesson_reminders import extract_plan, digests
            try:
                extracted = payload["extracted"]
                if extracted.get("notice"):
                    raise ValueError("Источник обработан частично. Пришлите отдельные страницы расписания.")
                source_text = "\n".join(extracted.get("chunks", []))
                from .schedules import zone
                plan = await extract_plan(router, key_text, payload["question"], source_text,
                                          payload["timezone"], utcnow().astimezone(zone(payload["timezone"])))
                plan_items = digests(plan, payload["timezone"], utcnow())
                answer = ""
            except (ValueError, Unavailable) as exc:
                answer = str(exc) if isinstance(exc, Unavailable) or type(exc) is ValueError else (
                    "Не удалось надёжно разобрать расписание. Уточните даты, группу и время отправки.")
        elif job_kind == "analyze":
            extracted = payload["extracted"]
            original_question = question
            question += ('\nВложение действительно получено приложением. Ниже его извлечённое содержимое. '
                         'Если это OCR, это только распознанный текст, не полное изображение. '
                         'Не называй пустой JSON истории отсутствующим вложением. '
                         'Если визуальных данных недостаточно, честно укажи предел OCR; не выдумывай объекты.')
            # bounded per-part analysis; each result stays within this job/scope.
            segments = extracted.get("chunks", [])
            from .temporal_context import dated_excerpt, requested_day
            if requested_day(question, group.timezone):
                joined = '\n'.join(segments)
                segments = [dated_excerpt(joined, question, settings.input_chars - 2500, group.timezone)]
            images = extracted.get('images', []) if settings.provider == 'openrouter' or settings.lama_vision else []
            try:
                partials = []
                if len(segments) > 8:
                    segments = segments[:8]
                    partials.append("Материал обработан частично: лимит 8 частей.")
                for segment in segments:
                    from .file_analysis import attachment_record, short_text_answer
                    direct = short_text_answer(original_question, segment, payload.get('media_kind'),
                                               extracted.get('images', [])) if len(segments) == 1 else None
                    if direct is not None:
                        partials.append(redact(direct))
                    else:
                        partials.append(await router.complete(key_text, attachment_record(segment),
                            question[:1000], images=images[:4] if not partials else None,
                            role='Помощник команды. ' + calendar))
                if not partials and images:
                    try:
                        partials.append(await router.complete(key_text, [], question, images=images[:4]))
                    except Unavailable:
                        raise Unavailable("Бесплатная vision-модель недоступна, OCR не извлёк текст.") from None
                if not partials:
                    raise Unavailable('Текст не распознан. Для анализа фотографии без текста нужна модель с Vision.')
                if len(partials) == 1:
                    answer = partials[0]
                else:
                    combined = "\n\n".join(partials)
                    answer = await router.complete(key_text, [], "Объедини частичные результаты, сохрани "
                        "источники, противоречия и пометки пропусков. Вопрос: " + question[:1000] + '\n' +
                        combined[:settings.input_chars - 3000], role='Помощник команды. ' + calendar)
                answer = "Анализ вложения (неполнота возможна):\n" + answer
                if extracted.get("notice"):
                    answer += "\n" + extracted["notice"]
            except Unavailable as exc:
                local = "\n".join(segments)[:6000]
                answer = str(exc) + ("\nЛокально извлечённый текст (не смысловой анализ):\n" + local if local else "")
        else:
            try:
                answer = await router.complete(key_text, records, question,
                    calendar + '\n' + effective.get("role", "Помощник команды"),
                    effective.get("personality", "Кратко и вежливо"))
            except Unavailable as exc:
                failure('provider_unavailable', exc, job=identifier)
                answer = str(exc)
    trace['stage'] = 'finalize'
    async with db.transaction() as session:
        current = await session.get(Job, identifier, with_for_update=True)
        group = await session.get(Group, job.group_id, with_for_update=True)
        scope = await session.get(Scope, job.scope_id)
        if not current or current.state != "running":
            return
        if group.epoch != payload["epoch"] or group.version != payload["config_version"]:
            current.state, current.payload = "stale", {}
            return
        for file in payload.get('files', []):
            source = await session.get(Message, file['source_id'])
            if not source or source.scope_id != scope.id or source.version != file['source_version'] or source.expires_at <= utcnow():
                current.state, current.payload = 'stale', {}
                return
        if not await is_member(bot, group.chat_id, current.owner):
            current.state, current.payload = "access_denied", {}
            return
        if job_kind == 'create_reminders' and creation is not None:
            from .models import Pending
            action = secrets.token_hex(12)
            session.add(Pending(id=action, group_id=group.id, scope_id=scope.id, user_id=current.owner,
                kind='create_reminders', payload={'items': creation, 'epoch': group.epoch},
                expires_at=utcnow() + timedelta(minutes=10)))
            preview = '\n'.join(f"{item['spec']['at']} — {item['text']}" for item in creation)
            await add_job_output(session, current, group, scope,
                f"Создать ваших напоминаний в этой теме: {len(creation)}. Зона: {payload['timezone']}.\n"
                + preview + '\nПодтвердите кнопкой (10 минут).', settings.retention_days)
            await session.execute(update(Outbox).where(Outbox.dedup.like(f'job:{current.id}:%')).values(
                buttons={'action': action, 'epoch': group.epoch, 'config_version': group.version,
                         'owner': current.owner, 'retention_days': settings.retention_days}))
            current.state, current.payload, current.lease_until = 'done', {}, None
            return
        if job_kind == "manage_reminders" and management is not None:
            from .models import Pending
            change, selected = management
            identifier_action = secrets.token_hex(12)
            session.add(Pending(id=identifier_action, group_id=group.id, scope_id=scope.id,
                user_id=current.owner, kind='manage_reminders',
                payload={'action': change.action, 'rows': [{'id': r.id, 'version': r.version} for r in selected],
                         'send_time': change.send_time.isoformat() if change.send_time else None,
                         'text': change.text}, expires_at=utcnow() + timedelta(minutes=10)))
            labels = {'delete': 'Удалить', 'edit': 'Изменить', 'pause': 'Приостановить', 'resume': 'Возобновить'}
            preview = '\n'.join(f'#{r.id}: {r.text[:100]}' for r in selected[:15])
            answer = (f"{labels[change.action]} напоминания текущей темы: {len(selected)}.\n{preview}"
                      + (f"\nНовое время: {change.send_time}. В зоне каждого расписания." if change.send_time else '')
                      + (f"\nНовый текст: {change.text}" if change.text else '')
                      + '\nПодтвердите действие кнопкой (10 минут). Другие темы и группы не затрагиваются.')
            await add_job_output(session, current, group, scope, answer, settings.retention_days)
            # Attach the opaque confirmation ID to the one bounded preview message.
            await session.execute(update(Outbox).where(Outbox.dedup == f'job:{current.id}:0').values(
                buttons={'action': identifier_action, 'epoch': group.epoch, 'config_version': group.version,
                         'owner': current.owner, 'retention_days': settings.retention_days}))
            current.state, current.payload, current.lease_until = 'done', {}, None
            return
        if job_kind == "lesson_plan" and plan_items is not None:
            if not await is_admin(bot, group.chat_id, current.owner):
                current.state, current.payload = "access_denied", {}
                return
            if payload.get("source_id"):
                source = await session.get(Message, payload["source_id"])
                if not source or source.version != payload["source_version"] or source.expires_at <= utcnow():
                    current.state, current.payload = "stale", {}
                    return
            for at, body in plan_items:
                session.add(Reminder(group_id=group.id, scope_id=scope.id, owner=current.owner,
                    shared=True, text=body, next_at=at,
                    spec={"kind": "once", "at": at.isoformat(), "zone": payload["timezone"],
                          "source_message": payload["source_message"], "created_by_job": current.id,
                          "source_scope": scope.id,
                          "source_version": payload.get("source_version")}))
            await session.flush()
            from .schedules import zone
            first = plan_items[0][0].astimezone(zone(payload["timezone"]))
            last = plan_items[-1][0].astimezone(zone(payload["timezone"]))
            answer = (f"Напоминания созданы: {len(plan_items)} учебных дней, "
                      f"с {first:%d.%m.%Y} по {last:%d.%m.%Y}, в {first:%H:%M} "
                      f"({payload['timezone']}). В этой теме будет одно сообщение на день занятий "
                      "со временем, кабинетом и форматом. Управление: /reminders.\n"
                      "Сохранена текущая версия PDF; при изменении расписания удалите старые "
                      "напоминания и создайте заново.")
        if job_kind == "summarize" and group.capture and not answer.startswith(("OpenRouter", "Бесплат", "Нет ", "Не удалось")):
            expiry = await session.scalar(select(Message.expires_at).where(
                Message.scope_id == scope.id).order_by(Message.expires_at).limit(1))
            if expiry:
                await session.merge(Summary(scope_id=scope.id, text=redact(answer), sources=summary_sources,
                                            expires_at=expiry))
        await add_job_output(session, current, group, scope, answer, settings.retention_days)
        current.state, current.payload, current.lease_until = "done", {}, None


async def loop(name, action, interval):
    while True:
        try:
            await action()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Exception messages/tracebacks may contain tokens, DB credentials or chat text.
            failure('task_failed', exc, task=name)
        await asyncio.sleep(interval)


async def cleanup(db, settings):
    async with db.transaction() as session:
        await retention_cleanup(session, settings.retention_days)
        await session.execute(delete(MediaTask).where(MediaTask.created_at < utcnow() - timedelta(hours=1)))
    import time
    root = settings.media_dir
    if settings.media and root.exists():
        for path in root.iterdir():
            if (len(path.name) == 24 and all(c in '0123456789abcdef' for c in path.name)
                    and path.is_file() and time.time() - path.stat().st_mtime > 3600):
                path.unlink(missing_ok=True)
