"""Per-store, example-based learning for live sales conversations.

Fit a small TF-IDF nearest-neighbour classifier on approved customer questions.
Only the matched reply is shown as a style example. No chat logs, credentials,
or model-provider calls are needed to fit or evaluate it.
"""

from collections import Counter
from dataclasses import dataclass
from math import log, sqrt
import re

from app.domains.ai.guardrails.injection_detector import PromptInjectionDetector
from app.domains.ai.rag.arabic_normalizer import normalize_arabic


TOPICS = {
    "greeting": "اهلا سلام السلام صباح مساء مرحبا ازيك hi hey hello welcome",
    "pricing": "بكام كام سعر اسعار سعره سعرها تمن تمنه تكلفه ميزانيه ميزانيتي price prices cost costs much budget",
    "shipping": "شحن يشحن توصيل بتوصلوا بتشحنوا بيوصل هيوصل دليفري shipping ship deliver delivery shahn",
    "returns": "استبدال استرجاع مرتجع ارجع ابدل تبديل ترجيع return returns exchange refund refunds",
    "payment": "ادفع دفع الدفع كاش فيزا قسط تقسيط card cash payment payments pay cod",
    "stock": "متاح متاحه موجود موجوده مخزون توفر stock available availability",
    "sizing": "مقاس مقاسي مقاسات مقاسه مقاسها البس size sizing fit sizes",
    "orders": "طلب طلبي اوردر اوردري تتبع الغاء الغي كنسل order orders track tracking cancel",
    "discount": "خصم تخفيض كوبون عرض عروض غالي غاليه discount coupon promo offer expensive",
    "complaint": "عيب مشكله شكوي مكسور بايظ تالف غلط damaged defective complaint broken wrong",
}
_ALIASES = {
    token: group[0]
    for group in (
        ("شحن", "توصيل", "دليفري", "shahn"),
        ("سعر", "سعره", "سعرها", "تمنه", "بكام"),
        ("استرجاع", "ترجيع", "ارجع"),
        ("اعرف", "عارف", "عارفه"),
        ("استبدال", "تبديل", "ابدل"),
        ("اوردر", "طلبي", "اوردري", "طلب"),
        ("مقاس", "مقاسي", "مقاسات"),
        ("return", "returns"),
        ("pay", "payment", "payments"),
        ("order", "orders"),
        ("delivery", "deliver", "shipping", "ship"),
        ("price", "prices", "cost", "costs"),
    )
    for token in group
}
_STOP = set(
    "محتاج محتاجه عايز عايزه ممكن من لو سمحت عندي عندكم ده دي طب ايه هو هي هل انا فضلك في i a an the to can you me please my is do are it".split()
)
_CONTACT = re.compile(r"@|(?:\d[\s().+-]*){8}|https?://|\[image\s*:", re.I)
MAX_RULES = 12
MAX_PAIRS = 160


def _words(text: str) -> list[str]:
    words = re.findall(r"[^\W_]+", normalize_arabic(text[:800]))
    return [re.sub(r"^(?:وال|بال|ال)(?=[ء-ي]{3})", "", word) for word in words]


def topics_for(text: str) -> set[str]:
    words = set(_words(text))
    return {topic for topic, terms in TOPICS.items() if words.intersection(terms.split())}


def safe_example(text: str) -> bool:
    return not _CONTACT.search(text) and not PromptInjectionDetector.scan(text).is_injection


def _features(text: str) -> dict[str, float]:
    """Whole words dominate. Within-word trigrams tolerate spelling differences."""
    words = _words(text)
    filtered = [w for w in words if w not in _STOP] or words
    features = {}
    for word in filtered:
        word = _ALIASES.get(word, word)
        features[word] = 1.0
        if len(word) >= 4:
            for i in range(len(word) - 2):
                features["#" + word[i : i + 3]] = 0.32
    return features


@dataclass(frozen=True)
class Pair:
    rule: str
    customer: str
    reply: str


def _pairs(rules) -> list[Pair]:
    pairs = []
    for rule in rules:
        for raw in (rule.examples or [])[:10]:
            # Older starter packs had reply-only strings. Never match those to arbitrary questions.
            if not isinstance(raw, dict):
                continue
            question = raw.get("customer") or raw.get("question") or raw.get("input")
            reply = raw.get("reply") or raw.get("answer") or raw.get("output")
            if not isinstance(question, str) or not isinstance(reply, str):
                continue
            if not (question.strip() and reply.strip() and len(question) <= 300 and len(reply) <= 600):
                continue
            if safe_example(question) and safe_example(reply):
                pairs.append(Pair(str(rule.id), question.strip(), reply.strip()))
            if len(pairs) == MAX_PAIRS:
                return pairs
    return pairs


