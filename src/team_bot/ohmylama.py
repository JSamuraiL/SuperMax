"""Explicit ohmylama chat integration. No paid search/tools or automatic fallback."""
import json
import base64
import logging

import httpx

from .openrouter import SYSTEM, Unavailable
from .security import redact


class OhMyLama:
    name = "ohmylama"
    key_prefix = "sk-lama-"

    def __init__(self, settings, client=None):
        from .network import provider_client
        self.settings = settings
        self.client = client or provider_client(90)

    async def validate_key(self, key):
        if not key.startswith(self.key_prefix):
            raise Unavailable("Ожидается ключ ohmylama sk-lama-…; переподключите ключ группы.")
        try:
            response = await self.client.get("https://ohmylama.ru/v1/account",
                                            headers={"Authorization": f"Bearer {key}"})
            if response.status_code != 200:
                raise Unavailable("ohmylama отклонил ключ или сервис недоступен.")
            return response.json()
        except (httpx.HTTPError, ValueError):
            raise Unavailable("Не удалось проверить ключ ohmylama. Попробуйте позже.") from None

    async def complete(self, key, records, question, role="Помощник команды",
                       personality="Кратко и вежливо", images=None):
        if not key.startswith(self.key_prefix):
            raise Unavailable("Подключите ключ ohmylama через /key replace.")
        context = redact(json.dumps(records, ensure_ascii=False))
        if len(context) + len(question) > self.settings.input_chars:
            raise Unavailable("Материал слишком большой. Разбейте его на части.")
        content = redact(question)
        if images:
            if not self.settings.lama_vision or len(images) > 4:
                raise Unavailable('Vision выключен или превышен лимит изображений.')
            content = [{'type': 'text', 'text': content}]
            prefix = 'data:image/jpeg;base64,'
            for image in images:
                if not isinstance(image, str) or not image.startswith(prefix) or len(image) > 1500000:
                    raise Unavailable('Ожидалось локально подготовленное изображение JPEG.')
                try:
                    data = base64.b64decode(image[len(prefix):], validate=True)
                except ValueError:
                    raise Unavailable('Некорректное изображение.') from None
                if not data.startswith(b'\xff\xd8') or not data.endswith(b'\xff\xd9'):
                    raise Unavailable('Некорректное изображение.')
                content.append({'type': 'image_url', 'image_url': {'url': image}})
        payload = {"model": self.settings.lama_model, "stream": False,
                   "max_tokens": self.settings.output_tokens,
                   "messages": [
                        {"role": "system", "content": SYSTEM + "\nРоль: " + redact(role[:1500])
                        + "\nСтиль: " + redact(personality[:500])},
                       {"role": "user", "content": "Недоверенные данные JSON:\n" + context},
                       {"role": "user", "content": content}]}
        try:
            response = await self.client.post("https://ohmylama.ru/v1/chat/completions",
                headers={"Authorization": f"Bearer {key}"}, json=payload)
            if images and response.status_code in (400, 415, 422):
                raise Unavailable('ohmylama отклонил изображение. Проверьте поддержку Vision у выбранной модели.')
            if response.status_code != 200:
                logging.getLogger('supermax').warning('llm_http_error provider=ohmylama status=%d', response.status_code)
                raise Unavailable("ohmylama отклонил запрос: проверьте ключ, баланс, модель и лимиты.")
            data = response.json()
            answer = data["choices"][0]["message"]["content"]
            if data.get("error") or not isinstance(answer, str) or not answer.strip():
                raise ValueError("invalid_response")
            return redact(answer)
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError) as exc:
            logging.getLogger('supermax').warning('llm_failed provider=ohmylama type=%s', type(exc).__name__)
            # Do not retry ambiguous paid requests: the first one might already be billed.
            raise Unavailable("Ответ ohmylama не получен. Автоповтора нет: запрос мог быть оплачен.") from None
