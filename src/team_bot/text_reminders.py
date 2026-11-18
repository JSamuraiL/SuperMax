"""Validate model-proposed one-off reminders; never let it choose scope or rights."""
import json
import re
from datetime import datetime, timedelta

from pydantic import BaseModel, Field, ConfigDict

from .schedules import localize


def reminder_intent(text):
    return bool(re.search(r'\b(?:напомни\w*|напоминани\w*|уведомлени\w*)\b', text, re.I))


def simple_relative(text):
    match = re.fullmatch(r'\s*(?:напомни|напоминание)\s+через\s+(час|полчаса|\d+\s+(?:минут[уы]?|час(?:а|ов)?))\s*[,.:—-]\s*(.+)', text, re.I | re.S)
    if not match:
        return None
    expr = {'час': '1 час', 'полчаса': '30 минут'}.get(match[1].lower(), match[1].lower())
    return f'через {expr} | {match[2].strip()}'


class Entry(BaseModel):
    model_config = ConfigDict(extra='forbid')
    at: datetime
    text: str = Field(min_length=1, max_length=2000)


class Proposal(BaseModel):
    model_config = ConfigDict(extra='forbid')
    clarification: str = Field(max_length=500)
    items: list[Entry] = Field(max_length=50)


async def propose(router, key, records, question, timezone, now):
    prompt = f'''Предложи разовые напоминания по просьбе и контексту текущей темы.
Сейчас {now.isoformat()}, зона {timezone}. Верни только JSON:
{{"clarification":"", "items":[{{"at":"2026-12-15T08:00:00", "text":"Тест"}}]}}.
at — локальная дата и время отправки. Относительное время считай от сейчас.
Не создавай напоминания сам. Не угадывай неоднозначные месяц/год/время/событие:
при неоднозначности верни clarification с вопросом, items=[]. Диапазон дней раскрой в даты.
Сохрани существенные сведения, не добавляй вымышленных фактов. Просьба: {question[:3000]}'''
    raw = await router.complete(key, records, prompt)
    raw = re.sub(r'^```(?:json)?\s*|\s*```$', '', raw.strip())
    result = Proposal.model_validate(json.loads(raw))
    if result.clarification:
        raise ValueError(result.clarification)
    if not result.items:
        raise ValueError('Укажите событие и время напоминания.')
    items = []
    for entry in result.items:
        at = localize(entry.at.replace(tzinfo=None), timezone) if entry.at.tzinfo is None else entry.at
        if not now < at <= now + timedelta(days=366):
            raise ValueError('Выберите будущую дату в пределах года.')
        items.append({'spec': {'kind': 'once', 'at': at.isoformat(), 'zone': timezone}, 'text': entry.text})
    return items
