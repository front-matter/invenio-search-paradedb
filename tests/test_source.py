from typing import Any

import pytest

from invenio_search_paradedb.source import filter_source, source_params

DOC = {
    "id": "1",
    "metadata": {
        "title": "T",
        "creators": [{"name": "A", "orcid": "x"}, {"name": "B"}],
        "description": "D",
    },
    "files": {"entries": {"a.txt": {"size": 1}}},
}


@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({}, DOC),
        ({"_source": True}, DOC),
        ({"_source": False}, None),
        ({"_source": "false"}, None),
        ({"_source": "id"}, {"id": "1"}),
        ({"_source": ["metadata.title"]}, {"metadata": {"title": "T"}}),
        (
            {"_source": "metadata.creators.name"},
            {"metadata": {"creators": [{"name": "A"}, {"name": "B"}]}},
        ),
        ({"_source": ["metadata"]}, {"metadata": DOC["metadata"]}),
        ({"_source": ["meta*.title"]}, {"metadata": {"title": "T"}}),
        (
            {"_source": {"excludes": ["metadata.creators", "files"]}},
            {"id": "1", "metadata": {"title": "T", "description": "D"}},
        ),
        (
            {"_source": {"includes": ["metadata"], "excludes": ["*.orcid"]}},
            {
                "metadata": {
                    "title": "T",
                    "creators": [{"name": "A"}, {"name": "B"}],
                    "description": "D",
                }
            },
        ),
        (
            {"_source_includes": "id,metadata.title"},
            {"id": "1", "metadata": {"title": "T"}},
        ),
        ({"_source_excludes": ["metadata", "files"]}, {"id": "1"}),
    ],
)
def test_filter_source(params: dict[str, Any], expected: Any) -> None:
    includes, excludes = source_params(params)
    assert filter_source(DOC, includes, excludes) == expected
