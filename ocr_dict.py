from __future__ import annotations
import argparse
import bz2
import csv
import gzip
import hashlib
import html
import http.client
import io
import itertools
import json
import math
import os
import re
import shutil
import sqlite3
import sys
import threading
import time
import urllib.request
import xml.etree.ElementTree as ET
import zlib
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import NamedTuple

from ocr_dict_text import (
    fold_latin, german_digraphs, latin_index_forms, latin_query_variants, latin_tokens, looks_like_pinyin, optional_helper,
    pinyin_forms, pinyin_marks, pinyin_query_variants, pinyin_sort_key, tidy_cedict_gloss,
)
from ocr_nlp import is_han, is_kana, kata_to_hira, optional_tokenizer

SCHEMA_VERSION = 3
KINDS = ("vocab", "grammar", "kanji")
KIND_LABELS = {"vocab": "Vocab", "grammar": "Grammar", "kanji": "Kanji", "phrase": "Phrases", "hanzi": "Hanzi"}
PAGE_SIZE = 50
NOTE_SLOTS = (1, 2)
RECENTS_KEPT = 100
SENTENCE_CAP = 400                 # most example sentences collected for one entry
PROJECT_DIR = Path(__file__).resolve().parent
SEED_FILE = PROJECT_DIR / "data" / "seed_ja.json"
GRAMMAR_FILE = PROJECT_DIR / "data" / "grammar_jlpt.csv"
COMMON_ZH_KINDS = ("vocab", "hanzi")
JLPT_ORDER = ("N5", "N4", "N3", "N2", "N1")                  # easiest first; a grammar entry's rank is its position here
JLPT_RANK = {lv: i for i, lv in enumerate(JLPT_ORDER)}
_END = "\U0010ffff"                # sorts after every character: text >= q AND text < q + _END is a prefix match

# --------------------------------------------------------------------------------------------------------------
# languages and sources
# --------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class SourceSpec:
    key: str
    label: str
    url: str
    license: str
    filenames: tuple          # accepted file names in the source folder, best first
    group: str                # sources of one group are imported together: "jmdict", "kanjidic", "tatoeba", ...
    hint: str = ""
    fmt: str = ""             # jmdict | kanjidic | tatoeba | links | cedict | wikt | freq  (how the file is checked and read)
    code: str = ""            # Tatoeba language code, or the Wiktionary language code
    asset: str = ""           # file name in the source folder and in the mirror, when it is not the last part of url
    fallback_urls: tuple = ()  # tried after `url`
    transform: str = ""       # "wikt": the download is streamed, cut down to what the dictionary needs, and gzipped

    @property
    def asset_name(self) -> str:
        return self.asset or self.url.rsplit("/", 1)[-1]


@dataclass(frozen=True, eq=False)
class LanguageSpec:
    id: str
    name: str
    db_name: str
    kinds: tuple
    sources: tuple
    groups: tuple             # (group, what it provides) in display order
    script: str = "ja"        # ja | zh | latin: decides how text is searched, sorted and looked up
    count_parts: tuple = (("vocab", "words"), ("kanji", "kanji"), ("grammar", "grammar points"))
    optional_groups: tuple = ()          # a missing optional group does not make the dictionary "partial"
    tatoeba_keys: tuple = ("tatoeba_jpn", "tatoeba_eng", "tatoeba_links")      # sentences, English, links
    fts: str = "trigram"      # tokenizer of the example sentence index
    common_kinds: tuple = ("vocab",)     # kinds that have a "Common only" filter
    common_top: int = 0       # frequency-list words that count as common (0 = the language has no frequency list)
    seed_file: str = ""       # file name in data/ of the built-in sample
    placeholder: str = ""
    row_label: str = "row"

    @property
    def flag(self) -> str:
        return f" --lang {self.id}"


def _tatoeba(code: str, label: str) -> tuple:
    base = f"https://downloads.tatoeba.org/exports/per_language/{code}/"
    lic = "CC BY 2.0 FR, Tatoeba contributors"
    return (
        SourceSpec(f"tatoeba_{code}", f"Tatoeba {label} sentences", f"{base}{code}_sentences.tsv.bz2", lic,
                   (f"{code}_sentences.tsv", f"{code}_sentences.tsv.bz2", f"{code}_sentences.tsv.gz"), "tatoeba",
                   fmt="tatoeba", code=code),
        SourceSpec(f"tatoeba_links_{code}", f"Tatoeba {label}-English links", f"{base}{code}-eng_links.tsv.bz2", lic,
                   (f"{code}-eng_links.tsv", f"{code}-eng_links.tsv.bz2", f"{code}-eng_links.tsv.gz"), "tatoeba",
                   fmt="links", code=code),
    )


TATOEBA_ENG = SourceSpec("tatoeba_eng", "Tatoeba English sentences",
                         "https://downloads.tatoeba.org/exports/per_language/eng/eng_sentences.tsv.bz2",
                         "CC BY 2.0 FR, Tatoeba contributors",
                         ("eng_sentences.tsv", "eng_sentences.tsv.bz2", "eng_sentences.tsv.gz"), "tatoeba",
                         fmt="tatoeba", code="eng")

JAPANESE = LanguageSpec(
    id="ja", name="Japanese", db_name="dictionary.sqlite3", kinds=KINDS,
    sources=(
        SourceSpec("jmdict", "JMdict (English glosses)", "http://ftp.edrdg.org/pub/Nihongo/JMdict_e.gz",
                   "CC BY-SA 4.0, EDRDG", ("JMdict_e.gz", "JMdict_e", "JMdict_e.xml", "JMdict_e.xml.gz"), "jmdict",
                   fmt="jmdict"),
        SourceSpec("kanjidic", "KANJIDIC2", "http://www.edrdg.org/kanjidic/kanjidic2.xml.gz",
                   "CC BY-SA 4.0, EDRDG", ("kanjidic2.xml.gz", "kanjidic2.xml"), "kanjidic", fmt="kanjidic"),
        SourceSpec("tatoeba_jpn", "Tatoeba Japanese sentences",
                   "https://downloads.tatoeba.org/exports/per_language/jpn/jpn_sentences.tsv.bz2",
                   "CC BY 2.0 FR, Tatoeba contributors",
                   ("jpn_sentences.tsv", "jpn_sentences.tsv.bz2", "jpn_sentences.tsv.gz"), "tatoeba", fmt="tatoeba", code="jpn"),
        TATOEBA_ENG,
        SourceSpec("tatoeba_links", "Tatoeba Japanese-English links",
                   "https://downloads.tatoeba.org/exports/per_language/jpn/jpn-eng_links.tsv.bz2",
                   "CC BY 2.0 FR, Tatoeba contributors",
                   ("jpn-eng_links.tsv", "jpn-eng_links.tsv.bz2", "jpn-eng_links.tsv.gz"), "tatoeba", fmt="links", code="jpn"),
    ),
    groups=(("jmdict", "vocabulary and meanings"), ("kanjidic", "kanji"), ("tatoeba", "example sentences")),
    seed_file="seed_ja.json",
)

_FREQ_URL = "https://raw.githubusercontent.com/hermitdave/FrequencyWords/master/content/2018/{c}/{c}_50k.txt"
_FREQ_LIC = "CC BY-SA 4.0, hermitdave/FrequencyWords (OpenSubtitles 2018)"
_KAIKKI = "https://kaikki.org/dictionary/"
_WIKT_LIC = "CC BY-SA 4.0 and GFDL, Wiktionary contributors (extracted by Wiktextract / kaikki.org)"
KAIKKI_RAW = _KAIKKI + "raw-wiktextract-data.jsonl.gz"


def _wikt(code: str, label: str) -> SourceSpec:
    return SourceSpec(f"wikt_{code}", f"Wiktionary {label} (English glosses)", f"{_KAIKKI}{label}/kaikki.org-dictionary-{label}.jsonl",
                      _WIKT_LIC, (f"wikt-{code}.jsonl.gz", f"wikt-{code}.jsonl"), "wikt", fmt="wikt", code=code,
                      asset=f"wikt-{code}.jsonl.gz", fallback_urls=(KAIKKI_RAW,), transform="wikt")


def _freq(code: str, name: str, label: str) -> SourceSpec:
    fname = f"{name}_50k.txt"
    return SourceSpec(f"freq_{code}", f"{label} word frequency list", _FREQ_URL.format(c=name), _FREQ_LIC,
                      (fname,), "freq", fmt="freq", code=code)


CHINESE = LanguageSpec(
    id="zh", name="Chinese", db_name="dictionary_zh.sqlite3", kinds=("vocab", "hanzi"),
    sources=(
        SourceSpec("cedict", "CC-CEDICT", "https://www.mdbg.net/chinese/export/cedict/cedict_1_0_ts_utf-8_mdbg.txt.gz",
                   "CC BY-SA 4.0, CC-CEDICT contributors",
                   ("cedict_1_0_ts_utf-8_mdbg.txt.gz", "cedict_ts.u8", "cedict_1_0_ts_utf-8_mdbg.txt", "cedict_ts.u8.gz"),
                   "cedict", fmt="cedict"),
        *(lambda t: (t[0], TATOEBA_ENG, t[1]))(_tatoeba("cmn", "Mandarin")),
        _freq("zh", "zh_cn", "Chinese"),
    ),
    groups=(("cedict", "vocabulary and meanings"), ("tatoeba", "example sentences"), ("freq", "common-word marking")),
    script="zh", count_parts=(("vocab", "words"), ("hanzi", "characters")), optional_groups=("freq",),
    tatoeba_keys=("tatoeba_cmn", "tatoeba_eng", "tatoeba_links_cmn"), common_kinds=("vocab", "hanzi"), common_top=6000,
    seed_file="seed_zh.json", row_label="pinyin",
    placeholder="Search words: \u4f60\u597d, n\u01d0 h\u01ceo, ni3hao3, nihao or English",
)


def _european(lid: str, name: str, tcode: str, wname: str, seed: str, ph: str) -> LanguageSpec:
    t = _tatoeba(tcode, name)
    return LanguageSpec(
        id=lid, name=name, db_name=f"dictionary_{lid}.sqlite3", kinds=("vocab", "phrase"),
        sources=(_wikt(lid, wname), t[0], TATOEBA_ENG, t[1], _freq(lid, lid, name)),
        groups=(("wikt", "vocabulary and meanings"), ("tatoeba", "example sentences"), ("freq", "common-word marking")),
        script="latin", count_parts=(("vocab", "words"), ("phrase", "phrases")), optional_groups=("freq",),
        tatoeba_keys=(f"tatoeba_{tcode}", "tatoeba_eng", f"tatoeba_links_{tcode}"), fts="unicode61", common_top=8000,
        seed_file=seed, placeholder=ph, row_label="letter")


GERMAN = _european("de", "German", "deu", "German", "seed_de.json",
                   "Search words: Haus, H\u00e4user, gehen, ging, fuer (= f\u00fcr) or English")
FRENCH = _european("fr", "French", "fra", "French", "seed_fr.json",
                   "Search words: maison, \u00e9cole, ecole, mangeons or English")
LANGUAGES = {JAPANESE.id: JAPANESE, CHINESE.id: CHINESE, GERMAN.id: GERMAN, FRENCH.id: FRENCH}
DEFAULT_LANGUAGE = JAPANESE.id
SOURCES = {s.key: s for lang in LANGUAGES.values() for s in lang.sources}        # every source file, by key


def source_dir() -> Path:
    """Where downloaded source files are looked for: $OCR_SCANNER_DICT_DIR, else <project>/data/dictionary."""
    env = os.environ.get("OCR_SCANNER_DICT_DIR", "").strip()
    return Path(env).expanduser() if env else PROJECT_DIR / "data" / "dictionary"


def find_sources(lang: LanguageSpec = JAPANESE, directory: Path | None = None) -> dict:
    """{source key: Path or None}: the downloaded files found in the source folder."""
    directory = Path(directory) if directory else source_dir()
    out = {}
    for s in lang.sources:
        out[s.key] = next((directory / n for n in s.filenames if (directory / n).is_file()), None)
    return out


def default_paths(lang: LanguageSpec = JAPANESE):
    """(dictionary file, user file). $OCR_SCANNER_DICT_DB overrides the Japanese file ($OCR_SCANNER_DICT_DB_ZH, _DE, _FR the others)."""
    from ocr_core import config_dir
    base = config_dir()
    env = os.environ.get("OCR_SCANNER_DICT_DB" + ("" if lang.id == "ja" else f"_{lang.id.upper()}"), "").strip()
    db = Path(env).expanduser() if env else base / lang.db_name
    user = "dictionary_user.sqlite3" if lang.id == "ja" else f"dictionary_user_{lang.id}.sqlite3"     # notes and recents per language
    return db, base / user


