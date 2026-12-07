"""Stage 2 language-pack validation, selection, and search analysis."""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from importlib import resources
from pathlib import Path
from zipfile import ZipFile

import jsonschema
import pytest

from skill_crib import lexicon, rules
from skill_crib.lexicon import (
    BuiltinLexiconError,
    LexiconLoadError,
    LexiconSet,
    load_lexicons,
    tokenize,
    validate_language_pack,
)
from skill_crib.search import terms

ROOT = Path(__file__).resolve().parents[1]
SCHEMA = ROOT / "contracts" / "language-pack.schema.json"
EXAMPLES = ROOT / "contracts" / "examples" / "language-pack"
VALIDATOR = jsonschema.Draft202012Validator(json.loads(SCHEMA.read_text(encoding="utf-8")))
MAX_BYTES = 1_048_576


def pack(**changes):
    return {
        "schema_version": 1,
        "language": "ru",
        "script": "Cyrl",
        "min_stem_length": 3,
        "stopwords": [],
        "stems": {},
        "synonyms": {},
        **changes,
    }


def write_pack(path, **changes):
    path.write_text(json.dumps(pack(**changes), ensure_ascii=False), encoding="utf-8")
    return path


def shipped_bytes():
    return resources.files("skill_crib").joinpath("lexicons", "ru.json").read_bytes()


def record(language, raw):
    return {"language": language, "sha256": hashlib.sha256(raw).hexdigest()}


@pytest.mark.parametrize(
    "path",
    sorted(EXAMPLES.rglob("*.json")),
    ids=lambda path: path.stem.removeprefix("invalid-").removeprefix("valid-").replace("min-stem-length", "minimum"),
)
def test_stdlib_validator_agrees_with_schema_and_rules_on_every_example(path):
    document = json.loads(path.read_text(encoding="utf-8"))
    if not VALIDATOR.is_valid(document):
        with pytest.raises(ValueError):
            validate_language_pack(document)
        return
    broken = rules.violations("language-pack", document)
    if broken:
        with pytest.raises(ValueError) as raised:
            validate_language_pack(document)
        assert str(raised.value) == broken[0]
    else:
        validate_language_pack(document)


@pytest.mark.parametrize(
    "tag",
    """
    EN-gb-OED i-Ami i-bnn i-default i-enochian i-hak i-klingon i-lux i-mingo
    i-navajo i-pwn i-tao i-tay i-tsu sgn-BE-FR sgn-be-nl sgn-ch-de Art-LOJBAN
    cel-gaulish no-bok no-nyn ZH-guoyu zh-hakka zh-min-nan zh-min zh-xiang
    x-private zh-KK en-u-a en-GB-extra-too_long
    """.split(),
    ids=lambda tag: "kelvin-script" if "K" in tag else tag,
)
def test_excluded_language_tags(tag):
    document = pack(language=tag)
    assert not VALIDATOR.is_valid(document)
    with pytest.raises(ValueError, match="fails the language-pack contract"):
        validate_language_pack(document)


@pytest.mark.parametrize(
    "tag",
    ["en", "english", "sl-rozaj-biske-1994", "ar-aao", "zh-cmn-Hans-CN", "en-419-u-ca-gregory-X-foo"],
    ids=["en", "long-primary", "variants", "extlang", "script-region", "extensions"],
)
def test_well_formed_language_tags(tag):
    document = pack(language=tag)
    VALIDATOR.validate(document)
    validate_language_pack(document)


@pytest.mark.parametrize(
    ("changes", "valid"),
    [
        ({"schema_version": 1.0, "min_stem_length": 3.0}, True),
        ({"schema_version": True}, False),
        ({"min_stem_length": True}, False),
        ({"min_stem_length": 3.25}, False),
        ({"stopwords": ["В", "в"], "synonyms": {"файл": ["file", "FILE"]}}, True),
    ],
    ids=["integer-floats", "boolean-version", "boolean-minimum", "fraction", "case"],
)
def test_schema_distinguishes_numbers_booleans_and_exact_string_duplicates(changes, valid):
    document = pack(**changes)
    assert VALIDATOR.is_valid(document) is valid
    if valid:
        validate_language_pack(document)
    else:
        with pytest.raises(ValueError):
            validate_language_pack(document)


