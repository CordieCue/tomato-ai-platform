"""Tenant-isolated semantic cache.

Similarity alone cannot decide reuse: "Delhi to Mumbai" and "Mumbai to Delhi" score 0.99, and
adding "not" barely moves a vector. So two checks must agree: the question signature (specific terms,
numbers, negation, answer type and direction) must be equal, and the embeddings must be at least as
similar as the team's threshold. That trades some hits for never knowingly answering a different question.

The signature is an indexed equality test, so it runs first. A miss usually costs one indexed read and
no embedding. New answers are embedded after the caller has been served.
"""
import hashlib
import json
import os
import re
import time
from contextlib import closing
from pathlib import Path

from .db import connect

ENCODER_VERSION = "minilm-l6-v2-q8-masked"
# Words that frame a question without changing which answer is correct.
FRAMING = set("""a an the is are was were be been am do does did can could would will shall should may might
of in on at for by with as and or it its this that these those there here i me my mine we us our you your
yours please kindly tell explain describe define definition give show let know want need like just about
what whats which who whom whose when where why how much many long time times duration days hours
take takes taken taking get gets getting got receive received have has had help
way ways step steps process procedure processing method methods option options
available accept accepted accepts support supported mean means meaning called name exactly usually typically
city sentence word brief briefly short quick simple hi hello hey thanks thank tomato""".split())
SYNONYMS = {"reimbursement": "refund", "reimburse": "refund", "cancellation": "cancel", "cancelling": "cancel",
            "purchase": "order", "cost": "price", "costs": "price", "delivery": "deliver", "pay": "payment"}
NEGATIONS = {"not", "no", "never", "without", "cannot", "except", "neither", "nor", "unless", "नहीं", "मत", "nahi"}
DIRECTIONAL = {"from", "to", "into", "than", "before", "after", "over", "versus", "vs", "until", "since", "से"}
# Answers to these depend on when or by whom they are asked.
VOLATILE = set("""today tonight tomorrow yesterday now currently current latest recent recently live status track
tracking balance weather news random another again different more continue आज अभी कल""".split())
ANSWER_TYPES = (
    ("who", r"\b(who|whom|whose)\b"),
    ("where", r"\bwhere\b"),
    ("why", r"\b(why|reason|reasons)\b"),
    ("quantity", r"\b(how (much|many)|price|costs?|fees?)\b"),
    ("when", r"\b(when|how long|duration|what time|(processing|delivery|refund) time)\b"),
    ("howto", r"\b(how (do|can|to|should|would|could)|steps?|process|procedure|ways? to)\b"),
)
PARAMS = {"messages", "model", "temperature", "stream", "stream_options", "max_tokens",
          "max_completion_tokens", "n", "top_p", "seed", "user"}


def stem(word):
    word = SYNONYMS.get(word, word)
    if not word.isascii() or len(word) < 4 or any(c.isdigit() for c in word):
        return word
    for suffix, keep in (("ies", "y"), ("sses", "ss"), ("ing", ""), ("ed", ""), ("s", "")):
        if word.endswith(suffix) and not word.endswith("ss") and len(word) - len(suffix) >= 3:
            word = word[: -len(suffix)] + keep
            break
    return SYNONYMS.get(word, word)


def words(text):
    text = re.sub(r"[’`]", "'", text.casefold())
    text = re.sub(r"\b(can|won|don|doesn|isn|aren|didn|shouldn|wouldn|couldn|wasn|weren|hasn|haven)'?t\b", " not ", text)
    text = re.sub(r"'(s|re|ve|ll|d|m)\b", " ", text)
    found = (w.strip(".,;:!?\"'()[]{}<>*_~।") for w in re.split(r"[\s/]+", text))
    return [w for w in found if w]


def signature(query):
    """What must match exactly before one answer can stand in for another."""
    tokens = words(query)
    specific = [stem(w) for w in tokens if w not in FRAMING and w not in NEGATIONS and w not in DIRECTIONAL]
    links = sorted({w for w in tokens if w in DIRECTIONAL} - {"to"})
    # "to" only marks direction when it joins two things, as in "from Delhi to Mumbai" or "usd to inr".
    directed = bool(links) or any(
        w == "to" and 0 < i < len(tokens) - 1 and tokens[i - 1] not in FRAMING and tokens[i + 1] not in FRAMING
        for i, w in enumerate(tokens))
    kind = next((name for name, pattern in ANSWER_TYPES if re.search(pattern, " ".join(tokens))), "what")
    return {
        "terms": specific if directed or len(set(specific)) > 2 else sorted(set(specific)),
        "links": links,
        "qualifiers": [w for w in tokens if w in NEGATIONS or w in {"and", "or", "hour", "hours", "day", "days"}],
        "kind": kind,
    }


