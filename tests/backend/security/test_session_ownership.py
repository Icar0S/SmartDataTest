"""Session ids are checked for shape and owner before they reach the disk.

Covers the fixes from the security audit of 2026-12-09:
* a client-supplied id never becomes a path outside the feature directory;
* data created by one account cannot be read or changed by another;
* old session directories are purged;
* exported spreadsheets cannot carry live formulas;
* names from a DSL cannot break out of the generated PySpark script.
"""

import io
import os
import time

import pandas as pd
import pytest
from flask import Flask, g, request

import ownership
from ownership import claim, owned_session_dir, owns, purge_expired, session_dir
from spreadsheet_safety import neutralize_formulas


def _app_with(*blueprints):
    """Bare app whose requests carry the account named in X-Test-User."""
    app = Flask(__name__)
    app.config["TESTING"] = True

    @app.before_request
    def _identity():
        name = request.headers.get("X-Test-User")
        g.user = {"id": name, "email": f"{name}@example.com"} if name else None

    for blueprint in blueprints:
        app.register_blueprint(blueprint)
    return app


# ── ownership helpers ────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "bad",
    [
        "../../etc",
        "/etc",
        "..",
        "abc",
        "3F2504E0-4F89-41D3-9A0C-0305E82C3301",  # uppercase uuid4
        "6ba7b810-9dad-11d1-80b4-00c04fd430c8",  # uuid1
        "",
        None,
        42,
    ],
)
def test_session_dir_refuses_anything_but_a_uuid4(tmp_path, bad):
    assert session_dir(tmp_path, bad) is None


def test_session_dir_accepts_an_issued_id(tmp_path):
    sid = ownership.new_session_id()
    assert session_dir(tmp_path, sid) == (tmp_path / sid).resolve()


def test_other_account_and_legacy_dirs_are_not_owned(tmp_path):
    app = _app_with()
    sid = ownership.new_session_id()
    with app.test_request_context(headers={"X-Test-User": "alice"}):
        g.user = {"id": "alice"}
        claim(tmp_path / sid)
        assert owned_session_dir(tmp_path, sid) is not None
    with app.test_request_context():
        g.user = {"id": "bob"}
        assert owned_session_dir(tmp_path, sid) is None
        g.user = None  # machine token
        assert owned_session_dir(tmp_path, sid) is None

    legacy = ownership.new_session_id()
    (tmp_path / legacy).mkdir()
    with app.test_request_context():
        g.user = {"id": "alice"}
        assert not owns(tmp_path / legacy)


def test_purge_removes_only_old_session_dirs(tmp_path, monkeypatch):
    monkeypatch.setenv("STORAGE_RETENTION_HOURS", "1")
    monkeypatch.setattr(ownership, "_last_sweep", {})
    old, fresh = ownership.new_session_id(), ownership.new_session_id()
    for name in (old, fresh, "not-a-session"):
        (tmp_path / name).mkdir()
        (tmp_path / name / "file.csv").write_text("x")
    two_hours_ago = time.time() - 7200
    for path in (tmp_path / old, tmp_path / old / "file.csv", tmp_path / "not-a-session"):
        os.utime(path, (two_hours_ago, two_hours_ago))

    assert purge_expired(tmp_path) == 1
    assert not (tmp_path / old).exists()
    assert (tmp_path / fresh).exists()
    assert (tmp_path / "not-a-session").exists()


# ── routes ───────────────────────────────────────────────────────────────


def test_metrics_report_is_only_for_its_owner(tmp_path, monkeypatch):
    from limiter import limiter
    from metrics import routes as metrics_routes

    monkeypatch.setattr(metrics_routes.config, "storage_path", tmp_path)
    # /analyze has a fixed per-address limit that the rest of the suite uses up.
    monkeypatch.setattr(limiter, "enabled", False)
    client = _app_with(metrics_routes.metrics_bp).test_client()
    csv = io.BytesIO(b"id,name\n1,a\n2,b\n")

    upload = client.post(
        "/api/metrics/upload",
        data={"file": (csv, "data.csv")},
        headers={"X-Test-User": "alice"},
        content_type="multipart/form-data",
    )
    assert upload.status_code == 200, upload.get_json()
    sid = upload.get_json()["sessionId"]

    assert client.post(
        "/api/metrics/analyze", json={"sessionId": sid}, headers={"X-Test-User": "alice"}
    ).status_code == 200

    stranger = client.get(f"/api/metrics/report?sessionId={sid}", headers={"X-Test-User": "bob"})
    assert stranger.status_code == 404
    owner = client.get(f"/api/metrics/report?sessionId={sid}", headers={"X-Test-User": "alice"})
    assert owner.status_code == 200

    traversal = client.post(
        "/api/metrics/analyze", json={"sessionId": "../../etc"}, headers={"X-Test-User": "alice"}
    )
    assert traversal.status_code == 404