def test_shipped_russian_pack_validates_and_loads():
    raw = shipped_bytes()
    document = json.loads(raw)
    assert (document["language"], document["script"], document["schema_version"]) == ("ru", "Cyrl", 1)
    VALIDATOR.validate(document)
    assert rules.violations("language-pack", document) == []
    validate_language_pack(document)
    assert load_lexicons().index_lexicons == [record("ru", raw)]


def test_defaults_load_user_packs_and_compare_hashes_of_actual_bytes(tmp_path):
    directory = tmp_path / "lexicons"
    directory.mkdir()
    fr = write_pack(directory / "arbitrary-name.json", language="fr", script="Latn")
    (directory / "ignored.txt").write_bytes(b"not JSON")
    defaults = load_lexicons(directory)
    assert defaults.index_lexicons == [record("fr", fr.read_bytes()), record("ru", shipped_bytes())]
    assert load_lexicons(tmp_path / "missing").index_lexicons == [record("ru", shipped_bytes())]
    raw = fr.read_bytes() + b"\n"
    fr.write_bytes(raw)
    assert load_lexicons(directory).index_lexicons[0] == record("fr", raw)
    assert defaults.index_lexicons[0] != record("fr", raw)


def test_user_overrides_builtin_case_insensitively_by_document_tag(tmp_path):
    user = write_pack(tmp_path / "different-name.json", language="RU", synonyms={"тесты": ["specs"]})
    for options in ((), ("rU",)):
        active = load_lexicons(tmp_path, options)
        assert active.index_lexicons == [record("RU", user.read_bytes())]
        assert active.expand_query("тесты") == {"тесты", "spec"}


def test_explicit_tags_select_only_matching_json_packs_and_keep_english(tmp_path):
    (tmp_path / "unselected.json").write_bytes(b"{")
    japanese = write_pack(tmp_path / "search.json", language="ja-Jpan", script="Jpan", synonyms={"検索": ["search"]})
    active = load_lexicons(tmp_path, ("JA-jpan", "En", "JA-JPAN"))
    assert active.index_lexicons == [record("ja-Jpan", japanese.read_bytes())]
    assert active.analyze_text("the tests") == {"test": 1}
    assert active.expand_query("検索") == {"検索", "search"}
    assert load_lexicons(tmp_path, ("EN",)).index_lexicons == []
    assert load_lexicons(tmp_path, ("rU",)).index_lexicons == [record("ru", shipped_bytes())]


def test_user_en_pack_coexists_with_the_english_core(tmp_path):
    user = write_pack(tmp_path / "english.json", language="EN", script="Latn", synonyms={"inspect": ["review"]})
    active = load_lexicons(tmp_path, ("en",))
    assert active.index_lexicons == [record("EN", user.read_bytes())]
    assert active.expand_query("the inspect tests") == {"inspect", "review", "test", "tests"}


def test_explicit_path_loads_outside_directory_and_resolves_from_cwd(tmp_path, monkeypatch):
    directory = tmp_path / "lexicons"
    directory.mkdir()
    (directory / "bad.json").write_bytes(b"{")
    user = write_pack(tmp_path / "custom.json", language="uk")
    monkeypatch.chdir(tmp_path)
    active = load_lexicons(directory, ("custom.json", user, "./custom.json"))
    assert active.index_lexicons == [record("uk", user.read_bytes())]


def test_paths_and_tags_can_select_the_same_file(tmp_path):
    user = write_pack(tmp_path / "custom.json", language="uk")
    active = load_lexicons(tmp_path, (user, "UK"))
    assert active.index_lexicons == [record("uk", user.read_bytes())]


