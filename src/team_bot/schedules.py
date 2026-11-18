import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from dateutil.tz import datetime_exists, datetime_ambiguous


UTC = timezone.utc
DAYS = {"пн": 0, "вт": 1, "ср": 2, "чт": 3, "пт": 4, "сб": 5, "вс": 6}


def zone(name: str):
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ValueError("Укажите IANA-зону, например Europe/Moscow или Europe/Berlin.") from None


def localize(value: datetime, name: str, *, recurring=False):
    tz = zone(name)
    aware = value.replace(tzinfo=tz, fold=0)
    if not datetime_exists(aware):
        if not recurring:
            raise ValueError("Это локальное время не существует из-за DST. Выберите другое время.")
        for _ in range(180):
            value += timedelta(minutes=1)
            aware = value.replace(tzinfo=tz, fold=0)
            if datetime_exists(aware):
                break
        else:
            raise ValueError("Не удалось вычислить время DST.")
    if datetime_ambiguous(aware) and not recurring:
        raise ValueError("Время встречается дважды из-за DST. Укажите дату ISO со смещением, например +01:00.")
    return aware.astimezone(UTC)


def next_run(spec: dict, after: datetime):
    kind = spec["kind"]
    if kind == "once":
        at = datetime.fromisoformat(spec["at"])
        return at if at > after else None
    if kind == "interval":
        anchor = datetime.fromisoformat(spec["anchor"])
        seconds = spec["seconds"]
        n = max(0, int((after - anchor).total_seconds() // seconds) + 1)
        return anchor + timedelta(seconds=n * seconds)
    local = after.astimezone(zone(spec["zone"]))
    hour, minute = map(int, spec["time"].split(":"))
    for offset in range(370):
        day = local.date() + timedelta(days=offset)
        if kind == "weekly" and day.weekday() not in spec["days"]:
            continue
        if kind == "monthly" and day.day != spec["day"]:
            continue
        candidate = localize(datetime(day.year, day.month, day.day, hour, minute), spec["zone"],
                             recurring=True)
        if candidate > after:
            return candidate
    raise ValueError("Не найден следующий запуск.")


def parse_schedule(raw: str, timezone_name: str, now: datetime):
    """Explicit Russian grammar. No silent guessing of ambiguous natural dates."""
    zone(timezone_name)
    if " | " not in raw:
        raise ValueError("Отделите текст знаком | с пробелами: через 40 минут | Проверить отчёт")
    expr, text = raw.split(" | ", 1)
    expr, text = expr.strip(), text.strip()
    if not text or len(text) > 2000:
        raise ValueError("Текст должен содержать от 1 до 2000 символов.")
    low = expr.lower()
    match = re.fullmatch(r"через (\d+) (минут[уы]?|час(?:а|ов)?|дн(?:я|ей)|день)", low)
    if match:
        count = int(match[1])
        unit = 60 if match[2].startswith("мин") else 3600 if match[2].startswith("час") else 86400
        if not 1 <= count * unit <= 366 * 86400:
            raise ValueError("Относительное время: от 1 минуты до 366 дней.")
        spec = {"kind": "once", "at": (now + timedelta(seconds=count * unit)).isoformat(),
                "zone": timezone_name}
    elif match := re.fullmatch(r"каждые (\d+) часов", low):
        hours = int(match[1])
        if not 1 <= hours <= 8760:
            raise ValueError("Интервал должен быть от 1 до 8760 часов.")
        spec = {"kind": "interval", "seconds": hours * 3600,
                "anchor": (now + timedelta(hours=hours)).isoformat(), "zone": timezone_name}
    elif match := re.fullmatch(r"(ежедневно|еженедельно ([а-я,]+)|ежемесячно (\d{1,2})) (\d{2}:\d{2})", low):
        clock = match[4]
        datetime.strptime(clock, "%H:%M")
        spec = {"kind": "daily", "time": clock, "zone": timezone_name}
        if match[2]:
            try:
                spec.update(kind="weekly", days=sorted({DAYS[x] for x in match[2].split(",")}))
            except KeyError:
                raise ValueError("Дни недели: пн,вт,ср,чт,пт,сб,вс.") from None
        if match[3]:
            day = int(match[3])
            if not 1 <= day <= 31:
                raise ValueError("Число месяца должно быть от 1 до 31.")
            spec.update(kind="monthly", day=day)
    else:
        try:
            at = datetime.fromisoformat(expr)
        except ValueError:
            raise ValueError("Неоднозначная дата. Используйте ГГГГ-ММ-ДД ЧЧ:ММ или явное повторение.") from None
        if at.tzinfo is None:
            at = localize(at, timezone_name)
        spec = {"kind": "once", "at": at.astimezone(UTC).isoformat(), "zone": timezone_name}
    at = next_run(spec, now)
    if at is None:
        raise ValueError("Дата уже прошла.")
    return spec, text, at
