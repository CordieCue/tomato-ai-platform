import pytest
from tomato.guard import sanitize, schema_validator, validated
from tomato.limits import Denied


def test_nested_indian_pii_and_unicode():
    raw = [{"content":"फ़ोन ९८७६५४३२१० और 1234 5678 9012 या ABCDE1234F",
            "tool_calls":[{"function":{"arguments":'{"email":"a@b.org"}'}}]}]
    safe, count = sanitize(raw)
    assert count == 4
    assert safe[0]["content"] == "फ़ोन [PHONE] और [AADHAAR] या [PAN]"
    assert "[EMAIL]" in safe[0]["tool_calls"][0]["function"]["arguments"]


def test_topic_and_schema():
    with pytest.raises(Denied, match="topic"):
        sanitize("GaM\u200bbling strategy",["gambling"])
    assert sanitize("a band","ban".split())[1] == 0
    with pytest.raises(Denied):
        schema_validator({"response_format":{"type":"json_schema","json_schema":{"schema":{"$ref":"http://remote"}}}})
    validator = schema_validator({"response_format":{"type":"json_schema","json_schema":{"schema":{"type":"integer"}}}})
    assert not validated(validator, {"choices":[{"message":{"content":"{}"}}]})