def test_explicit_case_aliases_select_one_file(tmp_path):
    user = write_pack(tmp_path / "user.json", language="uk")
    alias = tmp_path / "UsEr.json"
    if not alias.exists():
        pytest.skip("requires a case-insensitive file system")
    assert load_lexicons(selections=(user, alias)).index_lexicons == [record("uk", user.read_bytes())]


def test_explicit_hardlinks_select_one_file(tmp_path):
    user = write_pack(tmp_path / "user.json", language="uk")
    alias = tmp_path / "alias.json"
    os.link(user, alias)
    assert load_lexicons(selections=(user, alias)).index_lexicons == [record("uk", user.read_bytes())]


def test_explicit_path_with_missing_parent_is_not_deduplicated(tmp_path):
    user = write_pack(tmp_path / "user.json", language="uk")
    missing = tmp_path / "absent" / ".." / user.name
    with pytest.raises(LexiconLoadError) as raised:
        load_lexicons(selections=(user, missing))
    assert raised.value.diagnostics == ("skill-crib: lexicon-invalid: user.json: cannot be read",)


def test_distinct_selected_user_files_with_the_same_tag_fail(tmp_path):
    directory = tmp_path / "lexicons"
    directory.mkdir()
    first = write_pack(directory / "a.json", language="ru")
    second = write_pack(directory / "b.json", language="RU")
    external = write_pack(tmp_path / "external.json", language="rU")
    cases = [((), "b.json"), ((first, external), "external.json"), ((external, "ru"), "a.json")]
    for selections, basename in cases:
        with pytest.raises(LexiconLoadError) as raised:
            load_lexicons(directory, selections)
        assert raised.value.diagnostics[0] == f"skill-crib: lexicon-invalid: {basename}: duplicate language tag"
    assert load_lexicons(directory, (second,)).index_lexicons == [record("RU", second.read_bytes())]
    assert load_lexicons(directory, ("en",)).index_lexicons == []


def test_unknown_tag_and_malformed_pack_selection(tmp_path):
    with pytest.raises(LexiconLoadError) as raised:
        load_lexicons(tmp_path, ("FR-ca",))
    assert str(raised.value) == "skill-crib: lexicon-invalid: fr-ca: unknown language tag"

    (tmp_path / "ru.json").write_bytes(b"{")
    with pytest.raises(LexiconLoadError) as raised:
        load_lexicons(tmp_path, ("ru",))
    assert str(raised.value) == "skill-crib: lexicon-invalid: ru.json: is not valid JSON"


@pytest.mark.skipif(os.name == "nt", reason="creating symlinks can require privileges on Windows")
def test_unselected_alias_does_not_hide_a_malformed_tagged_file(tmp_path):
    path = tmp_path / "ru.json"
    path.write_bytes(b"{")
    (tmp_path / "alias.json").symlink_to(path)
    with pytest.raises(LexiconLoadError) as raised:
        load_lexicons(tmp_path, ("ru",))
    assert raised.value.diagnostics == ("skill-crib: lexicon-invalid: ru.json: is not valid JSON",)


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        (b"\xef\xbb\xbf{}", "has a byte-order mark"),
        (b" " * (MAX_BYTES + 1), "exceeds the size limit"),
        (b"\xff", "is not valid UTF-8"),
        (b"{", "is not valid JSON"),
        (b'{"language":NaN}', "is not valid JSON"),
        (b"[]", "is not a JSON object"),
        (b"{}", "fails the language-pack contract"),
        (b'{"schema_version":1,"language":"ru","script":"Xxxx","min_stem_length":1,'
         b'"stopwords":[],"stems":{},"synonyms":{}}', "language-pack.script-unknown"),
    ],
    ids=[
        "bom",
        "oversized",
        "invalid-utf8",
        "malformed-json",
        "non-json-number",
        "non-object",
        "missing-fields",
        "unknown-script",
    ],
)
def test_invalid_pack_reasons_are_fixed_and_contain_only_the_basename(tmp_path, raw, reason):
    path = tmp_path / "bad.json"
    path.write_bytes(raw)
    with pytest.raises(LexiconLoadError) as raised:
        load_lexicons(tmp_path)
    assert type(raised.value) is LexiconLoadError
    assert raised.value.diagnostics == (f"skill-crib: lexicon-invalid: bad.json: {reason}",)
    assert str(tmp_path) not in str(raised.value)


