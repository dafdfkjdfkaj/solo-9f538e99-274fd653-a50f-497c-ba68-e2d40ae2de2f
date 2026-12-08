"""Flask API 测试：预览/应用/过期拒绝/下载。"""
import json
import os
import pathlib
import sys
import tempfile

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="tfmig-api-test-"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "app"))

import pytest  # noqa: E402

import server  # noqa: E402

MOVES = [
    {"from": "terraform_data.web", "to": "module.platform.terraform_data.web"},
    {"from": "terraform_data.db", "to": "module.platform.terraform_data.db"},
    {"from": "terraform_data.legacy", "to": "terraform_data.settings"},
]


@pytest.fixture()
def client(sample_state):
    server.store._current = None
    server.store._previews.clear()
    with server.app.test_client() as c:
        yield c, sample_state
    server.store._current = None
    server.store._previews.clear()


def upload(client, state):
    return client.post("/api/state", data=json.dumps(state), content_type="application/json")


def test_upload_summary_and_download(client):
    c, state = client
    r = upload(c, state)
    assert r.status_code == 200
    summary = r.get_json()["summary"]
    assert summary["loaded"] is True
    assert summary["version"] == 4
    assert summary["serial"] == 7
    addresses = {res["address"] for res in summary["resources"]}
    assert "terraform_data.web" in addresses
    assert "data.terraform_data.cfg" in addresses  # data 源地址带 data. 前缀

    r = c.get("/api/state/download")
    assert r.status_code == 200
    assert "attachment" in r.headers["Content-Disposition"]
    downloaded = json.loads(r.data)
    assert downloaded["serial"] == 7
    assert downloaded["outputs"]["web_id"]["value"] == "id-web"


def test_upload_rejects_non_v4(client):
    c, state = client
    state["version"] = 3
    r = upload(c, state)
    assert r.status_code == 422
    assert "v4" in r.get_json()["error"] or "v4" in str(r.get_json())


def test_preview_then_apply_happy_path(client):
    c, state = client
    upload(c, state)

    r = c.post("/api/preview", json={"moves": MOVES})
    assert r.status_code == 200
    body = r.get_json()
    token = body["token"]
    assert len(body["plan"]["moves"]) == 3
    assert body["plan"]["dependency_rewrites"][0]["to"] == (
        "module.platform.terraform_data.web"
    )

    r = c.post("/api/apply", json={"token": token})
    assert r.status_code == 200
    stats = r.get_json()["stats"]
    assert stats == {"moved": 3, "dependency_rewrites": 1, "serial": 8}

    # 迁移后下载：地址已改、ID 与输出保留
    downloaded = json.loads(c.get("/api/state/download").data)
    addrs = {
        (f"{res.get('module')}." if res.get("module") else "")
        + f"{res['type']}.{res['name']}"
        for res in downloaded["resources"]
    }
    assert "module.platform.terraform_data.web" in addrs
    assert "terraform_data.settings" in addrs
    assert "terraform_data.web" not in addrs
    assert downloaded["outputs"]["web_id"]["value"] == "id-web"
    db = next(
        res for res in downloaded["resources"]
        if res.get("module") == "module.platform" and res["name"] == "db"
    )
    assert db["instances"][0]["dependencies"] == ["module.platform.terraform_data.web"]


def test_apply_rejects_stale_preview_after_state_swap(client):
    c, state = client
    upload(c, state)
    token = c.post("/api/preview", json={"moves": MOVES}).get_json()["token"]

    # 预览后换入另一份源状态
    other = json.loads(json.dumps(state))
    other["serial"] = 99
    other["resources"][0]["instances"][0]["attributes"]["id"] = "id-CHANGED"
    upload(c, other)

    r = c.post("/api/apply", json={"token": token})
    assert r.status_code == 409
    assert "已变化" in r.get_json()["error"]

    # 整批拒绝：当前状态原样可下载，且未被迁移
    downloaded = json.loads(c.get("/api/state/download").data)
    assert downloaded["serial"] == 99
    names = {res["name"] for res in downloaded["resources"]}
    assert "settings" not in names
    assert downloaded["resources"][0]["instances"][0]["attributes"]["id"] == "id-CHANGED"


def test_apply_rejects_unknown_or_reused_token(client):
    c, state = client
    upload(c, state)
    assert c.post("/api/apply", json={"token": "nope"}).status_code == 409

    token = c.post("/api/preview", json={"moves": MOVES}).get_json()["token"]
    assert c.post("/api/apply", json={"token": token}).status_code == 200
    # 令牌一次性：重放被拒绝
    assert c.post("/api/apply", json={"token": token}).status_code == 409


def test_preview_validation_failure_returns_422(client):
    c, state = client
    upload(c, state)
    r = c.post(
        "/api/preview",
        json={"moves": [{"from": "terraform_data.web", "to": "terraform_data.db"}]},
    )
    assert r.status_code == 422
    assert any("冲突" in d for d in r.get_json()["details"])
    # 状态未被改动
    assert json.loads(c.get("/api/state/download").data)["serial"] == 7


def test_preview_and_apply_require_state(client):
    c, _ = client
    assert c.post("/api/preview", json={"moves": MOVES}).status_code == 409
    assert c.post("/api/apply", json={"token": "x"}).status_code == 409
    assert c.get("/api/state/download").status_code == 404
