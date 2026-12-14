import json

import pytest

from voice_note_intake.note_action import InvalidNoteAction, parse_note_action
from voice_note_intake.writer import slugify


def test_tag_rules_preserve_case_and_nesting():
    def parse(tags):
        return parse_note_action(json.dumps(dict(title="Title", body="Body", summary="Summary", tags=tags)))

    for tag in ["two words", "#tag", "123", "two_words", "parent//child", "bad!", "a\tb"]:
        with pytest.raises(InvalidNoteAction, match="tag"):
            parse([tag])
    with pytest.raises(InvalidNoteAction, match="tag"):
        parse(["AI", "ai"])
    tags = ["AI", "Bible/OT", "infant-care", "y1984", "café", "😀"]
    assert parse(tags).tags == tuple(tags)


def test_windows_safe_titles():
    assert slugify("CON") == "_CON"
    assert slugify("Title. ") == "Title"
    assert slugify("///") == "Voice Note"
    assert len(slugify("猫" * 200).encode()) <= 200
