from datetime import datetime, timezone

from team_bot.temporal_context import clock_context, dated_excerpt, requested_day


NOW = datetime(2026, 11, 9, 22, 30, tzinfo=timezone.utc)


def test_calendar_uses_group_date_across_midnight():
    assert str(requested_day('Какие завтра занятия?', 'Europe/Moscow', NOW)) == '2026-11-11'
    assert str(requested_day('Какие послезавтра занятия?', 'UTC', NOW)) == '2026-11-11'
    assert 'завтра: 2026-11-11' in clock_context('Europe/Moscow', NOW)
    assert len(clock_context('Europe/Moscow', NOW)) < 500


def test_date_section_not_file_prefix_is_selected():
    text = 'Заголовок\n' + 'старые сведения ' * 500 + (
        '\n09.11.26\nПонедельник\n18:00 Другой предмет\n'
        '10.11.26\nВторник\n18:00 - 19:30 Разработка ПО (Лек.) 403\n'
        '19:40 - 21:10 Разработка ПО (Сем.) 403\n11.11.26\nСреда\nИное занятие')
    result = dated_excerpt(text, 'какие завтра занятия', 2000, 'UTC', NOW)
    assert '10.11.26' in result and 'Лек.' in result and 'Сем.' in result
    assert 'Другой предмет' not in result and 'Иное занятие' not in result


def test_repeated_date_across_pages_and_explicit_date():
    text = '27.11.2026\n18:00 Лекция\n27.11.2026\n19:40 Семинар\n28.11.2026\nИное'
    result = dated_excerpt(text, 'занятия 2026-11-27', 2000)
    assert 'Лекция' in result and 'Семинар' in result and 'Иное' not in result


def test_invalid_date_and_unknown_date_do_not_invent_lessons():
    assert requested_day('31.02.2026') is None
    assert dated_excerpt('исходные данные', 'завтра', 5, 'UTC', NOW) == 'исход'
