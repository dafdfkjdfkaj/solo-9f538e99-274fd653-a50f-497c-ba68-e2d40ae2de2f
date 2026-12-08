"""plan 隔离工作区测试（真实 terraform + 故障注入）。

覆盖需求：
- 原验证目录（含 terraform.tfstate 与 .bak）在成功/失败/超时后原样保留；
- 原验证目录只读也能跑（非 root 下只读即无法写入）；
- 支持本地后端与目录内本地子模块（sample/v2 的 ./modules/platform）；
- 运维修改子模块后再次验证使用新配置（每次重新复制、重新 init）；
- 每次 plan 记录所用状态（serial/lineage/digest）；
- 页面换入不同状态后旧结果标为过期，包括验证中途才返回的结果；
  即使两份状态 serial 相同，digest 不同也算过期。

无 terraform 时自动跳过。
"""
import json
import os
import pathlib
import shutil
import stat
import sys
import threading
import time
from pathlib import Path

import pytest

TF_BIN = os.environ.get("TF_BIN") or shutil.which("terraform")
pytestmark = pytest.mark.skipif(not TF_BIN, reason="terraform 不可用，跳过端到端测试")

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "app"))

import server  # noqa: E402

SAMPLE_MOVES = [
    {"from": "terraform_data.web", "to": "module.platform.terraform_data.web"},
    {"from": "terraform_data.db", "to": "module.platform.terraform_data.db"},
    {"from": "terraform_data.legacy_settings", "to": "terraform_data.settings"},
]


def _readonly(path: Path):
    """递归去掉写权限（非 root 下即只读）。"""
    for root, dirs, files in os.walk(path):
        for name in dirs + files:
            p = pathlib.Path(root) / name
            p.chmod(p.stat().st_mode & ~stat.S_IWUSR & ~stat.S_IWGRP & ~stat.S_IWOTH)
    path.chmod(path.stat().st_mode & ~stat.S_IWUSR & ~stat.S_IWGRP & ~stat.S_IWOTH)


def _writable(path: Path):
    for root, dirs, files in os.walk(path):
        for name in dirs + files:
            p = pathlib.Path(root) / name
            p.chmod(p.stat().st_mode | stat.S_IWUSR)
    path.chmod(path.stat().st_mode | stat.S_IWUSR)


@pytest.fixture()
def env(tmp_path, monkeypatch):
    repo = pathlib.Path(__file__).resolve().parents[1]
    work = tmp_path / "sample"
    shutil.copytree(repo / "sample", work)
    ws_root = tmp_path / "workspaces"
    monkeypatch.setattr(server, "SEED_CONFIG_DIR", work / "v1")
    monkeypatch.setattr(server, "PLAN_CONFIG_DIR", work / "v2")
    monkeypatch.setattr(server, "TERRAFORM_BIN", TF_BIN)
    monkeypatch.setattr(server, "PLAN_WORKSPACE_ROOT", str(ws_root))
    server.store._current = None
    server.store._previews.clear()
    server.plan_runs._runs.clear()
    with server.app.test_client() as c:
        yield {"client": c, "v1": work / "v1", "v2": work / "v2", "tmp": tmp_path}
    server.store._current = None
    server.store._previews.clear()
    server.plan_runs._runs.clear()


def _seed(c):
    r = c.post("/api/state/seed")
    assert r.status_code == 200, r.get_json()
    return r.get_json()["summary"]


def _migrate(c):
    r = c.post("/api/preview", json={"moves": SAMPLE_MOVES})
    assert r.status_code == 200, r.get_json()
    token = r.get_json()["token"]
    r = c.post("/api/apply", json={"token": token})
    assert r.status_code == 200, r.get_json()


def test_plan_success_and_failure_leave_source_untouched(env):
    c, v2 = env["client"], env["v2"]
    _seed(c)

    # 在原验证目录预置 tfstate 与备份，模拟运维现场
    tfstate = v2 / "terraform.tfstate"
    backup = v2 / "terraform.tfstate.bak"
    tfstate.write_text('{"version": 4, "lineage": "ORIGINAL-STATE"}')
    backup.write_text("ORIGINAL-BACKUP")
    extra = v2 / "NOTES.txt"
    extra.write_text("do-not-touch")
    before = server.snapshot_tree(v2)

    # 迁移前的状态对 v2 plan：有变更（exit=2），且不产生任何目录写入
    r = c.post("/api/plan")
    assert r.status_code == 200
    assert r.get_json()["verdict"] == "changes"
    assert server.snapshot_tree(v2) == before, "plan(changes) 改动了原验证目录"

    # 迁移后再 plan：No changes（exit=0），目录依旧原样
    _migrate(c)
    r = c.post("/api/plan")
    body = r.get_json()
    assert body["verdict"] == "no_changes", "\n".join(body["logs"])
    assert body["exit_code"] == 0
    assert server.snapshot_tree(v2) == before, "plan(no_changes) 改动了原验证目录"
    assert tfstate.read_text() == '{"version": 4, "lineage": "ORIGINAL-STATE"}'
    assert backup.read_text() == "ORIGINAL-BACKUP"
    assert extra.read_text() == "do-not-touch"

    # 工作区已清理，不在原目录留下任何东西
    leftovers = [p for p in v2.rglob("*") if ".terraform" in p.parts or p.name.endswith(".tmp")]
    assert leftovers == []


