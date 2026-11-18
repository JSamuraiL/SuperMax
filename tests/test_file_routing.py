from types import SimpleNamespace

import pytest

from team_bot.routing import request_command


@pytest.mark.parametrize('kind', ['document', 'photo', 'video'])
def test_reply_to_attachment_routes_to_analysis(kind):
    source = SimpleNamespace(document=None, photo=None, video=None)
    setattr(source, kind, object())
    message = SimpleNamespace(reply_to_message=source)
    assert request_command('ask', 'Кратко перескажи этот файл', message) == 'analyze'
    assert request_command('analyze', 'Найди сроки', message) == 'analyze'


def test_notifications_have_priority_over_general_file_analysis():
    message = SimpleNamespace(reply_to_message=SimpleNamespace(document=object(), photo=None, video=None))
    assert request_command('ask', 'сделай уведомления на расписание по этому файлу, в 9 часов утра',
                           message) == 'lesson_plan'
    assert request_command('ask', 'удали все напоминания', message) == 'manage_reminders'


def test_normal_conversation_remains_conversation():
    assert request_command('ask', 'Привет', SimpleNamespace(reply_to_message=None)) == 'ask'
    assert request_command('ask', 'Что думаешь?', SimpleNamespace(reply_to_message=SimpleNamespace(
        document=None, photo=None, video=None))) == 'ask'


@pytest.mark.parametrize('kind', ['document', 'photo', 'video'])
def test_caption_with_own_attachment_routes_to_analysis(kind):
    message = SimpleNamespace(document=None, photo=None, video=None, reply_to_message=None)
    setattr(message, kind, object())
    assert request_command('ask', 'Что в файле или на картинке?', message) == 'analyze'
