"""Run InvenioRDM v14 module test suites with the ParadeDB search backend.

Usage (from the repository root)::

    docker compose up -d && docker compose -f integration/compose.yml up -d
    cd integration && uv sync
    uv run python run.py invenio-records-resources [-- pytest args]
    uv run python run.py all
    uv run python run.py --backend opensearch invenio-records-resources  # baseline

Each module is cloned at its v14 release tag into ``integration/.src`` and
installed in its own environment (``integration/.venvs/<module>``) with its
``tests`` extra, resolved like the module's own CI does (test extras may pin
other modules below their v14 versions), plus the invenio-search fork and
this package. Its ``tests`` directory is run
with ``INVENIO_SEARCH_BACKEND=paradedb`` (or against OpenSearch 2 for a baseline
in the same environment). Results go to
``integration/results/<module>[.opensearch].xml`` and ``results/summary.md``.
"""

import argparse
import os
import subprocess
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

HERE = Path(__file__).resolve().parent
SRC = HERE / ".src"
VENVS = HERE / ".venvs"
INVENIO_SEARCH = (
    "invenio-search[opensearch2] @ "
    "git+https://github.com/front-matter/invenio-search@feat/search-backends"
)
RESULTS = HERE / "results"

# InvenioRDM v14 (invenio-app-rdm 14.0.7) module versions.
MODULES = {
    "invenio-records-resources": "v10.2.4",
    "invenio-drafts-resources": "v10.1.1",
    "invenio-rdm-records": "v32.3.3",
    "invenio-communities": "v28.3.0",
    "invenio-vocabularies": "v13.1.2",
    "invenio-requests": "v14.1.1",
    "invenio-users-resources": "v12.1.2",
    "invenio-stats": "v6.2.0",
    "invenio-jobs": "v10.1.2",
    "invenio-audit-logs": "v3.0.2",
    "invenio-collections": "v9.1.1",
    "invenio-indexer": "v5.0.1",
    "invenio-oaiserver": "v5.1.2",
    "invenio-app-rdm": "v14.0.7",
}

PG = os.environ.get(
    "PARADEDB_URI", "postgresql+psycopg2://invenio:invenio@localhost:5432"
)
DB_URI = f"{PG}/invenio_test"
SEARCH_URI = f"{PG}/invenio_search_test"


def clone(module: str) -> Path:
    """Shallow-clone a module at its v14 tag (once)."""
    target = SRC / module
    if not target.exists():
        SRC.mkdir(exist_ok=True)
        subprocess.run(
            [
                "git",
                "clone",
                "--quiet",
                "--depth",
                "1",
                "--branch",
                MODULES[module],
                f"https://github.com/inveniosoftware/{module}.git",
                str(target),
            ],
            check=True,
        )
    return target


def environment(module: str, source: Path) -> Path:
    """A module's own environment; returns its Python executable.

    Module test suites assume only their own dependencies are installed
    (e.g. drafts-resources' mock module clashes with rdm-records' schemas).
    """
    venv = VENVS / module
    python = venv / "bin" / "python"
    if not python.exists():
        subprocess.run(
            ["uv", "venv", "--quiet", "--python", "3.14", str(venv)], check=True
        )
        subprocess.run(
            [
                "uv",
                "pip",
                "install",
                "--quiet",
                "--python",
                str(python),
                "--editable",
                f"{source}[tests,opensearch2]",
                "--editable",
                str(HERE.parent),
                INVENIO_SEARCH,
            ],
            check=True,
        )
    return python


def prepare_search_database() -> None:
    """Create a fresh search database with the pg_search extension."""
    url = make_url(SEARCH_URI)
    admin = create_engine(url.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'DROP DATABASE IF EXISTS "{url.database}" WITH (FORCE)'))
        conn.execute(text(f'CREATE DATABASE "{url.database}"'))
    admin.dispose()
    engine = create_engine(url)
    with engine.begin() as conn:
        conn.execute(text("CREATE EXTENSION IF NOT EXISTS pg_search"))
    engine.dispose()


OPENSEARCH = os.environ.get("OPENSEARCH_URL", "http://localhost:9200")


def reset_opensearch() -> None:
    """Delete all indices, data streams and templates (baseline runs)."""
    for path in (
        "/_data_stream/*",
        "/*?expand_wildcards=all",
        "/_index_template/*",
        "/_template/*",
        "/_component_template/*",
    ):
        request = urllib.request.Request(OPENSEARCH + path, method="DELETE")
        try:
            urllib.request.urlopen(request).read()
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise


