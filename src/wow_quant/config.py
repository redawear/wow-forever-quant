"""Configuration and credential loading for wow-forever-quant."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml


REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DATA_DIR = REPO_ROOT / "data"
DEFAULT_CONFIG_DIR = REPO_ROOT / "config"
DEFAULT_CREDS_FILE = Path.home() / ".config" / "wow-quant" / "blizzard.env"


@dataclass(frozen=True)
class HouseTarget:
    name: str
    region: str
    ruleset_id: int
    house_id: int
    namespace: str
    include_items: bool = False


@dataclass(frozen=True)
class BlizzardCredentials:
    client_id: str
    client_secret: str


def load_yaml(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def load_markets_config(config_dir: Path = DEFAULT_CONFIG_DIR) -> dict[str, Any]:
    return load_yaml(config_dir / "markets.yaml")


def load_risk_config(config_dir: Path = DEFAULT_CONFIG_DIR) -> dict[str, Any]:
    return load_yaml(config_dir / "risk.yaml")


def load_calendar_config(config_dir: Path = DEFAULT_CONFIG_DIR) -> dict[str, Any]:
    return load_yaml(config_dir / "calendar.yaml")


def get_house_targets(config_dir: Path = DEFAULT_CONFIG_DIR) -> list[HouseTarget]:
    cfg = load_markets_config(config_dir)
    p = cfg["primary"]
    targets = [
        HouseTarget(
            name="primary",
            region=p["region"],
            ruleset_id=int(p["ruleset_id"]),
            house_id=int(p["house_id"]),
            namespace=p["namespace"],
            include_items=True,
        )
    ]
    for ref in cfg.get("references", []):
        targets.append(
            HouseTarget(
                name=ref["name"],
                region=ref["region"],
                ruleset_id=int(ref["ruleset_id"]),
                house_id=int(ref["house_id"]),
                namespace=ref["namespace"],
                include_items=False,
            )
        )
    return targets


def load_blizzard_credentials(creds_file: Path = DEFAULT_CREDS_FILE) -> BlizzardCredentials:
    cid = os.environ.get("BLIZZARD_CLIENT_ID", "").strip()
    csec = os.environ.get("BLIZZARD_CLIENT_SECRET", "").strip()

    if (not cid or not csec) and creds_file.exists():
        for raw_line in creds_file.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            if key == "BLIZZARD_CLIENT_ID" and not cid:
                cid = val
            elif key == "BLIZZARD_CLIENT_SECRET" and not csec:
                csec = val

    if not cid or not csec:
        raise RuntimeError(
            f"Missing Blizzard API credentials. Set BLIZZARD_CLIENT_ID and BLIZZARD_CLIENT_SECRET "
            f"in environment or {creds_file}."
        )
    return BlizzardCredentials(client_id=cid, client_secret=csec)
