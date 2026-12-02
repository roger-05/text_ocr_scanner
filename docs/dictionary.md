# Dictionaries: Japanese, Chinese, German, French

The Dictionary tab provides offline search and browsing for four languages. Pick one in **CHOOSE DICTIONARY** at the bottom of the tab; the choice is remembered.

| Dictionary | Browse | Search by | Sources |
|---|---|---|---|
| **Japanese** | Vocab, Grammar, Kanji, in kana order | Japanese text, romaji (**あ** button), English | JMdict, KANJIDIC2, Tatoeba, bundled JLPT grammar CSV |
| **Chinese** | Vocab, Hanzi (single characters), in pinyin order | Simplified or Traditional hanzi, pinyin (`nǐ hǎo`, `ni3hao3`, `nihao`), English | CC-CEDICT, Tatoeba, word frequency list |
| **German** | Vocab, Phrases (idioms, proverbs, set phrases), A-Z | Any inflected form (`Häuser`, `ging`), `ae`/`oe`/`ue`/`ss` for umlauts and ß, English | Wiktionary (English glosses), Tatoeba, word frequency list |
| **French** | Vocab, Phrases, A-Z | Any inflected form (`mangeons`), with or without accents (`ecole`), English | Wiktionary (English glosses), Tatoeba, word frequency list |

Every dictionary has the same tools: **Recents**, Back/Forward, a search that stays scoped to the category you are browsing, example sentences with translations, and two note fields per entry. Entries show readings and every meaning; German entries show the article and plural/principal parts (*das Haus*, *Haus n (strong, genitive Hauses, plural Häuser)*), IPA, and the inflected forms. Chinese entries show pinyin with tone marks, the Traditional form and measure words. **Common only** filters vocabulary to common words (Japanese: JMdict priority marks; Chinese, German, French: the most frequent words of the frequency list, when it is installed).

## Search and lookup

- Search with text in the dictionary's language or with English meanings. Results are ranked: exact written form, exact reading/inflection, beginning of a word, whole English meaning, part of an English meaning.
- Japanese: if your system cannot enter Japanese, toggle **あ** and type romaji (`taberu` becomes `たべる`). Grammar can be searched by romaji, such as `tai` or `sou da`.
- Chinese pinyin may be typed with tone marks, tone numbers or no tones; spaces and apostrophes are ignored; `ü` can be typed `ü`, `v` or `u:`.
- German and French search ignores case and accents, and finds a word by any of its inflected forms (`ging` finds *gehen*).
- Select text in Capture output or the Table Cleaner preview and choose **Lookup**. The dictionary follows the text: the *Language of the text* you set in Settings (Japanese, Chinese, German, French) decides; with *Auto-detect* the script does (kana opens Japanese, Han characters keep the Japanese or Chinese dictionary that is open, other text keeps the current one).
- Chinese has no spaces: Lookup takes the longest dictionary words found in the selection (with `jieba` installed, its word boundaries are tried first). German and French look up each word of the selection; with `simplemma` installed, a form the dictionary does not list is reduced to its dictionary form.

The status line shows the dictionary state, entry counts, sources and build time. If a dictionary is not built yet, the tab explains how to build it and shows a small built-in sample.

## Install or refresh a dictionary

Run these commands from the repository root, using the same Python environment as the app. `--lang` takes `ja` (the default if omitted for backwards compatibility), `zh`, `de`, `fr`, several of them, or `all`.

```bash
python ocr_dict.py download --lang zh de fr      # get the source files
python ocr_dict.py --lang zh de fr               # build the dictionaries
python ocr_dict.py --check --lang all            # verify
```

For Japanese, use `python ocr_dict.py download --lang ja` to get the source files, then `python ocr_dict.py --lang ja` to build the dictionary.

The download saves source files into `data/dictionary/` (or the folder in `OCR_SCANNER_DICT_DIR`). For Japanese, it also fetches `grammar_jlpt.csv` from this repository's release mirror if the tracked copy is missing. Dictionary sources try the mirror first, then the original servers. Existing files are skipped; use `--force` to fetch them again. Downloads are checked before they are kept, so a wrong file, an HTML error page or a truncated download is rejected.

| Language | Files (names in `data/dictionary/`) | Size |
|---|---|---|
| Japanese | `JMdict_e.gz`, `kanjidic2.xml.gz`, `jpn_sentences.tsv.bz2`, `jpn-eng_links.tsv.bz2` | small |
| Chinese | `cedict_1_0_ts_utf-8_mdbg.txt.gz`, `cmn_sentences.tsv.bz2`, `cmn-eng_links.tsv.bz2`, `zh_cn_50k.txt` | about 6 MB |
| German | `wikt-de.jsonl.gz`, `deu_sentences.tsv.bz2`, `deu-eng_links.tsv.bz2`, `de_50k.txt` | Wiktionary file tens of MB |
| French | `wikt-fr.jsonl.gz`, `fra_sentences.tsv.bz2`, `fra-eng_links.tsv.bz2`, `fr_50k.txt` | Wiktionary file tens of MB |
| all | `eng_sentences.tsv.bz2` (English sentences, shared by every language) | about 40 MB |

The word frequency list is optional: without it a dictionary still works, but "Common only" is hidden and common words are not ranked first.

Useful options:

```bash
python ocr_dict.py download --lang de --only wikt          # one source or group (jmdict kanjidic cedict wikt tatoeba freq)
python ocr_dict.py download --lang ja --dir /path/to/source-files
python ocr_dict.py download --upstream --lang all          # ignore the mirror: what you run to collect the files
python ocr_dict.py --lang de --src wikt_de=my-file.jsonl   # build from a file you chose
```

### About the Wiktionary files (German, French)

