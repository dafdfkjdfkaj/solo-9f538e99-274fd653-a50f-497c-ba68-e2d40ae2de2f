"""端到端自测：真实 terraform 跑 terraform_data 重构样例。

流程：v1 apply 生成状态 -> 迁移前对 v2 plan（应有重建）-> 预览/应用迁移
-> 再对 v2 plan（应 No changes）-> 校验 ID/输出保留。

需要 terraform 可执行文件（TF_BIN 环境变量或 PATH 中的 terraform），否则跳过。
"""
import json
import os
import pathlib
import shutil
import sys
import tempfile

os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="tfmig-e2e-test-"))
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "app"))

import pytest  # noqa: E402

TF_BIN = os.environ.get("TF_BIN") or shutil.which("terraform")
pytestmark = pytest.mark.skipif(not TF_BIN, reason="terraform 不可用，跳过端到端测试")

import server  # noqa: E402

SAMPLE_MOVES = [
    {"from": "terraform_data.web", "to": "module.platform.terraform_data.web"},
    {"from": "terraform_data.db", "to": "module.platform.terraform_data.db"},
    {"from": "terraform_data.legacy_settings", "to": "terraform_data.settings"},
]


@pytest.fixture()
def e2e(tmp_path):
    repo = pathlib.Path(__file__).resolve().parents[1]
    work = tmp_path / "sample"
    shutil.copytree(repo / "sample", work)
    old = (server.SEED_CONFIG_DIR, server.PLAN_CONFIG_DIR, server.TERRAFORM_BIN)
    server.SEED_CONFIG_DIR = work / "v1"
    server.PLAN_CONFIG_DIR = work / "v2"
    server.TERRAFORM_BIN = TF_BIN
    server.store._current = None
    server.store._previews.clear()
    with server.app.test_client() as c:
        yield c
    server.SEED_CONFIG_DIR, server.PLAN_CONFIG_DIR, server.TERRAFORM_BIN = old
    server.store._current = None
    server.store._previews.clear()


def test_full_refactor_flow_with_real_terraform(e2e):
    c = e2e

    # 1) 生成 v1 初始状态（terraform init + apply）
    r = c.post("/api/state/seed")
    assert r.status_code == 200, r.get_json()
    summary = r.get_json()["summary"]
    assert summary["version"] == 4
    before_addrs = {res["address"] for res in summary["resources"]}
    assert before_addrs == {
        "terraform_data.web",
        "terraform_data.db",
        "terraform_data.legacy_settings",
    }
    before_ids = {
        res["address"]: res["ids"][0] for res in summary["resources"]
    }
    before_outputs = {o["name"]: o["value"] for o in summary["outputs"]}

    # 2) 迁移前对 v2 配置 plan：应当有变更（不迁移就会销毁重建）
    r = c.post("/api/plan")
    assert r.status_code == 200
    assert r.get_json()["verdict"] == "changes"
    assert r.get_json()["exit_code"] == 2

    # 3) 预览 -> 应用
    r = c.post("/api/preview", json={"moves": SAMPLE_MOVES})
    assert r.status_code == 200, r.get_json()
    token = r.get_json()["token"]
    r = c.post("/api/apply", json={"token": token})
    assert r.status_code == 200, r.get_json()
    assert r.get_json()["stats"]["moved"] == 3

    # 4) 迁移后再 plan：No changes，无重建
    r = c.post("/api/plan")
    assert r.status_code == 200
    body = r.get_json()
    assert body["exit_code"] == 0, "\n".join(body["logs"])
    assert body["verdict"] == "no_changes"
    assert body["forces_replacement"] is False
    assert "No changes" in body["logs"][-1]

    # 5) 下载迁移后状态：ID、输出、依赖都正确
    downloaded = json.loads(c.get("/api/state/download").data)
    by_addr = {}
    for res in downloaded["resources"]:
        prefix = f"{res['module']}." if res.get("module") else ""
        by_addr[prefix + res["type"] + "." + res["name"]] = res
    assert set(by_addr) == {
        "module.platform.terraform_data.web",
        "module.platform.terraform_data.db",
        "terraform_data.settings",
    }
    assert by_addr["module.platform.terraform_data.web"]["instances"][0][
        "attributes"
    ]["id"] == before_ids["terraform_data.web"]
    assert by_addr["terraform_data.settings"]["instances"][0]["attributes"]["id"] == (
        before_ids["terraform_data.legacy_settings"]
    )
    deps = by_addr["module.platform.terraform_data.db"]["instances"][0].get(
        "dependencies"
    )
    assert deps == ["module.platform.terraform_data.web"]
    outputs = {k: v["value"] for k, v in downloaded["outputs"].items()}
    assert outputs == before_outputs