def scope(team, route, body, redactions, selected_provider=None, variant=None):
    """Return (partition, query) or None when the request must not touch the cache."""
    messages = body["messages"]
    if (redactions or not team["cache_ttl"] or set(body) - PARAMS or body.get("temperature") not in (None, 0)
            or messages[-1].get("role") != "user" or not isinstance(messages[-1].get("content"), str)
            or any(m.get("role") not in ("system", "developer") for m in messages[:-1])):
        return None
    query = " ".join(messages[-1]["content"].split())
    tokens = set(words(query))
    if not 2 <= len(tokens) <= 60 or len(query) > 400 or tokens & VOLATILE or not signature(query)["terms"]:
        return None
    partition = [team["id"], route, body.get("model"), team["policy"], team["routes"].get(route), messages[:-1],
                 body.get("max_completion_tokens", body.get("max_tokens")), body.get("top_p"), body.get("seed"),
                 ENCODER_VERSION, selected_provider, variant, body.get("user"), team["cache_ttl"]]
    return hashlib.sha256(json.dumps(partition, sort_keys=True).encode()).hexdigest(), query


class Encoder:
    def __init__(self):
        import onnxruntime as ort
        from tokenizers import Tokenizer
        root = Path(os.getenv("TOMATO_ENCODER_DIR", ".runtime/encoder"))
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 1  # requests already run in parallel
        opts.inter_op_num_threads = 1
        self.model = ort.InferenceSession(str(root / "model_quantized.onnx"), opts, providers=["CPUExecutionProvider"])
        self.tokenizer = Tokenizer.from_file(str(root / "tokenizer.json"))
        # The published tokenizer pads to 128. Padding would dominate the mean-pooled vector.
        self.tokenizer.no_padding()
        self.tokenizer.enable_truncation(256)

    def embed(self, text):
        import numpy as np
        tokens = self.tokenizer.encode(text.casefold())
        vectors = self.model.run(None, {
            "input_ids": np.asarray([tokens.ids], dtype=np.int64),
            "attention_mask": np.asarray([tokens.attention_mask], dtype=np.int64),
            "token_type_ids": np.asarray([tokens.type_ids], dtype=np.int64),
        })[0]
        pooled = vectors[0].mean(axis=0)
        return (pooled / np.linalg.norm(pooled)).astype(np.float32)


def lookup(encoder, key, threshold):
    """Return (answer, similarity). Similarity is None when no stored question had the same signature."""
    import numpy as np
    partition, query = key
    with closing(connect()) as db:
        rows = db.execute("""SELECT embedding,response FROM cache WHERE scope=? AND signature=? AND expires>?
                             ORDER BY expires DESC LIMIT 64""",
                          (partition, json.dumps(signature(query)), time.time())).fetchall()
    if not rows:
        return None, None
    scores = np.frombuffer(b"".join(r["embedding"] for r in rows), dtype=np.float32).reshape(len(rows), -1) @ encoder.embed(query)
    best = int(scores.argmax())
    similarity = float(scores[best])
    return (json.loads(rows[best]["response"]) if similarity >= threshold - 1e-6 else None), similarity


def save(encoder, key, ttl, answer):
    choice = answer["choices"][0]
    if not choice["message"].get("content") or choice.get("finish_reason") != "stop":
        return
    vector = encoder.embed(key[1])
    with closing(connect()) as db, db:
        db.execute("DELETE FROM cache WHERE expires <= ?", (time.time(),))
        db.execute("INSERT OR REPLACE INTO cache(scope,question,expires,embedding,signature,response) VALUES(?,?,?,?,?,?)",
                   (key[0], hashlib.sha256(" ".join(words(key[1])).encode()).hexdigest(), time.time() + ttl,
                    vector.tobytes(), json.dumps(signature(key[1])), json.dumps(answer)))
