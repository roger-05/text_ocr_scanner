from __future__ import annotations

import importlib.util
import re
import unicodedata

from ocr_nlp import is_han

# --------------------------------------------------------------------------------------------------------------
# accent folding for Latin-script languages (German, French)
# --------------------------------------------------------------------------------------------------------------

_SPECIAL = str.maketrans({"\u00df": "ss", "\u1e9e": "ss", "\u00e6": "ae", "\u00c6": "ae", "\u0153": "oe", "\u0152": "oe",
                          "\u00f8": "o", "\u00d8": "o", "\u0111": "d", "\u0110": "d", "\u0142": "l", "\u0141": "l",
                          "\u0131": "i", "\u2019": "'", "\u2018": "'"})
_UMLAUT = str.maketrans({"\u00e4": "ae", "\u00f6": "oe", "\u00fc": "ue", "\u00c4": "ae", "\u00d6": "oe", "\u00dc": "ue"})


def fold_latin(text: str) -> str:
    """'Café' -> 'cafe', 'Straße' -> 'strasse', 'Häuser' -> 'hauser', 'cœur' -> 'coeur'. Lower case, no accents."""
    s = unicodedata.normalize("NFKD", (text or "").lower().translate(_SPECIAL))
    return "".join(c for c in s if not unicodedata.combining(c)).strip()


def german_digraphs(text: str) -> str:
    """'Häuser' -> 'haeuser', 'Fuß' -> 'fuss': how German is typed on a keyboard without umlauts."""
    return fold_latin((text or "").lower().translate(_UMLAUT))


def latin_index_forms(text: str, lang_id: str) -> list:
    """[(form, role)] that make `text` findable. role 0 = as written / lower case, role 1 = accent-folded."""
    t = (text or "").strip()
    out, seen = [], set()

    def add(form: str, role: int):
        if form and (form, role) not in seen:
            seen.add((form, role))
            out.append((form, role))

    add(t, 0)
    add(t.lower(), 0)
    add(fold_latin(t), 1)
    if lang_id == "de":
        add(german_digraphs(t), 1)
    return out


def latin_query_variants(q: str, lang_id: str) -> list:
    """Every spelling of a typed query that may be in the index, most exact first."""
    q = (q or "").strip()
    out = []
    for v in (q, q.lower(), fold_latin(q), german_digraphs(q) if lang_id == "de" else ""):
        if v and v not in out:
            out.append(v)
    return out


WORD_RE = re.compile(r"[^\W\d_]+(?:['\u2019\-][^\W\d_]+)*", re.UNICODE)


def latin_tokens(text: str) -> list:
    """Words of a selection in reading order: 'Das Haus, l'école' -> ['Das', 'Haus', "l'école"]."""
    return [m.group(0).replace("\u2019", "'") for m in WORD_RE.finditer(text or "")]


# --------------------------------------------------------------------------------------------------------------
# pinyin
# --------------------------------------------------------------------------------------------------------------

_TONE_MARKS = {"a": "\u0101\u00e1\u01ce\u00e0", "e": "\u0113\u00e9\u011b\u00e8", "i": "\u012b\u00ed\u01d0\u00ec",
               "o": "\u014d\u00f3\u01d2\u00f2", "u": "\u016b\u00fa\u01d4\u00f9", "\u00fc": "\u01d6\u01d8\u01da\u01dc"}
_SYLLABLE = re.compile(r"^([A-Za-z\u00fc\u00dc:]+?)([1-5])?$")
_PINYIN_QUERY = re.compile(r"^[a-z\u00fc:'\u2019\-\s1-5"
                           r"\u0101\u00e1\u01ce\u00e0\u0113\u00e9\u011b\u00e8\u012b\u00ed\u01d0\u00ec\u014d\u00f3\u01d2\u00f2"
                           r"\u016b\u00fa\u01d4\u00f9\u01d6\u01d8\u01da\u01dc]+$", re.I)
_MARKED_CHARS = set("".join(_TONE_MARKS.values()))


def _mark_syllable(base: str, tone: int) -> str:
    if tone not in (1, 2, 3, 4):
        return base
    low = base.lower()
    idx = next((i for i, c in enumerate(low) if c in "ae"), -1)          # a and e always carry the mark
    if idx < 0:
        idx = low.find("ou")                                              # ou: the o
    if idx < 0:
        idx = next((i for i in range(len(low) - 1, -1, -1) if low[i] in "aeiou\u00fc"), -1)    # else the last vowel
    if idx < 0:
        return base
    marked = _TONE_MARKS[low[idx]][tone - 1]
    return base[:idx] + (marked.upper() if base[idx].isupper() else marked) + base[idx + 1:]


