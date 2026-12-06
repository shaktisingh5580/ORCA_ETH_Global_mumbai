"""Purpose: present a provider's verified numerical contribution in the research workspace.
Behavior: emit a deterministic read-only A2UI 1.0 surface bound to a single signed A2A task.
Refs: a2ui.org/specification/v1.0-a2ui/, main_implementation plan.md P09/P13, frontend.md.
Phase: P09/P13 evidence presentation.
"""

from math import isfinite
from typing import Any
from uuid import UUID

BASIC_CATALOG = "https://a2ui.org/specification/v1_0/catalogs/basic/catalog.json"


def evidence_surface(task_id: UUID, capability: str, result: dict[str, Any]) -> dict[str, Any]:
    if result == {"status": "insufficient_evidence"}:
        lines = ["Insufficient evidence", "The provider could not compute a mean."]
    elif capability == "temperature_summary_v1":
        lines = [
            "Analyst result",
            f"Mean {result['mean_celsius']:.3f} °C",
            f"{result['count']} observations",
        ]
    elif capability == "temperature_review_v1":
        mean = float(result["recomputed_mean_celsius"])
        if not isfinite(mean):
            raise ValueError("Invalid reviewer temperature")
        title = (
            "Reviewer matched the result"
            if result["verdict"] == "matched"
            else "Reviewer challenged the result"
        )
        lines = [title, f"Recomputed mean {mean:.3f} °C", f"{result['count']} observations checked"]
    else:
        raise ValueError("Unsupported evidence presentation")
    nodes = [{"id": f"line_{i}", "component": "Text", "text": line} for i, line in enumerate(lines)]
    return {
        "version": "1.0",
        "createSurface": {
            "surfaceId": f"evidence_{task_id.hex}",
            "catalogId": BASIC_CATALOG,
            "components": [
                {"id": "root", "component": "Column", "children": [n["id"] for n in nodes]},
                *nodes,
            ],
        },
    }
