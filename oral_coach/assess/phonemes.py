"""G2P with espeak-ng (en-us) and phone inventories.

The acoustic model (``facebook/wav2vec2-*-espeak-cv-ft``) was trained on transcripts
phonemized by ``phonemizer`` + espeak-ng, so we produce the expected phones with exactly
that tool: same symbols, same splitting of diphthongs and r-colored vowels.

espeak-ng comes from ``espeakng-loader`` (bundled shared library + data) which
``kokoro-onnx`` already installs for the Coach TTS, so nothing new is needed on Colab.
espeak-ng and phonemizer are GPL-3.0, which is why this repository is GPL-3.0 too.

Words are phonemized one by one (cached): we lose cross-word effects such as "the" ->
/ðiː/ before a vowel, but every expected phone maps to exactly one written word.
"""

from __future__ import annotations

import re
import threading
from functools import lru_cache
from typing import Callable, Sequence

# Phones espeak-ng en-us emits (phonemizer separator " "), as they appear in the
# wav2vec2-espeak vocabularies. Competitor set for GOP = this list ∩ model vocab.
EN_US_PHONES: tuple[str, ...] = (
    # consonants
    "p", "b", "t", "d", "k", "ɡ", "f", "v", "θ", "ð", "s", "z", "ʃ", "ʒ", "h",
    "m", "n", "ŋ", "l", "ɹ", "w", "j", "tʃ", "dʒ", "ɾ", "ʔ", "n̩",
    # vowels / diphthongs / r-colored
    "ə", "ɐ", "ɪ", "i", "iː", "ɛ", "æ", "ʌ", "ʊ", "uː", "ɑː", "ɔː", "ɔ", "ɜː", "ɚ", "ᵻ",
    "oʊ", "eɪ", "aɪ", "aʊ", "ɔɪ", "əl", "ɑːɹ", "ɔːɹ", "oːɹ", "ɛɹ", "ɪɹ", "ʊɹ", "aɪɚ", "aɪə", "iə",
)

VOWELS = frozenset(
    {"ə", "ɐ", "ɪ", "i", "iː", "ɛ", "æ", "ʌ", "ʊ", "uː", "ɑː", "ɔː", "ɔ", "ɜː", "ɚ", "ᵻ", "oʊ", "eɪ",
     "aɪ", "aʊ", "ɔɪ", "əl", "ɑːɹ", "ɔːɹ", "oːɹ", "ɛɹ", "ɪɹ", "ʊɹ", "aɪɚ", "aɪə", "iə", "n̩"}
)

# ARPAbet (speechocean762 / CMUdict, stress stripped) -> closest espeak en-us phone(s).
# Used only to line up the benchmark's human phone labels with our phones.
ARPABET_TO_IPA: dict[str, tuple[str, ...]] = {
    "AA": ("ɑː",), "AE": ("æ",), "AH": ("ʌ", "ə", "ɐ"), "AO": ("ɔː", "ɔ"), "AW": ("aʊ",),
    "AY": ("aɪ",), "EH": ("ɛ",), "ER": ("ɜː", "ɚ"), "EY": ("eɪ",), "IH": ("ɪ", "ᵻ", "i"),
    "IY": ("iː", "i"), "OW": ("oʊ",), "OY": ("ɔɪ",), "UH": ("ʊ",), "UW": ("uː",),
    "B": ("b",), "CH": ("tʃ",), "D": ("d", "ɾ"), "DH": ("ð",), "F": ("f",), "G": ("ɡ",),
    "HH": ("h",), "JH": ("dʒ",), "K": ("k",), "L": ("l", "əl"), "M": ("m",), "N": ("n", "n̩"),
    "NG": ("ŋ",), "P": ("p",), "R": ("ɹ",), "S": ("s",), "SH": ("ʃ",), "T": ("t", "ɾ", "ʔ"),
    "TH": ("θ",), "V": ("v",), "W": ("w",), "Y": ("j",), "Z": ("z",), "ZH": ("ʒ",),
}

_WORD_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9'\-\.]*")


def split_words(text: str) -> list[str]:
    """Written words of a sentence (keeps apostrophes / hyphens / digits)."""
    return [w.strip(".-'") or w for w in _WORD_RE.findall(text or "") if w.strip(".-'")]


def arpabet_base(phone: str) -> str:
    return re.sub(r"\d", "", (phone or "").upper()).strip()


def phones_match_arpabet(ipa: str, arpabet: str) -> bool:
    return ipa in ARPABET_TO_IPA.get(arpabet_base(arpabet), ())