def test_checklist_run_is_only_for_its_owner(tmp_path, monkeypatch):
    from checklist import routes as checklist_routes
    from checklist.storage import ChecklistStorage

    monkeypatch.setattr(checklist_routes, "storage", ChecklistStorage(tmp_path))
    client = _app_with(checklist_routes.checklist_bp).test_client()

    created = client.post(
        "/api/checklist/runs", json={"user_id": "ignored"}, headers={"X-Test-User": "alice"}
    )
    assert created.status_code == 201
    run_id = created.get_json()["id"]
    assert created.get_json()["user_id"] == "alice@example.com"

    assert client.get(f"/api/checklist/runs/{run_id}", headers={"X-Test-User": "bob"}).status_code == 404
    assert (
        client.put(
            f"/api/checklist/runs/{run_id}",
            json={"marks": [{"itemId": "UNIT_1", "status": "DONE"}]},
            headers={"X-Test-User": "bob"},
        ).status_code
        == 404
    )

    owner = {"X-Test-User": "alice"}
    assert client.get(f"/api/checklist/runs/{run_id}", headers=owner).status_code == 200
    unknown_item = client.put(
        f"/api/checklist/runs/{run_id}",
        json={"marks": [{"itemId": "NOT_IN_TEMPLATE", "status": "DONE"}]},
        headers=owner,
    )
    assert unknown_item.status_code == 400
    assert client.get("/api/checklist/runs/..%2F..%2Fsecret", headers=owner).status_code == 404


# ── exports and generated code ───────────────────────────────────────────


def test_formulas_are_neutralized_but_numbers_kept():
    df = pd.DataFrame(
        {
            "text": [
                '=HYPERLINK("http://x")',
                "@SUM(A1)",
                "+cmd|' /C calc'!A0",
                "-2+3+cmd|' /C calc'!A0",
                "\t=1+1",
                "-5",
                "+55 (11) 9999-0000",
                "ok",
            ],
            "number": [1, 2, 3, 4, 5, 6, 7, 8],
        }
    )
    safe = neutralize_formulas(df)
    assert list(safe["text"]) == [
        '\'=HYPERLINK("http://x")',
        "'@SUM(A1)",
        "'+cmd|' /C calc'!A0",
        "'-2+3+cmd|' /C calc'!A0",
        "'\t=1+1",
        "-5",
        "+55 (11) 9999-0000",
        "ok",
    ]
    assert list(safe["number"]) == [1, 2, 3, 4, 5, 6, 7, 8]
    assert df["text"][0].startswith("=")  # the original frame is untouched


def test_ordinary_values_keep_their_exact_text():
    # The cleaned and corrected files go back into data pipelines: a value
    # that cannot call a function or open a link must not gain a quote.
    values = ["-pendente", "- item", "-10 kg", "@usuario", "+A1", "-", "+"]
    safe = neutralize_formulas(pd.DataFrame({"status": values}))
    assert list(safe["status"]) == values


def test_pyspark_endpoint_refuses_names_that_break_the_script(client):
    dsl = {
        "dataset": {"name": "d", "format": "csv"},
        "rules": [{"type": "not_null", "column": 'x"); __import__("os").system("id"); ("'}],
    }
    response = client.post("/api/datasets/generate-pyspark", json={"dsl": dsl})
    assert response.status_code == 400

    dsl["rules"][0]["column"] = "Preço Unitário"
    assert client.post("/api/datasets/generate-pyspark", json={"dsl": dsl}).status_code == 200
