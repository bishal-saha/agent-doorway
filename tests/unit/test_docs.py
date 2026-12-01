"""The docs can't drift from the code: every policy field is documented, every relative link
resolves, the README follows the design's order, and every threat-model mitigation names a test
that exists."""

import re
from pathlib import Path

from agent_doorway.policy import model

REPO = Path.cwd()
DOCS = [
    REPO / "README.md",
    *sorted((REPO / "docs").glob("*.md")),
    *sorted((REPO / "docs" / "adr").glob("*.md")),
]
LINK = re.compile(r"\[[^\]]*\]\(([^)\s]+)\)")


def slug(heading: str) -> str:
    """GitHub's anchor for a heading."""
    text = re.sub(r"[^\w\- ]", "", heading.strip().lower())
    return text.replace(" ", "-")


def anchors(path: Path) -> set[str]:
    return {
        slug(line.lstrip("#")) for line in path.read_text().splitlines() if line.startswith("#")
    }


def test_policies_doc_covers_every_field() -> None:
    text = (REPO / "docs" / "policies.md").read_text()
    rows = [line for line in text.splitlines() if line.startswith("|")]
    for cls in (
        model.Policy,
        model.TeamPolicy,
        model.Guardrails,
        model.PiiSettings,
        model.RateLimits,
        model.Budget,
        model.McpServer,
        model.BodyCapture,
    ):
        for name in cls.model_fields:
            assert any(f"`{name}`" in row for row in rows), f"{cls.__name__}.{name}"


def test_doc_links_resolve() -> None:
    broken = []
    for doc in DOCS:
        for target in LINK.findall(doc.read_text()):
            if target.startswith(("http://", "https://", "mailto:")):
                continue
            path, _, anchor = target.partition("#")
            resolved = (doc.parent / path).resolve() if path else doc
            if target == "docs/demo.gif" and doc.name == "README.md":
                continue  # recorded by `make gif` on the public repo (ADR 0012)
            if not resolved.exists():
                broken.append(f"{doc.name}: {target}")
            elif anchor and resolved.suffix == ".md" and anchor not in anchors(resolved):
                broken.append(f"{doc.name}: {target} (no such heading)")
    assert broken == []


def test_readme_sections_in_design_order() -> None:
    headings = [
        line[3:].strip()
        for line in (REPO / "README.md").read_text().splitlines()
        if line.startswith("## ")
    ]
    order = ["The problem", "Demo", "Quick start", "Architecture", "Features", "Docs"]
    positions = [headings.index(name) for name in order]
    assert positions == sorted(positions)


def test_readme_status_is_current() -> None:
    text = (REPO / "README.md").read_text()
    assert "phase 3 of 10" not in text


def test_threat_model_mitigations_cite_tests() -> None:
    text = (REPO / "docs" / "threat-model.md").read_text()
    sources = "\n".join(p.read_text() for p in (REPO / "tests").rglob("*.py"))
    rows = [line for line in text.splitlines() if line.startswith("| ") and "---" not in line]
    cited = 0
    for row in rows:
        names = re.findall(r"`(test_[a-z0-9_]+)`", row)
        for name in names:
            assert f"def {name}(" in sources, name
        cited += len(names)
        cells = [c.strip() for c in row.strip("|").split("|")]
        if cells[0] in ("Threat", "Asset", "Boundary"):
            continue  # a header row
        if len(cells) >= 4 and cells[-1] and "residual" not in row.lower():
            assert names, f"row without a test or 'residual': {row[:80]}"
    assert cited >= 15
