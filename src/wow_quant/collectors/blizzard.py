"""Blizzard Battle.net Game Data API collector for WoW: Forever Level-2 order books."""

from __future__ import annotations

import email.utils
import time
from dataclasses import dataclass
from typing import Any

import httpx

from wow_quant.config import BlizzardCredentials, HouseTarget


OAUTH_TOKEN_URL = "https://oauth.battle.net/token"
USER_AGENT = "wow-forever-quant/0.1.0 (+https://github.com/redawear/wow-forever-quant)"


@dataclass
class SnapshotPayload:
    target: HouseTarget
    kind: str  # "commodities" | "items"
    last_modified_ts: int
    last_modified_http: str
    fetched_ts: int
    auctions: list[dict[str, Any]]
    not_modified: bool = False


class BlizzardClient:
    """Thin Battle.net OAuth2 client with token caching and conditional GET support."""

    def __init__(self, creds: BlizzardCredentials, timeout: float = 45.0) -> None:
        self._creds = creds
        self._token: str | None = None
        self._token_expires_at: float = 0.0
        self._client = httpx.Client(
            timeout=timeout,
            headers={"User-Agent": USER_AGENT, "Accept-Encoding": "gzip"},
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> BlizzardClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _get_token(self) -> str:
        now = time.time()
        if self._token and now < self._token_expires_at - 60:
            return self._token
        resp = self._client.post(
            OAUTH_TOKEN_URL,
            auth=(self._creds.client_id, self._creds.client_secret),
            data={"grant_type": "client_credentials"},
        )
        resp.raise_for_status()
        payload = resp.json()
        self._token = payload["access_token"]
        self._token_expires_at = now + int(payload.get("expires_in", 3600))
        return self._token

    def fetch_house(
        self,
        target: HouseTarget,
        kind: str = "commodities",
        if_modified_since: str | None = None,
    ) -> SnapshotPayload:
        if kind not in ("commodities", "items"):
            raise ValueError(f"Unsupported auction kind: {kind}")

        suffix = "/commodities" if kind == "commodities" else ""
        url = (
            f"https://{target.region}.api.blizzard.com"
            f"/data/wow/ruleset/{target.ruleset_id}/auctions/{target.house_id}{suffix}"
        )
        headers = {"Authorization": f"Bearer {self._get_token()}"}
        if if_modified_since:
            headers["If-Modified-Since"] = if_modified_since

        fetched_ts = int(time.time())
        resp = self._client.get(url, params={"namespace": target.namespace}, headers=headers)

        if resp.status_code == 304:
            lm_ts = parse_http_date(if_modified_since) if if_modified_since else fetched_ts
            return SnapshotPayload(
                target=target,
                kind=kind,
                last_modified_ts=lm_ts,
                last_modified_http=if_modified_since or "",
                fetched_ts=fetched_ts,
                auctions=[],
                not_modified=True,
            )

        resp.raise_for_status()
        lm_http = resp.headers.get("Last-Modified", "")
        lm_ts = parse_http_date(lm_http) if lm_http else fetched_ts
        data = resp.json()
        auctions = data.get("auctions", [])
        return SnapshotPayload(
            target=target,
            kind=kind,
            last_modified_ts=lm_ts,
            last_modified_http=lm_http,
            fetched_ts=fetched_ts,
            auctions=auctions,
            not_modified=False,
        )


def parse_http_date(value: str) -> int:
    dt = email.utils.parsedate_to_datetime(value)
    return int(dt.timestamp())
