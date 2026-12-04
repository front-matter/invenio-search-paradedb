"""Translate OpenSearch analyzers and normalizers to ParadeDB tokenizers.

ParadeDB configures text analysis with a tokenizer cast on the indexed
expression, for example ``(f_text::pdb.unicode_words('ascii_folding=true'))``.
This module maps OpenSearch's built-in analyzers and the custom analyzers
defined in ``settings.analysis`` to such casts. The mapping is best-effort:
filters without a ParadeDB equivalent are dropped and reported as warnings.
"""

import hashlib
import re
from dataclasses import dataclass, field
from typing import Any

# Option values are interpolated into DDL, so they are restricted to a safe
# alphabet. Analysis settings come from mapping files shipped with Invenio
# modules, but are validated anyway.
_SAFE_VALUE = re.compile(r"^[A-Za-z0-9_]+$")

_LANGUAGES = {
    "arabic": "Arabic",
    "danish": "Danish",
    "dutch": "Dutch",
    "english": "English",
    "finnish": "Finnish",
    "french": "French",
    "german": "German",
    "greek": "Greek",
    "hungarian": "Hungarian",
    "italian": "Italian",
    "norwegian": "Norwegian",
    "portuguese": "Portuguese",
    "romanian": "Romanian",
    "russian": "Russian",
    "spanish": "Spanish",
    "swedish": "Swedish",
    "tamil": "Tamil",
    "turkish": "Turkish",
}


@dataclass(frozen=True)
class Tokenizer:
    """A ParadeDB tokenizer with its options.

    :param kind: ParadeDB tokenizer type, e.g. ``unicode_words`` or ``literal``.
    :param args: Positional type modifiers, e.g. ``(2, 20)`` for ``edge_ngram``.
    :param options: ``key=value`` type modifiers, sorted by key.
    """

    kind: str
    args: tuple[int, ...] = ()
    options: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        """Validate everything that ends up in DDL."""
        if not _SAFE_VALUE.match(self.kind):
            raise ValueError(f"invalid tokenizer kind {self.kind!r}")
        for key, value in self.options:
            if not (_SAFE_VALUE.match(key) and _SAFE_VALUE.match(value)):
                raise ValueError(f"invalid tokenizer option {key}={value}")

    @classmethod
    def build(cls, kind: str, *args: int, **options: str | bool) -> "Tokenizer":
        """Create a tokenizer, normalising option values to strings."""
        opts = tuple(
            sorted(
                (k, str(v).lower() if isinstance(v, bool) else str(v))
                for k, v in options.items()
            )
        )
        return cls(kind, tuple(int(a) for a in args), opts)

    @property
    def is_literal(self) -> bool:
        """Whether values are indexed verbatim (exact match, fast field)."""
        return self.kind == "literal" and not self.args and not self.options

    def cast_sql(self) -> str:
        """Return the type to cast a column to, e.g. ``pdb.edge_ngram(2,20)``."""
        mods = [str(a) for a in self.args]
        mods += [f"'{k}={v}'" for k, v in self.options]
        return f"pdb.{self.kind}({','.join(mods)})" if mods else f"pdb.{self.kind}"

    @property
    def slug(self) -> str:
        """Short, stable identifier used in column names."""
        digest = hashlib.sha1(self.cast_sql().encode()).hexdigest()[:8]
        return f"{self.kind}_{digest}"


LITERAL = Tokenizer("literal")
STANDARD = Tokenizer.build("unicode_words")


