"""Calendar facts and bounded date-aware excerpts, independent of the LLM."""
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo


DATE_HEADER = re.compile(r'(?m)^\s*(\d{2}\.\d{2}\.\d{4}|\d{2}\.\d{2}\.\d{2})(?=\s|$)')


def clock_context(zone_name=None, now=None):
    local = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo(zone_name or 'UTC'))
    label = zone_name or 'UTC (зона группы не настроена; не считать местной зоной пользователя)'
    return (f'Время: {local.isoformat()}. Зона: {label}. '
            f'Сегодня: {local.date().isoformat()}; завтра: {(local.date() + timedelta(days=1)).isoformat()}; '
            f'послезавтра: {(local.date() + timedelta(days=2)).isoformat()}. '
            'Относительные даты — от этого времени. Дата раздела расписания действует до следующей даты. '
            'Не путай соседние даты. Неполный источник не доказывает отсутствие занятий.')


def requested_day(question, zone_name=None, now=None):
    today = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo(zone_name or 'UTC')).date()
    for word, delta in [('послезавтра', 2), ('завтра', 1), ('сегодня', 0), ('вчера', -1)]:
        if re.search(r'\b' + word + r'\b', question, re.I):
            return today + timedelta(days=delta)
    match = re.search(r'\b(\d{4}-\d{2}-\d{2}|\d{2}\.\d{2}\.\d{4}|\d{2}\.\d{2}\.\d{2})\b', question)
    if match:
        try:
            value = match[0]
            return datetime.strptime(value, '%Y-%m-%d' if '-' in value else
                                     '%d.%m.%Y' if len(value) == 10 else '%d.%m.%y').date()
        except ValueError:
            pass
    return None


def dated_excerpt(text, question, limit, zone_name=None, now=None):
    target = requested_day(question, zone_name, now)
    if target is None:
        return text[:limit]
    headers = list(DATE_HEADER.finditer(text))
    parts = []
    for index, match in enumerate(headers):
        try:
            day = datetime.strptime(match[1], '%d.%m.%Y' if len(match[1]) == 10 else '%d.%m.%y').date()
        except ValueError:
            continue
        if day == target:
            end = headers[index + 1].start() if index + 1 < len(headers) else len(text)
            parts.append(text[match.start():end].strip())
    if not parts:
        return text[:limit]
    result = '\n'.join(parts)
    return result[:limit] + ('\n[Фрагмент даты неполный: достигнут бюджет.]' if len(result) > limit else '')