# --------------------------------------------------------------------------------------------------------------
# schema
# --------------------------------------------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS entries (
    id             INTEGER PRIMARY KEY,
    kind           TEXT NOT NULL,                 -- vocab | grammar | kanji
    level          INTEGER NOT NULL DEFAULT 0,    -- legacy (old JLPT column): kept so old files stay readable, never used
    headword       TEXT NOT NULL,
    key            TEXT NOT NULL,
    reading        TEXT NOT NULL DEFAULT '',
    meaning        TEXT NOT NULL DEFAULT '',      -- all senses, for display
    extra          TEXT NOT NULL DEFAULT '{}',    -- JSON: senses, kanji forms, kana forms, pos, on/kun readings ...
    rank           INTEGER NOT NULL DEFAULT 1,    -- 0 = common word, listed first
    freq           INTEGER NOT NULL DEFAULT 99,   -- JMdict nfNN frequency band, 99 = none
    sort_key       TEXT NOT NULL DEFAULT '',      -- reading in hiragana: alphabetical order
    search_meaning TEXT NOT NULL DEFAULT ''       -- ';gloss;gloss;' lower case, for English search
);
CREATE TABLE IF NOT EXISTS forms (                -- every way to write / read an entry, for exact and prefix search
    entry_id INTEGER NOT NULL,
    text     TEXT NOT NULL,
    role     INTEGER NOT NULL,                    -- 0 = written form (headword), 1 = reading, 2 = romaji (grammar only, found last)
    PRIMARY KEY (text, role, entry_id)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS sentences (id INTEGER PRIMARY KEY, ja TEXT NOT NULL, en TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

INDEXES = """
CREATE INDEX IF NOT EXISTS ix_entries_browse ON entries(kind, sort_key, headword, id);
CREATE INDEX IF NOT EXISTS ix_entries_common ON entries(kind, rank, sort_key, headword, id);
CREATE INDEX IF NOT EXISTS ix_forms_entry ON forms(entry_id);
CREATE UNIQUE INDEX IF NOT EXISTS ux_sentences_pair ON sentences(ja, en);
"""

USER_SCHEMA = """
CREATE TABLE IF NOT EXISTS notes (
    kind TEXT NOT NULL, headword TEXT NOT NULL, reading TEXT NOT NULL DEFAULT '', slot INTEGER NOT NULL,
    value TEXT NOT NULL, PRIMARY KEY (kind, headword, reading, slot)
);
CREATE TABLE IF NOT EXISTS recents (
    kind TEXT NOT NULL, headword TEXT NOT NULL, reading TEXT NOT NULL DEFAULT '', ts REAL NOT NULL,
    PRIMARY KEY (kind, headword, reading)
);
"""
USER_SCHEMA_VERSION = 2


class DictionaryError(Exception):
    """The dictionary file cannot be used. The message is meant to be shown as is."""


# --------------------------------------------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------------------------------------------

POS_NAMES = {
    "n": "noun", "n-adv": "adverbial noun", "n-suf": "noun (suffix)", "n-pref": "noun (prefix)", "n-t": "temporal noun",
    "pn": "pronoun", "adj-i": "i-adjective", "adj-na": "na-adjective", "adj-no": "no-adjective", "adj-f": "prenominal",
    "adj-pn": "pre-noun adjectival", "adv": "adverb", "adv-to": "adverb (to)", "aux": "auxiliary", "aux-v": "auxiliary verb",
    "aux-adj": "auxiliary adjective", "conj": "conjunction", "cop": "copula", "ctr": "counter", "exp": "expression",
    "int": "interjection", "num": "numeric", "pref": "prefix", "suf": "suffix", "prt": "particle", "vs": "suru verb",
    "vs-i": "suru verb (included)", "vs-s": "suru verb (special)", "v1": "Ichidan verb", "v1-s": "Ichidan verb (kureru)",
    "vk": "kuru verb", "vi": "intransitive verb", "vt": "transitive verb", "v5u": "Godan verb (u)", "v5k": "Godan verb (ku)",
    "v5g": "Godan verb (gu)", "v5s": "Godan verb (su)", "v5t": "Godan verb (tsu)", "v5n": "Godan verb (nu)",
    "v5b": "Godan verb (bu)", "v5m": "Godan verb (mu)", "v5r": "Godan verb (ru)", "v5r-i": "Godan verb (ru, irregular)",
    "v5aru": "Godan verb (-aru)", "v5k-s": "Godan verb (iku/yuku)", "v5u-s": "Godan verb (u, special)",
    "vz": "Ichidan verb (zuru)", "unc": "unclassified",
}
ALPHA_ROWS = (("あ", "\u3041", "\u304b"), ("か", "\u304b", "\u3055"), ("さ", "\u3055", "\u305f"), ("た", "\u305f", "\u306a"),
              ("な", "\u306a", "\u306f"), ("は", "\u306f", "\u307e"), ("ま", "\u307e", "\u3084"), ("や", "\u3084", "\u3089"),
              ("ら", "\u3089", "\u308f"), ("わ", "\u308f", "\u30a0"))
OTHER_ROW = "other"                                    # latin letters, digits, symbols: anything that is not kana
ROW_RANGE = {k: (lo, hi) for k, lo, hi in ALPHA_ROWS}
ROW_KEYS = tuple(k for k, _lo, _hi in ALPHA_ROWS) + (OTHER_ROW,)
LATIN_ROWS = tuple((c.upper(), c, chr(ord(c) + 1)) for c in "abcdefghijklmnopqrstuvwxyz")      # sort keys are folded, lower case


def row_ranges(lang) -> dict:
    """{row key: (low, high)} on the sort key: kana rows for Japanese, letters A-Z for the other languages."""
    return ROW_RANGE if lang.script == "ja" else {k: (lo, hi) for k, lo, hi in LATIN_ROWS}


def other_bounds(lang) -> tuple:
    """Sort keys below the first or from the last bound are 'other' (digits, symbols, another script)."""
    return ("\u3041", "\u30a0") if lang.script == "ja" else ("a", "{")


def row_keys(lang) -> tuple:
    return ROW_KEYS if lang.script == "ja" else tuple(row_ranges(lang)) + (OTHER_ROW,)


def norm_key(headword: str) -> str:
    """'〜ざるを得ない' -> 'ざるを得ない': what is looked for in text. Wave dashes, ellipsis and spaces are dropped."""
    return re.sub(r"[〜~～…\.\s・]", "", headword or "").strip()


_STRIP_EDGES = " \t\r\n\u300c\u300d\u300e\u300f\uff08\uff09()[]{}<>\u201c\u201d\u201e\u2018\u2019\"'\u3001\u3002\uff0c,.\uff01\uff1f!?\uff1a:\uff1b;\u30fb*_`\u300a\u300b\u3010\u3011\u00ab\u00bb\u2026"


def has_japanese(s: str) -> bool:
    return any(is_han(c) or is_kana(c) for c in s)


def has_text_of(s: str, lang) -> bool:
    """Does `s` hold writing of this dictionary's language? (Japanese: kana or kanji; Chinese: hanzi; others: letters)"""
    if lang.script == "ja":
        return has_japanese(s)
    if lang.script == "zh":
        return any(is_han(c) for c in s)
    return any(c.isalpha() for c in s)


def clean_selection(text: str, lang=None) -> str:
    """Selected text from the Capture output or the table preview -> what to look up.

    Table rows look like '| 食べる | たべる | to eat |': a selection that spans cells is reduced to its first cell that
    holds text of the dictionary's language. Newlines, bullet marks and surrounding quotes or punctuation are removed."""
    lang = lang or JAPANESE
    t = (text or "").replace("\u2029", "\n").replace("\u2028", "\n")
    if "|" in t:
        segs = [x.strip() for x in t.split("|") if x.strip()]
        jp = [x for x in segs if has_text_of(x, lang)]
        t = (jp or segs or [""])[0]
    t = " ".join(t.split())
    return t.strip(_STRIP_EDGES)[:200]


def sort_key_for(reading: str, headword: str = "") -> str:
    first = re.split(r"[、,;/]", reading or "")[0].replace(".", "").replace("-", "").strip()
    return kata_to_hira(first or headword or "")


def _gloss_list(extra: dict, meaning: str) -> list:
    senses = extra.get("senses")
    if senses:
        return [g for s in senses for g in s.get("gloss", [])]
    return [g.strip() for g in re.split(r"[;|]", meaning or "") if g.strip()]


def search_meaning_for(extra: dict, meaning: str) -> str:
    glosses = [g.lower().replace(";", ",") for g in _gloss_list(extra, meaning)]
    return ";" + ";".join(glosses) + ";" if glosses else ""


@dataclass
class Entry:
    id: int
    kind: str
    headword: str
    reading: str = ""
    meaning: str = ""
    extra: dict = field(default_factory=dict)
    rank: int = 1
    freq: int = 99
    level: int = 0            # legacy column of old databases. Read, never used.

    @property
    def common(self) -> bool:
        return self.rank == 0

    @property
    def jlpt(self) -> str:
        """'N5' ... 'N1' for grammar points of the JLPT list, otherwise ''."""
        v = str(self.extra.get("jlpt", "")) if self.kind == "grammar" else ""
        return v if v in JLPT_RANK else ""

    @property
    def senses(self) -> list:
        """[{'pos': [...], 'gloss': [...]}]. Old databases and kanji/grammar entries get one sense made from `meaning`."""
        s = self.extra.get("senses")
        if s:
            return s
        pos = [p.strip() for p in str(self.extra.get("pos", "")).split(",") if p.strip()]
        return [{"pos": pos, "gloss": [g.strip() for g in re.split(r"[;|]", self.meaning) if g.strip()]}] if self.meaning else []

    @property
    def readings(self) -> list:
        return list(self.extra.get("kana") or ([self.reading] if self.reading else []))

    @property
    def written_forms(self) -> list:
        return list(self.extra.get("kanji") or [self.headword])

    def short_meaning(self, limit: int = 90) -> str:
        lead = f"{self.jlpt} \u00b7 " if self.jlpt else ""
        senses = self.senses
        if not senses:
            return lead + self.meaning[:limit]
        text = "; ".join(senses[0].get("gloss", [])) or self.meaning
        more = len(senses) - 1
        if len(text) > limit:
            text = text[:limit - 1] + "\u2026"
        return lead + (f"{text}  (+{more} more)" if more > 0 else text)


_COLS_E = "e.id, e.kind, e.headword, e.reading, e.meaning, e.extra, e.rank, e.freq, e.level"


def _row_to_entry(r) -> Entry:
    try:
        extra = json.loads(r[5]) if r[5] else {}
    except ValueError:
        extra = {}
    return Entry(id=r[0], kind=r[1], headword=r[2], reading=r[3], meaning=r[4], extra=extra if isinstance(extra, dict) else {},
                 rank=r[6], freq=r[7], level=r[8])


class Sentence(NamedTuple):
    ja: str
    en: str            # one or several English translations, joined with " / "; may be empty


@dataclass
class SentenceResult:
    items: list
    total: int         # distinct Japanese sentences found (at most SENTENCE_CAP)
    capped: bool       # True when there may be more than `total`


# --------------------------------------------------------------------------------------------------------------
# creating and filling a database (used by ocr_dict.py and for the built-in sample)
# --------------------------------------------------------------------------------------------------------------

def create_schema(con: sqlite3.Connection):
    con.executescript(SCHEMA)
    con.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def add_entry(con: sqlite3.Connection, kind: str, headword: str, reading: str = "", meaning: str = "",
              extra: dict | None = None, rank: int = 1, freq: int = 99, forms: list | None = None,
              sort_key: str | None = None, key: str | None = None) -> int:
    """Insert one entry and the forms it can be found by. forms = [(text, role)]; the default is the headword
    (role 0), its normalised key and the reading (role 1, also in hiragana when it is written in katakana)."""
    extra = extra or {}
    cur = con.execute(
        "INSERT INTO entries (kind, headword, key, reading, meaning, extra, rank, freq, sort_key, search_meaning) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (kind, headword, norm_key(headword) if key is None else key, reading or "", meaning or "",
         json.dumps(extra, ensure_ascii=False), int(rank), int(freq),
         sort_key_for(reading, headword) if sort_key is None else sort_key, search_meaning_for(extra, meaning)))
    eid = cur.lastrowid
    if forms is None:
        forms = [(headword, 0), (norm_key(headword), 0)] + [(r, 1) for r in re.split(r"[、,]", reading or "")]
    seen = set()
    for text, role in forms:
        text = (text or "").strip()
        variants = [text] + ([kata_to_hira(text)] if role == 1 else [])
        for t in variants:
            if t and (t, role) not in seen:
                seen.add((t, role))
                con.execute("INSERT OR IGNORE INTO forms (entry_id, text, role) VALUES (?,?,?)", (eid, t, role))
    return eid


def load_seed(path: Path = SEED_FILE) -> dict:
    """The built-in sample. A missing file is not an error: the sample is then simply empty."""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


_JP_WORD = re.compile(r"^[\u3041-\u3096\u30a1-\u30fa\u30fc\u3005\u3400-\u9fff]+$")      # kana, ー, kanji and nothing else
_ALL_KANA = re.compile(r"^[\u3041-\u3096\u30a1-\u30fa\u30fc]+$")


def grammar_variants(expr: str) -> list:
    """'ちゃいけない・じゃいけない' -> ['ちゃいけない', 'じゃいけない']; '[A]', '(optional)' parts and ellipses are dropped."""
    s = re.sub(r"[\[\uff3b][^\]\uff3d]*[\]\uff3d]", "\u301c", expr)       # [A] marks a gap, [2] a homonym number
    s = re.sub(r"[(\uff08][^)\uff09]*[)\uff09]", "", s)                    # とか（で）: the optional part is not searched for
    s = re.sub(r"[\u30fb\uff65]{2,}|\.{2,}|\u2026+", "\u301c", s)            # ・・・ ... … all mean "something goes here"
    return [v.strip() for v in re.split(r"\s*[/\uff0f\u30fb\uff65;\uff1b&+\u3001]\s*", s) if v.strip()]


def grammar_keys(expr: str) -> list:
    """What to look for in sentences: per variant its longest fixed piece ('は〜より' -> 'より', 'ようが〜ようが' -> 'ようが').
    Pieces of one kana (は, が, に ...) match every sentence, so they are not used."""
    keys: list = []
    for v in grammar_variants(expr):
        pieces = [x for x in re.split(r"[\u301c~\uff5e\u2026\s]+", v) if x and _JP_WORD.match(x)]
        if not pieces:
            continue
        best = max(pieces, key=len)
        if (len(best) >= 2 or any(is_han(c) for c in best)) and best not in keys:
            keys.append(best)
    return keys


def grammar_romaji_forms(romaji: str) -> list:
    s = re.sub(r"\[[^\]]*\]", "", (romaji or "").lower())
    out: list = []
    for v in re.split(r"\s*[/;]\s*", s):
        v = " ".join(re.sub(r"[~\u2026]|\.{2,}", " ", v).split())
        for t in (v, v.replace(" ", "")):
            if t and t not in out:
                out.append(t)
    return out


def parse_grammar_csv(path) -> list:
    """Read the JLPT grammar list (data/grammar_jlpt.csv). One point per row, no header row:
    level (N5..N1), number, expression, romaji, English meaning. Further columns and rows without a valid JLPT level
    (blank lines, a header) are ignored. Returns records in the shape insert_seed() takes for grammar."""
    try:
        with open(path, encoding="utf-8-sig", newline="") as f:
            rows = [[c.strip() for c in r] for r in csv.reader(f)]
    except (OSError, UnicodeDecodeError, csv.Error) as exc:
        raise DictBuildError(f"Grammar file {path}: {exc}") from exc
    recs = []
    for r in rows:
        if len(r) < 5 or r[0].upper() not in JLPT_RANK or not r[2] or not r[4]:
            continue
        expr = " ".join(r[2].split())
        variants = grammar_variants(expr)
        first = variants[0].strip("\u301c~\uff5e\u2026 ") if variants else ""
        if re.search(r"[\u301c~\uff5e\u2026\s]", first):                      # a gap inside (は〜より): no plain reading
            first = ""
        aliases = []
        for t in [expr] + variants + [norm_key(v) for v in variants]:
            if t and t not in aliases:
                aliases.append(t)
        recs.append({"headword": expr, "reading": first if _ALL_KANA.match(first) else "", "meaning": r[4],
                     "jlpt": r[0].upper(), "romaji": r[3], "no": int(r[1]) if r[1].isdigit() else 0,
                     "key": grammar_keys(expr), "aliases": aliases, "rforms": grammar_romaji_forms(r[3])})
    if not recs:
        raise DictBuildError(f"Grammar file {path}: no usable rows. Expected: level (N5-N1), number, expression, romaji, meaning.")
    # the same expression at two levels (こと N4 / N3) or twice in one (そうだ [1] / [2]) must stay two entries
    per_expr, per_level = Counter(x["headword"] for x in recs), Counter((x["headword"], x["jlpt"]) for x in recs)
    running: Counter = Counter()
    for x in recs:
        if per_expr[x["headword"]] > 1:
            running[(x["headword"], x["jlpt"])] += 1
            tag = x["jlpt"] + (f" #{running[(x['headword'], x['jlpt'])]}" if per_level[(x["headword"], x["jlpt"])] > 1 else "")
            x["headword"] = f"{x['headword']} ({tag})"
    return recs


def load_grammar_file(path) -> list:
    """A JLPT grammar CSV (see parse_grammar_csv) or a JSON list / {"grammar": [...]} of objects with a headword."""
    path = Path(path)
    if path.suffix.lower() != ".json":
        return parse_grammar_csv(path)
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        recs = data["grammar"] if isinstance(data, dict) else data
        for g in recs:
            g["headword"]
        return recs
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise DictBuildError(f"Grammar file {path}: {exc}. Expected a list of objects with a headword.") from exc


def insert_seed(con: sqlite3.Connection, seed: dict, kinds=KINDS, with_sentences: bool = True):
    """Insert the bundled sample (or any JSON of the same shape: see data/seed_ja.json)."""
    for kind in kinds:
        for e in seed.get(kind, []):
            extra = {k: v for k, v in e.items() if k not in ("level", "headword", "reading", "meaning")}
            reading = e.get("reading", "")
            if kind == "kanji" and not reading:
                reading = "、".join(x for x in (e.get("onyomi", ""), e.get("kunyomi", "")) if x)
            forms = None
            rank = 0 if kind == "vocab" else 1
            if kind == "grammar":
                aliases, romaji_forms = extra.pop("aliases", []), extra.pop("rforms", [])
                forms = [(e["headword"], 0), (norm_key(e["headword"]), 0)] + [(a, 0) for a in aliases] \
                    + [(e.get("reading", ""), 1)] + [(r, 2) for r in romaji_forms]
                rank = JLPT_RANK.get(e.get("jlpt", ""), 1)
            elif kind == "kanji":
                readings = [r for r in re.split(r"[、,]", reading) if r]
                forms = [(e["headword"], 0)] + [(r, 1) for r in readings] + \
                        [(r.split(".")[0], 1) for r in readings if "." in r] + \
                        [(r.replace(".", ""), 1) for r in readings if "." in r]
            elif kind == "vocab":
                gl = [g.strip() for g in re.split(r"[;|]", e.get("meaning", "")) if g.strip()]
                extra["senses"] = [{"pos": [p.strip() for p in str(e.get("pos", "")).split(",") if p.strip()], "gloss": gl}]
                extra["kanji"] = [e["headword"]]
                extra["kana"] = [reading] if reading else []
            add_entry(con, kind, e["headword"], reading, e.get("meaning", ""), extra, rank=rank, forms=forms)
    if with_sentences:
        con.executemany("INSERT OR IGNORE INTO sentences (ja, en) VALUES (?, ?)",
                        [(s["ja"], s.get("en", "")) for s in seed.get("sentences", [])])


# --------------------------------------------------------------------------------------------------------------
# Chinese (CC-CEDICT) and German / French (Wiktionary) entries
# --------------------------------------------------------------------------------------------------------------

PHRASE_POS = frozenset({"phrase", "proverb", "prep_phrase", "adv_phrase", "adj_phrase", "verb_phrase", "idiom", "saying"})
SKIP_POS = frozenset({"character", "symbol", "punct", "romanization", "diacritic", "letter"})
WIKT_POS_NAMES = {"adj": "adjective", "adv": "adverb", "conj": "conjunction", "det": "determiner", "intj": "interjection",
                  "name": "proper noun", "num": "numeral", "postp": "postposition", "prep": "preposition",
                  "pron": "pronoun", "abbrev": "abbreviation", "prep_phrase": "prepositional phrase",
                  "adv_phrase": "adverbial phrase", "art": "article"}
ARTICLES = {"m": "der", "f": "die", "n": "das"}


def load_frequency(path, limit: int = 60000) -> dict:
    """{word: rank} from a 'word count' list (rank 1 = most frequent). Words are lower case."""
    ranks: dict = {}
    for line in _lines(path, "Frequency list"):
        parts = line.strip().lstrip("\ufeff").rsplit(None, 1)
        if len(parts) != 2 or not parts[1].isdigit():
            continue
        ranks.setdefault(parts[0].lower(), len(ranks) + 1)
        if len(ranks) >= limit:
            break
    return ranks


def freq_fields(lang, ranks: dict, words) -> tuple:
    """(rank, freq band) for an entry: rank 0 = common. The best rank among its written forms decides."""
    best = min((ranks[w.lower()] for w in words if w and w.lower() in ranks), default=None)
    if best is None:
        return 1, 99
    return (0 if best <= lang.common_top else 1), min(99, 1 + (best - 1) // 500)


def pos_name(code: str) -> str:
    return WIKT_POS_NAMES.get(code, (code or "").replace("_", " "))


def insert_cedict(con: sqlite3.Connection, lang, records, ranks: dict | None = None) -> dict:
    """records: {trad, simp, pinyin (numbered, as in the file), glosses, cl}. Adds the words, then one 'hanzi' entry per
    single character (all its pronunciations together). Returns {"vocab": n, "hanzi": n}."""
    ranks = ranks or {}
    hanzi: dict = {}
    n = 0
    for r in records:
        simp, trad, py = r["simp"], r["trad"] or r["simp"], r["pinyin"]
        marks = pinyin_marks(py)
        written = [simp] + ([trad] if trad != simp else [])
        rank, fq = freq_fields(lang, ranks, written)
        gl = r["glosses"]
        extra = {"src": "cedict", "kanji": written, "pinyin": py, "senses": [{"pos": [], "gloss": gl}]}
        if r.get("cl"):
            extra["cl"] = r["cl"]
        forms = [(w, 0) for w in written] + [(f, 1) for f in pinyin_forms(py)]
        add_entry(con, "vocab", simp, marks, "; ".join(gl), extra, rank=rank, freq=fq, forms=forms,
                  sort_key=pinyin_sort_key(py), key=simp)
        n += 1
        if len(simp) == 1:
            h = hanzi.setdefault(simp, {"trad": [], "readings": {}})
            if trad != simp and trad not in h["trad"]:
                h["trad"].append(trad)
            rd = h["readings"].setdefault(marks, {"py": py, "gloss": []})
            rd["gloss"].extend([g for g in gl if g not in rd["gloss"]])
    hn = 0
    for ch, h in hanzi.items():
        reads = list(h["readings"].items())
        written = [ch] + h["trad"]
        rank, fq = freq_fields(lang, ranks, [ch])
        senses = [{"pos": [], "gloss": d["gloss"], "reading": m} for m, d in reads]
        forms = [(w, 0) for w in written] + [(f, 1) for _m, d in reads for f in pinyin_forms(d["py"])]
        meaning = " | ".join(f"{m}: " + "; ".join(d["gloss"]) for m, d in reads)
        add_entry(con, "hanzi", ch, "\u3001".join(m for m, _d in reads), meaning,
                  {"src": "hanzi", "kanji": written, "trad": h["trad"], "senses": senses},
                  rank=rank, freq=fq, forms=forms, sort_key=pinyin_sort_key(reads[0][1]["py"]), key=ch)
        hn += 1
    return {"vocab": n, "hanzi": hn}


def _article(word: str, head: str) -> str:
    """German gender from the headline ('Haus n (strong, ...)' -> 'das'). Empty when it is not clear."""
    if head.startswith(word + " "):
        tok = head[len(word) + 1:].split(" ", 1)[0].strip("(),")
        return ARTICLES.get(tok, "")
    return ""


def insert_wikt(con: sqlite3.Connection, lang, records, ranks: dict | None = None, progress=lambda m: None) -> dict:
    """records: the slim Wiktionary lines (see slim_wikt_record). Lemmas become entries. Lines that only say 'this is
    an inflected form of X' ({"w", "o"}) are kept as extra ways to find X."""
    ranks = ranks or {}
    con.execute("CREATE TEMP TABLE IF NOT EXISTS pending (form TEXT NOT NULL, lemma TEXT NOT NULL)")
    batch: list = []
    seen: dict = {}
    counts = {"vocab": 0, "phrase": 0, "forms_of": 0}
    for rec in records:
        word, pos = rec.get("w"), rec.get("p", "")
        if not word or pos in SKIP_POS:
            continue
        if rec.get("o"):
            batch.extend((word, lemma) for lemma in rec["o"])
            counts["forms_of"] += 1
            if len(batch) >= 50000:
                con.executemany("INSERT INTO pending VALUES (?, ?)", batch)
                batch = []
            continue
        senses = [{"pos": [], "gloss": [g for g in sn.get("g", []) if g], "tags": sn.get("t", [])} for sn in rec.get("s", [])]
        senses = [sn for sn in senses if sn["gloss"]]
        if not senses:
            continue
        kind = "phrase" if pos in PHRASE_POS else "vocab"
        n = seen[(word, pos)] = seen.get((word, pos), 0) + 1
        reading = pos if n == 1 else f"{pos} {n}"                    # tells entries with the same word and kind of word apart
        forms_in = [f for f in rec.get("f", []) if f and f != word][:80]
        rank, fq = freq_fields(lang, ranks, [word] + forms_in)
        head = rec.get("h", "")
        extra = {"src": "wikt", "pos": pos, "senses": senses, "forms": forms_in}
        if head:
            extra["head"] = head
        if rec.get("i"):
            extra["ipa"] = rec["i"]
        if lang.id == "de" and pos == "noun":
            art = _article(word, head)
            if art:
                extra["article"] = art
        idx = latin_index_forms(word, lang.id)
        seen_forms = set(idx)
        for f in forms_in:
            for t in dict.fromkeys((fold_latin(f), german_digraphs(f) if lang.id == "de" else "")):
                if t and (t, 1) not in seen_forms:
                    seen_forms.add((t, 1))
                    idx.append((t, 1))
        meaning = " | ".join("; ".join(sn["gloss"]) for sn in senses)
        add_entry(con, kind, word, reading, meaning, extra, rank=rank, freq=fq, forms=idx,
                  sort_key=fold_latin(word), key=fold_latin(word))
        counts[kind] += 1
        if (counts["vocab"] + counts["phrase"]) % 50000 == 0:
            progress(f"  {counts['vocab'] + counts['phrase']:,} entries ...")
    if batch:
        con.executemany("INSERT INTO pending VALUES (?, ?)", batch)
    if counts["forms_of"]:
        progress("Linking inflected forms ...")
        con.execute("CREATE INDEX IF NOT EXISTS tmp_headword ON entries(headword)")
        cur = con.execute("SELECT p.form, e.id FROM pending p JOIN entries e ON e.headword = p.lemma")
        while True:
            rows = cur.fetchmany(50000)
            if not rows:
                break
            out = []
            for form, eid in rows:
                for t in dict.fromkeys((fold_latin(form), german_digraphs(form) if lang.id == "de" else "")):
                    if t:
                        out.append((eid, t, 1))
            con.executemany("INSERT OR IGNORE INTO forms (entry_id, text, role) VALUES (?,?,?)", out)
        con.execute("DROP INDEX IF EXISTS tmp_headword")
    con.execute("DROP TABLE IF EXISTS pending")
    return counts


def insert_sample(con: sqlite3.Connection, lang, seed: dict):
    """The built-in sample of zh / de / fr: the same records the real importers read, so it goes through the same code."""
    if lang.script == "zh":
        insert_cedict(con, lang, seed.get("cedict", []), {w: i + 1 for i, w in enumerate(seed.get("frequency", []))})
    else:
        insert_wikt(con, lang, seed.get("wikt", []), {w: i + 1 for i, w in enumerate(seed.get("frequency", []))})
    con.executemany("INSERT OR IGNORE INTO sentences (ja, en) VALUES (?, ?)",
                    [(x["ja"], x.get("en", "")) for x in seed.get("sentences", [])])


def finish_database(con: sqlite3.Connection, fts: str = "trigram") -> bool:
    """Create the indexes (after the bulk inserts, which is faster) and the sentence search index.
    Returns True when the full text index for sentences could be built."""
    con.executescript(INDEXES)
    return build_sentence_index(con, fts)


def build_sentence_index(con: sqlite3.Connection, fts: str = "trigram") -> bool:
    """FTS5 with the trigram tokenizer finds any 3+ character substring of a Japanese or Chinese sentence quickly; German
    and French use the word tokenizer (whole words, accents ignored). Older SQLite builds do not have FTS5; lookups then
    use a plain scan (slower, same results). The column is called `ja` in every language (kept for old files)."""
    con.execute("DROP TABLE IF EXISTS sentences_fts")
    tok = "unicode61 remove_diacritics 2" if fts == "unicode61" else "trigram"
    try:
        con.execute(f"CREATE VIRTUAL TABLE sentences_fts USING fts5(ja, tokenize='{tok}')")
    except sqlite3.OperationalError:
        return False
    con.execute("INSERT INTO sentences_fts (rowid, ja) SELECT id, ja FROM sentences")
    return True


def set_meta(con: sqlite3.Connection, key: str, value):
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False)
    con.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))


