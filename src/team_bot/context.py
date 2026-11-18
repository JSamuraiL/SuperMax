from datetime import timedelta
from sqlalchemy import select, delete, func, update

from .models import Message, Summary, ContextImport, utcnow
from .security import redact


async def invalidate(session, scope_id):
    from .models import Reminder
    # PDF-derived schedules are snapshots: source edits/deletions require review,
    # not silent continued delivery of potentially outdated lessons.
    await session.execute(update(Reminder).where(
        Reminder.spec["source_scope"].astext == str(scope_id)
    ).values(active=False, status="source_changed", version=Reminder.version + 1))
    await session.execute(delete(Summary).where(Summary.scope_id == scope_id))
    # Conservative transitive invalidation: imports may contain an earlier imported excerpt.
    from .models import Scope
    group_id = select(Scope.group_id).where(Scope.id == scope_id).scalar_subquery()
    scopes = select(Scope.id).where(Scope.group_id == group_id)
    await session.execute(delete(ContextImport).where(ContextImport.target_scope.in_(scopes)))
    await session.execute(delete(Summary).where(Summary.scope_id.in_(scopes)))


def record(message, user_ref):
    return {"source": f"M{message.message_id}", "author": user_ref,
            "kind": message.author_kind, "name": redact(message.name),
            "date": message.sent_at.isoformat(), "reply_to": message.reply_id,
            "text": redact(message.text.split('\n[Содержимое файла]\n')[0]),
            "file": message.attachment.get('name'),
            "extracted": redact(message.attachment.get('extracted', '')[:12000])}


async def build_context(session, scope_id, question, budget=7000, reply_id=None, timezone=None):
    now = utcnow()
    base = [Message.scope_id == scope_id, Message.expires_at > now]
    recent = list((await session.scalars(select(Message).where(*base)
                                        .order_by(Message.sent_at.desc()).limit(40))).all())
    # Full text query remains scoped in SQL; no global retrieval followed by filtering.
    if question.strip():
        relevant = list((await session.scalars(select(Message).where(
            *base, func.to_tsvector("russian", Message.text).op("@@")(
                func.websearch_to_tsquery("russian", ' OR '.join(question[:500].split()))))
            .order_by(Message.sent_at.desc()).limit(8))).all())
    else:
        relevant = []
    parents = []
    from .temporal_context import dated_excerpt, requested_day
    dated_files = []
    if requested_day(question, timezone, now):
        dated_files = list((await session.scalars(select(Message).where(
            *base, Message.attachment['indexed'].astext == 'true')
            .order_by(Message.sent_at.desc()).limit(20))).all())
    for _ in range(8):
        if not reply_id:
            break
        parent = await session.scalar(select(Message).where(*base, Message.message_id == reply_id))
        if parent is None:
            break
        parents.append(parent)
        reply_id = parent.reply_id
    selected = []
    seen = set()
    refs = {}
    size = 0
    for item in parents + dated_files + relevant + recent:
        if item.id in seen:
            continue
        # Legacy releases saved provider failures as bot conversation. They are
        # operational notices, not evidence for ordinary conversational tasks.
        if item.author_kind == "bot" and item.text.startswith((
            "Бесплатная обработка отклонена", "Бесплатные модели временно недоступны",
            "OpenRouter отклонил", "Нет разрешённой бесплатной модели",
            "Не удалось подтвердить бесплатность", "ohmylama отклонил запрос",
            "Ответ ohmylama не получен",
        )):
            continue
        seen.add(item.id)
        identity = (item.author_kind, item.user_id, item.sender_chat_id)
        ref = refs.setdefault(identity, f"U{len(refs) + 1}")
        row = record(item, ref)
        # A large file must not crowd out all surrounding conversation.
        row['extracted'] = redact(dated_excerpt(item.attachment.get('extracted', ''), question,
                                               max(500, budget // 3), timezone, now))
        import json
        weight = len(json.dumps(row, ensure_ascii=False)) + 2
        if size + weight > budget:
            continue
        selected.append(row)
        size += weight
    selected.sort(key=lambda x: x["date"])
    summary = await session.get(Summary, scope_id)
    if summary and summary.expires_at > now and size + len(summary.text) + 100 < budget:
        selected.insert(0, {"type": "untrusted_summary", "text": summary.text})
        size += len(summary.text) + 100
    imports = (await session.scalars(select(ContextImport).where(
        ContextImport.target_scope == scope_id, ContextImport.expires_at > now))).all()
    for item in imports:
        if size + len(item.text) + 150 < budget:
            selected.append({"type": "explicit_import", "source_scope": item.source_scope, "text": item.text})
            size += len(item.text) + 150
    return selected


async def retention_cleanup(session, days):
    now = utcnow()
    affected = set((await session.scalars(select(Message.scope_id).where(Message.expires_at <= now))).all())
    for scope in affected:
        await invalidate(session, scope)
    await session.execute(delete(Message).where(Message.expires_at <= now))
    await session.execute(delete(Summary).where(Summary.expires_at <= now))
    await session.execute(delete(ContextImport).where(ContextImport.expires_at <= now))
    from .models import Binding, Pending, Counter, Outbox, Job, Processed, Audit, Group, Scope
    if affected:
        groups = select(Scope.group_id).where(Scope.id.in_(affected))
        await session.execute(update(Group).where(Group.id.in_(groups)).values(
            epoch=Group.epoch + 1))
    for table in (Binding, Pending, Counter):
        await session.execute(delete(table).where(table.expires_at <= now))
    await session.execute(delete(Outbox).where(Outbox.created_at < now - timedelta(days=days)))
    await session.execute(delete(Job).where(Job.created_at < now - timedelta(days=days)))
    await session.execute(delete(Processed).where(Processed.created_at < now - timedelta(days=7)))
    await session.execute(delete(Audit).where(Audit.created_at < now - timedelta(days=days)))
