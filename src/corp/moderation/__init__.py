"""Automatic message filtering.

Matching works on a normalised copy of the text (case, accents, look-alike characters,
stretched letters such as "shiiit", and separators such as "s.h.i.t"), while a position map
lets the original text be edited in place. Terms only match whole words, so innocent words
that merely contain one ("Scunthorpe", "class") are left alone.
"""
from __future__ import annotations

import json
import re
import unicodedata
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

WORDLIST_DIR = Path(__file__).parent / "wordlists"
SEVERE_CATEGORIES = {"slur", "abuse"}
_LOOKALIKES = str.maketrans({
    "0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s", "!": "i",
    "|": "i", "€": "e",
    # Cyrillic letters indistinguishable from Latin ones
    "а": "a", "е": "e", "о": "o", "р": "p", "с": "c", "у": "y", "х": "x", "і": "i", "к": "k",
})
_LATIN_MARKS = re.compile(r"[\u0300-\u036f]")


def available_languages() -> list[str]:
    return sorted(p.stem for p in WORDLIST_DIR.glob("*.json"))


@lru_cache(maxsize=None)
def load_wordlist(language: str) -> dict[str, list[str]]:
    if language not in available_languages():
        return {}
    return json.loads((WORDLIST_DIR / f"{language}.json").read_text("utf-8"))


def _fold(char: str) -> str:
    return _LATIN_MARKS.sub("", unicodedata.normalize("NFKD", char.casefold()))


def _normalise(text: str) -> tuple[str, list[int]]:
    """Folded text plus, for each folded character, its index in the original."""
    out, index = [], []
    for i, char in enumerate(text):
        if unicodedata.category(char) == "Cf":  # zero-width characters used to split words
            continue
        for c in _fold(char):
            out.append(c)
            index.append(i)
    return "".join(out), index


def _is_wordish(char: str) -> bool:
    return char.isalnum() or unicodedata.category(char) in ("Mn", "Mc")


@dataclass
class Rule:
    term: str
    category: str = "custom"
    action: str = ""  # "" follows the engine's mode; mask | remove | replace | block
    replacement: str = ""

    @property
    def severe(self) -> bool:
        return self.action == "block" or self.category in SEVERE_CATEGORIES


@dataclass
class Match:
    term: str
    category: str
    severe: bool
    start: int
    end: int
    rule: Rule = field(repr=False)


@dataclass
class Result:
    original: str
    text: str
    matches: list[Match]
    blocked: bool

    @property
    def changed(self) -> bool:
        return self.blocked or self.text != self.original


class ModerationEngine:
    def __init__(self, languages=("en",), rules: list[Rule] = (), allowed: list[str] = (),
                 mode: str = "mask", replacement: str = "*", block_severe: bool = True):
        self.mode, self.replacement, self.block_severe = mode, replacement or "*", block_severe
        exempt = {self._key(t) for t in allowed}
        self._rules: dict[str, Rule] = {}
        for language in languages:
            for category, terms in load_wordlist(language).items():
                for term in terms:
                    self._rules.setdefault(self._key(term), Rule(term, category))
        for rule in rules:  # organisation rules override the built-in lists
            self._rules[self._key(rule.term)] = rule
        for key in exempt | {""}:
            self._rules.pop(key, None)
        self._pattern = self._compile()

    @staticmethod
    def _key(term: str) -> str:
        return " ".join(_normalise(term)[0].split())

    def _compile(self):
        if not self._rules:
            return None
        self._order = sorted(self._rules, key=len, reverse=True)
        return re.compile("|".join(f"({self._term_pattern(t)})" for t in self._order))

    @staticmethod
    def _term_pattern(term: str) -> str:
        """Each letter may repeat or be separated by punctuation ("s.h.i.t")."""
        words = []
        for word in term.split():
            parts, previous = [], ""
            for char in word:
                if char == previous:
                    # A doubled letter in the term needs at least two in the text.
                    parts[-1] = parts[-1].replace("+", "{2,}")
                else:
                    parts.append(re.escape(char) + "+")
                previous = char
            words.append(r"[.\-_*~'`]{0,2}".join(parts))
        return r"[\s.\-_,]+".join(words)

    def _find(self, folded: str):
        if self._pattern is None:
            return
        position = 0
        while match := self._pattern.search(folded, position):
            start, end = match.span()
            before = folded[start - 1] if start else " "
            after = folded[end] if end < len(folded) else " "
            if _is_wordish(before) or _is_wordish(after):
                # The longest term failed the word test; a shorter one may still fit here.
                hit = self._at(folded, start) if not _is_wordish(before) else None
                if hit is None:
                    position = start + 1
                    continue
                end, term = hit
            else:
                term = self._order[match.lastindex - 1]
            yield start, end, self._rules[term]
            position = end

    def _at(self, folded: str, start: int):
        for term in self._order:
            if term[0] != folded[start]:
                continue
            match = re.compile(self._term_pattern(term)).match(folded, start)
            if match and (match.end() == len(folded) or not _is_wordish(folded[match.end()])):
                return match.end(), term
        return None

    def check(self, text: str) -> Result:
        folded, index = _normalise(text)
        # Second pass reads digits/symbols as letters; third joins "f u c k" style spelling.
        variants = [(folded, index), (folded.translate(_LOOKALIKES), index)]
        joined = variants[1][0]
        for run in re.finditer(r"(?<![^\W_])[^\W_]([ .\-_*])(?:[^\W_]\1)+[^\W_](?![^\W_])", joined):
            keep = [i for i in range(*run.span()) if joined[i].isalnum()]
            for letters in (keep, keep[1:]):  # "a f u c k": the first letter may be its own word
                variants.append(("".join(joined[i] for i in letters), [index[i] for i in letters]))

        matches: list[Match] = []
        for variant, positions in variants:
            for start, end, rule in self._find(variant):
                a, b = positions[start], positions[end - 1] + 1
                while b < len(text) and unicodedata.combining(text[b]):
                    b += 1
                if not any(a < m.end and m.start < b for m in matches):
                    matches.append(Match(rule.term, rule.category, rule.severe, a, b, rule))
        matches.sort(key=lambda m: m.start)
        if not matches:
            return Result(text, text, [], False)
        blocked = any(m.rule.action == "block" or (m.severe and self.block_severe) for m in matches)
        return Result(text, self._clean(text, matches), matches, blocked)

    def _clean(self, text: str, matches: list[Match]) -> str:
        out, position, removed = [], 0, False
        for m in matches:
            out.append(text[position:m.start])
            action = m.rule.action if m.rule.action not in ("", "block") else self.mode
            if action == "replace":
                out.append(m.rule.replacement)
            elif action == "remove":
                removed = True
            elif len(self.replacement) == 1:
                out.append("".join(c if c.isspace() else self.replacement for c in text[m.start:m.end]))
            else:
                out.append(self.replacement)
            position = m.end
        out.append(text[position:])
        cleaned = "".join(out)
        if removed:
            cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
            cleaned = re.sub(r"[ \t]+([,.;:!?])", r"\1", cleaned).strip()
        return cleaned