def read_meta(con: sqlite3.Connection) -> dict:
    out = {}
    for k, v in con.execute("SELECT key, value FROM meta"):
        try:
            out[k] = json.loads(v) if k in ("sources", "counts", "skipped") else v
        except ValueError:
            out[k] = v
    return out


def compute_counts(con: sqlite3.Connection) -> dict:
    c = {k: n for k, n in con.execute("SELECT kind, COUNT(*) FROM entries GROUP BY kind")}
    out = {"vocab": c.get("vocab", 0), "grammar": c.get("grammar", 0), "kanji": c.get("kanji", 0)}
    out.update({k: n for k, n in c.items() if k not in out})                 # phrase, hanzi ...
    out["sentences"] = con.execute("SELECT COUNT(*) FROM sentences").fetchone()[0]
    out["common"] = con.execute("SELECT COUNT(*) FROM entries WHERE rank = 0 AND kind IN ('vocab','hanzi','phrase')").fetchone()[0]
    return out


def build_sample_database(con: sqlite3.Connection, lang=None):
    """The small bundled sample (a few dozen entries). Marked source='sample' so the UI never presents it as the
    full dictionary."""
    lang = lang or JAPANESE
    create_schema(con)
    seed = load_seed(PROJECT_DIR / "data" / lang.seed_file) if lang.seed_file else {}
    if lang.id == "ja":
        insert_seed(con, seed)
    else:
        insert_sample(con, lang, seed)
    finish_database(con, lang.fts)
    set_meta(con, "fts_tokenizer", lang.fts)
    set_meta(con, "schema_version", str(SCHEMA_VERSION))
    set_meta(con, "dictionary_id", lang.id)
    set_meta(con, "dictionary_name", lang.name)
    set_meta(con, "source", "sample")
    set_meta(con, "imported_at", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    set_meta(con, "sources", {})
    set_meta(con, "counts", compute_counts(con))
    con.commit()


# --------------------------------------------------------------------------------------------------------------
# status: is there a database, is it valid, is it complete, is it current
# --------------------------------------------------------------------------------------------------------------

@dataclass
class DictStatus:
    state: str                 # missing | invalid | sample | partial | stale | ready | upgrade
    path: Path
    message: str               # what to tell the user
    command: str = ""          # exact command to run, when there is something to do
    info: dict = field(default_factory=dict)
    using_builtin_sample: bool = False

    @property
    def usable(self) -> bool:
        return self.state in ("sample", "partial", "stale", "ready", "upgrade")

    @property
    def complete(self) -> bool:
        return self.state in ("ready", "stale")


def _connect_ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{Path(path).resolve().as_uri()}?mode=ro", uri=True, check_same_thread=False)


def build_command(lang: LanguageSpec = JAPANESE, found: dict | None = None) -> str:
    return "python ocr_dict.py" + lang.flag          # detects the files in the source folder by itself


def full_build_command(lang: LanguageSpec = JAPANESE, directory: Path | None = None) -> str:
    d = Path(directory) if directory else source_dir()
    try:
        d = d.relative_to(PROJECT_DIR)
    except ValueError:
        pass
    flags = {"jmdict": "--jmdict", "kanjidic": "--kanjidic", "tatoeba_jpn": "--tatoeba-jpn",
             "tatoeba_eng": "--tatoeba-eng", "tatoeba_links": "--tatoeba-links"}
    parts = ["python ocr_dict.py" + lang.flag]
    for sp in lang.sources:
        parts.append(f"{flags[sp.key]} {(d / sp.filenames[0]).as_posix()}" if sp.key in flags
                     else f"--src {sp.key}={(d / sp.filenames[0]).as_posix()}")
    return " \\\n    ".join(parts)


def _missing_groups(lang: LanguageSpec, sources: dict) -> list:
    have = set()
    for s in lang.sources:
        if s.key in sources:
            have.add(s.group)
    return [g for g, _what in lang.groups if g not in have and g not in lang.optional_groups]


def inspect_db(path, lang: LanguageSpec = JAPANESE, directory: Path | None = None) -> DictStatus:
    """Look at the dictionary file and say what it is. Opens it read-only, never changes it, reads no entries."""
    path = Path(path)
    found = find_sources(lang, directory)
    present = [k for k, p in found.items() if p]
    cmd = build_command(lang, found)
    folder = Path(directory) if directory else source_dir()
    if not path.exists():
        if all(found[x.key] for x in lang.sources if x.group not in lang.optional_groups):
            msg = (f"The full {lang.name} dictionary has not been built yet, but the downloaded files are in {folder}. "
                   f"Build it with:  {cmd}")
        elif present:
            msg = (f"The full {lang.name} dictionary has not been built yet. Some source files are in {folder}; "
                   f"missing: {', '.join(k for k in found if not found[k])}. Get the rest with:  python ocr_dict.py download{lang.flag}   "
                   f"then run:  {cmd}")
        else:
            msg = (f"The full {lang.name} dictionary is not installed. Get the source files (into {folder}) with:  "
                   f"python ocr_dict.py download{lang.flag}   then run:  {cmd}")
        return DictStatus("missing", path, msg, cmd)
    try:
        con = _connect_ro(path)
    except sqlite3.Error as exc:
        return DictStatus("invalid", path, f"The dictionary file {path} cannot be opened ({exc}). Rebuild it with:  {cmd}", cmd)
    try:
        tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type IN ('table','view')")}
        if not {"entries", "meta", "sentences"} <= tables:
            raise DictionaryError("it is not a dictionary file (tables are missing)")
        con.execute("SELECT 1 FROM entries LIMIT 1").fetchall()
        meta = read_meta(con)
        if meta.get("dictionary_id") and meta["dictionary_id"] != lang.id:
            raise DictionaryError(f"it is the {meta.get('dictionary_name', meta['dictionary_id'])} dictionary, not {lang.name}")
        version = int(meta.get("schema_version", 1))
        counts = meta.get("counts") or compute_counts(con)
        has_fts = "sentences_fts" in tables
    except (sqlite3.Error, DictionaryError, ValueError) as exc:
        return DictStatus("invalid", path, f"The dictionary file {path} is not valid ({exc}). Rebuild it with:  {cmd}", cmd)
    finally:
        con.close()

    sources = meta.get("sources") or {}
    info = {"counts": counts, "sources": sources, "imported_at": meta.get("imported_at", ""), "schema_version": version,
            "name": meta.get("dictionary_name", lang.name), "fts": has_fts, "path": str(path)}
    if version > SCHEMA_VERSION:
        return DictStatus("invalid", path, f"The dictionary file was made by a newer version of this app (schema {version}). "
                          f"Update the app, or rebuild it with:  {cmd}", cmd, info)
    if version < SCHEMA_VERSION or "forms" not in tables:
        return DictStatus("upgrade", path, "The dictionary file is from an older version and will be upgraded when opened "
                          "(a backup copy is kept).", cmd, info)
    if meta.get("source") == "sample":
        return DictStatus("sample", path, f"This is only the small built-in sample ({counts.get('vocab', 0)} words). "
                          f"Install the full dictionary: python ocr_dict.py download{lang.flag} (into {folder}), "
                          f"then run:  {cmd}", cmd, info)
    missing = _missing_groups(lang, sources)
    if missing:
        names = {g: what for g, what in lang.groups}
        what = ", ".join(names[g] for g in missing)
        return DictStatus("partial", path, f"Imported, but without: {what}. Add the missing source files to {folder} and run:  {cmd}",
                          cmd, info)
    # complete: is it current? Compare with the files on disk.
    changed, newer = [], []
    for s in lang.sources:
        rec, disk = sources.get(s.key), found.get(s.key)
        if disk is None:
            continue
        try:
            size = disk.stat().st_size
        except OSError:
            continue
        if rec and rec.get("size") not in (None, size):
            changed.append(s.key)
    if changed:
        return DictStatus("stale", path, f"The downloaded files changed since the last import ({', '.join(changed)}). "
                          f"Update with:  {cmd}", cmd, info)
    return DictStatus("ready", path, "", "", info)


# --------------------------------------------------------------------------------------------------------------
# upgrading old files (schema 1 had no forms table, no sort key, no sentence index)
# --------------------------------------------------------------------------------------------------------------

def upgrade_db(path) -> list:
    """Bring an older dictionary file to the current schema in place. A copy of the old file is kept next to it
    (<name>.bak-v<old>). Returns the list of steps done. Raises DictionaryError when it cannot be done."""
    path = Path(path)
    steps = []
    con = sqlite3.connect(path)
    try:
        meta = {}
        try:
            meta = read_meta(con)
        except sqlite3.Error:
            pass
        old = int(meta.get("schema_version", 1))
        if old >= SCHEMA_VERSION and "forms" in {r[0] for r in con.execute("SELECT name FROM sqlite_master")}:
            return steps
        backup = path.with_name(f"{path.name}.bak-v{old}")
        con.close()
        try:
            shutil.copy2(path, backup)
        except OSError as exc:
            raise DictionaryError(f"could not make a backup copy before upgrading ({exc})") from exc
        steps.append(f"backup {backup.name}")
        con = sqlite3.connect(path)
        cols = {r[1] for r in con.execute("PRAGMA table_info(entries)")}
        for name, ddl in (("level", "INTEGER NOT NULL DEFAULT 0"), ("rank", "INTEGER NOT NULL DEFAULT 1"),
                          ("freq", "INTEGER NOT NULL DEFAULT 99"), ("sort_key", "TEXT NOT NULL DEFAULT ''"),
                          ("search_meaning", "TEXT NOT NULL DEFAULT ''"), ("key", "TEXT NOT NULL DEFAULT ''")):
            if name not in cols:
                con.execute(f"ALTER TABLE entries ADD COLUMN {name} {ddl}")
                steps.append(f"column {name}")
        con.executescript(SCHEMA)           # adds forms, and meta/sentences when missing
        rows = con.execute("SELECT id, kind, headword, reading, meaning, extra FROM entries").fetchall()
        con.execute("DELETE FROM forms")
        for eid, kind, hw, reading, meaning, extra_s in rows:
            try:
                extra = json.loads(extra_s) if extra_s else {}
            except ValueError:
                extra = {}
            con.execute("UPDATE entries SET key=?, sort_key=?, search_meaning=? WHERE id=?",
                        (norm_key(hw), sort_key_for(reading, hw), search_meaning_for(extra, meaning), eid))
            forms = [(hw, 0), (norm_key(hw), 0)] + [(r, 1) for r in re.split(r"[、,]", reading or "")]
            if kind == "kanji":
                forms += [(r.split(".")[0], 1) for r in re.split(r"[、,]", reading or "") if "." in r]
                forms += [(r.replace(".", ""), 1) for r in re.split(r"[、,]", reading or "") if "." in r]
            seen = set()
            for text, role in forms:
                for t in ([text] + ([kata_to_hira(text)] if role == 1 else [])):
                    if t and (t, role) not in seen:
                        seen.add((t, role))
                        con.execute("INSERT OR IGNORE INTO forms (entry_id, text, role) VALUES (?,?,?)", (eid, t, role))
        steps.append("forms")
        # old files could hold the same pair twice; the unique index needs them gone
        con.execute("DELETE FROM sentences WHERE id NOT IN (SELECT MIN(id) FROM sentences GROUP BY ja, en)")
        finish_database(con)
        steps.append("indexes")
        set_meta(con, "schema_version", str(SCHEMA_VERSION))
        if "source" not in meta:
            set_meta(con, "source", "imported")
        set_meta(con, "dictionary_id", meta.get("dictionary_id", JAPANESE.id))
        set_meta(con, "dictionary_name", meta.get("dictionary_name", JAPANESE.name))
        set_meta(con, "counts", compute_counts(con))
        con.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        con.commit()
        return steps
    except sqlite3.Error as exc:
        con.rollback()
        raise DictionaryError(f"upgrade failed ({exc}); the original file was copied to {path.name}.bak-v*") from exc
    finally:
        con.close()


# --------------------------------------------------------------------------------------------------------------
# the dictionary
# --------------------------------------------------------------------------------------------------------------

class Dictionary:
    """Read access to the dictionary plus the user's notes and recents. Safe to use from the GUI thread."""

    def __init__(self, path=None, user_path=None, tokenizer=None, *, _memory: sqlite3.Connection | None = None,
                 lang: LanguageSpec = JAPANESE):
        self.lang = lang
        if user_path is None or (path is None and _memory is None):
            dp, up = default_paths(lang)
            path = path or dp
            user_path = user_path or up
        self.builtin_sample = _memory is not None
        self.path = Path(path) if path else None
        self.user_path = Path(user_path)
        self._lock = threading.RLock()
        if _memory is not None:
            self.con = _memory
        else:
            if not self.path.exists():
                raise DictionaryError(f"The dictionary file {self.path} does not exist.")
            try:
                self.con = _connect_ro(self.path)
                self.con.execute("SELECT 1 FROM entries LIMIT 1").fetchall()
                self.con.execute("SELECT 1 FROM forms LIMIT 1").fetchall()
            except sqlite3.Error as exc:
                raise DictionaryError(f"The dictionary file {self.path} cannot be used ({exc}).") from exc
        self._meta = read_meta(self.con)
        self._has_fts = self.con.execute("SELECT 1 FROM sqlite_master WHERE name='sentences_fts'").fetchone() is not None
        self._fts_word = self._meta.get("fts_tokenizer", "trigram") == "unicode61"
        self.user_path.parent.mkdir(parents=True, exist_ok=True)
        self.ucon = sqlite3.connect(self.user_path, check_same_thread=False)
        _init_user_db(self.ucon)
        self._tokenizer = tokenizer
        self._tokenizer_tried = tokenizer is not None

    @classmethod
    def builtin(cls, user_path=None, tokenizer=None, *, lang: LanguageSpec = JAPANESE) -> "Dictionary":
        """The bundled sample in memory. Used while no real dictionary file is installed; the UI says so."""
        con = sqlite3.connect(":memory:", check_same_thread=False)
        build_sample_database(con, lang)
        return cls(None, user_path or default_paths(lang)[1], tokenizer, _memory=con, lang=lang)

    def close(self):
        with self._lock:
            for c in (self.con, self.ucon):
                try:
                    c.close()
                except sqlite3.Error:
                    pass

    def _q(self, sql: str, args=()):
        with self._lock:
            return self.con.execute(sql, args).fetchall()

    # -- information
    @property
    def meta(self) -> dict:
        return self._meta

    @property
    def is_sample(self) -> bool:
        return self._meta.get("source") == "sample"

    @property
    def has_sentence_index(self) -> bool:
        return self._has_fts

    @property
    def has_common(self) -> bool:
        """Does this dictionary know which words are common? (always for Japanese; others need the frequency list)"""
        return self.lang.id == "ja" or bool(self.counts().get("common"))

    def counts(self) -> dict:
        c = self._meta.get("counts")
        return c if isinstance(c, dict) and c else compute_counts(self.con)

    # -- single entries
    def get(self, entry_id: int):
        rows = self._q(f"SELECT {_COLS_E} FROM entries e WHERE e.id=?", (entry_id,))
        return _row_to_entry(rows[0]) if rows else None

    def find(self, kind: str, headword: str, reading: str = ""):
        rows = self._q(f"SELECT {_COLS_E} FROM entries e WHERE e.kind=? AND e.headword=? AND e.reading=? ORDER BY e.id LIMIT 1",
                       (kind, headword, reading))
        return _row_to_entry(rows[0]) if rows else None

    # -- alphabetical browsing
    def _browse_where(self, kind: str, row: str, common: bool, jlpt: str = ""):
        where, args = ["e.kind = ?"], [kind]
        if common:
            where.append("e.rank = 0")
        if jlpt:
            if jlpt not in JLPT_RANK:
                raise ValueError(f"unknown JLPT level {jlpt!r}")
            where.append("e.rank = ?")
            args.append(JLPT_RANK[jlpt])
        ranges = row_ranges(self.lang)
        if row == OTHER_ROW:
            where.append("(e.sort_key < ? OR e.sort_key >= ?)")
            args += list(other_bounds(self.lang))
        elif row:
            if row not in ranges:
                raise ValueError(f"unknown row {row!r}")
            lo, hi = ranges[row]
            where.append("e.sort_key >= ? AND e.sort_key < ?")
            args += [lo, hi]
        return " AND ".join(where), args

    def browse(self, kind: str, row: str = "", common: bool = False, offset: int = 0, limit: int = PAGE_SIZE,
               jlpt: str = "") -> list:
        """Entries of one kind in kana order (readings, then headword). row = one of ROW_KEYS to show one kana row;
        common=True only common words (vocab); jlpt='N4' only grammar of that level."""
        where, args = self._browse_where(kind, row, common, jlpt)
        rows = self._q(f"SELECT {_COLS_E} FROM entries e WHERE {where} ORDER BY e.sort_key, e.headword, e.id LIMIT ? OFFSET ?",
                       args + [max(1, limit), max(0, offset)])
        return [_row_to_entry(r) for r in rows]

    def browse_count(self, kind: str, row: str = "", common: bool = False, jlpt: str = "") -> int:
        where, args = self._browse_where(kind, row, common, jlpt)
        return self._q(f"SELECT COUNT(*) FROM entries e WHERE {where}", args)[0][0]

    # -- searching
    def _variants(self, q: str) -> list:
        """The spellings of a typed query to look for in the index (most exact first)."""
        sc = self.lang.script
        if sc == "ja":
            return list(dict.fromkeys((q, kata_to_hira(q))))
        if sc == "zh":
            if any(is_han(c) for c in q):
                return [q]
            return list(dict.fromkeys([q.lower()] + (pinyin_query_variants(q) if looks_like_pinyin(q) else [])))
        return latin_query_variants(q, self.lang.id)

    def _english_query(self, q: str) -> bool:
        """Is the query worth searching in the English meanings? (not when it is written in the language itself)"""
        sc = self.lang.script
        if sc == "ja":
            return not has_japanese(q)
        if sc == "zh":
            return not any(is_han(c) for c in q)
        return True

    def _search_parts(self, q: str, kind: str | None):
        variants = self._variants(q)
        args = {"q": q, "ql": q.lower(), "qle": q.lower() + _END}
        conds = []
        for i, v in enumerate(variants):
            args[f"v{i}"], args[f"e{i}"] = v, v + _END
            conds.append(f"(text >= :v{i} AND text < :e{i})")
        exact0 = "text = :q" if self.lang.script in ("ja", "zh") else "text IN (:q, :ql)"     # written as typed (any case)
        exact1 = " OR ".join(f"text = :v{i}" for i in range(len(variants))) or "0"
        sub = ("SELECT entry_id AS id, CASE WHEN role = 2 THEN (CASE WHEN text = :ql THEN 3 ELSE 6 END) "
               f"WHEN role = 0 AND {exact0} THEN 0 WHEN {exact1} THEN 1 ELSE 2 END AS tier "
               f"FROM forms WHERE {' OR '.join(conds)} "
               "OR (role = 2 AND text >= :ql AND text < :qle)")
        if self._english_query(q):          # English meaning search: whole gloss first, then part of a gloss
            sub += (" UNION ALL SELECT id, CASE WHEN instr(search_meaning, ';' || :ql || ';') > 0 THEN 3 ELSE 4 END "
                    "FROM entries WHERE instr(search_meaning, :ql) > 0")
        where = ""
        if kind:
            where = "WHERE e.kind = :kind"
            args["kind"] = kind
        return sub, where, args

    def search(self, query: str, kind: str | None = None, limit: int = PAGE_SIZE, offset: int = 0) -> list:
        """Headword, any written form, reading (hiragana or katakana) or English meaning.

        Order: 1 exact headword, 2 exact reading, 3 headword/reading starts with the query, 4 a whole English gloss
        equals it, 5 the query is part of a gloss. Inside each group vocabulary comes before grammar and kanji, common
        words before uncommon ones, then by frequency band, then alphabetically (reading, headword, id), which keeps
        pages stable."""
        q = (query or "").strip()
        if not q:
            return []
        sub, where, args = self._search_parts(q, kind)       # CROSS JOIN below: start from the small candidate set, not from all entries
        args.update(limit=max(1, limit), offset=max(0, offset))
        sql = (f"SELECT {_COLS_E}, MIN(c.tier) AS tier FROM ({sub}) c CROSS JOIN entries e ON e.id = c.id {where} "
               "GROUP BY e.id ORDER BY tier, CASE e.kind WHEN 'vocab' THEN 0 WHEN 'grammar' THEN 1 ELSE 2 END, "
               "e.rank, e.freq, e.sort_key, e.headword, e.id LIMIT :limit OFFSET :offset")
        return [_row_to_entry(r) for r in self._q(sql, args)]

    def search_count(self, query: str, kind: str | None = None) -> int:
        q = (query or "").strip()
        if not q:
            return 0
        sub, where, args = self._search_parts(q, kind)
        return self._q(f"SELECT COUNT(DISTINCT e.id) FROM ({sub}) c CROSS JOIN entries e ON e.id = c.id {where}", args)[0][0]

    def _exact(self, text: str, whole: bool, limit: int = 20) -> list:
        """Entries written exactly `text` (or, for the whole selection, also read / inflected exactly `text`)."""
        if self.lang.script == "ja":
            vs = list(dict.fromkeys((text, kata_to_hira(text))))
        elif self.lang.script == "zh":
            vs = [text] + ([v for v in pinyin_query_variants(text)] if whole and looks_like_pinyin(text) else [])
        else:
            vs = latin_query_variants(text, self.lang.id)
        role = "AND f.role < 2" if whole or self.lang.script == "latin" else "AND f.role = 0"
        sql = (f"SELECT {_COLS_E} FROM forms f JOIN entries e ON e.id = f.entry_id WHERE f.text IN ({','.join('?' * len(vs))}) {role} "
               "GROUP BY e.id ORDER BY MIN(f.role), CASE e.kind WHEN 'vocab' THEN 0 WHEN 'kanji' THEN 1 WHEN 'hanzi' THEN 1 ELSE 2 END, "
               "e.rank, e.freq, e.id LIMIT ?")
        return [_row_to_entry(r) for r in self._q(sql, (*vs, limit))]

    def _get_tokenizer(self):
        if not self._tokenizer_tried:
            self._tokenizer_tried = True
            try:
                self._tokenizer = optional_tokenizer() if self.lang.script == "ja" else optional_helper(self.lang.id)
            except Exception:  # noqa: BLE001  a broken optional dependency must not break lookups
                self._tokenizer = None
        return self._tokenizer

    def lookup(self, text: str, limit: int = 40) -> list:
        """Entries for text the user selected on screen.

        1. an exact hit on the whole selection (written form or reading)
        2. the dictionary form of each word, when SudachiPy is installed (食べました -> 食べる)
        3. the longest dictionary words found inside the selection, scanning left to right"""
        t = clean_selection(text, self.lang)
        if not t:
            return []
        out, seen = [], set()

        def add(entries):
            for e in entries:
                if e.id not in seen:
                    seen.add(e.id)
                    out.append(e)

        add(self._exact(t, whole=True))
        if out:
            return out[:limit]
        if self.lang.script == "zh":
            return self._lookup_zh(t, limit, add, out)
        if self.lang.script == "latin":
            return self._lookup_latin(t, limit, add, out)
        tok = self._get_tokenizer()
        if tok is not None:
            try:
                for token in tok.tokenize(t):
                    if token.pos and token.pos[0] in ("助詞", "助動詞", "補助記号", "空白", "記号"):
                        continue
                    for form in dict.fromkeys((token.lemma, token.surface)):
                        if form:
                            add(self._exact(form, whole=False))
            except Exception:  # noqa: BLE001
                pass
            if out:
                return out[:limit]
        n, i = len(t), 0
        while i < n and len(out) < limit:
            hit = False
            for j in range(min(n, i + 10), i, -1):
                span = t[i:j]
                if j - i == 1 and not is_han(span):
                    continue            # single kana would match every particle
                found = self._exact(span, whole=False, limit=5)
                if not found and j - i >= 2:
                    # no SudachiPy: guess the dictionary form of a stem (食べ -> 食べる, 美味し -> 美味しい)
                    for tail in ("る", "い"):
                        found = [e for e in self._exact(span + tail, whole=False, limit=5) if e.kind == "vocab"]
                        if found:
                            break
                if found:
                    add(found)
                    i, hit = j, True
                    break
            if not hit:
                i += 1
        return out[:limit]

    def _lookup_zh(self, t: str, limit: int, add, out: list) -> list:
        """Chinese has no spaces: take the dictionary words found inside the selection, longest first, left to right.
        With jieba installed its word boundaries are tried first."""
        seg = self._get_tokenizer()
        if seg is not None:
            try:
                for w in seg.tokenize(t):
                    if any(is_han(c) for c in w):
                        add(self._exact(w, whole=False, limit=5))
            except Exception:  # noqa: BLE001
                pass
            if out:
                return out[:limit]
        n, i = len(t), 0
        while i < n and len(out) < limit:
            hit = False
            if is_han(t[i]):
                for j in range(min(n, i + 10), i, -1):
                    span = t[i:j]
                    if not all(is_han(c) for c in span):
                        continue
                    found = self._exact(span, whole=False, limit=5)
                    if found:
                        add(found)
                        i, hit = j, True
                        break
            if not hit:
                i += 1
        return out[:limit]

    def _lookup_latin(self, t: str, limit: int, add, out: list) -> list:
        """German / French: each word of the selection, by its inflected form first, then its dictionary form
        (simplemma, when installed). Longer words come first so that 'das Haus' shows Haus before das."""
        toks = latin_tokens(t)
        lem = self._get_tokenizer()
        order = sorted(range(len(toks)), key=lambda i: (len(toks) > 1 and len(toks[i]) < 4, i))
        for i in order:
            tok = toks[i]
            cands = [tok]
            if "'" in tok:                                      # l'école -> école, qu'il -> il
                cands.append(tok.split("'", 1)[1])
            for c in cands:
                found = self._exact(c, whole=True, limit=6)
                if not found and lem is not None:
                    try:
                        found = self._exact(lem.lemma(c), whole=True, limit=6)
                    except Exception:  # noqa: BLE001
                        found = []
                if found:
                    add(found)
                    break
            if len(out) >= limit:
                break
        return out[:limit]

    # -- example sentences
    def sentence_patterns(self, e: Entry) -> list:
        """[(text, score)]: what to look for in sentences. 0 = the written form, 1 = the reading, 2 = a stem of the
        written form, 3 = a stem of the reading (a verb or i-adjective appears conjugated)."""
        pats: dict = {}

        def put(text: str, score: int):
            if text and (len(text) >= 2 or any(is_han(c) for c in text)):
                pats[text] = min(score, pats.get(text, 9))

        if self.lang.script == "latin":
            put(e.headword, 0)
            if e.kind == "vocab":
                for f in list(e.extra.get("forms") or [])[:30]:
                    put(f, 1)
        elif self.lang.script == "zh":
            for w in e.written_forms:
                put(w, 0)
        elif e.kind == "grammar":
            for k in e.extra.get("key") or [norm_key(e.headword)]:
                put(k, 0)
        elif e.kind == "kanji":
            put(e.headword, 0)
        else:
            first = ""
            for s in e.senses:
                if s.get("pos"):
                    first = s["pos"][0]
                    break
            inflects = first.startswith(("verb", "v1", "v5", "vk", "vz")) or first in ("adjective-i", "adj-i")
            for w in e.written_forms:
                put(w, 0)
                if inflects and len(w) > 1:
                    put(w[:-1], 2)
            for r in e.readings:
                put(r, 0 if r == e.headword else 1)
                if inflects and len(r) > 1:
                    put(r[:-1], 3)
        return sorted(pats.items(), key=lambda kv: (kv[1], -len(kv[0])))

    def _sentence_ids(self, pattern: str, cap: int) -> list:
        if self._has_fts and (self._fts_word or len(pattern) >= 3):
            phrase = '"' + pattern.replace('"', '""') + '"'
            try:
                return [r[0] for r in self._q("SELECT rowid FROM sentences_fts WHERE sentences_fts MATCH ? LIMIT ?", (phrase, cap))]
            except sqlite3.OperationalError:                    # a pattern the full text syntax refuses: plain scan
                pass
        if self._fts_word:
            return [r[0] for r in self._q("SELECT id FROM sentences WHERE instr(lower(ja), lower(?)) > 0 LIMIT ?", (pattern, cap))]
        return [r[0] for r in self._q("SELECT id FROM sentences WHERE instr(ja, ?) > 0 LIMIT ?", (pattern, cap))]

    def sentences_for(self, e: Entry, limit: int = 5, offset: int = 0) -> SentenceResult:
        """Example sentences for an entry, best first: sentences that contain the exact written form, then the
        reading, then conjugated stems; shorter sentences first inside a group. A Japanese sentence with several
        English translations appears once with the translations joined. Pair duplicates are removed."""
        best: dict = {}                       # sentence id -> best pattern score
        capped = False
        for pat, score in self.sentence_patterns(e):
            ids = self._sentence_ids(pat, SENTENCE_CAP)
            capped = capped or len(ids) >= SENTENCE_CAP
            for i in ids:
                if i not in best or score < best[i]:
                    best[i] = score
        if not best:
            return SentenceResult([], 0, False)
        rows = []
        ids = list(best)
        for k in range(0, len(ids), 500):
            chunk = ids[k:k + 500]
            rows += self._q(f"SELECT id, ja, en FROM sentences WHERE id IN ({','.join('?' * len(chunk))})", chunk)
        grouped: dict = {}                    # ja -> (score, id, [en...])
        for sid, ja, en in rows:
            sc = best[sid]
            cur = grouped.get(ja)
            if cur is None:
                grouped[ja] = [sc, sid, [en] if en else []]
            else:
                cur[0] = min(cur[0], sc)
                cur[1] = min(cur[1], sid)
                if en and en not in cur[2]:
                    cur[2].append(en)
        ordered = sorted(grouped.items(), key=lambda kv: (kv[1][0], len(kv[0]), kv[1][1]))
        items = [Sentence(ja, " / ".join(v[2])) for ja, v in ordered]
        return SentenceResult(items[offset:offset + limit], len(items), capped or len(items) >= SENTENCE_CAP)

    # -- the user's own notes and recent entries
    def get_notes(self, e: Entry) -> dict:
        with self._lock:
            rows = self.ucon.execute("SELECT slot, value, reading FROM notes WHERE kind=? AND headword=? AND reading IN (?, '')",
                                     (e.kind, e.headword, e.reading)).fetchall()
        out = {}
        for slot, value, reading in sorted(rows, key=lambda r: r[2] != ""):   # exact reading overrides a legacy note
            out[slot] = value
        return out

    def set_note(self, e: Entry, slot: int, value: str):
        if slot not in NOTE_SLOTS:
            raise ValueError(f"note slot must be one of {NOTE_SLOTS}")
        value = (value or "").strip()
        with self._lock:
            if value:
                self.ucon.execute("INSERT OR REPLACE INTO notes (kind, headword, reading, slot, value) VALUES (?,?,?,?,?)",
                                  (e.kind, e.headword, e.reading, slot, value))
            else:
                self.ucon.execute("DELETE FROM notes WHERE kind=? AND headword=? AND reading=? AND slot=?",
                                  (e.kind, e.headword, e.reading, slot))
            self.ucon.commit()

    def add_recent(self, e: Entry):
        with self._lock:
            self.ucon.execute("INSERT OR REPLACE INTO recents (kind, headword, reading, ts) VALUES (?,?,?,?)",
                              (e.kind, e.headword, e.reading, time.time()))
            self.ucon.execute("DELETE FROM recents WHERE rowid NOT IN (SELECT rowid FROM recents ORDER BY ts DESC LIMIT ?)",
                              (RECENTS_KEPT,))
            self.ucon.commit()

    def recents(self, limit: int = 40) -> list:
        """Recently opened entries as Entry objects, newest first. Entries that are not in the current dictionary
        file any more are left out."""
        with self._lock:
            rows = self.ucon.execute("SELECT kind, headword, reading FROM recents ORDER BY ts DESC, rowid DESC LIMIT ?",
                                     (limit * 2,)).fetchall()
        out = []
        for kind, hw, reading in rows:
            e = self.find(kind, hw, reading)
            if e is not None:
                out.append(e)
            if len(out) >= limit:
                break
        return out

    def clear_recents(self):
        with self._lock:
            self.ucon.execute("DELETE FROM recents")
            self.ucon.commit()


def _init_user_db(con: sqlite3.Connection):
    """Create or upgrade the user file. Version 1 had notes keyed by (kind, headword, slot); notes are now also keyed
    by reading, because JMdict has many entries with the same headword. Old notes are kept (reading '')."""
    cols = [r[1] for r in con.execute("PRAGMA table_info(notes)")]
    if cols and "reading" not in cols:
        con.execute("BEGIN")
        try:
            con.execute("ALTER TABLE notes RENAME TO notes_v1")
            con.execute("CREATE TABLE notes (kind TEXT NOT NULL, headword TEXT NOT NULL, reading TEXT NOT NULL DEFAULT '', "
                        "slot INTEGER NOT NULL, value TEXT NOT NULL, PRIMARY KEY (kind, headword, reading, slot))")
            con.execute("INSERT INTO notes (kind, headword, reading, slot, value) SELECT kind, headword, '', slot, value FROM notes_v1")
            con.execute("DROP TABLE notes_v1")
            con.execute("COMMIT")
        except sqlite3.Error:
            con.execute("ROLLBACK")
            raise
    con.executescript(USER_SCHEMA)
    con.execute(f"PRAGMA user_version = {USER_SCHEMA_VERSION}")
    con.commit()


def load_dictionary(lang: LanguageSpec = JAPANESE, path=None, user_path=None, tokenizer=None, directory=None):
    """(Dictionary, DictStatus). Never raises. When the real file is missing or unusable the bundled sample is
    opened instead and the status says so (status.using_builtin_sample, state 'missing' or 'invalid')."""
    if path is None or user_path is None:
        dp, up = default_paths(lang)
        path = path or dp
        user_path = user_path or up
    st = inspect_db(path, lang, directory)
    if st.state == "upgrade":
        try:
            steps = upgrade_db(path)
            st = inspect_db(path, lang, directory)
            st.info["upgraded"] = steps
        except DictionaryError as exc:
            st = DictStatus("invalid", Path(path), f"The dictionary file {path} could not be upgraded: {exc}", st.command, st.info)
    if st.usable:
        try:
            return Dictionary(path, user_path, tokenizer, lang=lang), st
        except DictionaryError as exc:
            st = DictStatus("invalid", Path(path), str(exc) + f" Rebuild it with:  {st.command or build_command(lang)}",
                            st.command or build_command(lang), st.info)
    st.using_builtin_sample = True
    return Dictionary.builtin(user_path, tokenizer, lang=lang), st


# --------------------------------------------------------------------------------------------------------------
# back / forward
# --------------------------------------------------------------------------------------------------------------

class History:
    """Browser style navigation. A page is any hashable value."""

    def __init__(self):
        self._pages: list = []
        self._pos = -1

    @property
    def current(self):
        return self._pages[self._pos] if 0 <= self._pos < len(self._pages) else None

    @property
    def can_back(self) -> bool:
        return self._pos > 0

    @property
    def can_forward(self) -> bool:
        return 0 <= self._pos < len(self._pages) - 1

    def push(self, page):
        """Go to a new page. Anything that was forward of the current page is dropped. Going to the page you are
        already on does nothing."""
        if self.current == page:
            return
        del self._pages[self._pos + 1:]
        self._pages.append(page)
        self._pos = len(self._pages) - 1

    def replace(self, page):
        """Change the current page without adding a step (paging inside a list, selecting an entry)."""
        if self._pos < 0:
            self.push(page)
        else:
            self._pages[self._pos] = page

    def back(self):
        if self.can_back:
            self._pos -= 1
        return self.current

    def forward(self):
        if self.can_forward:
            self._pos += 1
        return self.current


# --------------------------------------------------------------------------------------------------------------
# what the Dictionary tab shows (view state, pages, history, HTML for an entry)
# --------------------------------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Page:
    mode: str = "home"               # home | browse | results | lookup
    kind: str | None = None          # vocab | grammar | kanji, or None for all kinds
    query: str = ""                  # search text or looked up text
    row: str = ""                    # kana row for browse ("" = all)
    common: bool = False             # browse: common words only
    number: int = 0                  # page number, 0 based
    sel: int | None = None           # id of the selected entry
    jlpt: str = ""                   # browse grammar: one JLPT level ("" = all)


@dataclass
class View:
    page: Page
    title: str = ""
    entries: list = field(default_factory=list)
    total: int = 0
    pages: int = 1
    selected: object = None          # Entry or None
    message: str = ""                # shown instead of the list when it is empty
    recents: list = field(default_factory=list)

    @property
    def is_home(self) -> bool:
        return self.page.mode == "home"

    @property
    def selected_index(self) -> int:
        if self.selected is None:
            return -1
        for i, e in enumerate(self.entries):
            if e.id == self.selected.id:
                return i
        return -1


class BrowserState:
    """Navigation state for one open dictionary."""

    def __init__(self, dic: Dictionary, page_size: int = PAGE_SIZE):
        self.dic = dic
        self.page_size = max(1, page_size)
        self.history = History()
        self.history.push(Page())

    # -- navigation (each returns the View to draw)
    @property
    def page(self) -> Page:
        return self.history.current or Page()

    @property
    def scope(self):
        """The kind a search typed now is limited to, or None for all kinds."""
        p = self.page
        return p.kind if p.mode in ("browse", "results") else None

    def _go(self, page: Page) -> View:
        self.history.push(page)
        return self.view()

    def home(self) -> View:
        return self._go(Page())

    def browse(self, kind: str, row: str = "", common: bool = False, jlpt: str = "") -> View:
        if kind not in self.dic.lang.kinds:
            raise ValueError(f"unknown kind {kind!r}")
        if jlpt and jlpt not in JLPT_RANK:
            raise ValueError(f"unknown JLPT level {jlpt!r}")
        return self._go(Page("browse", kind, "", row, common, jlpt=jlpt if kind == "grammar" else ""))

    def search(self, query: str, kind: str | None = "scope") -> View:
        """Search in the current scope (the kind being browsed), or in `kind` (None = everything)."""
        q = (query or "").strip()
        if not q:
            return self.view()
        if kind == "scope":
            kind = self.scope
        return self._go(Page("results", kind, q))

    def lookup(self, text: str) -> View:
        """Text selected elsewhere in the app. One match opens it directly; several give a list."""
        q = clean_selection(text)
        found = self.dic.lookup(q) if q else []
        page = Page("lookup", None, q, sel=found[0].id if len(found) == 1 else None)
        v = self._go(page)
        if len(found) == 1:
            self.dic.add_recent(found[0])
        return v

    def open_recent(self, entry) -> View:
        """An entry from RECENTS: a search for its headword with that entry selected."""
        self.dic.add_recent(entry)
        return self._go(Page("results", None, entry.headword, sel=entry.id))

    def goto(self, number: int) -> View:
        p = self.page
        if p.mode == "home":
            return self.view()
        self.history.replace(replace(p, number=max(0, number), sel=None))
        return self.view()

    def next_page(self) -> View:
        return self.goto(self.page.number + 1)

    def prev_page(self) -> View:
        return self.goto(self.page.number - 1)

    def select(self, entry_id: int):
        """The user clicked an entry. Kept in the history entry (so back / forward restore it) and added to recents."""
        e = self.dic.get(entry_id)
        if e is not None:
            self.history.replace(replace(self.page, sel=e.id))
            self.dic.add_recent(e)
        return e

    def back(self) -> View:
        self.history.back()
        return self.view()

    def forward(self) -> View:
        self.history.forward()
        return self.view()

    @property
    def can_back(self) -> bool:
        return self.history.can_back

    @property
    def can_forward(self) -> bool:
        return self.history.can_forward

    # -- computing what to show
    def _slice(self, found: list, p: Page):
        pages = max(1, math.ceil(len(found) / self.page_size))
        n = min(p.number, pages - 1)
        return found[n * self.page_size:(n + 1) * self.page_size], n, pages

    def view(self) -> View:
        p = self.page
        dic, size = self.dic, self.page_size
        if p.mode == "home":
            names = [KIND_LABELS[k] for k in dic.lang.kinds]
            pick = ", ".join(names[:-1]) + (" or " if len(names) > 1 else "") + names[-1]
            return View(p, "Recents", recents=dic.recents(), message=f"Nothing opened yet. Search above, or pick {pick} to browse.")
        if p.mode == "browse":
            total = dic.browse_count(p.kind, p.row, p.common, p.jlpt)
            pages = max(1, math.ceil(total / size))
            n = min(p.number, pages - 1)
            entries = dic.browse(p.kind, p.row, p.common, offset=n * size, limit=size, jlpt=p.jlpt)
            bits = [KIND_LABELS[p.kind]]
            if p.jlpt:
                bits.append(p.jlpt)
            if p.row:
                bits.append("other" if p.row == OTHER_ROW else f"{p.row} {dic.lang.row_label}" if dic.lang.script == "ja" else f"{dic.lang.row_label} {p.row}")
            if p.common:
                bits.append("common only")
            title, empty = " \u00b7 ".join(bits), "No entries here."
        elif p.mode == "results":
            total = dic.search_count(p.query, p.kind)
            pages = max(1, math.ceil(total / size))
            n = min(p.number, pages - 1)
            entries = dic.search(p.query, p.kind, limit=size, offset=n * size)
            scope = f" in {KIND_LABELS[p.kind]}" if p.kind else ""
            title, empty = f"\u201c{p.query}\u201d{scope}", f"No match for \u201c{p.query}\u201d."
        elif p.mode == "lookup":
            found = dic.lookup(p.query) if p.query else []
            total = len(found)
            entries, n, pages = self._slice(found, p)
            title, empty = f"Lookup: \u201c{p.query}\u201d", f"No match for \u201c{p.query}\u201d."
        else:
            raise ValueError(f"unknown page mode {p.mode!r}")
        selected = next((e for e in entries if e.id == p.sel), None) or (entries[0] if entries else None)
        fixed = replace(p, number=n, sel=selected.id if selected else None)
        if fixed != p:
            self.history.replace(fixed)
        return View(fixed, title, entries, total, pages, selected, "" if entries else empty)


# --------------------------------------------------------------------------------------------------------------
# text for the detail panel and the status line (HTML for QLabel rich text)
# --------------------------------------------------------------------------------------------------------------

MUTED = "#85858d"
DOT = " \u00b7 "
COMMA = "\u3001"          # Japanese comma used between readings and written forms


def _e(s) -> str:
    return html.escape(str(s))


def pos_label(code: str) -> str:
    return POS_NAMES.get(code, code)


def _entry_html_other(e: Entry) -> str:
    """Chinese words, hanzi and German / French entries."""
    src = e.extra.get("src")
    out = [f"<div style='font-size:34px'><b>{_e(e.headword)}</b></div>"]
    tags = [KIND_LABELS.get(e.kind, e.kind)]
    if src == "wikt" and e.extra.get("pos"):
        tags.append(pos_name(e.extra["pos"]))
    if e.kind in ("vocab", "hanzi") and e.common:
        tags.append("common")
    out.append(f"<div style='color:{MUTED}'>{_e(DOT.join(tags))}</div>")
    if src in ("cedict", "hanzi"):
        if e.reading:
            out.append(f"<div style='font-size:20px'>{_e(e.reading)}</div>")
        trad = [w for w in e.written_forms if w != e.headword]
        if trad:
            out.append(f"<div style='color:{MUTED}'>Traditional: {_e(COMMA.join(trad))}</div>")
        if e.extra.get("cl"):
            out.append(f"<div style='color:{MUTED}'>Classifier: {_e(COMMA.join(e.extra['cl']))}</div>")
    else:
        if e.extra.get("article"):
            out.append(f"<div style='font-size:18px'>{_e(e.extra['article'])} {_e(e.headword)}</div>")
        if e.extra.get("head"):
            out.append(f"<div style='font-size:16px'>{_e(e.extra['head'])}</div>")
        if e.extra.get("ipa"):
            out.append(f"<div style='color:{MUTED}'>{_e(e.extra['ipa'])}</div>")
    senses = e.senses
    if senses:
        out.append("<div style='margin-top:8px'>")
        for i, sn in enumerate(senses, 1):
            gloss = "; ".join(sn.get("gloss", []))
            lead = f"<span style='color:{MUTED}'>{_e(sn['reading'])}</span> " if sn.get("reading") else ""
            line = f"<b>{i}.</b> {lead}{_e(gloss)}" if len(senses) > 1 else f"{lead}{_e(gloss)}"
            bits = [pos_label(x) for x in sn.get("pos", [])] + list(sn.get("tags", []))[:5]
            if bits:
                line += f" <span style='color:{MUTED}'>({_e(', '.join(bits))})</span>"
            out.append(f"<div>{line}</div>")
        out.append("</div>")
    forms = e.extra.get("forms")
    if forms:
        more = f" \u2026 (+{len(forms) - 24})" if len(forms) > 24 else ""
        out.append(f"<div style='color:{MUTED}; margin-top:6px'>Forms: {_e(', '.join(forms[:24]))}{more}</div>")
    return "".join(out)


def entry_html(e: Entry, lang=None) -> str:
    """All readings, all written forms and every sense of an entry. Nothing is collapsed to a single meaning."""
    if (lang is not None and lang.script != "ja") or e.extra.get("src") in ("cedict", "hanzi", "wikt"):
        return _entry_html_other(e)
    out = [f"<div style='font-size:34px'><b>{_e(e.headword)}</b></div>"]
    tags = [KIND_LABELS.get(e.kind, e.kind)]
    if e.kind == "vocab" and e.common:
        tags.append("common")
    if e.jlpt:
        tags.append(f"JLPT {e.jlpt}")
    out.append(f"<div style='color:{MUTED}'>{_e(DOT.join(tags))}</div>")
    if e.kind == "vocab":
        readings = [r for r in e.readings if r]
        if readings:
            out.append(f"<div style='font-size:18px'>{_e(COMMA.join(readings))}</div>")
        others = [w for w in e.written_forms if w != e.headword]
        if others:
            out.append(f"<div style='color:{MUTED}'>Also written: {_e(COMMA.join(others))}</div>")
    elif e.reading and not (e.kind == "grammar" and e.reading == e.headword):
        out.append(f"<div style='font-size:18px'>{_e(e.reading)}</div>")
    if e.kind == "grammar" and e.extra.get("romaji"):
        out.append(f"<div style='color:{MUTED}'>{_e(e.extra['romaji'])}</div>")
    if e.kind == "kanji":
        bits = []
        if e.extra.get("onyomi"):
            bits.append(f"On: {_e(e.extra['onyomi'])}")
        if e.extra.get("kunyomi"):
            bits.append(f"Kun: {_e(e.extra['kunyomi'])}")
        if e.extra.get("strokes"):
            bits.append(f"{_e(e.extra['strokes'])} strokes")
        if bits:
            out.append(f"<div style='color:{MUTED}'>{'&nbsp;&nbsp;&nbsp;'.join(bits)}</div>")
    if e.kind == "grammar" and e.extra.get("connection"):
        out.append(f"<div style='color:{MUTED}'>Connection: {_e(e.extra['connection'])}</div>")
    senses = e.senses
    if senses:
        out.append("<div style='margin-top:8px'>")
        for i, s in enumerate(senses, 1):
            pos = ", ".join(pos_label(p) for p in s.get("pos", []))
            gloss = "; ".join(s.get("gloss", []))
            line = f"<b>{i}.</b> {_e(gloss)}" if len(senses) > 1 else _e(gloss)
            if pos:
                line += f" <span style='color:{MUTED}'>({_e(pos)})</span>"
            out.append(f"<div>{line}</div>")
        out.append("</div>")
    return "".join(out)


def sentences_html(result: SentenceResult) -> str:
    if not result.items:
        return f"<span style='color:{MUTED}'>No example sentences for this entry.</span>"
    parts = []
    for s in result.items:
        parts.append(f"<div style='margin-bottom:10px'><div style='font-size:16px'>{_e(s.ja)}</div>"
                     + (f"<div style='color:{MUTED}'>{_e(s.en)}</div>" if s.en else "") + "</div>")
    return "".join(parts)


def sentence_count_text(result: SentenceResult) -> str:
    """'3 of 37' (shown of available); 'of 400+' when the search stopped at its cap."""
    if result.total == 0:
        return "no examples"
    return f"{len(result.items)} of {result.total}{'+' if result.capped else ''}"


def row_texts(e: Entry, lang=None) -> tuple:
    """(title line, detail line) for one list row. Entries with the same headword stay distinguishable by reading
    and meaning."""
    src = e.extra.get("src")
    if src in ("cedict", "hanzi"):
        head = f"{e.headword}  \u3010{e.reading}\u3011" if e.reading else e.headword
        tag = KIND_LABELS.get(e.kind, e.kind) if e.kind != "vocab" else ""
        detail = e.short_meaning(110) + (f"   \u00b7 {tag}" if tag else "") + ("   \u00b7 common" if e.common else "")
        return head, detail
    if src == "wikt":
        art = e.extra.get("article", "")
        head = f"{art} {e.headword}" if art else e.headword
        if e.extra.get("ipa"):
            head += f"  \u3010{e.extra['ipa']}\u3011"
        lead = pos_name(e.extra.get("pos", ""))
        tag = "   \u00b7 phrase" if e.kind == "phrase" else "   \u00b7 common" if e.common else ""
        return head, f"{lead} \u00b7 {e.short_meaning(100)}{tag}" if lead else e.short_meaning(110) + tag
    head = e.headword
    reading = COMMA.join(r for r in e.readings if r) if e.kind == "vocab" else e.reading
    if reading and reading != head:
        head = f"{head}  \u3010{reading}\u3011"
    tag = KIND_LABELS.get(e.kind, e.kind) if e.kind != "vocab" else ("common" if e.common else "")
    detail = e.short_meaning(110)
    return head, f"{detail}   \u00b7 {tag}" if tag else detail


def status_summary(st: DictStatus, dic: Dictionary) -> dict:
    """Everything the bottom bar and the banner say.
        name     'Japanese'
        counts   '219,000 words · 13,000 kanji · 10 grammar points · 250,000 example sentences'
        source   what it was built from, and when
        banner   a message to show prominently (empty when the dictionary is complete and current)
        command  the exact command to run, if there is something to do
        level    ok | warn | error"""
    counts = dic.counts()
    name = dic.meta.get("dictionary_name") or dic.lang.name
    parts = [f"{counts.get(k, 0):,} {label}" for k, label in dic.lang.count_parts] + [f"{counts.get('sentences', 0):,} example sentences"]
    sources = dic.meta.get("sources") or {}
    if st.using_builtin_sample:
        src = "Built-in sample only (not the full dictionary)"
    elif dic.is_sample:
        src = "Sample database (not the full dictionary)"
    else:
        labels = [v.get("label", k) for k, v in sources.items()]
        when = str(dic.meta.get("imported_at", "")).replace("T", " ").replace("Z", " UTC")
        src = ("Source: " + ", ".join(labels) if labels else "Imported dictionary") + (f"  \u00b7  imported {when}" if when else "")
        if st.state == "ready":
            src += "  \u00b7  up to date"
    level = {"ready": "ok"}.get(st.state, "error" if st.state in ("missing", "invalid") else "warn")
    return {"name": name, "counts": "  \u00b7  ".join(parts), "source": src, "banner": st.message, "command": st.command,
            "level": level, "state": st.state}


# --------------------------------------------------------------------------------------------------------------
# building the database from the downloaded files
# --------------------------------------------------------------------------------------------------------------

_COMMON_PRI = ("news1", "ichi1", "spec1", "spec2", "gai1")
_ENTITY_DEF = re.compile(r'<!ENTITY\s+([\w-]+)\s+"[^"]*">')
_ENTITY_REF = re.compile(r"&([\w-]+);")
_XML_BUILTIN = {"amp", "lt", "gt", "quot", "apos"}
_XML_LANG = "{http://www.w3.org/XML/1998/namespace}lang"
MAX_SENTENCE_CHARS = 200
TAB = "\t"


class DictBuildError(Exception):
    """A source file is missing or malformed. The message says which file and what is wrong."""


def log(msg: str):
    print(msg, flush=True)


# --------------------------------------------------------------------------------------------------------------
# reading files
# --------------------------------------------------------------------------------------------------------------

def open_text(path):
    """Text stream for a plain, .gz or .bz2 file."""
    p = str(path)
    if p.endswith(".gz"):
        return io.TextIOWrapper(gzip.open(p, "rb"), encoding="utf-8")
    if p.endswith(".bz2"):
        return io.TextIOWrapper(bz2.open(p, "rb"), encoding="utf-8")
    return open(p, encoding="utf-8", newline="")


_READ_ERRORS = (OSError, EOFError, zlib.error, UnicodeDecodeError)       # gzip.BadGzipFile is an OSError


def _damaged(what: str, path, exc: Exception) -> DictBuildError:
    return DictBuildError(f"{what} {path}: the file is damaged or incomplete ({exc.__class__.__name__}: {exc}). "
                          "Download it again.")


def _lines(path, what: str):
    """Yield lines, turning a damaged or truncated archive into a DictBuildError that names the file."""
    try:
        with open_text(path) as f:
            for line in f:
                yield line
    except _READ_ERRORS as exc:
        raise _damaged(what, path, exc) from exc


def file_facts(path) -> dict:
    p = Path(path)
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return {"file": p.name, "size": p.stat().st_size, "sha256": h.hexdigest()}


def check_file(path, what: str) -> Path:
    p = Path(path)
    if not p.exists():
        raise DictBuildError(f"{what}: {p} does not exist.")
    if not p.is_file():
        raise DictBuildError(f"{what}: {p} is not a file.")
    if p.stat().st_size == 0:
        raise DictBuildError(f"{what}: {p} is empty.")
    return p


def _head_text(path, what: str, n: int = 65536) -> str:
    try:
        with open_text(path) as f:
            return f.read(n)
    except _READ_ERRORS as exc:
        raise DictBuildError(f"{what} {path}: cannot be read ({exc.__class__.__name__}: {exc}). Is it really a "
                             "gzip/bzip2/text file of the right kind? Download it again.") from exc


# --------------------------------------------------------------------------------------------------------------
# validation before anything is imported
# --------------------------------------------------------------------------------------------------------------

def _first_rows(path, what: str, limit: int = 60) -> list:
    rows = []
    for line in _lines(path, what):
        line = line.rstrip("\r\n")
        if line.strip():
            rows.append(line.split(TAB))
            if len(rows) >= limit:
                break
    return rows


_CEDICT_LINE = re.compile(r"^\S+ \S+ \[[^\]]*\] /.*/\s*$")


def validate_source(key: str, path) -> Path:
    """Cheap checks that catch the usual mistakes before a long import: wrong or missing file, an HTML page saved
    instead of the data, a truncated download, the wrong kind of file. Raises DictBuildError."""
    spec = SOURCES[key]
    what = spec.label
    p = check_file(path, what)
    fmt = spec.fmt
    if fmt == "jmdict":
        if "<JMdict" not in _head_text(p, what):
            raise DictBuildError(f"{what}: {p} does not look like JMdict (no <JMdict> root element). "
                                 f"Expected {spec.filenames[0]} from {spec.url}")
    elif fmt == "kanjidic":
        if "<kanjidic2" not in _head_text(p, what):
            raise DictBuildError(f"{what}: {p} does not look like KANJIDIC2 (no <kanjidic2> root element). "
                                 f"Expected {spec.filenames[0]} from {spec.url}")
    elif fmt == "tatoeba":
        rows = _first_rows(p, what)
        if not rows:
            raise DictBuildError(f"{what}: {p} has no data lines.")
        for r in rows:
            if len(r) < 3 or not r[0].isdigit():
                shown = TAB.join(r)[:80]
                raise DictBuildError(f"{what}: {p} must have three tab separated columns (id, language, text); found: {shown!r}")
            if r[1] != spec.code:
                raise DictBuildError(f"{what}: {p} holds language {r[1]!r}, expected {spec.code!r}. "
                                     "Did you swap the sentence files?")
    elif fmt == "links":
        rows = _first_rows(p, what)
        if not rows:
            raise DictBuildError(f"{what}: {p} has no data lines.")
        for r in rows:
            if len(r) < 2 or not r[0].isdigit() or not r[1].isdigit():
                shown = TAB.join(r)[:80]
                raise DictBuildError(f"{what}: {p} must have two tab separated sentence ids per line; found: {shown!r}")
    elif fmt == "cedict":
        head = _head_text(p, what, 16384)
        lines = [ln for ln in head.splitlines() if ln.strip() and not ln.startswith("#")][:40]
        if "<html" in head.lower() or not lines or not any(_CEDICT_LINE.match(ln) for ln in lines):
            raise DictBuildError(f"{what}: {p} does not look like CC-CEDICT (lines like '你好 你好 [ni3 hao3] /hello/'). "
                                 f"Expected {spec.filenames[0]} from {spec.url}")
    elif fmt == "wikt":
        kind, first = wikt_file_kind(p, spec.code, what)
        if kind is None:
            raise DictBuildError(f"{what}: {p} is not a {spec.label} file ({first}). Expected {spec.asset_name}; "
                                 "make it with:  python ocr_dict.py download --upstream --lang " + spec.code)
    elif fmt == "freq":
        rows = [ln.split() for ln in itertools.islice((x for x in _lines(p, what) if x.strip()), 40)]
        if not rows or not all(len(r) == 2 and r[1].isdigit() for r in rows[:20]):
            raise DictBuildError(f"{what}: {p} must have lines of 'word count'. Expected {spec.filenames[0]} from {spec.url}")
    return p


# --------------------------------------------------------------------------------------------------------------
# JMdict
# --------------------------------------------------------------------------------------------------------------

def _expand(text: str, names: set) -> bytes:
    if names:
        text = _ENTITY_REF.sub(lambda m: m.group(1) if m.group(1) in names else m.group(0), text)
    return text.encode("utf-8")


def _jmdict_xml(path):
    """Yield UTF-8 byte chunks of the JMdict XML with its DTD removed and part-of-speech entities replaced by their
    short codes ('v1', 'n', 'adj-i'). ElementTree cannot expand JMdict's ~100 thousand entity references (the XML
    parser limits entity expansion), and the codes are exactly what is stored."""
    names: set = set()
    header, in_header = [], True
    batch, size = [], 0
    for line in _lines(path, "JMdict"):
        if in_header:
            header.append(line)
            text = "".join(header)
            m = re.search(r"<JMdict[\s>]", text.replace("<!DOCTYPE JMdict", "<!DOCTYPE X"))
            if m:
                start = text.find("<!DOCTYPE")
                if start != -1:
                    end = text.find("]>", start)
                    names = set(_ENTITY_DEF.findall(text[start:end if end != -1 else None])) - _XML_BUILTIN
                    if end != -1:
                        text = text[:start] + text[end + 2:]
                yield text.encode("utf-8")
                in_header = False
            elif len(header) > 20000:
                raise DictBuildError(f"JMdict {path}: no <JMdict> root element found. Not a JMdict file?")
            continue
        batch.append(line)
        size += len(line)
        if size > 1 << 20:
            yield _expand("".join(batch), names)
            batch, size = [], 0
    if in_header:
        raise DictBuildError(f"JMdict {path}: no <JMdict> root element found. Not a JMdict file?")
    if batch:
        yield _expand("".join(batch), names)


def _pull_entries(chunks, tag: str, root_tag: str, what: str, path):
    """Yield each finished <tag> element from XML given as byte chunks. Checks the root element, turns XML errors
    into DictBuildError."""
    parser = ET.XMLPullParser(events=("start", "end"))
    root_checked = False
    try:
        for chunk in chunks:
            parser.feed(chunk)
            for ev, el in parser.read_events():
                if ev == "start" and not root_checked:
                    root_checked = True
                    if el.tag != root_tag:
                        raise DictBuildError(f"{what} {path}: root element is <{el.tag}>, expected <{root_tag}>.")
                elif ev == "end" and el.tag == tag:
                    yield el
        parser.close()
    except ET.ParseError as exc:
        raise DictBuildError(f"{what} {path}: malformed XML ({exc}).") from exc


def parse_jmdict(path, stats: dict | None = None):
    """Yield one dict per JMdict entry: headword, reading, kanji (written forms), kana (readings), senses
    [{pos, gloss, misc}], search_kanji (all written forms, including search-only ones), rank, freq."""
    stats = stats if stats is not None else {}
    stats.setdefault("skipped_entries", 0)
    n = 0
    for el in _pull_entries(_jmdict_xml(path), "entry", "JMdict", "JMdict", path):
        n += 1
        kebs = []                         # (text, search_only, priorities)
        for k in el.findall("k_ele"):
            t = (k.findtext("keb") or "").strip()
            if t:
                kebs.append((t, any((i.text or "") == "sK" for i in k.findall("ke_inf")), [p.text or "" for p in k.findall("ke_pri")]))
        rebs = []                         # (text, restrict-to-kanji list or None, no-kanji flag, priorities)
        for r in el.findall("r_ele"):
            t = (r.findtext("reb") or "").strip()
            if t:
                restr = [x.text for x in r.findall("re_restr") if x.text]
                rebs.append((t, restr or None, r.find("re_nokanji") is not None, [p.text or "" for p in r.findall("re_pri")]))
        senses, pos = [], []
        for s in el.findall("sense"):
            sp = [p.text for p in s.findall("pos") if p.text]
            if sp:
                pos = sp                  # JMdict lists the part of speech once; it applies to the senses that follow
            glosses = [g.text.strip() for g in s.findall("gloss")
                       if g.text and g.text.strip() and g.get(_XML_LANG, "eng") == "eng"]
            if glosses:
                senses.append({"pos": list(pos), "gloss": glosses, "misc": [m.text for m in s.findall("misc") if m.text]})
        if not rebs or not senses:
            stats["skipped_entries"] += 1
            el.clear()
            continue
        display = [t for t, search_only, _p in kebs if not search_only]
        headword = display[0] if display else (kebs[0][0] if kebs else rebs[0][0])
        reading = next((t for t, restr, nokanji, _p in rebs
                        if (restr is None or headword in restr) and not (nokanji and kebs)), rebs[0][0])
        pri = [p for _t, _s, ps in kebs for p in ps] + [p for *_x, ps in rebs for p in ps]
        nf = [int(m.group(1)) for p in pri for m in [re.fullmatch(r"nf(\d+)", p)] if m]
        yield {"headword": headword, "reading": reading, "kanji": display, "kana": [t for t, *_r in rebs],
               "search_kanji": [t for t, _s, _p in kebs], "senses": senses,
               "rank": 0 if any(p in _COMMON_PRI for p in pri) else 1, "freq": min(nf) if nf else 99}
        el.clear()
    if n == 0:
        raise DictBuildError(f"JMdict {path}: no <entry> elements found.")


# --------------------------------------------------------------------------------------------------------------
# KANJIDIC2
# --------------------------------------------------------------------------------------------------------------

def parse_kanjidic(path, stats: dict | None = None):
    stats = stats if stats is not None else {}
    stats.setdefault("skipped_kanji", 0)

    def chunks():
        buf = []
        for line in _lines(path, "KANJIDIC2"):
            buf.append(line)
            if len(buf) >= 4000:
                yield "".join(buf).encode("utf-8")
                buf = []
        if buf:
            yield "".join(buf).encode("utf-8")

    n = 0
    for el in _pull_entries(chunks(), "character", "kanjidic2", "KANJIDIC2", path):
        n += 1
        lit = (el.findtext("literal") or "").strip()
        on, kun, mean = [], [], []
        for r in el.iter("reading"):
            if r.text and r.get("r_type") == "ja_on":
                on.append(r.text)
            elif r.text and r.get("r_type") == "ja_kun":
                kun.append(r.text)
        for m in el.iter("meaning"):
            if m.text and m.get("m_lang") in (None, "en"):
                mean.append(m.text)
        if not lit:
            stats["skipped_kanji"] += 1
            el.clear()
            continue
        misc = el.find("misc")
        strokes = misc.findtext("stroke_count") if misc is not None else None
        grade = misc.findtext("grade") if misc is not None else None
        freq = misc.findtext("freq") if misc is not None else None
        yield {"headword": lit, "onyomi": "、".join(on), "kunyomi": "、".join(kun), "meaning": "; ".join(mean),
               "strokes": int(strokes) if strokes and strokes.isdigit() else None,
               "rank": 0 if grade and grade.isdigit() else 1, "freq": int(freq) if freq and freq.isdigit() else 99}
        el.clear()
    if n == 0:
        raise DictBuildError(f"KANJIDIC2 {path}: no <character> elements found.")


# --------------------------------------------------------------------------------------------------------------
# Tatoeba
# --------------------------------------------------------------------------------------------------------------

def _tsv(path, what: str, min_cols: int):
    for no, line in enumerate(_lines(path, what), 1):
        line = line.rstrip("\r\n")
        if not line.strip():
            continue
        parts = line.split(TAB)
        if len(parts) < min_cols:
            raise DictBuildError(f"{what} {path}, line {no}: expected {min_cols} tab separated columns, found {len(parts)}.")
        yield no, parts


def read_tatoeba(jpn_path, eng_path, links_path, stats: dict | None = None, name: str = "Japanese") -> list:
    """[(japanese, english)] with every translation linked to a Japanese sentence.

    * Links are treated as undirected pairs, so a file that lists (jpn, eng), (eng, jpn) or both works.
    * A Japanese sentence with several translations gives several pairs.
    * Duplicate links and duplicate (japanese, english) pairs are dropped.
    * A link to an English id that is not in the English file (a missing translation) is skipped and counted.
    * Sentences longer than MAX_SENTENCE_CHARS are skipped and counted."""
    stats = stats if stats is not None else {}
    for k in ("links", "duplicate_links", "missing_translations", "too_long", "duplicate_pairs"):
        stats.setdefault(k, 0)
    jpn = {}
    for no, p in _tsv(jpn_path, f"Tatoeba {name} sentences", 3):
        if not p[0].isdigit():
            raise DictBuildError(f"Tatoeba {name} sentences {jpn_path}, line {no}: first column must be a number.")
        jpn[p[0]] = p[2]
    if not jpn:
        raise DictBuildError(f"Tatoeba {name} sentences {jpn_path}: no sentences.")
    linked, seen = [], set()
    for no, p in _tsv(links_path, "Tatoeba links", 2):
        if not (p[0].isdigit() and p[1].isdigit()):
            raise DictBuildError(f"Tatoeba links {links_path}, line {no}: ids must be numbers.")
        stats["links"] += 1
        a, b = p[0], p[1]
        pair = (a, b) if a in jpn else (b, a) if b in jpn else None
        if pair is None:
            continue
        if pair in seen:
            stats["duplicate_links"] += 1
            continue
        seen.add(pair)
        linked.append(pair)
    want = {e for _j, e in linked}
    eng = {}
    for no, p in _tsv(eng_path, "Tatoeba English sentences", 3):
        if p[0] in want:
            eng[p[0]] = p[2]
    out, pairs = [], set()
    for jid, eid in linked:
        en = eng.get(eid)
        if not en:
            stats["missing_translations"] += 1
            continue
        ja = jpn[jid]
        if len(ja) > MAX_SENTENCE_CHARS or len(en) > MAX_SENTENCE_CHARS * 2:
            stats["too_long"] += 1
            continue
        if (ja, en) in pairs:
            stats["duplicate_pairs"] += 1
            continue
        pairs.add((ja, en))
        out.append((ja, en))
    return out


# --------------------------------------------------------------------------------------------------------------
# CC-CEDICT
# --------------------------------------------------------------------------------------------------------------

_CEDICT_RE = re.compile(r"^(\S+) (\S+) \[([^\]]*)\] /(.*)/\s*$")
_CL_ITEM = re.compile(r"(?:([^\s\[\]|,]+)\|)?([^\s\[\]|,]+)\[([^\]]+)\]")


def parse_cedict(path, stats: dict | None = None):
    """Yield {trad, simp, pinyin, glosses, cl} per CC-CEDICT line. Classifiers ('CL:个[ge4]') are split off the meanings."""
    stats = stats if stats is not None else {}
    stats.setdefault("skipped_lines", 0)
    n = 0
    for line in _lines(path, "CC-CEDICT"):
        line = line.rstrip("\r\n")
        if not line.strip() or line.startswith("#"):
            continue
        m = _CEDICT_RE.match(line)
        if not m:
            stats["skipped_lines"] += 1
            continue
        trad, simp, py, body = m.groups()
        glosses, cl = [], []
        for g in (x.strip() for x in body.split("/")):
            if not g:
                continue
            if g.startswith("CL:"):
                cl += [f"{mm.group(2)} ({pinyin_marks(mm.group(3))})" for mm in _CL_ITEM.finditer(g[3:])]
            else:
                glosses.append(tidy_cedict_gloss(g))
        if not glosses:
            stats["skipped_lines"] += 1
            continue
        n += 1
        yield {"trad": trad, "simp": simp, "pinyin": py, "glosses": glosses, "cl": cl}
    if n == 0:
        raise DictBuildError(f"CC-CEDICT {path}: no dictionary lines found.")


# --------------------------------------------------------------------------------------------------------------
# Wiktionary (German, French) through Wiktextract / kaikki.org
# --------------------------------------------------------------------------------------------------------------

_FORM_SKIP_TAGS = frozenset({"table-tags", "inflection-template", "class", "romanization", "no-table-tags"})
_SENSE_SKIP_TAGS = frozenset({"form-of", "alt-of", "no-gloss", "table-tags", "inflection-template", "canonical"})
_FORM_SKIP_TEXT = frozenset({"", "-", "\u2014", "\u2013", "no-table-tags"})


def slim_wikt_record(obj: dict, code: str):
    """One Wiktextract entry -> the small record the importer reads, or None.

    Lemma:            {"w": word, "p": pos, "s": [{"g": [gloss], "t": [tags]}], "f": [inflected forms], "h": headline, "i": ipa}
    Inflected form:   {"w": word, "p": pos, "o": [lemmas]}   (only 'form of X' senses: kept as another way to find X)
    Everything else Wiktextract stores (etymology, translations, audio, categories ...) is dropped."""
    if not isinstance(obj, dict) or obj.get("lang_code") != code:
        return None
    word, pos = (obj.get("word") or "").strip(), obj.get("pos") or ""
    if not word or not pos or pos in SKIP_POS:
        return None
    glossed = [sn for sn in (obj.get("senses") or []) if isinstance(sn, dict) and sn.get("glosses")]
    if not glossed:
        return None
    if all(sn.get("form_of") for sn in glossed):
        lemmas: list = []
        for sn in glossed:
            for fo in sn["form_of"]:
                w = fo.get("word") if isinstance(fo, dict) else fo
                if isinstance(w, str) and w and w not in lemmas:
                    lemmas.append(w)
        return {"w": word, "p": pos, "o": lemmas[:4]} if lemmas else None
    senses = []
    for sn in glossed:
        gl = [g.strip() for g in sn["glosses"] if isinstance(g, str) and g.strip()]
        if not gl:
            continue
        tags = [t for t in list(sn.get("tags") or []) + list(sn.get("raw_tags") or [])
                if isinstance(t, str) and t not in _SENSE_SKIP_TAGS]
        senses.append({"g": [": ".join(gl)], "t": list(dict.fromkeys(tags))[:5]})
    if not senses:
        return None
    forms: list = []
    for f in obj.get("forms") or []:
        if not isinstance(f, dict):
            continue
        text = (f.get("form") or "").strip()
        if text in _FORM_SKIP_TEXT or text == word or text in forms or _FORM_SKIP_TAGS & set(f.get("tags") or ()):
            continue
        forms.append(text)
    head = next((h.get("expansion") for h in obj.get("head_templates") or [] if isinstance(h, dict) and h.get("expansion")), "")
    ipa = next((x.get("ipa") for x in obj.get("sounds") or [] if isinstance(x, dict) and isinstance(x.get("ipa"), str)), "")
    rec: dict = {"w": word, "p": pos, "s": senses}
    if forms:
        rec["f"] = forms[:120]
    if head:
        rec["h"] = " ".join(head.split())[:300]
    if ipa:
        rec["i"] = ipa
    return rec


def wikt_header(code: str) -> str:
    return json.dumps({"slim": "wikt", "lang": code, "version": 1, "made": time.strftime("%Y-%m-%d", time.gmtime())})


def wikt_file_kind(path, code: str, what: str = "Wiktionary") -> tuple:
    """('slim' | 'raw', '') for a file this importer can read, otherwise (None, why)."""
    for line in _lines(path, what):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            return None, "the first line is not JSON"
        if isinstance(obj, dict) and obj.get("slim") == "wikt":
            return ("slim", "") if obj.get("lang") == code else (None, f"it is the {obj.get('lang')!r} file")
        if isinstance(obj, dict) and "word" in obj and "lang_code" in obj:
            return ("raw", "") if obj["lang_code"] == code else (None, f"it holds language {obj['lang_code']!r}")
        return None, "the first line is not a Wiktextract entry"
    return None, "the file is empty"


def read_wikt(path, code: str, stats: dict | None = None):
    """Yield slim records from a file made by `download` (slim) or a Wiktextract / kaikki.org JSONL of that language (raw)."""
    stats = stats if stats is not None else {}
    stats.setdefault("bad_lines", 0)
    total = 0
    for line in _lines(path, "Wiktionary"):
        line = line.strip()
        if not line:
            continue
        total += 1
        try:
            obj = json.loads(line)
        except ValueError:
            stats["bad_lines"] += 1
            if stats["bad_lines"] > 50 and stats["bad_lines"] > total // 1000:
                raise DictBuildError(f"Wiktionary {path}: too many lines are not valid JSON; the file is damaged. Download it again.")
            continue
        if not isinstance(obj, dict) or obj.get("slim"):
            continue
        rec = obj if "w" in obj else slim_wikt_record(obj, code)
        if rec:
            yield rec


def slim_wikt_stream(lines, targets: dict, progress=lambda m: None, every: int = 2_000_000) -> dict:
    """Read Wiktextract JSONL lines (bytes) once and write the slim file of every language in `targets`
    ({language code: path}). The input may hold other languages too (the raw dump of the whole English Wiktionary).
    Returns {code: records written}."""
    import gzip as _gz
    writers = {c: _gz.open(pth, "wt", encoding="utf-8", compresslevel=6) for c, pth in targets.items()}
    pats = {c: (f'"lang_code": "{c}"'.encode(), f'"lang_code":"{c}"'.encode()) for c in targets}
    written = {c: 0 for c in targets}
    bad = 0
    try:
        for w in writers.values():
            w.write(wikt_header(next(c for c, x in writers.items() if x is w)) + "\n")
        for n, raw in enumerate(lines, 1):
            for c, (a, b) in pats.items():
                if a in raw or b in raw:                          # cheap test first: most lines are other languages
                    try:
                        rec = slim_wikt_record(json.loads(raw), c)
                    except ValueError:
                        bad += 1
                        continue
                    if rec:
                        writers[c].write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
                        written[c] += 1
            if n % every == 0:
                progress("    " + ", ".join(f"{c}: {k:,} records" for c, k in written.items()) + f"  ({n:,} lines read)")
    finally:
        for w in writers.values():
            w.close()
    if bad > 100:
        raise DictBuildError(f"{bad:,} lines of the Wiktionary data were not valid JSON; the download is damaged.")
    return written


# --------------------------------------------------------------------------------------------------------------
# putting it together
# --------------------------------------------------------------------------------------------------------------

def _record(spec_key: str, path, entries: int) -> dict:
    spec = SOURCES[spec_key]
    d = file_facts(path)
    d.update(label=spec.label, url=spec.url, license=spec.license, entries=entries)
    return d


def _build_other(lang: LanguageSpec, out_path: Path, srcs: dict, sample: bool, progress) -> dict:
    """Chinese, German and French: the same safe procedure as the Japanese build (temporary file, integrity check,
    atomic replace). srcs = {source key: path}; missing or None entries are left out."""
    srcs = {k: v for k, v in (srcs or {}).items() if v}
    unknown = [k for k in srcs if k not in {x.key for x in lang.sources}]
    if unknown:
        raise DictBuildError(f"Unknown source for the {lang.name} dictionary: {', '.join(unknown)}.")
    main = lang.sources[0]
    tkeys = lang.tatoeba_keys
    if not sample and not (main.key in srcs or any(k in srcs for k in tkeys)):
        raise DictBuildError(f"Nothing to import: give at least {main.label} or the Tatoeba files.")
    paths = {k: validate_source(k, v) for k, v in srcs.items()}            # a wrong file should not cost a long import
    if any(k in paths for k in tkeys) and not all(k in paths for k in tkeys):
        raise DictBuildError("Tatoeba needs all three files: " + ", ".join(SOURCES[k].filenames[0] for k in tkeys) + ".")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(out_path.name + ".building")
    tmp.unlink(missing_ok=True)
    stats: dict = {"vocab": 0, "sentences": 0}
    sources: dict = {}
    freq_key = next((x.key for x in lang.sources if x.fmt == "freq"), "")
    con = sqlite3.connect(tmp)
    try:
        con.execute("PRAGMA journal_mode = OFF")
        con.execute("PRAGMA synchronous = OFF")
        create_schema(con)
        if sample:
            insert_sample(con, lang, load_seed(PROJECT_DIR / "data" / lang.seed_file) if lang.seed_file else {})
        else:
            ranks = {}
            if freq_key in paths:
                progress("Reading the word frequency list ...")
                ranks = load_frequency(paths[freq_key])
                sources[freq_key] = _record(freq_key, paths[freq_key], len(ranks))
            if main.key in paths:
                progress(f"Reading {main.label} ...")
                if lang.script == "zh":
                    cs: dict = {}
                    got = insert_cedict(con, lang, parse_cedict(paths[main.key], cs), ranks)
                    stats.update(got)
                    stats.update({k: v for k, v in cs.items() if v})
                else:
                    ws: dict = {}
                    got = insert_wikt(con, lang, read_wikt(paths[main.key], main.code, ws), ranks, progress)
                    stats["vocab"], stats["phrase"] = got["vocab"], got["phrase"]
                    stats.update({k: v for k, v in ws.items() if v})
                if stats["vocab"] + stats.get("phrase", 0) == 0:
                    raise DictBuildError(f"{main.label} {paths[main.key]}: no usable entries.")
                sources[main.key] = _record(main.key, paths[main.key], stats["vocab"] + stats.get("phrase", 0))
            if all(k in paths for k in tkeys):
                progress("Reading Tatoeba ...")
                tc = SOURCES[tkeys[0]].code
                pairs = read_tatoeba(paths[tkeys[0]], paths[tkeys[1]], paths[tkeys[2]], stats, name=lang.name)
                if not pairs:
                    raise DictBuildError(f"Tatoeba: no {lang.name} sentence has an English translation in these files. "
                                         f"Check that the links file ({tc}-eng_links) belongs to these sentence files.")
                con.executemany("INSERT OR IGNORE INTO sentences (ja, en) VALUES (?, ?)", pairs)
                stats["sentences"] = len(pairs)
                for k in tkeys:
                    sources[k] = _record(k, paths[k], len(pairs))
        progress("Creating indexes ...")
        if not finish_database(con, lang.fts):
            progress("  (this SQLite has no FTS5 index: example sentences use a slower scan)")
        counts = compute_counts(con)
        set_meta(con, "fts_tokenizer", lang.fts)
        set_meta(con, "schema_version", str(SCHEMA_VERSION))
        set_meta(con, "dictionary_id", lang.id)
        set_meta(con, "dictionary_name", lang.name)
        set_meta(con, "source", "sample" if sample else "imported")
        set_meta(con, "imported_at", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        set_meta(con, "sources", {x.key: sources[x.key] for x in lang.sources if x.key in sources})     # in display order
        set_meta(con, "counts", counts)
        set_meta(con, "skipped", {k: v for k, v in stats.items() if k not in ("vocab", "phrase", "hanzi", "sentences", "links")})
        con.commit()
        bad = con.execute("PRAGMA quick_check").fetchone()[0]
        if bad != "ok":
            raise DictBuildError(f"The new database failed its integrity check ({bad}); the old one was kept.")
        con.execute("VACUUM")
    except BaseException:
        con.close()
        tmp.unlink(missing_ok=True)
        raise
    con.close()
    tmp.replace(out_path)
    stats["path"] = str(out_path)
    return stats


def build(out_path, *, jmdict=None, kanjidic=None, tatoeba=None, grammar=None, sample: bool = False,
          progress=lambda msg: None, lang: LanguageSpec = JAPANESE, sources: dict | None = None) -> dict:
    """Build the dictionary into a temporary file and replace out_path only when everything succeeded.

    Japanese: tatoeba = (jpn_sentences, eng_sentences, links). Other languages: sources = {source key: path}.
    Returns the counts and the skipped-record statistics.
    Raises DictBuildError (or OSError) and leaves out_path as it was."""
    out_path = Path(out_path)
    if lang.id != JAPANESE.id:
        return _build_other(lang, out_path, sources or {}, sample, progress)
    if not sample and not (jmdict or kanjidic or tatoeba):
        raise DictBuildError("Nothing to import: give at least one of JMdict, KANJIDIC2 or the Tatoeba files.")
    # validate every input first: a wrong file should not cost a long import
    paths = {}
    if jmdict:
        paths["jmdict"] = validate_source("jmdict", jmdict)
    if kanjidic:
        paths["kanjidic"] = validate_source("kanjidic", kanjidic)
    if tatoeba:
        if len(tatoeba) != 3 or not all(tatoeba):
            raise DictBuildError("Tatoeba needs all three files: Japanese sentences, English sentences and the links.")
        for key, p in zip(("tatoeba_jpn", "tatoeba_eng", "tatoeba_links"), tatoeba):
            paths[key] = validate_source(key, p)
    if not grammar:
        if GRAMMAR_FILE.is_file():
            grammar = GRAMMAR_FILE
        elif sample:
            grammar = None
        else:
            grammar_cache = source_dir() / "grammar_jlpt.csv"
            grammar = grammar_cache if grammar_cache.is_file() else download_grammar_file(source_dir(), progress=progress)
    grammar_recs = load_grammar_file(grammar) if grammar else []
    replaces_sample = bool(grammar) and Path(grammar).suffix.lower() != ".json"    # a CSV is the whole list; a JSON file adds to the sample

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_name(out_path.name + ".building")
    tmp.unlink(missing_ok=True)
    stats: dict = {"vocab": 0, "kanji": 0, "grammar": 0, "sentences": 0}
    sources: dict = {}
    con = sqlite3.connect(tmp)
    try:
        con.execute("PRAGMA journal_mode = OFF")
        con.execute("PRAGMA synchronous = OFF")
        create_schema(con)
        seed = load_seed()
        seed["grammar"] = ([] if replaces_sample else list(seed.get("grammar", []))) + grammar_recs
        if sample:
            insert_seed(con, seed)
            stats.update(vocab=len(seed["vocab"]), kanji=len(seed["kanji"]), grammar=len(seed["grammar"]),
                         sentences=len(seed["sentences"]))
        else:
            if jmdict:
                progress("Reading JMdict ...")
                for e in parse_jmdict(paths["jmdict"], stats):
                    gloss = " | ".join("; ".join(s["gloss"]) for s in e["senses"])
                    forms = [(t, 0) for t in e["search_kanji"]] + [(t, 1) for t in e["kana"]]
                    if not e["search_kanji"]:
                        forms += [(t, 0) for t in e["kana"]]
                    add_entry(con, "vocab", e["headword"], e["reading"], gloss,
                              {"kanji": e["kanji"], "kana": e["kana"], "senses": e["senses"]},
                              rank=e["rank"], freq=e["freq"], forms=forms)
                    stats["vocab"] += 1
                    if stats["vocab"] % 50000 == 0:
                        progress(f"  {stats['vocab']:,} entries ...")
                if stats["vocab"] == 0:
                    raise DictBuildError(f"JMdict {paths['jmdict']}: no usable entries (each needs a reading and an English meaning).")
                sources["jmdict"] = _record("jmdict", paths["jmdict"], stats["vocab"])
            if kanjidic:
                progress("Reading KANJIDIC2 ...")
                for k in parse_kanjidic(paths["kanjidic"], stats):
                    reading = "、".join(x for x in (k["onyomi"], k["kunyomi"]) if x)
                    rs = [r for r in reading.split("、") if r]
                    forms = [(k["headword"], 0)] + [(r, 1) for r in rs] + [(r.split(".")[0], 1) for r in rs if "." in r] \
                        + [(r.replace(".", "").replace("-", ""), 1) for r in rs]
                    add_entry(con, "kanji", k["headword"], reading, k["meaning"],
                              {"onyomi": k["onyomi"], "kunyomi": k["kunyomi"], "strokes": k["strokes"]},
                              rank=k["rank"], freq=k["freq"], forms=forms)
                    stats["kanji"] += 1
                sources["kanjidic"] = _record("kanjidic", paths["kanjidic"], stats["kanji"])
            insert_seed(con, {"grammar": seed["grammar"]}, kinds=("grammar",), with_sentences=False)
            stats["grammar"] = len(seed["grammar"])
            if tatoeba:
                progress("Reading Tatoeba ...")
                pairs = read_tatoeba(paths["tatoeba_jpn"], paths["tatoeba_eng"], paths["tatoeba_links"], stats)
                if not pairs:
                    raise DictBuildError("Tatoeba: no Japanese sentence has an English translation in these files. "
                                         "Check that the links file belongs to these sentence files.")
                con.executemany("INSERT OR IGNORE INTO sentences (ja, en) VALUES (?, ?)", pairs)
                stats["sentences"] = len(pairs)
                for key in ("tatoeba_jpn", "tatoeba_eng", "tatoeba_links"):
                    sources[key] = _record(key, paths[key], len(pairs))
        progress("Creating indexes ...")
        fts = finish_database(con)
        if not fts:
            progress("  (this SQLite has no FTS5 trigram index: example sentences use a slower scan)")
        counts = compute_counts(con)
        set_meta(con, "schema_version", str(SCHEMA_VERSION))
        set_meta(con, "dictionary_id", JAPANESE.id)
        set_meta(con, "dictionary_name", JAPANESE.name)
        set_meta(con, "source", "sample" if sample else "imported")
        set_meta(con, "imported_at", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        set_meta(con, "sources", sources)
        set_meta(con, "counts", counts)
        set_meta(con, "skipped", {k: v for k, v in stats.items() if k not in ("vocab", "kanji", "grammar", "sentences", "links")})
        con.commit()
        bad = con.execute("PRAGMA quick_check").fetchone()[0]
        if bad != "ok":
            raise DictBuildError(f"The new database failed its integrity check ({bad}); the old one was kept.")
        con.execute("VACUUM")
    except BaseException:
        con.close()
        tmp.unlink(missing_ok=True)
        raise
    con.close()
    tmp.replace(out_path)                 # atomic on the same filesystem
    stats["path"] = str(out_path)
    return stats


# --------------------------------------------------------------------------------------------------------------
# command line
# --------------------------------------------------------------------------------------------------------------

def detection_report(found: dict, directory: Path, lang: LanguageSpec = JAPANESE) -> list:
    lines = [f"Source folder: {directory}"]
    for sp in lang.sources:
        p = found.get(sp.key)
        opt = " (optional)" if sp.group in lang.optional_groups else ""
        lines.append(f"  [{'found  ' if p else 'MISSING'}] {sp.label + opt:<44} "
                     + (p.name if p else f"expected {sp.filenames[0]}  ({sp.url})"))
    return lines


def _counts_line(c: dict, lang: LanguageSpec) -> str:
    return ", ".join(f"{c.get(k, 0):,} {label}" for k, label in lang.count_parts) + f", {c.get('sentences', 0):,} sentences"


def report_check(out: Path, directory: Path | None, lang: LanguageSpec = JAPANESE) -> int:
    st = inspect_db(out, lang, directory)
    log(f"{lang.name} dictionary file: {out}")
    log(f"State: {st.state}" + ("  (valid, complete, up to date)" if st.state == "ready" else ""))
    info = st.info
    if info:
        c = info.get("counts", {})
        log(f"Schema version: {info.get('schema_version')}   sentence index: {'yes' if info.get('fts') else 'no (slower sentence lookup)'}")
        log("Counts: " + _counts_line(c, lang))
        log(f"Imported: {info.get('imported_at') or 'unknown'}")
        for key, sr in (info.get("sources") or {}).items():
            log(f"  source {key}: {sr.get('label', '')} - {sr.get('file', '')} ({sr.get('size', 0):,} bytes, "
                f"sha256 {str(sr.get('sha256', ''))[:12]}..., {sr.get('entries', 0):,} records, {sr.get('license', '')})")
        if not info.get("sources"):
            log("  no source files recorded")
    if st.message:
        log(st.message)
    return {"ready": 0, "missing": 1, "invalid": 1}.get(st.state, 2)


# --------------------------------------------------------------------------------------------------------------
# downloading the source files:  python ocr_dict.py download --lang ja
# --------------------------------------------------------------------------------------------------------------

# Where YOUR copies of the source files live (a GitHub release named "data"). Edit this line after you have uploaded them,
# or set $OCR_SCANNER_DATA_URL, or pass --mirror. While it still says YOUR-USER only the original sources are used.
DATA_MIRROR = "https://github.com/roger-05/text_ocr_scanner/releases/download/data/"


def mirror_url(override: str | None = None) -> str:
    url = (override or os.environ.get("OCR_SCANNER_DATA_URL", "") or DATA_MIRROR).strip()
    return "" if not url or "YOUR-USER" in url else url.rstrip("/") + "/"


_NET_ERRORS = (OSError, ValueError, http.client.HTTPException)         # URLError and HTTPError are OSErrors


def _request(url: str) -> urllib.request.Request:
    return urllib.request.Request(url, headers={"User-Agent": "ocr-scanner-dictionary-downloader"})


def download_file(url: str, dest, progress=lambda msg: None, timeout: float = 60) -> Path:
    """Fetch url into dest. Written as dest.part and renamed when complete, so a failed download leaves nothing behind."""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")
    try:
        with urllib.request.urlopen(_request(url), timeout=timeout) as r, open(tmp, "wb") as f:
            total = int(r.headers.get("Content-Length") or 0)
            done, next_report = 0, 10 << 20
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                f.write(chunk)
                done += len(chunk)
                if done >= next_report:
                    progress(f"    {done >> 20} MB" + (f" of {total >> 20} MB" if total else ""))
                    next_report += 10 << 20
        if total and done != total:
            raise DictBuildError(f"{url}: the download stopped after {done:,} of {total:,} bytes.")
        os.replace(tmp, dest)
    except _NET_ERRORS as exc:
        tmp.unlink(missing_ok=True)
        raise DictBuildError(f"{url}: {exc}") from exc
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return dest


def download_grammar_file(directory, *, mirror: str = "", progress=lambda msg: None) -> Path:
    """Fetch and validate the JLPT grammar CSV from the release mirror."""
    base = mirror_url(mirror)
    if not base:
        raise DictBuildError("No dictionary data mirror is configured for downloading grammar_jlpt.csv.")
    directory = Path(directory)
    dest = directory / "grammar_jlpt.csv"
    tmp = dest.with_name(dest.name + ".checking")
    try:
        download_file(base + dest.name, tmp, progress)
        parse_grammar_csv(tmp)
        os.replace(tmp, dest)
    except (DictBuildError, OSError):
        tmp.unlink(missing_ok=True)
        raise
    return dest


class _Counting(io.RawIOBase):
    """Wraps a response so that the bytes read from the network can be counted (and reported) under a gzip reader."""

    def __init__(self, raw, progress=lambda msg: None, total: int = 0):
        self._raw, self.n, self._progress, self._total, self._next = raw, 0, progress, total, 100 << 20

    def readable(self):
        return True

    def readinto(self, b):
        data = self._raw.read(len(b))
        b[:len(data)] = data
        self.n += len(data)
        if self.n >= self._next:
            self._progress(f"    {self.n >> 20} MB downloaded" + (f" of {self._total >> 20} MB" if self._total else ""))
            self._next += 100 << 20
        return len(data)


def download_wikt_slim(url: str, targets: dict, progress=lambda msg: None, timeout: float = 120) -> dict:
    """Stream a Wiktextract JSONL (plain, or .gz) from url and write the slim file for each {code: dest}. Nothing is kept
    of the (very large) original. Each dest appears only when the whole stream was read."""
    tmps = {c: Path(d).with_name(Path(d).name + ".part") for c, d in targets.items()}
    for d in targets.values():
        Path(d).parent.mkdir(parents=True, exist_ok=True)
    try:
        with urllib.request.urlopen(_request(url), timeout=timeout) as r:
            total = int(r.headers.get("Content-Length") or 0)
            cnt = _Counting(r, progress, total)
            raw = io.BufferedReader(cnt, 1 << 20)
            stream = gzip.GzipFile(fileobj=raw) if url.endswith(".gz") else raw
            written = slim_wikt_stream(stream, tmps, progress)
            if total and cnt.n != total:
                raise DictBuildError(f"{url}: the download stopped after {cnt.n:,} of {total:,} bytes.")
        empty = [c for c, n in written.items() if n == 0]
        if empty:
            raise DictBuildError(f"{url}: no entries for language {', '.join(empty)} in this file.")
        for c, d in targets.items():
            os.replace(tmps[c], d)
    except _NET_ERRORS + (EOFError, zlib.error) as exc:
        raise DictBuildError(f"{url}: {exc}") from exc
    finally:
        for t in tmps.values():
            t.unlink(missing_ok=True)
    return written


def slim_wikt_file(path, targets: dict, progress=lambda msg: None) -> dict:
    """Same as download_wikt_slim, from a Wiktextract JSONL you already have (plain or .gz): the raw dump of the whole
    English Wiktionary works, one pass makes the files of every language in `targets`."""
    tmps = {c: Path(d).with_name(Path(d).name + ".part") for c, d in targets.items()}
    for d in targets.values():
        Path(d).parent.mkdir(parents=True, exist_ok=True)
    try:
        with (gzip.open(path, "rb") if str(path).endswith(".gz") else open(path, "rb")) as f:
            written = slim_wikt_stream(f, tmps, progress)
        empty = [c for c, n in written.items() if n == 0]
        if empty:
            raise DictBuildError(f"{path}: no entries for language {', '.join(empty)} in this file.")
        for c, d in targets.items():
            os.replace(tmps[c], d)
    except _READ_ERRORS as exc:
        raise _damaged("Wiktionary", path, exc) from exc
    finally:
        for t in tmps.values():
            t.unlink(missing_ok=True)
    return written


def _unique_specs(langs) -> list:
    out, seen = [], set()
    for lang in langs:
        for sp in lang.sources:
            if sp.key not in seen:
                seen.add(sp.key)
                out.append(sp)
    return out


def download_sources(directory, *, mirror: str = "", upstream_only: bool = False, force: bool = False, only=None,
                     progress=lambda msg: None, langs=None, wikt_raw=None) -> dict:
    """Fetch the source files of the given languages (default: Japanese) into `directory` under the names the importer
    looks for. For each file the mirror is tried first (unless upstream_only), then the original source(s). A file is
    kept only when validate_source accepts it. only = source keys or groups to fetch (default: all).
    wikt_raw = a Wiktextract JSONL you already have: German / French files are made from it instead of downloaded.
    Returns {source key: "downloaded" | "present" | error text}."""
    directory = Path(directory)
    langs = list(langs or [JAPANESE])
    wanted = {o.lower() for o in only} if only else None
    present = {}
    for lang in langs:
        present.update({k: v for k, v in find_sources(lang, directory).items() if v})
    mirror = "" if upstream_only else mirror_url(mirror)
    results: dict = {}
    wikt_todo: dict = {}
    for spec in _unique_specs(langs):
        if wanted and spec.key.lower() not in wanted and spec.group.lower() not in wanted:
            continue
        if present.get(spec.key) and not force:
            results[spec.key] = "present"
            progress(f"{spec.label}: already in {directory} ({present[spec.key].name}), skipped (use --force to fetch again)")
            continue
        name = spec.asset_name
        dest = directory / name
        if spec.transform == "wikt" and wikt_raw:
            wikt_todo[spec.code] = (spec, dest)
            continue
        urls = ([mirror + name] if mirror else []) + [spec.url, *spec.fallback_urls]
        errors = []
        for url in urls:
            progress(f"{spec.label}: {url}")
            from_mirror = bool(mirror) and url.startswith(mirror)
            try:
                if spec.transform == "wikt" and not from_mirror:
                    if url == KAIKKI_RAW:
                        progress("    (this is the dump of the whole English Wiktionary, about 3 GB; only "
                                 f"{spec.code} is kept. It can take a while)")
                    download_wikt_slim(url, {spec.code: dest}, progress)
                else:
                    download_file(url, dest, progress)
                validate_source(spec.key, dest)
            except DictBuildError as exc:
                dest.unlink(missing_ok=True)
                errors.append(str(exc))
                if url != urls[-1]:
                    progress("    failed, trying the next source ...")
                continue
            results[spec.key] = "downloaded"
            progress(f"    saved {dest} ({dest.stat().st_size:,} bytes)")
            break
        else:
            results[spec.key] = " | ".join(errors)
    if wikt_todo:
        progress(f"Reading {wikt_raw} for: " + ", ".join(wikt_todo))
        try:
            slim_wikt_file(wikt_raw, {c: d for c, (_sp, d) in wikt_todo.items()}, progress)
            for c, (spec, dest) in wikt_todo.items():
                validate_source(spec.key, dest)
                results[spec.key] = "downloaded"
                progress(f"    saved {dest} ({dest.stat().st_size:,} bytes)")
        except (DictBuildError, OSError) as exc:
            for c, (spec, dest) in wikt_todo.items():
                dest.unlink(missing_ok=True)
                results[spec.key] = str(exc)
    return results


HINT_NAMES = (("japanese", "ja"), ("chinese", "zh"), ("mandarin", "zh"), ("german", "de"), ("french", "fr"))


def language_for_text(text: str, current: str = DEFAULT_LANGUAGE, hint: str = "") -> str:
    """Which dictionary a Lookup of `text` should open. `hint` is the language the user set for the text in the app
    ('German', 'Chinese (Simplified)' ...); without a usable hint the script decides (kana = Japanese). Latin text keeps
    the current dictionary, Han text keeps Japanese or Chinese, whichever is open."""
    h = (hint or "").strip().lower()
    for name, lid in HINT_NAMES:
        if name in h:
            return lid
    if any(is_kana(c) for c in text):
        return "ja"
    if any(is_han(c) for c in text):
        return current if current in ("ja", "zh") else "ja"
    return current if current in LANGUAGES else DEFAULT_LANGUAGE


def _pick_languages(names, default=("ja",)) -> list:
    names = [n.lower() for n in (names or default)]
    if "all" in names:
        return list(LANGUAGES.values())
    unknown = [n for n in names if n not in LANGUAGES]
    if unknown:
        raise ValueError(f"Unknown language: {', '.join(unknown)}. Choose from: {', '.join(LANGUAGES)} or all")
    return [LANGUAGES[n] for n in dict.fromkeys(names)]


def download_main(argv) -> int:
    ap = argparse.ArgumentParser(prog="ocr_dict.py download", description="Download the dictionary source files "
                                 "(JMdict, KANJIDIC2, CC-CEDICT, Wiktionary, Tatoeba, word frequencies) into the source folder.")
    ap.add_argument("--lang", nargs="+", metavar="LANG", help="ja (default), zh, de, fr, or all")
    ap.add_argument("--dir", help="folder to save into (default: data/dictionary or $OCR_SCANNER_DICT_DIR)")
    ap.add_argument("--mirror", help="base URL of your own copies (default: DATA_MIRROR in this file or $OCR_SCANNER_DATA_URL)")
    ap.add_argument("--upstream", action="store_true", help="ignore the mirror and use the original sources only "
                    "(what you run to collect the files you then upload to your own repository)")
    ap.add_argument("--force", action="store_true", help="download again even when the file is already there")
    ap.add_argument("--only", nargs="+", metavar="NAME", help="only these sources or groups, for example: jmdict kanjidic "
                    "tatoeba cedict wikt freq (or one source key such as tatoeba_deu)")
    ap.add_argument("--wikt-raw", metavar="FILE", help="a Wiktextract JSONL you downloaded yourself (the raw dump "
                    "raw-wiktextract-data.jsonl.gz of the English Wiktionary works): German / French files are made from it")
    a = ap.parse_args(argv)
    try:
        langs = _pick_languages(a.lang)
    except ValueError as exc:
        log(str(exc))
        return 2
    directory = Path(a.dir).expanduser() if a.dir else source_dir()
    if a.only:
        known = {x for sp in _unique_specs(langs) for x in (sp.key, sp.group)}
        unknown = [o for o in a.only if o.lower() not in known]
        if unknown:
            log(f"Unknown source name: {', '.join(unknown)}. Choose from: {', '.join(sorted(known))}")
            return 2
    if a.wikt_raw and not Path(a.wikt_raw).expanduser().is_file():
        log(f"--wikt-raw: {a.wikt_raw} is not a file.")
        return 2
    where = "the original sources" if a.upstream or not mirror_url(a.mirror) else f"{mirror_url(a.mirror)} (then the original sources)"
    log(f"Saving into {directory}\nUsing {where}\n")
    results = download_sources(directory, mirror=a.mirror or "", upstream_only=a.upstream, force=a.force, only=a.only, progress=log,
                               langs=langs, wikt_raw=Path(a.wikt_raw).expanduser() if a.wikt_raw else None)
    failed = {k: v for k, v in results.items() if v not in ("downloaded", "present")}
    if JAPANESE in langs and not a.upstream and not GRAMMAR_FILE.is_file():
        grammar_cache = directory / "grammar_jlpt.csv"
        if a.force or not grammar_cache.is_file():
            try:
                download_grammar_file(directory, mirror=a.mirror or "", progress=log)
                log(f"JLPT grammar list saved to {grammar_cache}")
            except (DictBuildError, OSError) as exc:
                failed["grammar_jlpt"] = str(exc)
        else:
            log(f"JLPT grammar list already in {directory}, skipped (use --force to fetch again)")
    if failed:
        log("\nNot downloaded:")
        for k, v in failed.items():
            log(f"  {k}: {v}")
        return 1
    log("\nDone. Now build the dictionary with:  " + "   ".join(build_command(lg) for lg in langs))
    return 0


def _parse_src(items) -> dict:
    out = {}
    for it in items or []:
        key, _, path = it.partition("=")
        if not path:
            raise DictBuildError(f"--src needs KEY=FILE, got {it!r}. Keys: {', '.join(SOURCES)}")
        out[key.strip()] = Path(path).expanduser()
    return out


def _build_cli_other(lang, a, directory: Path, out: Path) -> int:
    explicit = _parse_src(a.src)
    if explicit:
        srcs = explicit
    elif a.sample:
        srcs = {}
    else:
        found = find_sources(lang, directory)
        for line in detection_report(found, directory, lang):
            log(line)
        srcs = found
        if not any(srcs.values()):
            log(f"\nNo source files found. Download them with:  python ocr_dict.py download{lang.flag}   "
                "or pass the files explicitly (see --help).")
            return 1
    try:
        stats = build(out, lang=lang, sources=srcs, sample=a.sample, progress=log)
    except (DictBuildError, OSError) as exc:
        log(f"\nERROR: {exc}\nThe existing {lang.name} dictionary was not changed.")
        return 1
    log(f"\nDatabase: {stats['path']}")
    log("Imported: " + _counts_line(stats, lang).replace(f", {stats.get('sentences', 0):,} sentences", f", {stats.get('sentences', 0):,} example sentences"))
    skip = {k: v for k, v in stats.items() if k not in ("vocab", "phrase", "hanzi", "sentences", "path", "links") and v}
    if skip:
        log("Skipped: " + ", ".join(f"{k.replace('_', ' ')} {v:,}" for k, v in skip.items()))
    need = [sp.key for sp in lang.sources if sp.group not in lang.optional_groups]
    if not a.sample and not all(k in srcs and srcs[k] for k in need):
        log("Note: the dictionary is incomplete (some sources were not imported). Run --check" + lang.flag + " for details.")
    return 0


def _build_cli_ja(a, directory: Path, out: Path) -> int:
    tat = (a.tatoeba_jpn, a.tatoeba_eng, a.tatoeba_links)
    explicit = any((a.jmdict, a.kanjidic, *tat))
    jm, kd = a.jmdict, a.kanjidic
    if not explicit and not a.sample:
        found = find_sources(JAPANESE, directory)
        for line in detection_report(found, directory):
            log(line)
        jm, kd = found["jmdict"], found["kanjidic"]
        tat = (found["tatoeba_jpn"], found["tatoeba_eng"], found["tatoeba_links"])
        if not any((jm, kd, *tat)):
            log("\nNo source files found. Download them with:  python ocr_dict.py download --lang ja   "
                "or pass the files explicitly (see --help).")
            return 1
    if any(tat) and not all(tat):
        have = [n for n, p in zip(("jpn_sentences", "eng_sentences", "jpn-eng_links"), tat) if p]
        log(f"Tatoeba needs all three files (Japanese sentences, English sentences, links); only got: {', '.join(have)}.")
        return 1
    try:
        stats = build(out, jmdict=jm, kanjidic=kd, tatoeba=tat if all(tat) else None, grammar=a.grammar, sample=a.sample,
                      progress=log)
    except (DictBuildError, OSError) as exc:
        log(f"\nERROR: {exc}\nThe existing dictionary was not changed.")
        return 1
    log(f"\nDatabase: {stats['path']}")
    log(f"Imported: {stats['vocab']:,} words, {stats['kanji']:,} kanji, {stats['grammar']:,} grammar points, "
        f"{stats['sentences']:,} example sentences")
    skipped = {k: v for k, v in stats.items() if k not in ("vocab", "kanji", "grammar", "sentences", "path", "links") and v}
    if skipped:
        log("Skipped: " + ", ".join(f"{k.replace('_', ' ')} {v:,}" for k, v in skipped.items()))
    if not a.sample and not (jm and kd and all(tat)):
        log("Note: the dictionary is incomplete (some sources were not imported). Run --check --lang ja for details.")
    return 0


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "download":
        return download_main(argv[1:])
    if argv and argv[0] == "build":                    # "build" is an alias for the default build
        argv = argv[1:]
    ap = argparse.ArgumentParser(prog="ocr_dict.py", description="Build a dictionary: Japanese (JMdict, KANJIDIC2, Tatoeba), "
                                 "Chinese (CC-CEDICT, Tatoeba), German or French (Wiktionary, Tatoeba).",
                                 epilog="With no source options, the files in the source folder are detected automatically. "
                                        "Get the files first with:  python ocr_dict.py download --lang ja (or specify other languages)")
    ap.add_argument("--lang", nargs="+", metavar="LANG", help="ja (default), zh, de, fr, or all")
    ap.add_argument("--out", help="dictionary file to write (default: the app's dictionary file)")
    ap.add_argument("--source-dir", help="folder with the downloaded files (default: data/dictionary or $OCR_SCANNER_DICT_DIR)")
    ap.add_argument("--jmdict", help="JMdict_e (.gz, .bz2 or plain XML)")
    ap.add_argument("--kanjidic", help="kanjidic2.xml (.gz, .bz2 or plain)")
    ap.add_argument("--tatoeba-jpn", help="jpn_sentences.tsv")
    ap.add_argument("--tatoeba-eng", help="eng_sentences.tsv")
    ap.add_argument("--tatoeba-links", help="jpn-eng_links.tsv (two columns of sentence ids)")
    ap.add_argument("--src", action="append", metavar="KEY=FILE", help="a source file of zh / de / fr, for example "
                    "--src cedict=cedict_ts.u8 (repeatable; keys: " + ", ".join(k for k in SOURCES if k not in
                    ("jmdict", "kanjidic", "tatoeba_jpn", "tatoeba_links")) + ")")
    ap.add_argument("--grammar", help="grammar list: a JLPT CSV (replaces data/grammar_jlpt.csv) or a JSON file of extra points")
    ap.add_argument("--sample", action="store_true", help="build only the small bundled sample")
    ap.add_argument("--check", action="store_true", help="report whether the installed dictionary is valid, complete and current")
    for old in ("--jlpt-vocab", "--jlpt-kanji"):
        ap.add_argument(old, help=argparse.SUPPRESS)           # JLPT lists are no longer used; accepted and ignored
    a = ap.parse_args(argv)

    for old, val in (("--jlpt-vocab", a.jlpt_vocab), ("--jlpt-kanji", a.jlpt_kanji)):
        if val:
            log(f"Note: {old} is ignored. JLPT levels are not used any more.")
    try:
        langs = _pick_languages(a.lang)
    except ValueError as exc:
        log(str(exc))
        return 2
    directory = Path(a.source_dir).expanduser() if a.source_dir else source_dir()
    if len(langs) > 1 and (a.out or a.src or a.jmdict or a.kanjidic or a.tatoeba_jpn or a.tatoeba_eng or a.tatoeba_links):
        log("--out and explicit source files need a single --lang.")
        return 2
    worst = 0
    for lang in langs:
        out = Path(a.out).expanduser() if a.out else default_paths(lang)[0]
        if a.check:
            rc = report_check(out, directory, lang)
        elif lang.id == "ja":
            rc = _build_cli_ja(a, directory, out)
        else:
            rc = _build_cli_other(lang, a, directory, out)
        if rc == 0 and not a.check:
            log("Restart the app, or press Reload in the Dictionary tab.")
        worst = max(worst, rc)
        if len(langs) > 1:
            log("")
    return worst


if __name__ == "__main__":
    sys.exit(main())