def report_path(module: str, backend: str) -> Path:
    """JUnit report of a module run."""
    suffix = "" if backend == "paradedb" else f".{backend}"
    return RESULTS / f"{module}{suffix}.xml"


def run(module: str, extra: list[str], backend: str = "paradedb") -> dict[str, int]:
    """Run one module's tests; return counts from the JUnit report."""
    path = clone(module)
    python = environment(module, path)
    RESULTS.mkdir(exist_ok=True)
    report = report_path(module, backend)
    env = {
        **os.environ,
        "SQLALCHEMY_DATABASE_URI": DB_URI,
        "CACHE_REDIS_URL": os.environ.get(
            "CACHE_REDIS_URL", "redis://localhost:6379/0"
        ),
        "INVENIO_SEARCH_BACKEND": backend,
    }
    if backend == "opensearch":
        reset_opensearch()
    if backend == "paradedb":
        prepare_search_database()
        env["INVENIO_SEARCH_PARADEDB_DATABASE_URI"] = SEARCH_URI
    command = [
        str(python),
        "-m",
        "pytest",
        "-p",
        "no:cacheprovider",
        "-o",
        "addopts=",
        "-q",
        f"--junitxml={report}",
        "tests",
        *extra,
    ]
    with report.with_suffix(".log").open("w") as out:
        subprocess.run(command, cwd=path, env=env, stdout=out, stderr=subprocess.STDOUT)
    return counts(report)


def counts(report: Path) -> dict[str, int]:
    """Totals of a JUnit XML report."""
    total = {"tests": 0, "failed": 0, "errors": 0, "skipped": 0}
    if report.exists():
        root = ET.parse(report).getroot()
        for suite in [root] if root.tag == "testsuite" else list(root):
            total["tests"] += int(suite.get("tests", 0))
            total["failed"] += int(suite.get("failures", 0))
            total["errors"] += int(suite.get("errors", 0))
            total["skipped"] += int(suite.get("skipped", 0))
    total["passed"] = (
        total["tests"] - total["failed"] - total["errors"] - total["skipped"]
    )
    return total


def _cells(report: Path) -> list[str]:
    if not report.exists():
        return ["", "", "", "", ""]
    c = counts(report)
    ran = c["tests"] - c["skipped"]
    rate = f"{100 * c['passed'] / ran:.0f}%" if ran else "-"
    values = [c["passed"], c["failed"], c["errors"], c["skipped"]]
    return [str(v) for v in values] + [rate]


def write_summary() -> None:
    """Rewrite results/summary.md from all JUnit reports."""
    rows = []
    for module in MODULES:
        ours = report_path(module, "paradedb")
        base = report_path(module, "opensearch")
        if not ours.exists() and not base.exists():
            continue
        tests = counts(ours if ours.exists() else base)["tests"]
        cells = " | ".join(_cells(ours))
        rows.append(
            f"| {module} | {MODULES[module]} | {tests} | {cells} | "
            f"{_cells(base)[-1]} |"
        )
    (RESULTS / "summary.md").write_text(
        "# InvenioRDM v14 test suites on ParadeDB\n\n"
        f"Updated {datetime.now(UTC):%Y-%m-%d %H:%M} UTC. Baseline: the same "
        "suite against OpenSearch 2.19 in the same environment.\n\n"
        "| Module | Tag | Tests | Passed | Failed | Errors | Skipped | Pass rate "
        "| Baseline pass rate |\n"
        "|---|---|---|---|---|---|---|---|---|\n" + "\n".join(rows) + "\n"
    )


def main() -> None:
    """Command-line entry point."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("modules", nargs="+", help="module names or 'all'")
    parser.add_argument(
        "--backend",
        default="paradedb",
        choices=["paradedb", "opensearch"],
        help="search backend (opensearch: baseline against OpenSearch 2)",
    )
    args, extra = parser.parse_known_args()
    extra = [a for a in extra if a != "--"]
    modules = list(MODULES) if args.modules == ["all"] else args.modules
    for module in modules:
        if module not in MODULES:
            parser.error(f"unknown module {module}")
        result = run(module, extra, args.backend)
        print(f"{module:28} {args.backend:10} {result}", flush=True)
    write_summary()


if __name__ == "__main__":
    main()
