"""Pure-Python BM25 over chunked .txt books.

The books are OCR text: Devanagari slokas come out as Latin junk ("qfli
qrqi iilGt"), spaces drop out ("theascendantlord") and ordinals are digits.
So at index time:

- lines that are mostly not word-shaped are dropped (that strips the
  sloka garble from the English translation next to it),
- chunks still mostly garble, or too short, are dropped,
- glued tokens are split against the corpus vocabulary,
- terms are normalised (lagna -> ascendant, sixth -> 6th).

Chunks break at numbered verses ("6. If ...") so a hit is one verse with its
notes. Each chunk keeps the book name and, when the text shows them, the page
(form feed or "Page N") and chapter ("CHAPTER N").
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

CHUNK_WORDS = 160
MIN_VERSE_WORDS = 25    # a numbered verse starts a new chunk past this size
MIN_WORDS = 15
MIN_LINE_WORDISH = 0.6
MIN_CHUNK_WORDISH = 0.8
MIN_ALPHA = 0.6
VOCAB_MIN_COUNT = 2
GLUE_FACTOR = 5
BIGRAM_BONUS = 0.5
DOMAIN_COUNT = 10**6
# Words glued tokens are split into even when the corpus is small.
DOMAIN_WORDS = frozenset("""ascendant lord house native planet sign aspect aspected
related benefic malefic exalted debilitated conjunct conjunction wife wives
sons children wealth enemies disease diseases king father mother brother sun moon
mars mercury jupiter venus saturn rahu ketu dasha period effects results yoga
strength strong weak placed occupied going lagna bhava rasi""".split())
K1, B = 1.5, 0.75

_RAW_TOKEN = re.compile(r"[a-z]+|\d{1,2}(?:st|nd|rd|th)\b")
_PAGE = re.compile(r"^\s*page\s+(\d+)\s*$", re.I)
_CHAPTER = re.compile(r"^\s*(?:chapter|ch\.)\s+([0-9ivxlc]+)\b", re.I)
_VERSE = re.compile(r"^\s*\d{1,3}\.\s+[A-Z(]")
_WORD = re.compile(r"^[(\"']*([A-Za-z][a-z]*|\d+(?:st|nd|rd|th)?|\d+)[.,;:!?)\"'-]*$")
_CONSONANT_RUN = re.compile(r"[bcdfghjklmnpqrstvwxz]{5,}")
STOP = frozenset("the of and to in is an be by for if on or with as at it his he "
                 "will this that from are was its which who what not but my me "
                 "does do about how tell when where why happens happen mean means "
                 "should would can could your you i".split())
ORDINALS = {w: f"{i}{s}" for i, (w, s) in enumerate(
    [("first", "st"), ("second", "nd"), ("third", "rd"), ("fourth", "th"), ("fifth", "th"),
     ("sixth", "th"), ("seventh", "th"), ("eighth", "th"), ("ninth", "th"), ("tenth", "th"),
     ("eleventh", "th"), ("twelfth", "th")], 1)}
SYNONYMS = {"lagna": "ascendant", "lagnesh": "ascendant", "asc": "ascendant",
            "dasa": "dasha", "bhava": "house", "houses": "house", "lords": "lord",
            "graha": "planet", "grahas": "planet", "planets": "planet",
            "rasi": "sign", "rashi": "sign", "signs": "sign",
            **ORDINALS}


def looks_like_word(raw: str) -> bool:
    """True for an English word or ordinal as OCR would print it, false for
    Devanagari read as Latin ("qfli", "iilGt", "gqattlit:llqll")."""
    m = _WORD.match(raw)
    if not m:
        return False
    w = m.group(1).lower()
    if w[0].isdigit():
        return True
    if not re.search(r"[aeiouy]", w) and len(w) > 1:
        return False
    if re.search(r"q(?!u)", w) or _CONSONANT_RUN.search(w) or re.search(r"(.)\1\1", w):
        return False
    return True


def wordish_ratio(text: str) -> float:
    parts = text.split()
    return sum(looks_like_word(p) for p in parts) / len(parts) if parts else 0.0


def alpha_ratio(text: str) -> float:
    chars = [c for c in text if not c.isspace()]
    return sum(c.isalpha() for c in chars) / len(chars) if chars else 0.0


def _split_glued(tok: str, vocab) -> list[str] | None:
    """Split a token like "theascendantlord" into vocab words, fewest pieces."""
    n = len(tok)
    best: list[list[str] | None] = [None] * (n + 1)
    best[0] = []
    for end in range(1, n + 1):
        for start in range(max(0, end - 20), end):
            prev = best[start]
            piece = tok[start:end]
            if (prev is not None and len(piece) > 1 and piece != tok
                    and (piece in vocab or piece in STOP)):
                if best[end] is None or len(prev) + 1 < len(best[end]):
                    best[end] = prev + [piece]
    return best[n]


def tokens(text: str, vocab: dict | None = None) -> list[str]:
    """Normalised terms. With vocab (word -> corpus count), a long token is
    split into words when it is unknown, or when every piece is far more
    common than the token itself: OCR glues "ascendantlord" often enough for
    it to recur, but "ascendant" and "lord" recur much more."""
    out = []
    for tok in _RAW_TOKEN.findall(text.lower()):
        for p in _unglue(tok, vocab) if vocab else [tok]:
            p = SYNONYMS.get(p, p)
            if p not in STOP and len(p) > 1:
                out.append(p)
    return out


def _unglue(tok: str, vocab: dict) -> list[str]:
    if len(tok) < 6 or tok[0].isdigit():
        return [tok]
    split = _split_glued(tok, vocab)
    own = vocab.get(tok, 0)
    if split and all(p in STOP or vocab.get(p, 0) >= GLUE_FACTOR * own for p in split):
        return [w for p in split for w in _unglue(p, vocab)]
    return [tok]


@dataclass
class Chunk:
    book: str
    page: int | None
    chapter: str | None
    text: str


@dataclass
class _Builder:
    book: str
    chunks: list[Chunk] = field(default_factory=list)
    words: list[str] = field(default_factory=list)
    start: tuple = (None, None)

    def flush(self):
        body = " ".join(self.words)
        if (len(self.words) >= MIN_WORDS and alpha_ratio(body) >= MIN_ALPHA
                and wordish_ratio(body) >= MIN_CHUNK_WORDISH):
            self.chunks.append(Chunk(self.book, self.start[0], self.start[1], body))
        self.words = []


def chunk_book(book: str, text: str) -> list[Chunk]:
    b = _Builder(book)
    page: int | None = 1 if "\f" in text else None
    chapter: str | None = None
    for i, part in enumerate(text.split("\f")):
        if i:
            b.flush()  # a page break starts a new chunk so page tags stay right
            page = (page or 1) + 1
        for line in part.splitlines():
            if not line.strip():
                continue
            if m := _PAGE.match(line):
                b.flush()
                page = int(m.group(1))
                continue
            if m := _CHAPTER.match(line):
                b.flush()
                chapter = m.group(1).upper()
            elif wordish_ratio(line) < MIN_LINE_WORDISH:
                continue
            if _VERSE.match(line) and len(b.words) >= MIN_VERSE_WORDS:
                b.flush()
            if not b.words:
                b.start = (page, chapter)
            b.words.extend(line.split())
            if len(b.words) >= CHUNK_WORDS:
                b.flush()
    b.flush()
    return b.chunks


_ORD = {1: "1st", 2: "2nd", 3: "3rd"}


def ordinal(n: int) -> str:
    return _ORD.get(n, f"{n}th")


_LAGNA_LORD = re.compile(r"\b(lagna|ascendant|asc)\s*(lord|lagnesh)|\blagnesh\b", re.I)
_NTH_LORD = re.compile(r"\b(\d{1,2})(?:st|nd|rd|th)?\s+(?:house\s+)?lord\b|\blord of (?:the )?"
                       r"(\d{1,2})(?:st|nd|rd|th)?\b", re.I)
_DASHA = re.compile(r"\b(dasha|dasa|period|bhukti|antardasha|mahadasha|now|current)\b", re.I)


def expand_query(question: str, ctx: dict) -> str:
    """Add chart phrases the books use to the question: "ascendant lord in
    6th house", "Saturn in 2nd house Dhanu", the running dasha lords."""
    lords: dict[int, str] = ctx.get("house_lords") or {}
    place: dict[str, dict] = ctx.get("placements") or {}
    norm = " ".join(ORDINALS.get(w.lower(), w) for w in question.split())
    extra: list[str] = []

    def house_of(graha):
        return (place.get(graha) or {}).get("house")

    # A question that names the house ("lagna lord in 6th") is about that
    # placement, not the native's own, so the chart phrase is left out.
    asks_house = re.search(r"\bin (?:the )?\d{1,2}(?:st|nd|rd|th)\b", norm, re.I)
    if _LAGNA_LORD.search(norm) and not asks_house and (h := house_of(lords.get(1))):
        extra.append(f"ascendant lord in {ordinal(h)} house")
    for m in _NTH_LORD.finditer(norm):
        n = int(m.group(1) or m.group(2))
        if 1 <= n <= 12 and not asks_house and (h := house_of(lords.get(n))):
            extra.append(f"{ordinal(n)} lord in {ordinal(h)} house")
    for graha, p in place.items():
        if re.search(rf"\b{graha}\b", question, re.I):
            extra.append(f"{graha} in {ordinal(p['house'])} house {p['sign']} {p.get('sign_en', '')}")
    if _DASHA.search(question):
        for lord in ctx.get("dasha") or []:
            p = place.get(lord) or {}
            extra.append(f"{lord} dasha" + (f" {lord} in {ordinal(p['house'])} house" if p else ""))
    return " ".join([question, *extra])


