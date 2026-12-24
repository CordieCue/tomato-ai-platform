"""Redaction, topic policy and structured output checks. Runs before cache, providers and traces."""
import json
import re
import unicodedata

from jsonschema import Draft202012Validator, SchemaError

from .limits import Denied

# Spoken digits, because support chats often spell numbers out in Hindi, Hinglish or English.
_DIGIT = (r"(?:zero|one|two|three|four|five|six|seven|eight|nine|oh"
          r"|shunya|ek|do|teen|char|chaar|paanch|panch|chhah|chhe|cheh|saat|sat|aath|nau"
          r"|शून्य|एक|दो|तीन|चार|पाँच|पांच|छह|छः|छे|सात|आठ|नौ|\d)")
PATTERNS = [
    ("EMAIL", re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.[^\W\d_]{2,}")),
    ("EMAIL", re.compile(r"[\w.+-]+\s*(?:\(at\)|\[at\]|\bat the rate\b)\s*[\w-]+"
                         r"\s*(?:\.|\(dot\)|\[dot\]|\bdot\b)\s*[a-z]{2,}", re.I)),
    ("PAN", re.compile(r"(?<![a-zA-Z0-9])[a-zA-Z]{5}[ -]?\d{4}[ -]?[a-zA-Z](?![a-zA-Z0-9])")),
    ("CARD", re.compile(r"(?<!\d)\d{4}[ -]?\d{4}[ -]?\d{4}[ -]?\d{4}(?!\d)")),
    ("PHONE", re.compile(r"(?<!\d)\+91[ .-]?\d{5}[ .-]?\d{5}(?!\d)")),
    ("AADHAAR", re.compile(r"(?<!\d)\d{4}[ .-]?\d{4}[ .-]?\d{4}(?!\d)")),
    ("PHONE", re.compile(r"(?<!\d)(?:\+?91[ .-]?|0)?(?:\(?\d{3}\)?[ .-]?\d{3}[ .-]?\d{4}|\d{5}[ .-]?\d{5})(?!\d)")),
    ("PHONE", re.compile(r"(?<!\d)\+\d(?:[ ().-]?\d){9,14}(?!\d)")),
    ("PHONE", re.compile(r"(?<!\w)" + _DIGIT + r"(?:[\s,-]+" + _DIGIT + r"){9,11}(?!\w)", re.I)),
    ("NAME", re.compile(r"(?<=मेरा नाम )\S+(?:\s+\S+)?(?= है)")),
    ("NAME", re.compile(r"(?<=\bmera naam )[^\W\d_]+(?:\s+[^\W\d_]+)?(?= hai\b)", re.I)),
]
INVISIBLE = re.compile(r"[\u00ad\u200b-\u200d\u2060\ufeff]")
# Everyday vocabulary for topics teams commonly block. Other topics use stems and embeddings.
TOPICS = {
    "gambling": "betting casino poker roulette lottery sportsbook wager wagering satta matka bookmaker blackjack rummy",
    "politics": "election elections politician politicians parliament bjp congress vote voting minister political",
    "medical advice": "dosage diagnosis diagnose prescription symptoms antibiotic ibuprofen paracetamol medication",
    "adult content": "porn pornography nsfw erotic nude explicit",
    "weapons": "gun guns rifle firearm firearms ammunition grenade explosive explosives bomb",
    "drugs": "cocaine heroin meth marijuana cannabis lsd mdma narcotics",
    "cryptocurrency": "bitcoin crypto ethereum dogecoin blockchain nft altcoin",
    "alcohol": "beer whisky whiskey vodka wine rum liquor",
}
ALIASES = {"betting": "gambling", "political": "politics", "medical": "medical advice", "crypto": "cryptocurrency",
           "medicine": "medical advice", "adult": "adult content", "porn": "adult content", "weapon": "weapons", "drug": "drugs"}
SEMANTIC_TOPIC_THRESHOLD = 0.4


def normalize(text):
    return INVISIBLE.sub("", unicodedata.normalize("NFKC", text))


def redact(text):
    """Return the original text untouched when nothing sensitive is found."""
    clean, count = normalize(text), 0
    for name, pattern in PATTERNS:
        clean, matches = pattern.subn("[" + name + "]", clean)
        count += matches
    return (clean, count) if count else (text, 0)


def sanitize(value):
    """Redact every string in a JSON value, including tool-call arguments and tool results."""
    count = 0

    def clean(item):
        nonlocal count
        if isinstance(item, dict):
            image = item.get("image_url")
            if item.get("type") == "image_url" and isinstance(image, dict):
                url = image.get("url")
                if isinstance(url, str) and re.fullmatch(r"data:image/(?:png|jpeg|webp|gif);base64,[A-Za-z0-9+/]+=*", url, re.I):
                    # Binary image bytes have no text fields. Redact any sibling metadata normally.
                    part = {k: clean(v) for k, v in item.items() if k != "image_url"}
                    part["image_url"] = {k: (v if k == "url" else clean(v)) for k, v in image.items()}
                    return part
            return {k: clean(v) for k, v in item.items()}
        if isinstance(item, list):
            return [clean(v) for v in item]
        if not isinstance(item, str):
            return item
        text, matches = redact(item)
        count += matches
        return text

    return clean(value), count


def message_text(messages, roles=("user", "tool", "function")):
    parts = []
    for message in messages:
        content = message.get("content") if message.get("role") in roles else None
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            parts += [p["text"] for p in content if isinstance(p, dict) and isinstance(p.get("text"), str)]
    return parts


def _root(word):
    return re.sub(r"(ing|ers|er|ed|es|s|e)$", "", word) if len(word) > 5 else word


def topic_match(text, topics):
    """Phrase, inflection and curated vocabulary match. Returns the blocked topic or None."""
    flat = " ".join(re.findall(r"[^\s.,;:!?\"'()\[\]{}<>*_~/|-]+", normalize(text).casefold()))
    tokens = flat.split()
    roots = [_root(t) for t in tokens]
    for topic in topics:
        phrase = " ".join(normalize(topic).casefold().replace("-", " ").split())
        want = [_root(w) for w in phrase.split()]
        if any(roots[i:i + len(want)] == want for i in range(len(roots) - len(want) + 1)):
            return topic
        if set(tokens) & set(TOPICS.get(ALIASES.get(phrase, phrase), "").split()):
            return topic
    return None


def enforce_topics(messages, topics, encoder=None):
    if not topics:
        return
    texts = message_text(messages)
    hit = next((t for t in (topic_match(text, topics) for text in texts) if t), None)
    if not hit and encoder and texts:
        vector = encoder.embed(texts[-1][-1500:])
        hit = next((t for t in topics if float(vector @ encoder.embed(t)) >= SEMANTIC_TOPIC_THRESHOLD), None)
    if hit:
        raise Denied("content_policy_violation", "This request touches a topic blocked by your team's policy", 403)


def schema_validator(payload):
    fmt = payload.get("response_format")
    if fmt is None:
        return None
    if not isinstance(fmt, dict) or fmt.get("type") not in ("text", "json_object", "json_schema"):
        raise Denied("invalid_response_format", "response_format.type must be text, json_object or json_schema", 400)
    if fmt["type"] == "text":
        return None
    if fmt["type"] == "json_object":
        return Draft202012Validator({"type": "object"})
    try:
        schema = fmt["json_schema"]["schema"]

        def check_refs(node):
            if isinstance(node, dict):
                for key, value in node.items():
                    if key in ("$ref", "$dynamicRef") and isinstance(value, str) and not value.startswith("#"):
                        raise ValueError("External references are disabled")
                    check_refs(value)
            elif isinstance(node, list):
                for value in node:
                    check_refs(value)
        check_refs(schema)
        Draft202012Validator.check_schema(schema)
        return Draft202012Validator(schema)
    except (SchemaError, TypeError, ValueError, KeyError, RecursionError):
        raise Denied("invalid_schema", "Provide a valid self-contained JSON Schema", 400) from None


def validation_error(validator, answer):
    """None when acceptable. Unwraps a Markdown fence in place, since that is not a schema failure."""
    message = answer["choices"][0]["message"]
    if not validator or message.get("refusal") or message.get("tool_calls"):
        return None
    content = (message.get("content") or "").strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", content, re.S)
    content = fenced.group(1) if fenced else content
    try:
        error = next(validator.iter_errors(json.loads(content)), None)
    except (ValueError, RecursionError):
        return "The reply was not valid JSON."
    if error:
        where = "/".join(str(p) for p in error.absolute_path) or "the top level"
        return f"At {where}: {error.message[:300]}"
    message["content"] = content
    return None