class EspeakG2P:
    """Thread-safe, cached ``word -> [phones]`` using phonemizer + espeak-ng."""

    def __init__(self, language: str = "en-us", phonemize_fn: Callable[[list[str]], list[str]] | None = None) -> None:
        self.language = language
        self._lock = threading.Lock()
        self._backend = None
        self._phonemize_fn = phonemize_fn
        self._cache: dict[str, tuple[str, ...]] = {}

    @property
    def name(self) -> str:
        return f"espeak-ng {self.language} (phonemizer)"

    def _ensure_backend(self) -> None:
        if self._phonemize_fn is not None or self._backend is not None:
            return
        try:  # same loader kokoro-onnx uses: bundled libespeak-ng + data
            import espeakng_loader  # type: ignore[import-not-found]
            from phonemizer.backend.espeak.wrapper import EspeakWrapper  # type: ignore[import-not-found]

            EspeakWrapper.set_library(espeakng_loader.get_library_path())
            if hasattr(EspeakWrapper, "set_data_path"):
                EspeakWrapper.set_data_path(espeakng_loader.get_data_path())
        except ImportError:
            pass  # fall back to a system espeak-ng
        from phonemizer.backend import EspeakBackend  # type: ignore[import-not-found]

        self._backend = EspeakBackend(self.language, with_stress=False, language_switch="remove-flags")

    def _run(self, words: list[str]) -> list[str]:
        if self._phonemize_fn is not None:
            return self._phonemize_fn(words)
        from phonemizer.separator import Separator  # type: ignore[import-not-found]

        return self._backend.phonemize(words, separator=Separator(phone=" ", word="|", syllable=""), strip=True)

    def phonemize_words(self, words: Sequence[str]) -> list[tuple[str, ...]]:
        keys = [w.lower() for w in words]
        missing = sorted({k for k in keys if k not in self._cache})
        if missing:
            with self._lock:
                self._ensure_backend()
                outs = self._run(list(missing))
            for k, out in zip(missing, outs):
                phones = tuple(p for p in re.split(r"[\s|]+", out or "") if p)
                self._cache[k] = phones
        return [self._cache[k] for k in keys]


@lru_cache(maxsize=4)
def default_g2p(language: str = "en-us") -> EspeakG2P:
    return EspeakG2P(language)


# Pronunciation variants that must not be marked wrong. Connected speech flaps /t d/,
# reduces vowels and many good speakers are non-rhotic (British-like) or have the
# cot-caught merger. ``accepted_variants(phone)`` always contains ``phone`` itself.
_VARIANT_GROUPS: tuple[frozenset[str], ...] = (
    frozenset({"ə", "ɐ", "ʌ"}),
    frozenset({"ɪ", "ᵻ", "i"}),
    frozenset({"iː", "i"}),
    frozenset({"ɑː", "ɔ", "ɔː"}),
    frozenset({"ɚ", "ɜː", "ə"}),
    frozenset({"əl", "l"}),
    frozenset({"n̩", "n"}),
    frozenset({"ɑːɹ", "ɑː"}),
    frozenset({"ɔːɹ", "oːɹ", "ɔː"}),
    frozenset({"ɛɹ", "ɛ"}),
    frozenset({"ɪɹ", "iə", "ɪ"}),
    frozenset({"ʊɹ", "ʊ"}),
    frozenset({"aɪɚ", "aɪə"}),
    frozenset({"uː", "u"}),
)
_DIRECTED_VARIANTS: dict[str, frozenset[str]] = {
    # flapping / glottal stop are fine where espeak gives a plain t / d and vice versa
    "t": frozenset({"ɾ", "ʔ"}),
    "d": frozenset({"ɾ"}),
    "ɾ": frozenset({"t", "d"}),
    "ʔ": frozenset({"t"}),
}
# Function words are usually reduced in connected speech: any vowel may become a schwa.
FUNCTION_WORDS = frozenset(
    {"a", "an", "the", "to", "of", "for", "and", "but", "or", "at", "as", "can", "could", "would", "should",
     "from", "was", "were", "you", "your", "her", "his", "them", "than", "that", "some", "do", "does", "has",
     "have", "had", "are", "am", "is", "be", "been", "by", "into", "on", "in", "with", "there", "we", "he",
     "she", "me", "my", "our", "us", "just", "so"}
)
REDUCED_VOWELS = frozenset({"ə", "ɐ", "ɪ", "ᵻ", "ʊ", "ɚ"})


def accepted_variants(phone: str, *, word: str = "") -> frozenset[str]:
    out = {phone}
    for group in _VARIANT_GROUPS:
        if phone in group:
            out |= group
    out |= _DIRECTED_VARIANTS.get(phone, frozenset())
    if word.lower().strip(".,'") in FUNCTION_WORDS and phone in VOWELS:
        out |= REDUCED_VOWELS
    return frozenset(out)