def test_loader_reports_each_invalid_pack_and_recovers_after_repair(tmp_path):
    (tmp_path / "a.json").write_bytes(b"{")
    write_pack(tmp_path / "b.json", language="uk", synonyms={"/private/file": ["file"]})
    with pytest.raises(LexiconLoadError) as raised:
        load_lexicons(tmp_path)
    assert raised.value.diagnostics == (
        "skill-crib: lexicon-invalid: a.json: is not valid JSON",
        "skill-crib: lexicon-invalid: b.json: language-pack.synonyms-key-script",
    )
    write_pack(tmp_path / "a.json")
    write_pack(tmp_path / "b.json", language="uk")
    assert [entry["language"] for entry in load_lexicons(tmp_path).index_lexicons] == ["ru", "uk"]


@pytest.mark.parametrize("filename", [
    pytest.param("custom.dat", id="dat"),
    pytest.param("custom.JSON", id="uppercase"),
])
def test_explicit_lexicon_path_requires_a_json_filename(tmp_path, filename):
    path = write_pack(tmp_path / filename)
    with pytest.raises(LexiconLoadError) as raised:
        load_lexicons(selections=(str(path),))
    assert raised.value.diagnostics == (f"skill-crib: lexicon-invalid: {filename}: filename must end in .json",)
    assert str(tmp_path) not in str(raised.value)


def test_accepts_exact_size_limit_and_arbitrarily_large_stem_minimum(tmp_path):
    path = tmp_path / "boundary.json"
    raw = json.dumps(pack(stems={"ы": ""})).encode()
    raw = raw.replace(b'"min_stem_length": 3', b'"min_stem_length": ' + b"9" * 5_000)
    raw = raw.ljust(MAX_BYTES)
    path.write_bytes(raw)
    active = load_lexicons(tmp_path, (path,))
    assert active.index_lexicons == [record("ru", raw)]
    assert active.analyze_text("тесты") == {"тесты": 1}


def test_accepts_stem_minimum_with_an_exponent_beyond_decimal_range(tmp_path):
    path = tmp_path / "huge.json"
    raw = json.dumps(pack(stems={"ы": ""})).encode()
    raw = raw.replace(b'"min_stem_length": 3', b'"min_stem_length": 1e1000000000000000000')
    path.write_bytes(raw)
    active = load_lexicons(selections=(path,))
    assert active.index_lexicons == [record("ru", raw)]
    assert active.analyze_text("тесты") == {"тесты": 1}


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("min_stem_length", "1e-1000000000000000000", "fails the language-pack contract"),
        ("min_stem_length", "0e1000000000000000000", "fails the language-pack contract"),
        ("schema_version", "1e1000000000000000000", "unsupported schema version"),
    ],
    ids=["tiny", "zero", "huge-version"],
)
def test_too_large_exponents_keep_the_numeric_schema_checks(tmp_path, field, value, reason):
    path = tmp_path / "invalid.json"
    raw = json.dumps(pack(**{field: "NUMBER"})).replace('"NUMBER"', value)
    path.write_text(raw, encoding="utf-8")
    with pytest.raises(LexiconLoadError) as raised:
        load_lexicons(selections=(path,))
    assert raised.value.diagnostics == (f"skill-crib: lexicon-invalid: invalid.json: {reason}",)