class ExampleModel:
    def __init__(self, pairs: list[Pair]):
        raw = [_features(p.customer) for p in pairs]
        frequencies = Counter(term for row in raw for term in row)
        self.weights = {term: 1 + log((1 + len(raw)) / (1 + n)) for term, n in frequencies.items()}
        self.rows = [(pair, self.vector(row)) for pair, row in zip(pairs, raw)]

    def vector(self, raw: dict[str, float]) -> dict[str, float]:
        weighted = {k: v * self.weights.get(k, 1.0) for k, v in raw.items()}
        magnitude = sqrt(sum(v * v for v in weighted.values())) or 1.0
        return {k: v / magnitude for k, v in weighted.items()}

    def predict(self, message: str) -> tuple[Pair | None, str]:
        # Keep the store's precise wording ahead of synonym and stop-word ties.
        words = _words(message)
        if not words:
            return None, "no_match"
        exact = [p for p, _ in self.rows if _words(p.customer) == words]
        if exact:
            if len({(p.rule, p.reply) for p in exact}) > 1:
                return None, "ambiguous"
            return exact[0], "matched"
        query = self.vector(_features(message))
        matches = []
        for pair, row in self.rows:
            # A shared product noun cannot turn an exchange request into a return.
            incompatible = (("استبدال", "استرجاع"), ("exchange", "return"))
            if any(
                (a in query and b in row and a not in row) or (b in query and a in row and b not in row)
                for a, b in incompatible
            ):
                continue
            score = sum(value * row.get(k, 0) for k, value in query.items())
            if score >= 0.52:
                matches.append((score, pair))
        if not matches:
            return None, "no_match"
        matches.sort(key=lambda m: m[0], reverse=True)
        score, best = matches[0]
        for other_score, other in matches[1:]:
            if score - other_score > 0.06:
                break
            if best.rule != other.rule or (
                _words(best.customer) == _words(other.customer) and best.reply != other.reply
            ):
                return None, "ambiguous"
        return best, "matched"


def _eligible(rules, channel: str, message: str):
    topics = topics_for(message)
    eligible = []
    for rule in rules:
        platforms = rule.active_for_platforms or []
        targets = rule.active_for_topics or []
        if not rule.is_active or (platforms and "all" not in platforms and channel not in platforms):
            continue
        if targets and "all" not in targets and not topics.intersection(targets):
            continue
        eligible.append(rule)
    return sorted(eligible, key=lambda r: (-(r.priority or 0), str(r.id)))


def select_training(rules, channel: str, message: str) -> dict:
    """One selector for the training inspector and the production model prompt."""
    eligible = _eligible(rules, channel, message)
    pairs = _pairs(eligible)
    match, reason = ExampleModel(pairs).predict(message)
    selected = eligible[:MAX_RULES]
    if match and match.rule not in {str(r.id) for r in selected}:
        selected[-1] = next(r for r in eligible if str(r.id) == match.rule)
    return {
        "topics": sorted(topics_for(message)),
        "rules": [
            {"id": str(r.id), "title": r.title, "instruction": r.instruction[:1500], "priority": r.priority or 0}
            for r in selected
        ],
        "example": vars(match) if match else None,
        "reason": reason,
        "eligible_examples": len(pairs),
    }


def evaluate_training(rules, channel: str) -> dict:
    """Test rule selection with each eligible question withheld, excluding duplicates."""
    active = [
        r
        for r in rules
        if r.is_active
        and (not r.active_for_platforms or "all" in r.active_for_platforms or channel in r.active_for_platforms)
    ]
    pairs = _pairs(sorted(active, key=lambda r: (-(r.priority or 0), str(r.id))))
    checks = []
    questions = {p: _words(p.customer) for p in pairs}
    for pair in pairs:
        allowed = {str(r.id) for r in _eligible(active, channel, pair.customer)}
        if pair.rule not in allowed:
            outcome = "topic_mismatch"
        else:
            same = [p for p in pairs if p.rule in allowed and questions[p] == questions[pair]]
            others = [p for p in pairs if p.rule in allowed and p not in same]
            if any(p.rule != pair.rule or p.reply != pair.reply for p in same):
                outcome = "conflict"
            elif not any(p.rule == pair.rule for p in others):
                outcome = "needs_example"
            else:
                prediction, reason = ExampleModel(others).predict(pair.customer)
                outcome = ("correct" if prediction.rule == pair.rule else "wrong_rule") if prediction else reason
        checks.append({"rule": pair.rule, "customer": pair.customer, "outcome": outcome})
    return {"checks": checks, "counts": dict(Counter(c["outcome"] for c in checks))}
