import pytest

from invenio_search_paradedb.analysis import LITERAL, STANDARD, Analysis, Tokenizer

V14_ANALYSIS = {
    "analysis": {
        "char_filter": {
            "strip_special_chars": {
                "type": "pattern_replace",
                "pattern": "[\\p{Punct}\\p{S}]",
                "replacement": "",
            }
        },
        "analyzer": {
            "accent_edge_analyzer": {
                "tokenizer": "standard",
                "type": "custom",
                "char_filter": ["strip_special_chars"],
                "filter": ["lowercase", "asciifolding", "edgegrams"],
            },
            "accent_analyzer": {
                "tokenizer": "standard",
                "type": "custom",
                "filter": ["lowercase", "asciifolding"],
            },
            "edge_analyzer": {
                "tokenizer": "uax_url_email",
                "type": "custom",
                "filter": ["lowercase", "edgegrams"],
            },
            "tok_edge": {"tokenizer": "my_edge", "filter": ["lowercase"]},
            "kw_lower": {"tokenizer": "keyword", "filter": ["lowercase"]},
            "no_lower": {"tokenizer": "standard", "filter": []},
            "german_custom": {"tokenizer": "standard", "filter": ["lowercase", "ger"]},
            "weird": {"tokenizer": "standard", "filter": ["lowercase", "shingle"]},
        },
        "tokenizer": {"my_edge": {"type": "edge_ngram", "min_gram": 3, "max_gram": 9}},
        "normalizer": {
            "accent_normalizer": {
                "type": "custom",
                "filter": ["lowercase", "asciifolding"],
            },
            "noop": {"type": "custom", "filter": []},
        },
        "filter": {
            # v14 mappings redefine "lowercase" with preserve_original
            "lowercase": {"type": "lowercase", "preserve_original": True},
            "edgegrams": {"type": "edge_ngram", "min_gram": 2, "max_gram": 20},
            "ger": {"type": "stemmer", "language": "light_german"},
        },
    }
}


@pytest.mark.parametrize(
    ("analyzer", "cast"),
    [
        (None, "pdb.unicode_words"),
        ("standard", "pdb.unicode_words"),
        ("simple", "pdb.simple"),
        ("whitespace", "pdb.whitespace('lowercase=false')"),
        ("keyword", "pdb.literal"),
        (
            "english",
            "pdb.unicode_words('stemmer=English','stopwords_language=English')",
        ),
        (
            "accent_edge_analyzer",
            "pdb.edge_ngram(2,20,'ascii_folding=true','lowercase=true')",
        ),
        (
            "accent_analyzer",
            "pdb.unicode_words('ascii_folding=true','lowercase=true')",
        ),
        ("edge_analyzer", "pdb.edge_ngram(2,20,'lowercase=true')"),
        ("tok_edge", "pdb.edge_ngram(3,9,'lowercase=true')"),
        ("kw_lower", "pdb.literal_normalized('lowercase=true')"),
        ("no_lower", "pdb.unicode_words('lowercase=false')"),
        ("german_custom", "pdb.unicode_words('lowercase=true','stemmer=German')"),
        ("weird", "pdb.unicode_words('lowercase=true')"),
    ],
)
def test_analyzer(analyzer: str | None, cast: str) -> None:
    assert Analysis(V14_ANALYSIS).analyzer(analyzer).cast_sql() == cast


@pytest.mark.parametrize(
    ("normalizer", "cast"),
    [
        (None, "pdb.literal"),
        ("noop", "pdb.literal"),
        ("lowercase", "pdb.literal_normalized('lowercase=true')"),
        (
            "accent_normalizer",
            "pdb.literal_normalized('ascii_folding=true','lowercase=true')",
        ),
    ],
)
def test_normalizer(normalizer: str | None, cast: str) -> None:
    assert Analysis(V14_ANALYSIS).normalizer(normalizer).cast_sql() == cast


def test_settings_under_index_key() -> None:
    analysis = Analysis({"index": V14_ANALYSIS})
    assert analysis.analyzer("accent_analyzer").options == (
        ("ascii_folding", "true"),
        ("lowercase", "true"),
    )


@pytest.mark.parametrize(
    ("analyzer", "warning"),
    [
        ("accent_edge_analyzer", "char_filter"),
        ("weird", "shingle"),
        ("does_not_exist", "unknown analyzer"),
    ],
)
def test_lossy_translation_warns(analyzer: str, warning: str) -> None:
    analysis = Analysis(V14_ANALYSIS)
    analysis.analyzer(analyzer)
    assert any(warning in w for w in analysis.warnings)


def test_literal_and_standard() -> None:
    assert LITERAL.is_literal
    assert not STANDARD.is_literal
    assert not Tokenizer.build("literal_normalized", lowercase=True).is_literal


@pytest.mark.parametrize(
    ("kind", "options"),
    [
        ("unicode_words", {"stemmer": "english'); DROP TABLE x; --"}),
        ("unicode_words(1)", {}),
        ("unicode_words", {"bad key": "x"}),
    ],
)
def test_ddl_parts_are_validated(kind: str, options: dict) -> None:
    with pytest.raises(ValueError):
        Tokenizer.build(kind, **options)


def test_slug_is_stable_and_distinct() -> None:
    a = Tokenizer.build("unicode_words", ascii_folding=True)
    b = Tokenizer.build("unicode_words", ascii_folding=True)
    c = Tokenizer.build("unicode_words")
    assert a.slug == b.slug != c.slug
    assert a.slug.startswith("unicode_words_")


@pytest.mark.paradedb
def test_all_casts_accepted_by_paradedb(client) -> None:
    """Every tokenizer the translator emits is valid ParadeDB DDL."""
    analyzers = [
        "standard",
        "simple",
        "whitespace",
        "keyword",
        "stop",
        "english",
        "german",
        *V14_ANALYSIS["analysis"]["analyzer"],
    ]
    properties = {
        f"f{i}": {"type": "text", "analyzer": name} for i, name in enumerate(analyzers)
    }
    for i, name in enumerate(V14_ANALYSIS["analysis"]["normalizer"]):
        properties[f"n{i}"] = {"type": "keyword", "normalizer": name}
    client.indices.create(
        index="casts",
        body={"settings": V14_ANALYSIS, "mappings": {"properties": properties}},
    )
    assert client.indices.exists("casts")