class BookIndex:
    def __init__(self, chunks: list[Chunk]):
        self.chunks = chunks
        counts: Counter = Counter()
        for c in chunks:
            counts.update(_RAW_TOKEN.findall(c.text.lower()))
        self.vocab = {t: n for t, n in counts.items()
                      if n >= VOCAB_MIN_COUNT and len(t) > 2 and not t[0].isdigit()}
        self.vocab.update(dict.fromkeys(DOMAIN_WORDS, DOMAIN_COUNT))
        toks = [tokens(c.text, self.vocab) for c in chunks]
        self.tfs = [Counter(t) for t in toks]
        self.bigrams = [set(zip(t, t[1:])) for t in toks]
        self.lens = [sum(tf.values()) for tf in self.tfs]
        self.avg = (sum(self.lens) / len(self.lens)) if self.lens else 0.0
        df: Counter = Counter()
        for tf in self.tfs:
            df.update(tf.keys())
        n = len(chunks)
        self.idf = {t: math.log(1 + (n - d + 0.5) / (d + 0.5)) for t, d in df.items()}

    @classmethod
    def load(cls, books_dir: str) -> "BookIndex":
        root = Path(books_dir)
        chunks: list[Chunk] = []
        if root.is_dir():
            for path in sorted(root.glob("*.txt")):
                text = path.read_text(encoding="utf-8", errors="replace")
                chunks.extend(chunk_book(path.stem, text))
        return cls(chunks)

    def search(self, query: str, k: int = 5) -> list[Chunk]:
        qt = tokens(query)
        q, qb = Counter(qt), set(zip(qt, qt[1:]))
        scored = []
        for i, tf in enumerate(self.tfs):
            s = 0.0
            for t, qf in q.items():
                f = tf.get(t)
                if f:
                    s += qf * self.idf[t] * f * (K1 + 1) / (
                        f + K1 * (1 - B + B * self.lens[i] / (self.avg or 1)))
            if s > 0:
                # Adjacent query terms in order ("ascendant lord", "lord 6th")
                # mark the verse that states the combination.
                s *= 1 + BIGRAM_BONUS * len(qb & self.bigrams[i])
                scored.append((s, i))
        scored.sort(reverse=True)
        return [self.chunks[i] for _, i in scored[:k]]