def test_plan_init_failure_does_not_touch_source(env):
    c, v2 = env["client"], env["v2"]
    _seed(c)
    tfstate = v2 / "terraform.tfstate"
    backup = v2 / "terraform.tfstate.bak"
    tfstate.write_text('{"version": 4, "lineage": "ORIGINAL-STATE"}')
    backup.write_text("ORIGINAL-BACKUP")
    before = server.snapshot_tree(v2)

    # 破坏工作区来源配置的语法 -> init 在隔离工作区失败
    main = v2 / "main.tf"
    original = main.read_text()
    main.write_text('resource "terraform_data" "broken" { input = ')
    r = c.post("/api/plan")
    body = r.get_json()
    assert r.status_code == 200
    assert body["verdict"] == "error"
    assert "init" in "\n".join(body["logs"])
    main.write_text(original)  # 恢复源配置

    assert server.snapshot_tree(v2) == before, "init 失败后原验证目录被改动"
    assert tfstate.read_text() == '{"version": 4, "lineage": "ORIGINAL-STATE"}'
    assert backup.read_text() == "ORIGINAL-BACKUP"

    # 恢复后立即重跑成功：证明失败没有留下任何脏状态
    _migrate(c)
    r = c.post("/api/plan")
    assert r.get_json()["verdict"] == "no_changes", "\n".join(r.get_json()["logs"])


def test_plan_runs_with_readonly_source_directory(env):
    c, v2, tmp = env["client"], env["v2"], env["tmp"]
    if os.geteuid() == 0:
        pytest.skip("root 可绕过只读权限，本用例需非 root 运行")
    _seed(c)
    tfstate = v2 / "terraform.tfstate"
    backup = v2 / "terraform.tfstate.bak"
    tfstate.write_text('{"version": 4, "lineage": "READONLY-STATE"}')
    backup.write_text("READONLY-BACKUP")
    before = server.snapshot_tree(v2)  # 先快照内容，再改权限
    _readonly(v2)
    readonly_snapshot = server.snapshot_tree(v2)
    try:
        # 只读目录 + 迁移前状态：plan 有变更，且全程没有任何写入尝试成功
        r = c.post("/api/plan")
        assert r.status_code == 200
        assert r.get_json()["verdict"] == "changes"
        # 内容与只读权限位都原样保留（plan 没有对原目录做任何写操作）
        assert server.snapshot_tree(v2) == readonly_snapshot
        # 与改权限前相比，文件内容也完全一致
        assert {k: v[2] for k, v in server.snapshot_tree(v2).items()} == {
            k: v[2] for k, v in before.items()
        }
        assert tfstate.read_text() == '{"version": 4, "lineage": "READONLY-STATE"}'
        assert backup.read_text() == "READONLY-BACKUP"
    finally:
        _writable(v2)


def _fake_slow_terraform(tmp_path, fake_bin):
    """伪造一个长时间不退出的 terraform（真实 init/plan 之外的超时注入）。"""
    script = tmp_path / fake_bin
    script.write_text("#!/bin/sh\nsleep 30\n")
    script.chmod(0o755)
    return str(script)


def test_plan_timeout_keeps_source_and_kills_process(env, monkeypatch):
    c, v2, tmp = env["client"], env["v2"], env["tmp"]
    _seed(c)
    tfstate = v2 / "terraform.tfstate"
    tfstate.write_text('{"version": 4, "lineage": "TIMEOUT-STATE"}')
    before = server.snapshot_tree(v2)

    fake = _fake_slow_terraform(tmp, "slow-terraform")
    monkeypatch.setattr(server, "TERRAFORM_BIN", fake)
    # run_terraform 在调用时读取模块级 TF_TIMEOUT
    monkeypatch.setattr(server, "TF_TIMEOUT", 3)

    started = time.time()
    r = c.post("/api/plan")
    elapsed = time.time() - started
    body = r.get_json()
    assert r.status_code == 200
    assert body["verdict"] == "timeout"
    assert body["exit_code"] == 124
    assert elapsed < 20, f"超时未及时返回，耗时 {elapsed:.1f}s"
    assert server.snapshot_tree(v2) == before, "超时后原验证目录被改动"

    # 伪造的 sleep 进程应已被整组杀掉
    time.sleep(0.5)
    assert "slow-terraform" not in os.popen("ps -eo args").read()

    # 超时后恢复真实 terraform 可直接重跑
    monkeypatch.setattr(server, "TERRAFORM_BIN", TF_BIN)
    _migrate(c)
    r = c.post("/api/plan")
    assert r.get_json()["verdict"] == "no_changes", "\n".join(r.get_json()["logs"])
    assert server.snapshot_tree(v2) == before


