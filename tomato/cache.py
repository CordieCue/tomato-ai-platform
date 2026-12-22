"""Small, exact cosine index over tenant-partitioned public support FAQs."""
import hashlib
import json
import os
import re
import time
from contextlib import closing
from pathlib import Path

from .db import connect

# Only immutable policy questions with no private slots or mutable tool context.
INTENTS = {
    "refund_time": r"(?=.*\brefunds?\b)(?=.*\b(?:long|time|days|when|duration)\b)",
    "cancel_steps": r"(?=.*\bcancel\b)(?=.*\b(?:how|steps|process)\b)",
    "payment_methods": r"(?=.*\bpayments?\b)(?=.*\b(?:methods?|options?|accepted|accept)\b)",
}
VOCABULARY = set("""a an the please what is are usually typical typically does do it take takes how much long
time for to arrive processed process processing get issued appear come through receive take days many when
will can i be credited back reach refunds refund duration of on tomato your you our at order cancel an
steps orders cancelling cancellation that should tell me available supported accepted accept which
methods method payment payments options option about could explain there by""".split())


def scope(team, route, provider, body, redactions, forced):
    if (forced or redactions or not team["cache_ttl"] or route not in ("default", "faq")
            or body.get("tools") or body.get("functions") or body.get("response_format")
            or body.get("temperature", 0) != 0 or len(body["messages"]) != 1
            or set(body) - {"messages", "model", "temperature", "stream", "stream_options",
                             "max_tokens", "max_completion_tokens", "n"}):
        return None
    turn = body["messages"][0]
    if turn.get("role") != "user" or not isinstance(turn.get("content"), str) or len(turn) != 2:
        return None
    query = " ".join(turn["content"].casefold().rstrip(" ?.!").split())
    if not set(query.split()).issubset(VOCABULARY):
        return None
    intents = [k for k, pattern in INTENTS.items() if re.match(pattern, query)]
    if len(intents) != 1:
        return None
    partition = [team["id"], route, team["policy"], team["routes"], team["blocked_topics"],
                 provider.name,provider.model, team["cache_ttl"], intents[0], body.get("temperature"),
                 body.get("max_completion_tokens", body.get("max_tokens")), "minilm-v1"]
    return hashlib.sha256(json.dumps(partition, sort_keys=True).encode()).hexdigest(), query


class Encoder:
    def __init__(self):
        import onnxruntime as ort
        from tokenizers import Tokenizer
        root = Path(os.getenv("TOMATO_ENCODER_DIR", ".runtime/encoder"))
        opts = ort.SessionOptions()
        opts.intra_op_num_threads = 2
        opts.inter_op_num_threads = 1
        self.model = ort.InferenceSession(str(root / "model_quantized.onnx"), opts, providers=["CPUExecutionProvider"])
        self.tokenizer = Tokenizer.from_file(str(root / "tokenizer.json"))

    def embed(self, query):
        import numpy as np
        tokens = self.tokenizer.encode(query)
        if len(tokens.ids) > 256:
            return None
        vectors = self.model.run(None, {
            "input_ids": np.asarray([tokens.ids], dtype=np.int64),
            "attention_mask": np.asarray([tokens.attention_mask], dtype=np.int64),
            "token_type_ids": np.asarray([tokens.type_ids], dtype=np.int64),
        })[0]
        pooled = vectors[0].mean(axis=0)
        return pooled / np.linalg.norm(pooled)


def lookup(encoder, key, threshold):
    import numpy as np
    partition, query = key
    vector = encoder.embed(query)
    if vector is None:
        return None, None
    with closing(connect()) as db:
        rows = db.execute("""SELECT embedding,response FROM cache WHERE scope=? AND expires>?
                                ORDER BY expires DESC LIMIT 256""", (partition, time.time()))
        best, answer = threshold - 1e-7, None
        for row in rows:
            similarity = np.dot(vector, np.frombuffer(row["embedding"], dtype=np.float32))
            if similarity >= best:
                best, answer = similarity, row["response"]
    return vector, json.loads(answer) if answer else None


def save(key, vector, ttl, answer):
    content = answer["choices"][0]["message"].get("content")
    if not content or answer["choices"][0].get("finish_reason") != "stop":
        return
    with closing(connect()) as db, db:
        db.execute("DELETE FROM cache WHERE expires <= ?", (time.time(),))
        db.execute("INSERT OR REPLACE INTO cache VALUES(?,?,?,?,?)",
                   (key[0], hashlib.sha256(key[1].encode()).hexdigest(), time.time()+ttl,
                    vector.tobytes(), json.dumps(answer)))
