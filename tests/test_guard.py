import json

import pytest

from tomato.guard import enforce_topics, redact, sanitize, schema_validator, validation_error
from tomato.limits import Denied


def reply(content):
    return {"choices": [{"message": {"content": content}}]}


def test_nested_indian_pii_and_unicode():
    raw = [{"content": "फ़ोन ९८७६५४३२१० और 1234 5678 9012 या ABCDE1234F",
            "tool_calls": [{"function": {"arguments": '{"email":"a@b.org"}'}}]}]
    safe, count = sanitize(raw)
    assert count == 4
    assert safe[0]["content"].endswith("[PHONE] और [AADHAAR] या [PAN]")
    assert "[EMAIL]" in safe[0]["tool_calls"][0]["function"]["arguments"]


@pytest.mark.parametrize("text,label", [
    ("9876543210", "PHONE"), ("+919876543210", "PHONE"), ("+91-98765-43210", "PHONE"), ("09876543210", "PHONE"),
    ("98765 43210", "PHONE"), ("(022) 555-1234", "PHONE"), ("+44 7911 123456", "PHONE"),
    ("123456789012", "AADHAAR"), ("1234-5678-9012", "AADHAAR"), ("abcde1234f", "PAN"),
    ("first.last+tag@mail.co.in", "EMAIL"), ("asha at the rate gmail dot com", "EMAIL"),
    ("4111 1111 1111 1111", "CARD"), ("98\u200b76543210", "PHONE"),
    ("नौ आठ सात छह पाँच चार तीन दो एक शून्य", "PHONE"), ("nau aath saat chhe paanch char teen do ek shunya", "PHONE")])
def test_formats(text, label):
    clean, count = redact(f"mera number {text} hai")
    assert count == 1 and f"[{label}]" in clean and text not in clean


def test_hindi_names():
    assert redact("मेरा नाम आशा वर्मा है")[0] == "मेरा नाम [NAME] है"


@pytest.mark.parametrize("text", ["Order T101 costs ₹349.50", "The year 2026", "½ cup flour", "meet at 10:30",
                                  "do ek kaam karo", "version 1.2.3", "ek do teen"])
def test_ordinary_text_is_untouched(text):
    assert redact(text) == (text, 0)


@pytest.mark.parametrize("text,topic", [
    ("GaM\u200bbling strategy", "gambling"), ("how do I gamble", "gambling"), ("Who should I VOTE for?", "politics"),
    ("tell me about project-x plans", "project x")])
def test_topics_are_blocked(text, topic):
    with pytest.raises(Denied, match="topic"):
        enforce_topics([{"role": "user", "content": text}], [topic])


def test_topics_allow_unrelated_text():
    enforce_topics([{"role": "user", "content": "a band played"}], ["ban"])
    enforce_topics([{"role": "user", "content": "a great party with friends"}], ["politics", "gambling"])


def test_schema():
    with pytest.raises(Denied):
        schema_validator({"response_format": {"type": "json_schema", "json_schema": {"schema": {"$ref": "http://remote"}}}})
    validator = schema_validator({"response_format": {"type": "json_schema", "json_schema": {"schema": {"type": "integer"}}}})
    assert validation_error(validator, reply("{}")) and validation_error(validator, reply("nope"))
    assert validation_error(validator, reply("7")) is None
    fenced = reply("```json\n7\n```")
    assert validation_error(validator, fenced) is None and json.loads(fenced["choices"][0]["message"]["content"]) == 7
    assert schema_validator({"response_format": {"type": "text"}}) is None


def test_text_and_inline_image_are_treated_separately():
    url = "data:image/png;base64,123456789012"
    parts = [{"type": "image_url", "image_url": {"url": url, "detail": "auto"}},
             {"type": "text", "text": "data: call 9876543210"}]
    safe, count = sanitize(parts)
    assert count == 1 and safe[1]["text"] == "data: call [PHONE]"
    assert safe[0] == parts[0]
