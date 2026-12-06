"""Purpose: supply the funded mission with a reproducible North Arabian Sea reference study.
Behavior: authenticate preserved January source bytes, apply P03 QC, and compare one grid point.
Refs: docs/gates/P03/baseline-qualification.json, main_implementation plan.md P03/P09. Phase: P03/P09.
"""

import hashlib
import json
from math import fsum
from pathlib import Path

from orca.domain.scientific_inputs import NativeGrid, parse_native_month, qualify_metadata

ROOT = Path(__file__).resolve().parents[3]
BASELINE = tuple(range(2003, 2023))


def verified_file(path: Path, expected_hash: str, expected_size: int) -> bytes:
    if not path.is_file():
        raise ValueError(
            f"Preserved NOAA input {path.name} is unavailable. Acquire the P03 MUR batch."
        )
    with path.open("rb") as stream:
        raw = stream.read(2 * 1024 * 1024 + 1)
    if len(raw) != expected_size or "sha256:" + hashlib.sha256(raw).hexdigest() != expected_hash:
        raise ValueError(f"Preserved NOAA input {path.name} differs from the pinned source.")
    return raw


def load_mur_study() -> tuple[tuple[float, ...], dict]:
    folder = ROOT / ".cache/science-inputs/mur-native-batch"
    record = json.loads((ROOT / "docs/gates/P03/baseline-qualification.json").read_text("utf-8"))
    product = record["product"]
    metadata = verified_file(
        folder / "metadata.json", product["metadata_sha256"], product["metadata_bytes"]
    )
    proof = qualify_metadata(json.loads(metadata))
    grid = NativeGrid(68.45, 20.45, 68.55, 20.55, proof.longitude_step, proof.latitude_step)
    inputs = {entry["year"]: entry for entry in record["input_compatibility"]["preserved_inputs"]}
    point = {}
    provenance = []
    for year in (*BASELINE, 2025):
        item = inputs[year]
        raw = verified_file(folder / f"{year}-01.csv", item["sha256"], item["bytes"])
        month = parse_native_month(raw, year, 1, grid, proof)
        daily = {
            c.day: c for c in month.cells if c.valid and c.latitude_index == c.longitude_index == 5
        }
        if set(daily) != set(range(1, 32)):
            raise ValueError(f"Incomplete January at 20.50° N, 68.50° E for {year}.")
        point[year] = tuple(daily[day].sst for day in range(1, 32))
        provenance.append({k: item[k] for k in ("year", "sha256", "retrieved_at", "query")})
    current_mean = fsum(point[2025]) / 31
    reference = fsum(fsum(point[y]) / 31 for y in BASELINE) / len(BASELINE)
    return point[2025], {
        "kind": "noaa_mur",
        "label": "January SST at 20.50° N, 68.50° E",
        "dataset": product["dataset"],
        "version": product["version"],
        "doi": product["doi"],
        "source_url": product["metadata_url"],
        "metadata_digest": product["metadata_sha256"],
        "current_period": "January 2025",
        "baseline_period": "January 2003–2022",
        "observation_count": 31,
        "baseline_count": 620,
        "current_mean_celsius": current_mean,
        "baseline_mean_celsius": reference,
        "difference_celsius": current_mean - reference,
        "daily_celsius": list(point[2025]),
        "input_files": provenance,
        "review_scope": "Independent arithmetic check of the 31 current readings. The historical comparison is source context.",
        "limitations": "One grid point. The 20 Januaries are a descriptive baseline. Aggregate uncertainty is unknown.",
        "attribution": [product["acknowledgement"], *product["required_attribution"]],
    }
