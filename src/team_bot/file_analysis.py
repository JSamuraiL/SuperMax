"""Keep attachment evidence separate from the user's instructions."""
import re


def attachment_record(text):
    return [{'type': 'attachment_text', 'text': text}]


def short_text_answer(question, text, media_kind, images):
    # Only literal content inspection, not arbitrary analysis or OCR images.
    if media_kind != 'document' or images or not text.strip() or len(text) > 1500:
        return None
    if re.fullmatch(r'\s*что\s+(?:в|содержится\s+в)\s+(?:этом\s+)?(?:файле|документе)\s*[?.!]*\s*',
                    question, re.I):
        return 'Содержимое файла:\n' + text
    return None
