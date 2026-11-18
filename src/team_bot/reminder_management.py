"""Natural-language reminder edits: model proposes, code authorizes and confirms."""
import json
import re
from datetime import datetime, time
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .schedules import localize


def management_intent(text):
    return bool(re.search(r"(?:удал|отмен|убер|убери|перенес|перенеси|измен|редакт|приостанов|возобнов).*напомин|"
                          r"напомин.*(?:удал|отмен|убер|перенес|измен|редакт|приостанов|возобнов)",
                          text, re.I | re.S))


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid")
    clarification: str = Field(max_length=500)
    action: Literal["delete", "edit", "pause", "resume"]
    ids: list[int] = Field(max_length=200)
    send_time: time | None = None
    text: str | None = Field(default=None, min_length=1, max_length=2000)


async def propose(router, key, request, rows):
    records = [{"id": r.id, "text": r.text, "schedule": r.spec, "status": r.status} for r in rows]
    raw = await router.complete(key, records, "Разбери просьбу управления напоминаниями. "
        "Верни только JSON: {\"clarification\":\"\",\"action\":\"delete|edit|pause|resume\","
        "\"ids\":[1],\"send_time\":null,\"text\":null}. "
        "Выбирай только явно подходящие ID из данных. Для 'все' выбери все доступные ID. "
        "send_time — новое локальное время HH:MM:SS или null; text — полная новая формулировка "
        "или null, если текст не меняют. Не меняй дату/дни/период, они пока не поддержаны: "
        "верни уточнение. Не угадывай неоднозначные цели, верни clarification. "
        "Просьба (данные): " + request[:2000])
    change = Change.model_validate(json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip())))
    if change.clarification:
        raise ValueError(change.clarification)
    available = {r.id for r in rows}
    if not change.ids or not set(change.ids) <= available:
        raise ValueError("Не удалось однозначно выбрать напоминания. Укажите номера из /reminders.")
    if change.send_time and change.send_time.tzinfo:
        raise ValueError("Время должно быть локальным, в зоне расписания.")
    if change.action == "edit" and change.send_time is None and change.text is None:
        raise ValueError("Укажите новое время отправки или новый текст.")
    return change


def edited_spec(row, clock):
    spec = dict(row.spec)
    if clock is None:
        return spec
    clock = time.fromisoformat(clock)
    if clock.tzinfo:
        raise ValueError("Недопустимое время.")
    if spec["kind"] == "once":
        from .schedules import zone
        day = datetime.fromisoformat(spec["at"]).astimezone(zone(spec["zone"])).date()
        spec["at"] = localize(datetime.combine(day, clock), spec["zone"]).isoformat()
    elif spec["kind"] in ("daily", "weekly", "monthly"):
        spec["time"] = clock.strftime("%H:%M")
    else:
        raise ValueError("Для интервального напоминания нельзя задать время суток; пересоздайте его.")
    return spec
