#!/usr/bin/env python3
"""Check whether today's screening output already exists (backfill gate).

Looks at the latest successful ``01-screening.yml`` runs via the GitHub
API, downloads the newest screening artifact, and checks it for a valid
``panel_recommendations_<today>.json`` with a non-empty picks list.

Exit codes: 0 = today's file exists, 1 = missing, 2 = check failed
(the caller treats 2 as missing and runs the screening anyway).

Env: GH_TOKEN (or GITHUB_TOKEN), GITHUB_REPOSITORY (owner/repo).
"""

from __future__ import annotations

import io
import json
import os
import sys
import urllib.error
import urllib.request
import zipfile
from datetime import datetime
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import logging

logger = logging.getLogger("screening_today_status")

WORKFLOW_FILE = "01-screening.yml"
ARTIFACT_PREFIX = "screening-recommendations-"


def _beijing_today() -> str:
    from zoneinfo import ZoneInfo

    return datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()


def _api_get(url: str, token: str) -> dict:
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "daily-stock-analysis",
        },
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        return json.loads(response.read().decode("utf-8"))


def _api_get_bytes(url: str, token: str) -> bytes:
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "daily-stock-analysis",
        },
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read()


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    repo = os.environ.get("GITHUB_REPOSITORY") or ""
    if not token or not repo:
        logger.error("GH_TOKEN/GITHUB_TOKEN and GITHUB_REPOSITORY are required")
        return 2
    today = _beijing_today()
    target = f"panel_recommendations_{today.replace('-', '')}.json"
    api = f"https://api.github.com/repos/{repo}"
    try:
        runs = _api_get(
            f"{api}/actions/workflows/{WORKFLOW_FILE}/runs?status=success&per_page=5",
            token,
        )
    except Exception as exc:  # noqa: BLE001 - API failure must fail open (rerun).
        logger.error("failed to list workflow runs: %s", exc)
        return 2
    for run in runs.get("workflow_runs") or []:
        run_id = run.get("id")
        if not run_id:
            continue
        try:
            artifacts = _api_get(f"{api}/actions/runs/{run_id}/artifacts", token)
        except Exception as exc:  # noqa: BLE001 - try the next run.
            logger.warning("failed to list artifacts for run %s: %s", run_id, exc)
            continue
        for artifact in artifacts.get("artifacts") or []:
            name = artifact.get("name") or ""
            if not name.startswith(ARTIFACT_PREFIX) or artifact.get("expired"):
                continue
            try:
                blob = _api_get_bytes(
                    f"{api}/actions/artifacts/{artifact['id']}/zip", token
                )
            except Exception as exc:  # noqa: BLE001 - try the next artifact.
                logger.warning("failed to download artifact %s: %s", name, exc)
                continue
            try:
                with zipfile.ZipFile(io.BytesIO(blob)) as zf:
                    members = zf.namelist()
                    if target not in members and not any(
                        m.endswith(target) for m in members
                    ):
                        continue
                    member = next(m for m in members if m.endswith(target))
                    payload = json.loads(zf.read(member).decode("utf-8"))
            except Exception as exc:  # noqa: BLE001 - a bad zip is not a hit.
                logger.warning("failed to read %s from %s: %s", target, name, exc)
                continue
            picks = payload.get("picks") if isinstance(payload, dict) else None
            if isinstance(picks, list) and picks:
                logger.info("today's screening exists (%s, %d picks)", target, len(picks))
                return 0
            logger.info("%s found but has no picks, treating as missing", target)
            return 1
    logger.info("no screening artifact with %s found", target)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