def test_missing_file_and_directory_are_fixed_failures(tmp_path):
    directory = tmp_path / "directory.json"
    directory.mkdir()
    with pytest.raises(LexiconLoadError) as raised:
        load_lexicons(tmp_path, (directory, tmp_path / "missing.json"))
    assert raised.value.diagnostics == (
        "skill-crib: lexicon-invalid: directory.json: not a regular file",
        "skill-crib: lexicon-invalid: missing.json: cannot be read",
    )


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="requires POSIX FIFOs")
def test_fifo_is_refused_without_waiting_for_a_writer(tmp_path):
    fifo = tmp_path / "pipe.json"
    os.mkfifo(fifo)
    result = subprocess.run(
        [
            sys.executable, "-c",
            "import sys; from skill_crib.lexicon import load_lexicons; load_lexicons(selections=sys.argv[1:])",
            str(fifo),
        ],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode != 0
    assert result.stderr.endswith("skill-crib: lexicon-invalid: pipe.json: not a regular file\n")
    assert str(tmp_path) not in result.stderr


@pytest.mark.skipif(os.name == "nt", reason="Windows prohibits controls in filenames")
def test_basename_uses_startup_path_escaping(tmp_path):
    path = tmp_path / "bad\n\\name.json"
    path.write_bytes(b"{")
    with pytest.raises(LexiconLoadError) as raised:
        load_lexicons(tmp_path)
    assert str(raised.value) == r"skill-crib: lexicon-invalid: bad\x0a\x5cname.json: is not valid JSON"


def test_broken_builtin_is_distinct_from_bad_user_input(tmp_path, monkeypatch):
    resource_root = tmp_path / "installed"
    package = resource_root / "lexicons"
    package.mkdir(parents=True)
    (package / "ru.json").write_bytes(b"{")
    monkeypatch.setattr(lexicon.resources, "files", lambda _: resource_root)
    with pytest.raises(BuiltinLexiconError) as raised:
        load_lexicons(selections=("RU",))
    assert raised.value.diagnostics == ("skill-crib: lexicon-invalid: ru.json: is not valid JSON",)
    assert load_lexicons(selections=("en",)).index_lexicons == []


@pytest.mark.parametrize("selections", [(), ("rU",)], ids=["default", "tag"])
def test_user_override_does_not_hide_broken_builtin(tmp_path, monkeypatch, selections):
    resource_root = tmp_path / "installed"
    package = resource_root / "lexicons"
    package.mkdir(parents=True)
    (package / "ru.json").write_bytes(b"{")
    write_pack(tmp_path / "custom.json", language="RU")
    monkeypatch.setattr(lexicon.resources, "files", lambda _: resource_root)
    with pytest.raises(BuiltinLexiconError) as raised:
        load_lexicons(tmp_path, selections)
    assert raised.value.diagnostics == ("skill-crib: lexicon-invalid: ru.json: is not valid JSON",)


def test_resource_oserror_does_not_expose_system_text_or_absolute_paths(tmp_path, monkeypatch):
    def refuse(_):
        raise PermissionError(13, "OS detail should stay private", str(tmp_path))

    monkeypatch.setattr(lexicon.resources, "files", refuse)
    with pytest.raises(BuiltinLexiconError) as raised:
        load_lexicons()
    assert str(raised.value) == "skill-crib: lexicon-invalid: ru.json: cannot be read"


def test_importing_lexicon_does_not_import_yaml():
    result = subprocess.run(
        [sys.executable, "-I", "-c", """
import sys
import skill_crib.lexicon
assert "yaml" not in sys.modules
"""],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stderr


def test_tokenization_matches_stage_one_and_preserves_occurrences():
    text = "e\u0301 É İ_Foo ²  हिन्दी\u20dd, Straße--foo"
    assert tokenize(text) == ("é", "é", "i\u0307", "foo", "²", "हिन्दी\u20dd", "strasse", "foo")
    assert frozenset(tokenize(text)) == terms(text)
    assert tokenize("_！？—") == ()


def test_en_and_ru_stopwords_stems_frequencies_and_script_boundaries():
    active = load_lexicons()
    assert active.analyze_text("The_TESTS testing и в файлах файл файлы 42") == Counter(
        {"test": 2, "файл": 3, "42": 1}
    )
    assert active.analyze_text("ТЕСТЫ and the") == Counter({"тест": 1})
    assert active.expand_query("the в И") == frozenset()
    assert active.analyze_text("git—气象—42") == {"git": 1, "气象": 1, "42": 1}
    assert LexiconSet().analyze_text("the tests и тесты") == {"test": 1, "и": 1, "тесты": 1}


def test_stemming_uses_longest_applicable_suffix_and_minimum(tmp_path):
    user = write_pack(
        tmp_path / "local.json",
        min_stem_length=4,
        stems={"а": "О", "КА": "", "кафка": "жук", "ами": ""},
        synonyms={"КАФКА": ["streaming"]},
    )
    active = load_lexicons(selections=(user,))
    assert active.analyze_text("яблока Кафка домами") == {"ябло": 1, "кафко": 1, "домами": 1}
    assert active.expand_query("кафка") == {"кафко", "stream"}


@pytest.mark.parametrize(
    ("query", "skill_text", "shared"),
    [
        ("как отладить и прогнать тесты?", "Debugging and testing", {"debug", "test"}),
        ("ветки и коммиты", "Git branches and commits", {"branch", "commit"}),
        ("сборки и рефакторинг", "Build automation and refactoring", {"build", "refactor"}),
        ("поиск в базе данных", "Database search", {"database", "search"}),
        ("документации, деплой, скрипт, файлы", "Documentation for deployment scripts and files",
         {"documentation", "deployment", "script", "file"}),
    ],
    ids=["debug-tests", "git", "build-refactor", "database", "deployment"],
)
def test_russian_query_matches_english_index_terms(query, skill_text, shared):
    active = load_lexicons()
    assert shared <= active.expand_query(query).intersection(active.analyze_text(skill_text))
    assert not shared.intersection(active.analyze_text(query))


def test_phrase_and_target_tokenization_and_one_hop_expansion(tmp_path):
    user = write_pack(
        tmp_path / "local.json",
        stopwords=["с"],
        stems={"а": ""},
        synonyms={"работа с кодом": ["The source_files", "файл"], "файл": ["document"]},
    )
    active = load_lexicons(selections=(user,))
    assert active.expand_query("рабоТА с кодом") == {"работ", "кодом", "source", "file", "файл"}
    assert active.expand_query("работа на кодом") == {"работ", "на", "кодом"}


@pytest.mark.skipif(shutil.which("uv") is None, reason="building a wheel requires uv")
def test_shipped_pack_is_usable_from_an_installed_wheel():
    with tempfile.TemporaryDirectory(prefix="skill-crib-wheel-") as temporary:
        workspace = Path(temporary)
        subprocess.run(
            ["uv", "build", "--wheel", "--out-dir", str(workspace)],
            cwd=ROOT, check=True, capture_output=True, timeout=120,
        )
        wheel, = workspace.glob("*.whl")
        with ZipFile(wheel) as archive:
            assert archive.read("skill_crib/lexicons/ru.json") == shipped_bytes()
        installed = workspace / "installed"
        subprocess.run(
            ["uv", "pip", "install", "--no-deps", "--target", str(installed), str(wheel)],
            cwd=workspace, check=True, capture_output=True, timeout=60,
        )
        subprocess.run(
            [sys.executable, "-I", "-c", """
import sys
from pathlib import Path
target = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(target))
from skill_crib import lexicon
assert Path(lexicon.__file__).resolve().is_relative_to(target)
active = lexicon.load_lexicons()
assert active.index_lexicons == [{"language": "ru", "sha256": sys.argv[2]}]
assert "test" in active.expand_query("тесты")
""", str(installed), hashlib.sha256(shipped_bytes()).hexdigest()],
            cwd=workspace, check=True, capture_output=True, timeout=30,
        )
