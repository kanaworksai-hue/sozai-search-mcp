"""Mint Modeler originals from Mint's CC0 repository snapshot.

The live website catalog also includes third-party models. Pin the originals-only
snapshot so its scope and licence can be checked together when updating it.
"""
from __future__ import annotations

from collections.abc import Callable

from sozai.http import Http

REVISION = "996a0680ae566fc4e7c9dc2e6490ab9978ac8023"
CATALOG = f"https://raw.githubusercontent.com/mintdotgg/free-3d-models/{REVISION}/catalog.json"
STYLES = {"realistic": "photoreal", "low-poly": "lowpoly", "stylized": "stylized"}


def records(http: Http, log: Callable[[str], None]) -> list[dict]:
    log("sozai: reading Mint's CC0 originals catalog")
    result = []
    for model in http.get_json(CATALOG):
        slug = model["slug"]
        filename = f"{slug}.glb"
        result.append({
            "id": f"mint:{slug}", "source": "mint", "source_id": slug, "title": model["name"],
            "url": model["url"], "authors": ["Mint"], "licence": "CC0-1.0",
            "credit": "Mint Modeler (AI-generated), CC0 1.0", "creation": "AI-generated",
            "kind": "model", "style": STYLES.get(model["style"]), "category": model["categoryName"],
            "description": model["description"], "published": model["createdOn"],
            "thumbnail_url": model["imageUrl"], "polycount": model["triangles"],
            # As-delivered bounds can differ greatly from the object's real-world size.
            "attributes": {"file_bounds_m": model["dimensionsMeters"]},
            "acquire": "direct",
            "downloads": {"catalog": CATALOG, "main": filename, "files": {filename: model["glbUrl"]}},
        })
    return result
