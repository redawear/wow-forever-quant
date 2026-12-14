"""Umbral Market metadata & TSM velocity collector.

Data by Umbral Market (https://umbralmarket.com/forever).
"""

from __future__ import annotations

import time
from typing import Any

import httpx


UMBRAL_BASE_URL = "https://umbralmarket.com/api/forever/v1"
USER_AGENT = "wow-forever-quant/0.1.0 (+https://github.com/redawear/wow-forever-quant)"

RULESET_TO_SET = {
    "pvp": "A",
    "normal": "B",
    "rp": "D",
    "rppvp": "E",
}


def fetch_items_metadata(
    region: str = "us",
    ruleset_slug: str = "normal",
    faction: str = "alliance",
    timeout: float = 45.0,
) -> list[dict[str, Any]]:
    """Fetch base item metadata (names, classes, TSM sold_per_day/sale_rate priors)."""
    set_key = RULESET_TO_SET[ruleset_slug]
    url = f"{UMBRAL_BASE_URL}/items"
    params = {"region": region, "set": set_key, "faction": faction}
    with httpx.Client(
        timeout=timeout,
        headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip"},
    ) as client:
        resp = client.get(url, params=params)
        resp.raise_for_status()
        payload = resp.json()

    fields = payload["fields"]
    idx = {name: i for i, name in enumerate(fields)}
    now_ts = int(time.time())

    # Deduplicate to base items (bkey == "") while keeping fallback names for suffix-only items
    by_id: dict[int, dict[str, Any]] = {}
    for row in payload["rows"]:
        iid = int(row[idx["id"]])
        bkey = row[idx["bkey"]]
        if iid in by_id and bkey != "":
            continue
        by_id[iid] = {
            "item_id": iid,
            "name": row[idx["name"]],
            "quality": int(row[idx["q"]]) if row[idx["q"]] is not None else 0,
            "cls": row[idx["cls"]],
            "sub": row[idx["sub"]],
            "ilvl": int(row[idx["ilvl"]]) if row[idx["ilvl"]] is not None else 0,
            "sold_per_day": (
                float(row[idx["sold_per_day"]]) if row[idx["sold_per_day"]] is not None else 0.0
            ),
            "sale_rate": (
                float(row[idx["sale_rate"]]) if row[idx["sale_rate"]] is not None else 0.0
            ),
            "avg_sale": int(row[idx["avg_sale"]]) if row[idx["avg_sale"]] is not None else 0,
            "umbral_mkt": int(row[idx["mkt"]]) if row[idx["mkt"]] is not None else 0,
            "updated_ts": now_ts,
        }
    return list(by_id.values())