The data comes from the English Wiktionary as extracted by [Wiktextract](https://github.com/tatuylonen/wiktextract) and published by [kaikki.org](https://kaikki.org/dictionary/rawdata.html). The raw files are far too large to ship (about 1 GB per language, or 3 GB for the dump of the whole Wiktionary), so `download --upstream` **streams** the data and writes a small `wikt-<language>.jsonl.gz`: it keeps the headword, kind of word, meanings, tags, headline (gender, plural, principal parts), IPA and inflected forms, and drops everything else. The downloader tries the per-language file first and the whole-Wiktionary dump second. kaikki.org marks the per-language files as deprecated, so if both fail or you already have the dump, use:

```bash
python ocr_dict.py download --upstream --lang de fr --wikt-raw raw-wiktextract-data.jsonl.gz
```

This reads your local file once and makes both languages' files from it. A per-language kaikki JSONL (`kaikki.org-dictionary-German.jsonl`) can also be given to the builder directly with `--src wikt_de=...`.

Entries that only say "inflected form of X" are not entries of their own: they become extra ways to find X.

### Build, check, safety

The build validates the files, builds a new database, and replaces the current one only after it passes integrity checks; a failed build leaves the current database in place. Notes and recents are stored separately (one file per language) and are never overwritten by a rebuild.

`python ocr_dict.py --check [--lang ...]` exits with `0` when the database is complete and current, `2` when usable but incomplete, out of date or a sample, and `1` when missing or invalid. The app checks on startup and when **Reload** is pressed. A dictionary file of the wrong language is reported as invalid.

Files: `dictionary.sqlite3` (Japanese), `dictionary_zh.sqlite3`, `dictionary_de.sqlite3`, `dictionary_fr.sqlite3`, in the app's config folder. Set `OCR_SCANNER_DICT_DB` (Japanese) or `OCR_SCANNER_DICT_DB_ZH`, `_DE`, `_FR` to use another location.

## Publishing the source files to your own GitHub release

The downloaded source files are not committed to the repository (`data/dictionary/` is git-ignored). They live in the `data` release; the workflow `.github/workflows/dictionary-data.yml` publishes them along with the tracked `data/grammar_jlpt.csv`. `ocr_dict.py download --lang ja` (or another language code) fetches dictionary sources from that release first (`DATA_MIRROR`) and falls back to the original servers.

1. Push the code, including `.github/workflows/dictionary-data.yml`.
2. On GitHub open **Actions**, choose **Dictionary data**, click **Run workflow**, leave `all` (or type `zh de fr`) and run it. German and French read 1-3 GB of Wiktionary data, so allow some time.
3. When it is green, the `data` release holds the dictionary sources and JLPT grammar CSV. Done: nobody needs to download anything by hand.

Run it again whenever you want fresh copies; the files in the release are replaced. If a source server is down, the other files are still uploaded and the run is marked failed; run it again later.

## Sources and licences

| Data | Source | File(s) | Licence |
|---|---|---|---|
| Japanese vocabulary and meanings | [JMdict](https://www.edrdg.org/wiki/index.php/JMdict-EDICT_Dictionary_Project), EDRDG | `JMdict_e.gz` | [CC BY-SA 4.0](https://www.edrdg.org/edrdg/licence.html) |
| Kanji | [KANJIDIC2](https://www.edrdg.org/wiki/index.php/KANJIDIC_Project), EDRDG | `kanjidic2.xml.gz` | CC BY-SA 4.0 |
| Chinese vocabulary and meanings | [CC-CEDICT](https://cc-cedict.org/wiki/), community maintained, downloaded from [MDBG](https://www.mdbg.net/chinese/dictionary?page=cc-cedict) | `cedict_1_0_ts_utf-8_mdbg.txt.gz` | [CC BY-SA 4.0](https://creativecommons.org/licenses/by-sa/4.0/) (see the CC-CEDICT page for current terms) |
| German and French vocabulary and meanings | [Wiktionary](https://en.wiktionary.org/) contributors, extracted by [Wiktextract](https://github.com/tatuylonen/wiktextract) / [kaikki.org](https://kaikki.org/) | `wikt-de.jsonl.gz`, `wikt-fr.jsonl.gz` (a reduced copy) | CC BY-SA 4.0 and GFDL |
| Example sentences and translations | [Tatoeba](https://tatoeba.org/downloads) contributors | `jpn_`, `cmn_`, `deu_`, `fra_sentences.tsv.bz2`, `eng_sentences.tsv.bz2`, `*-eng_links.tsv.bz2` | [CC BY 2.0 FR](https://tatoeba.org/terms_of_use); some sentences are CC0 |
| Word frequencies (common-word marking) | [FrequencyWords](https://github.com/hermitdave/FrequencyWords) by hermitdave, from OpenSubtitles 2018 | `zh_cn_50k.txt`, `de_50k.txt`, `fr_50k.txt` | CC BY-SA 4.0 |

The JLPT grammar CSV contains grammar expressions, romaji, and meanings. If the tracked copy is absent, `python ocr_dict.py download --lang ja` or the first full Japanese dictionary build fetches it from the `data` release. If the release cannot be reached, the build reports the download error rather than silently omitting the full grammar list. If you replace the CSV or redistribute it, make sure your copy's licence permits that use. The built-in samples are `data/seed_ja.json` (Japanese) and `data/seed_zh.json`, `seed_de.json`, and `seed_fr.json` (Chinese, German and French); the latter three are original text written for this project.

## Not included

Grammar lists exist for Japanese only (JLPT). The Chinese, German and French dictionaries have no grammar section. Korean, Russian, Spanish, Italian and other languages have no dictionary yet; the engine is built so that another language is one more entry in `LANGUAGES` plus a source parser.