def pinyin_marks(text: str) -> str:
    """CC-CEDICT pinyin to tone marks: 'ni3 hao3' -> 'nǐ hǎo', 'nu:3' -> 'nǚ', 'r5' -> 'r'. Other text is kept."""
    out = []
    for tok in (text or "").split():
        m = _SYLLABLE.match(tok)
        if not m:
            out.append(tok)
            continue
        base = m.group(1).replace("u:", "\u00fc").replace("U:", "\u00dc")
        out.append(_mark_syllable(base, int(m.group(2)) if m.group(2) else 0))
    return " ".join(out)


def pinyin_numbered(text: str) -> str:
    """'ni3 hao3' kept, 'nu:3' -> 'nv3': lower case, u-umlaut written v, one space between syllables."""
    return " ".join(t for t in (text or "").lower().replace("u:", "v").replace("\u00fc", "v").split())


def pinyin_toneless(text: str) -> str:
    return re.sub(r"[1-5]", "", pinyin_numbered(text))


def pinyin_forms(text: str) -> list:
    """The three spellings a pinyin reading is indexed under, without spaces: toneless, numbered, tone marks."""
    num = pinyin_numbered(text)
    forms = [num.replace(" ", "").replace("'", ""), None, pinyin_marks(text).lower().replace(" ", "")]
    forms[0], forms[1] = re.sub(r"[1-5]", "", forms[0]), forms[0]
    out = []
    for f in forms:
        if f and f not in out:
            out.append(f)
    return out


def pinyin_sort_key(text: str) -> str:
    """Alphabetical order of pinyin: syllable by syllable, then by tone ('ma1' < 'ma2' < 'mai1')."""
    return pinyin_numbered(text)


def looks_like_pinyin(q: str) -> bool:
    """True for typed pinyin: letters, tone numbers, tone marks, spaces, apostrophes ('nihao', 'ni3 hao3', 'nǐ hǎo')."""
    return bool(q) and bool(_PINYIN_QUERY.match(q.strip())) and not any(is_han(c) for c in q)


def pinyin_query_variants(q: str) -> list:
    """What to look for in the index for a typed pinyin query (spaces and apostrophes are ignored)."""
    s = (q or "").strip().lower().replace("\u2019", "'")
    compact = re.sub(r"[\s'\-]+", "", s).replace("u:", "v").replace("\u00fc", "v")
    out = []
    if any(c in _MARKED_CHARS for c in s):                                # typed with tone marks: nǐhǎo
        out.append(re.sub(r"[\s'\-]+", "", s))
        plain = "".join(unicodedata.normalize("NFD", c)[0] if c in _MARKED_CHARS else c for c in compact)
        out.append(plain.replace("\u00fc", "v"))                         # ... also its toneless spelling
    else:
        out.append(compact)                                               # nihao / ni3hao3 / nv3
    seen = []
    for v in out:
        if v and v not in seen:
            seen.append(v)
    return seen


_CEDICT_XREF = re.compile(r"([^\s\[\]|/,;()]+)\|([^\s\[\]|/,;()]+)\[([^\]]+)\]")
_CEDICT_REF1 = re.compile(r"([^\s\[\]|/,;()]+)\[([^\]]+)\]")


def tidy_cedict_gloss(gloss: str) -> str:
    """'see 傳統|传统[chuan2 tong3]' -> 'see 传统 (chuán tǒng)': cross references made readable."""
    g = _CEDICT_XREF.sub(lambda m: f"{m.group(2)} ({pinyin_marks(m.group(3))})", gloss)
    return _CEDICT_REF1.sub(lambda m: f"{m.group(1)} ({pinyin_marks(m.group(2))})", g)


# --------------------------------------------------------------------------------------------------------------
# optional word splitters (never required)
# --------------------------------------------------------------------------------------------------------------

def _have(module: str) -> bool:
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


class JiebaSegmenter:
    """Chinese word splitting with jieba (pip install jieba). tokenize() -> list of words."""

    def __init__(self):
        import jieba
        self._jieba = jieba

    def tokenize(self, text: str) -> list:
        return [w for w in self._jieba.cut(text, cut_all=False) if w and not w.isspace()]


class SimplemmaLemmatizer:
    """German / French dictionary forms with simplemma (pip install simplemma). lemma(word) -> str."""

    def __init__(self, lang_id: str):
        import simplemma
        self._simplemma, self._lang = simplemma, lang_id

    def lemma(self, word: str) -> str:
        try:
            return self._simplemma.lemmatize(word, lang=self._lang) or word
        except Exception:  # noqa: BLE001  a lemmatizer problem must not break a lookup
            return word


def optional_helper(lang_id: str):
    """A jieba segmenter (zh) or simplemma lemmatizer (de, fr) when the package is installed, else None."""
    try:
        if lang_id == "zh" and _have("jieba"):
            return JiebaSegmenter()
        if lang_id in ("de", "fr") and _have("simplemma"):
            return SimplemmaLemmatizer(lang_id)
    except Exception:  # noqa: BLE001  a broken optional dependency must not break lookups
        return None
    return None
