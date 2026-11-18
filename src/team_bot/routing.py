"""Route addressed requests without letting a model choose access scope."""
import re
from .lesson_reminders import is_schedule_request
from .reminder_management import management_intent


def attachment_source(message):
    if any(getattr(message, field, None) for field in ('document', 'photo', 'video')):
        return message
    return message.reply_to_message


def request_command(command, text, message):
    if command != "ask":
        return command
    if management_intent(text):
        return "manage_reminders"
    if is_schedule_request(text):
        source = attachment_source(message)
        return 'lesson_plan' if source and (source.document or source.photo) else 'create_reminders'
    from .text_reminders import reminder_intent
    if reminder_intent(text):
        return 'create_reminders'
    if re.search(r'\bM\d+\b', text, re.I):
        return 'analyze'
    source = attachment_source(message)
    if source and (source.document or source.photo or source.video):
        return "analyze"
    return "ask"
