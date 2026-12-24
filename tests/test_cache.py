"""The verifier must reject questions that embeddings consider nearly identical."""
import numpy as np
import pytest

from tomato.cache import lookup, save, scope, signature

SAME = [
    ("What is the capital of France?", "Tell me France's capital"),
    ("How do I reset my password?", "What are the steps to reset a password?"),
    ("What is your refund policy?", "Explain the refund policy"),
    ("How long do refunds take?", "When will I get my refund?"),
    ("How do I cancel my order?", "What is the process to cancel an order?"),
    ("Which payment options are accepted?", "What payment methods do you accept?"),
]
DIFFERENT = [
    ("What is the capital of France?", "What is the capital of Germany?"),
    ("How do I cancel my order?", "How do I track my order?"),
    ("Is pork halal?", "Is pork not halal?"),
    ("Can I cancel?", "Can't I cancel?"),
    ("Convert 100 USD to INR", "Convert 200 USD to INR"),
    ("Convert USD to INR", "Convert INR to USD"),
    ("flights from Delhi to Mumbai", "flights from Mumbai to Delhi"),
    ("Who founded Apple?", "When was Apple founded?"),
    ("Can I get a refund after delivery?", "Can I get a refund before delivery?"),
    ("What is a refund?", "How do I get a refund?"),
    ("Is Python better than Java?", "Is Java better than Python?"),
    ("Did the dog bite the man?", "Did the man bite the dog?"),
    ("What is 2+2?", "What is 2+3?"),
    ("रिफंड नीति क्या है", "रिफंड नीति क्या नहीं है"),
]
TEAM = {"id": "a", "cache_ttl": 60, "policy": "cheapest", "routes": {}}


@pytest.mark.parametrize("a,b", SAME)
def test_paraphrases_agree(a, b):
    assert signature(a) == signature(b)


@pytest.mark.parametrize("a,b", DIFFERENT)
def test_near_misses_disagree(a, b):
    assert signature(a) != signature(b)


def key(text="What is the refund policy?", team=TEAM, redactions=0, **extra):
    messages = extra.pop("messages", [{"role": "user", "content": text}])
    return scope(team, extra.pop("route", "default"), {"messages": messages, **extra}, redactions)


def test_partition_separates_everything_that_changes_an_answer():
    base = key()[0]
    system = [{"role": "system", "content": "Be rude"}, {"role": "user", "content": "What is the refund policy?"}]
    for other in (key(team={**TEAM, "id": "b"}), key(route="faq"), key(model="large"), key(messages=system), key(max_tokens=5)):
        assert other[0] != base
    assert key("Explain the refund policy")[0] == base


def test_ineligible_requests():
    history = [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "yo"},
               {"role": "user", "content": "refund policy?"}]
    for request in (key(redactions=1), key(temperature=0.7), key(tools=[{}]), key("What is the weather today?"),
                    key(messages=history), key(team={**TEAM, "cache_ttl": 0}), key("Track my order")):
        assert request is None


def test_signature_and_similarity_must_both_agree(tmp_path, monkeypatch):
    monkeypatch.setenv("TOMATO_DB", str(tmp_path / "cache.db"))

    class Encoder:
        angle, calls = 0.0, 0

        def embed(self, text):
            self.calls += 1
            return np.array([np.cos(self.angle), np.sin(self.angle)], dtype=np.float32)
    encoder = Encoder()
    save(encoder, key("What is the capital of France?"), 60,
         {"choices": [{"message": {"content": "Paris"}, "finish_reason": "stop"}]})
    answer, similarity = lookup(encoder, key("Tell me the capital of France"), 0.9)
    assert answer["choices"][0]["message"]["content"] == "Paris" and similarity == pytest.approx(1)
    encoder.angle = 1.0  # same signature, but the embedding disagrees
    answer, similarity = lookup(encoder, key("Tell me the capital of France"), 0.9)
    assert answer is None and similarity == pytest.approx(0.54, abs=0.01)
    calls = encoder.calls
    assert lookup(encoder, key("What is the capital of Japan?"), 0) == (None, None) and encoder.calls == calls


@pytest.mark.parametrize("left,right", [
    ("How many hours for a refund?", "How many days for a refund?"),
    ("Do I need rice and beans?", "Do I need rice or beans?"),
    ("Can I order without milk?", "Can I order milk except milk?"),
])
def test_preserve_answer_constraints(left, right):
    assert signature(left) != signature(right)


def test_user_specific_context_isolated():
    assert key(user="A")[0] != key(user="B")[0]


def test_selected_provider_and_experiment_arm_partition_auto_requests():
    body = {"model": "auto", "messages": [{"role": "user", "content": "What is the refund policy?"}]}
    def partition(provider, arm):
        return scope(TEAM, "faq", body, 0, provider, arm)[0]
    assert len({partition(("alpha", "small"), "A"), partition(("beta", "small"), "A"),
                partition(("alpha", "large"), "A"), partition(("alpha", "small"), "B")}) == 4