def test_submodule_change_is_picked_up_on_next_plan(env):
    c, v2 = env["client"], env["v2"]
    _seed(c)
    _migrate(c)
    # 基线：迁移后 No changes
    r = c.post("/api/plan")
    assert r.get_json()["verdict"] == "no_changes", "\n".join(r.get_json()["logs"])

    # 运维修改目录内本地子模块（改 web 的 input），下次 plan 必须感知到差异
    module_tf = v2 / "modules" / "platform" / "main.tf"
    original = module_tf.read_text()
    module_tf.write_text(original.replace('input = var.web_input', 'input = "changed-by-ops"'))
    try:
        r = c.post("/api/plan")
        body = r.get_json()
        assert body["verdict"] == "changes", "\n".join(body["logs"])
        assert "module.platform.terraform_data.web" in "\n".join(body["logs"])
    finally:
        module_tf.write_text(original)

    # 恢复后再跑又回到 No changes —— 每次都重新复制、重新 init
    r = c.post("/api/plan")
    assert r.get_json()["verdict"] == "no_changes", "\n".join(r.get_json()["logs"])


def test_plan_records_state_identity_and_marks_stale_after_swap(env):
    c = env["client"]
    summary = _seed(c)
    _migrate(c)
    r = c.post("/api/plan")
    first = r.get_json()
    assert first["verdict"] == "no_changes"
    assert first["state_serial"] == summary["serial"] + 1
    assert first["state_digest"]
    assert first["stale"] is False

    # 换入一份不同状态（serial 保持相同，仅内容不同）
    current = json.loads(c.get("/api/state/download").data)
    other = json.loads(json.dumps(current))
    other.setdefault("outputs", {})["_swap_marker"] = {"value": "x"}
    assert other["serial"] == current["serial"]  # serial 相同
    r = c.post("/api/state", json=other)
    assert r.status_code == 200

    runs = c.get("/api/plan/runs").get_json()
    assert runs["current_digest"] != first["state_digest"]
    old = next(x for x in runs["runs"] if x["id"] == first["id"])
    assert old["stale"] is True, "serial 相同但 digest 不同，旧结果必须标过期"

    # 新状态下的 plan 记录不标过期，且页面能看到两份状态各自的 digest
    r = c.post("/api/plan")
    second = r.get_json()
    assert second["stale"] is False
    assert second["state_digest"] != first["state_digest"]
    runs = c.get("/api/plan/runs").get_json()
    digests = {x["id"]: x["state_digest"] for x in runs["runs"]}
    assert digests[first["id"]] != digests[second["id"]]


def test_result_returning_during_state_swap_is_marked_stale(env, monkeypatch):
    # Flask 测试客户端不能跨线程共享，这里起一个真实的 Werkzeug HTTP 服务，
    # 用两个并发请求模拟"验证中途换入状态"。
    import urllib.request

    c = env["client"]
    _seed(c)
    _migrate(c)
    original_digest = server.state_digest(server.store.get())

    barrier = threading.Event()
    real_run = server.run_terraform

    def slow_run(args, cwd, timeout=None):
        result = real_run(args, cwd, timeout=timeout)
        if args and args[0] == "plan":
            barrier.wait(10)
        return result

    monkeypatch.setattr(server, "run_terraform", slow_run)

    from werkzeug.serving import make_server

    httpd = make_server("127.0.0.1", 0, server.app, threaded=True)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()

    def post(path, payload=None):
        data = json.dumps(payload).encode() if payload is not None else b""
        req = urllib.request.Request(
            f"http://127.0.0.1:{port}{path}",
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=30) as resp:
            return json.loads(resp.read())

    try:
        holder = {}

        def do_plan():
            holder["body"] = post("/api/plan")

        t = threading.Thread(target=do_plan)
        t.start()
        time.sleep(1.0)  # 等 plan 子进程跑起来并停在栅栏处

        swapped = json.loads(c.get("/api/state/download").data)
        swapped["outputs"]["_mid_swap"] = {"value": "swapped"}
        r = c.post("/api/state", json=swapped)
        assert r.status_code == 200
        assert server.state_digest(server.store.get()) != original_digest

        barrier.set()
        t.join(timeout=30)
        body = holder["body"]
        assert body["state_digest"] == original_digest
        assert body["stale"] is True, "验证中途换入状态，晚到的结果也必须标过期"

        # runs 列表中同样标过期
        runs = c.get("/api/plan/runs").get_json()
        assert runs["current_digest"] != original_digest
        assert all(x["stale"] for x in runs["runs"] if x["id"] == body["id"])
    finally:
        httpd.shutdown()


def test_plan_requires_state(env):
    c = env["client"]
    server.store._current = None
    r = c.post("/api/plan")
    assert r.status_code == 409


def test_workspaces_are_cleaned_up_after_run(env):
    c, tmp = env["client"], env["tmp"]
    _seed(c)
    ws_root = pathlib.Path(server.PLAN_WORKSPACE_ROOT)
    c.post("/api/plan")
    remaining = list(ws_root.glob("tfplan-*")) if ws_root.exists() else []
    assert remaining == [], f"工作区未清理: {remaining}"