@dataclass
class Analysis:
    """Resolve analyzer and normalizer names for one index.

    :param settings: The index settings; ``analysis`` may sit at the top level
        or under ``index``.
    """

    settings: dict[str, Any]
    warnings: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        """Extract the analysis section."""
        index = self.settings.get("index", {})
        self._analysis: dict[str, Any] = (
            index.get("analysis") or self.settings.get("analysis") or {}
        )

    def _section(self, name: str) -> dict[str, Any]:
        return self._analysis.get(name, {})

    def analyzer(self, name: str | None) -> Tokenizer:
        """Return the tokenizer for an analyzer name (``None`` = standard)."""
        if name is None or name == "default":
            custom = self._section("analyzer").get("default")
            return self._custom(name or "default", custom) if custom else STANDARD
        custom = self._section("analyzer").get(name)
        if custom is not None:
            return self._custom(name, custom)
        return self._builtin(name)

    def normalizer(self, name: str | None) -> Tokenizer:
        """Return the tokenizer for a keyword field's normalizer."""
        if name is None:
            return LITERAL
        definition = self._section("normalizer").get(name)
        if definition is None:
            if name == "lowercase":
                return Tokenizer.build("literal_normalized", lowercase=True)
            self.warnings.append(f"unknown normalizer {name!r}; indexing verbatim")
            return LITERAL
        if definition.get("char_filter"):
            self.warnings.append(
                f"{name}: char_filter {definition['char_filter']} is ignored"
            )
        flags = self._filter_flags(name, definition.get("filter", []))
        if not (flags.get("lowercase") or flags.get("ascii_folding")):
            return LITERAL
        return Tokenizer.build(
            "literal_normalized",
            lowercase=flags.get("lowercase", False),
            ascii_folding=flags.get("ascii_folding", False),
        )

    def _builtin(self, name: str) -> Tokenizer:
        match name:
            case "standard":
                return STANDARD
            case "simple":
                return Tokenizer.build("simple")
            case "whitespace":
                return Tokenizer.build("whitespace", lowercase=False)
            case "keyword":
                return LITERAL
            case "stop":
                return Tokenizer.build("unicode_words", stopwords_language="English")
            case _ if name in _LANGUAGES:
                lang = _LANGUAGES[name]
                return Tokenizer.build(
                    "unicode_words", stemmer=lang, stopwords_language=lang
                )
        self.warnings.append(f"unknown analyzer {name!r}; using standard")
        return STANDARD

    def _filter_flags(self, owner: str, filters: list[str]) -> dict[str, Any]:
        """Collapse a filter chain into ParadeDB options."""
        flags: dict[str, Any] = {}
        defs = self._section("filter")
        for name in filters:
            definition = defs.get(name, {"type": name})
            ftype = definition.get("type", name)
            match ftype:
                case "lowercase":
                    flags["lowercase"] = True
                case "asciifolding":
                    flags["ascii_folding"] = True
                case "edge_ngram" | "edgeNGram":
                    flags["edge_ngram"] = (
                        int(definition.get("min_gram", 1)),
                        int(definition.get("max_gram", 2)),
                    )
                case "ngram" | "nGram":
                    flags["ngram"] = (
                        int(definition.get("min_gram", 1)),
                        int(definition.get("max_gram", 2)),
                    )
                case "stemmer" | "snowball" | "porter_stem" | "kstem":
                    lang = definition.get("language", definition.get("name", "english"))
                    lang = _LANGUAGES.get(str(lang).lower().removeprefix("light_"))
                    if lang:
                        flags["stemmer"] = lang
                case "stop":
                    lang = str(definition.get("stopwords", "_english_")).strip("_")
                    if lang in _LANGUAGES:
                        flags["stopwords_language"] = _LANGUAGES[lang]
                case _:
                    self.warnings.append(
                        f"{owner}: filter {name!r} ({ftype}) has no ParadeDB "
                        "equivalent and is ignored"
                    )
        return flags

    def _custom(self, name: str, definition: dict[str, Any]) -> Tokenizer:
        atype = definition.get("type", "custom")
        if atype != "custom":
            return self._builtin(atype)
        if definition.get("char_filter"):
            self.warnings.append(
                f"{name}: char_filter {definition['char_filter']} is ignored"
            )
        flags = self._filter_flags(name, definition.get("filter", []))
        tok_name = definition.get("tokenizer", "standard")
        tok_def = self._section("tokenizer").get(tok_name, {"type": tok_name})
        tok_type = tok_def.get("type", tok_name)

        lowercase = flags.get("lowercase", False)
        folding = {"ascii_folding": True} if flags.get("ascii_folding") else {}

        if tok_type == "keyword":
            if lowercase or folding:
                return Tokenizer.build(
                    "literal_normalized", lowercase=lowercase, **folding
                )
            return LITERAL
        ngram = None
        if tok_type in ("edge_ngram", "edgeNGram", "ngram", "nGram"):
            prefix = tok_type.startswith("edge")
            ngram = (
                "edge_ngram" if prefix else "ngram",
                int(tok_def.get("min_gram", 1)),
                int(tok_def.get("max_gram", 2)),
            )
        elif "edge_ngram" in flags:
            ngram = ("edge_ngram", *flags["edge_ngram"])
        elif "ngram" in flags:
            ngram = ("ngram", *flags["ngram"])
        if ngram:
            kind, low, high = ngram
            return Tokenizer.build(kind, low, high, lowercase=lowercase, **folding)

        extra: dict[str, str | bool] = {}
        if "stemmer" in flags:
            extra["stemmer"] = flags["stemmer"]
        if "stopwords_language" in flags:
            extra["stopwords_language"] = flags["stopwords_language"]
        match tok_type:
            case "whitespace":
                kind = "whitespace"
            case "icu_tokenizer":
                kind = "icu"
            case "standard" | "uax_url_email" | "classic" | "letter":
                kind = "unicode_words"
            case _:
                self.warnings.append(
                    f"{name}: tokenizer {tok_name!r} ({tok_type}) is approximated "
                    "by unicode_words"
                )
                kind = "unicode_words"
        return Tokenizer.build(kind, lowercase=lowercase, **folding, **extra)
