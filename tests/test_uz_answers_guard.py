"""UZ-C3 В, the guard: every Russian phrase that can reach a person as a refusal or as the ``message`` of an answer is in ``src/core/uz_answers.json`` (and nothing else is).

The sources are found by ``ast`` (``tests/uz_sources.py``: what counts as a source is said there).  A phrase that is not in the dictionary stays Russian for an Uzbek person, so a new
refusal without its twin fails the build here.  No database.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from src.core import uz_answers
from tests import uz_sources

pytestmark = pytest.mark.time_limit(120)

ROOT = Path(__file__).resolve().parent.parent
ROWS = json.loads((ROOT / "src/core/uz_answers.json").read_text(encoding="utf-8"))
DICTIONARY = {row["ru"]: row["uz"] for row in ROWS}
SOURCES = uz_sources.sources(ROOT)
SLOT = re.compile(r"\{\d+\}")
CYRILLIC = re.compile("[А-Яа-яЁё]")

# A phrase the scan finds that is NOT translated, with the reason (the lawful exceptions; empty is the best list).
NOT_TRANSLATED: dict[str, str] = {}
# A phrase of the dictionary the scan does not find, with the reason.
NOT_FOUND_BY_THE_SCAN: dict[str, str] = {}


def test_every_phrase_of_the_sources_has_its_twin():
    missing = sorted(t for t in SOURCES if t not in DICTIONARY and t not in NOT_TRANSLATED)
    assert not missing, "no Uzbek twin in src/core/uz_answers.json for:\n" + "\n".join(f"  {t!r}  {SOURCES[t][0]}" for t in missing)


def test_the_dictionary_has_no_phrase_that_no_source_says():
    extra = sorted(t for t in DICTIONARY if t not in SOURCES and t not in NOT_FOUND_BY_THE_SCAN)
    assert not extra, "in the dictionary but in no source (a report, a PDF or a removed text):\n" + "\n".join(f"  {t!r}" for t in extra)


def test_the_lists_of_exceptions_name_real_phrases_and_give_reasons():
    for table, where in ((NOT_TRANSLATED, SOURCES), (NOT_FOUND_BY_THE_SCAN, DICTIONARY)):
        for phrase, reason in table.items():
            assert phrase in where and len(reason) > 10 and phrase not in (DICTIONARY if where is SOURCES else SOURCES)


def test_the_scan_sees_what_it_must_see():
    """The scan is not asleep: it finds the plain kinds of source (a canary against a broken walker)."""
    kinds = {k[0].split(" ")[0] for places in SOURCES.values() for k in places}
    assert {"HTTPException", "CodedHTTPException", "JSONResponse", "constant"} <= kinds
    assert len(SOURCES) > 30
    assert "Экзамен не найден" in SOURCES


def test_the_scan_finds_an_f_string_as_a_template_and_a_helper_and_a_constant(tmp_path):
    (tmp_path / "src").mkdir()
    (tmp_path / "src/m.py").write_text(
        "from fastapi import HTTPException\n"
        "def refuse(text):\n    return HTTPException(409, text)\n"
        "LATE_MESSAGE = 'Поздно'\n"
        "def f(n, name):\n"
        "    refuse(f'Занято {n} раз «{name}»')\n"
        "    message = 'Сначала так'\n"
        "    raise HTTPException(400, message)\n"
        "    return {'message': 'Готово', 'other': 'Не наше'}\n",
        encoding="utf-8",
    )
    found = uz_sources.sources(tmp_path)
    assert set(found) == {"Занято {0} раз «{1}»", "Поздно", "Сначала так", "Готово"}


def test_every_row_is_a_phrase_and_its_twin():
    assert [set(row) for row in ROWS] == [{"ru", "uz"}] * len(ROWS)
    assert [row["ru"] for row in ROWS] == sorted(row["ru"] for row in ROWS), "rows stay sorted by the Russian text (one place for a phrase, a clean diff)"
    assert len(DICTIONARY) == len(ROWS)
    for row in ROWS:
        assert CYRILLIC.search(row["ru"]) and row["uz"].strip() == row["uz"] and row["uz"]


def test_the_twin_has_the_same_places_and_numbers_and_no_cyrillic_and_the_right_apostrophes():
    for ru, uz in DICTIONARY.items():
        assert sorted(SLOT.findall(ru)) == sorted(SLOT.findall(uz)) or set(SLOT.findall(ru)) == set(SLOT.findall(uz)), ru
        assert re.findall(r"\d+", SLOT.sub("", ru)) == re.findall(r"\d+", SLOT.sub("", uz)), (ru, uz)
        assert not CYRILLIC.search(uz), uz
        assert not re.search("['\u2018\u2019`\u00b4]", uz), f"only \u02bb and \u02bc are apostrophes: {uz}"


def test_a_phrase_with_its_values_finds_exactly_its_own_row():
    dictionary = uz_answers.load_dictionary()
    for ru, uz in DICTIONARY.items():
        values = {n: f"Ж{n}ж" for n in set(re.findall(r"\{(\d+)\}", ru))}
        filled_ru = SLOT.sub(lambda m: values[m.group(0)[1:-1]], ru)
        filled_uz = SLOT.sub(lambda m: values[m.group(0)[1:-1]], uz)
        assert dictionary.find(filled_ru) == filled_uz, ru


def test_the_dictionary_of_the_service_loads_as_the_layer_loads_it():
    d = uz_answers.load_dictionary()
    assert len(d.exact) + len(d.templates) == len(ROWS)
