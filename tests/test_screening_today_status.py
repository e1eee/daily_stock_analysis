"""Tests for the screening backfill gate (no network)."""

import importlib.util
import io
import json
import zipfile
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_module():
    spec = importlib.util.spec_from_file_location(
        "screening_today_status",
        REPO_ROOT / "scripts" / "screening_today_status.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _make_zip(files: dict) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


@pytest.fixture()
def module(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "fake")
    monkeypatch.setenv("GITHUB_REPOSITORY", "e1eee/daily_stock_analysis")
    return _load_module()


def _runs_response(module, monkeypatch):
    monkeypatch.setattr(
        module,
        "_api_get",
        lambda url, tok: (
            {"workflow_runs": [{"id": 1}]}
            if "runs?" in url
            else {
                "artifacts": [
                    {
                        "id": 9,
                        "name": "screening-recommendations-5",
                        "expired": False,
                    }
                ]
            }
        ),
    )


def test_today_file_with_picks_exists(module, monkeypatch):
    _runs_response(module, monkeypatch)
    today = module._beijing_today()
    target = "panel_recommendations_" + today.replace("-", "") + ".json"
    monkeypatch.setattr(
        module,
        "_api_get_bytes",
        lambda url, tok: _make_zip(
            {target: json.dumps({"date": today, "picks": [{"code": "601818"}]})}
        ),
    )
    assert module.main() == 0


def test_today_file_missing(module, monkeypatch):
    _runs_response(module, monkeypatch)
    monkeypatch.setattr(
        module, "_api_get_bytes", lambda url, tok: _make_zip({"other.json": "{}"})
    )
    assert module.main() == 1


def test_today_file_without_picks_counts_as_missing(module, monkeypatch):
    _runs_response(module, monkeypatch)
    today = module._beijing_today()
    target = "panel_recommendations_" + today.replace("-", "") + ".json"
    monkeypatch.setattr(
        module,
        "_api_get_bytes",
        lambda url, tok: _make_zip(
            {target: json.dumps({"date": today, "picks": []})}
        ),
    )
    assert module.main() == 1


def test_api_failure_fails_open(module, monkeypatch):
    def _boom(url, tok):
        raise RuntimeError("net down")

    monkeypatch.setattr(module, "_api_get", _boom)
    assert module.main() == 2
