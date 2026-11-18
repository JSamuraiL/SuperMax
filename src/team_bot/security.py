import base64
import hashlib
import os
import re

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


SECRET_PATTERN = re.compile(r"sk-(?:or-v1-)?[A-Za-z0-9_-]{16,}|\b\d{6,}:[A-Za-z0-9_-]{25,}")


def redact(text: str) -> str:
    return SECRET_PATTERN.sub("[секрет скрыт]", text)


def contains_secret(text: str) -> bool:
    return bool(SECRET_PATTERN.search(text))


def digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


class Vault:
    def __init__(self, encoded_key: str):
        key = base64.urlsafe_b64decode(encoded_key)
        if len(key) != 32:
            raise ValueError("Master key must contain 32 random bytes")
        self.aead = AESGCM(key)

    def encrypt(self, group_id: int, value: str) -> bytes:
        nonce = os.urandom(12)
        return b"v1" + nonce + self.aead.encrypt(nonce, value.encode(), f"group:{group_id}:v1".encode())

    def decrypt(self, group_id: int, value: bytes) -> str:
        if value[:2] != b"v1":
            raise ValueError("Unknown encryption version")
        return self.aead.decrypt(value[2:14], value[14:], f"group:{group_id}:v1".encode()).decode()


async def is_admin(bot, chat_id: int, user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        return member.status in {"creator", "administrator"}
    except Exception:
        return False


async def is_member(bot, chat_id: int, user_id: int) -> bool:
    try:
        member = await bot.get_chat_member(chat_id, user_id)
        return member.status in {"creator", "administrator", "member"} or (
            member.status == "restricted" and member.is_member)
    except Exception:
        return False


def author(message):
    if message.sender_chat:
        kind = "anonymous_admin" if message.sender_chat.id == message.chat.id else "chat"
        return dict(user_id=None, sender_chat_id=message.sender_chat.id, author_kind=kind,
                    name=message.sender_chat.title or "Чат", username=message.sender_chat.username)
    if message.from_user:
        return dict(user_id=message.from_user.id, sender_chat_id=None,
                    author_kind="bot" if message.from_user.is_bot else "user",
                    name=message.from_user.full_name, username=message.from_user.username)
    return dict(user_id=None, sender_chat_id=None, author_kind="unknown", name="Неизвестно", username=None)
