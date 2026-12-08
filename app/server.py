"""Terraform 状态地址迁移工具 —— Flask 本地服务。

页面流程：载入 v4 状态 -> 提交地址改动 -> 预览 -> 应用 -> 运行 terraform plan 验证。
约束：先预览后应用；预览后若源状态被换入，应用时整批拒绝，当前状态照常可下载。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
import uuid
from pathlib import Path

from flask import Flask, Response, jsonify, render_template, request

from statemig import (
    MigrationError,
    apply_moves,
    plan_moves,
    resource_address,
    state_digest,
    validate_state,
)

BASE_DIR = Path(__file__).resolve().parent
REPO_ROOT = BASE_DIR.parent

DATA_DIR = Path(os.environ.get("DATA_DIR", REPO_ROOT / "data"))
SEED_CONFIG_DIR = Path(os.environ.get("SEED_CONFIG_DIR", REPO_ROOT / "sample" / "v1"))
PLAN_CONFIG_DIR = Path(os.environ.get("PLAN_CONFIG_DIR", REPO_ROOT / "sample" / "v2"))
TERRAFORM_BIN = os.environ.get("TERRAFORM_BIN", "terraform")
TF_TIMEOUT = int(os.environ.get("TF_TIMEOUT", "180"))
PREVIEW_TTL = int(os.environ.get("PREVIEW_TTL", "1800"))  # 预览令牌有效期（秒）
STATE_FILE = DATA_DIR / "current_state.json"

# 重构样例的默认迁移批次（可用 SAMPLE_MOVES_JSON 覆盖）
DEFAULT_SAMPLE_MOVES = [
    {"from": "terraform_data.web", "to": "module.platform.terraform_data.web"},
    {"from": "terraform_data.db", "to": "module.platform.terraform_data.db"},
    {"from": "terraform_data.legacy_settings", "to": "terraform_data.settings"},
]
try:
    SAMPLE_MOVES = json.loads(os.environ.get("SAMPLE_MOVES_JSON", "")) or DEFAULT_SAMPLE_MOVES
except ValueError:
    SAMPLE_MOVES = DEFAULT_SAMPLE_MOVES


class StateStore:
    """当前状态 + 预览令牌。内存为主，当前状态落盘到 DATA_DIR 以便重启恢复。"""

    def __init__(self, path: Path):
        self._path = path
        self._lock = threading.RLock()
        self._current = None
        self._previews = {}  # token -> {"state_digest", "moves", "created"}
        if path.exists():
            try:
                self._current = json.loads(path.read_text(encoding="utf-8"))
            except Exception:
                self._current = None

    @property
    def lock(self):
        return self._lock

    def get(self):
        with self._lock:
            return self._current

    def set(self, state):
        with self._lock:
            self._current = state
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            os.replace(tmp, self._path)

    def add_preview(self, moves, digest):
        with self._lock:
            token = uuid.uuid4().hex
            self._previews[token] = {
                "state_digest": digest,
                "moves": moves,
                "created": time.time(),
            }
            return token

    def get_preview(self, token):
        with self._lock:
            pv = self._previews.get(token)
            if pv and time.time() - pv["created"] > PREVIEW_TTL:
                self._previews.pop(token, None)
                return None
            return pv

    def pop_preview(self, token):
        with self._lock:
            self._previews.pop(token, None)


store = StateStore(STATE_FILE)

# 启动时如指定了 INITIAL_STATE 且当前无状态，则自动载入（便于容器化演示）
_initial = os.environ.get("INITIAL_STATE")
if store.get() is None and _initial and Path(_initial).exists():
    try:
        _state = json.loads(Path(_initial).read_text(encoding="utf-8"))
        if not validate_state(_state):
            store.set(_state)
    except Exception:
        pass

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024 * 1024  # 状态文件可能较大
app.config["JSON_AS_ASCII"] = False

_tf_lock = threading.Lock()  # terraform 子进程串行执行


def err(status, message, details=None):
    payload = {"error": message}
    if details:
        payload["details"] = details
    return jsonify(payload), status


def summarize(state):
    if state is None:
        return {"loaded": False}
    resources = []
    for res in state.get("resources", []) or []:
        instances = res.get("instances", []) or []
        deps = sorted(
            {d for inst in instances for d in (inst.get("dependencies") or [])}
        )
        ids = [
            (inst.get("attributes") or {}).get("id")
            for inst in instances
            if isinstance(inst, dict)
        ]
        resources.append(
            {
                "address": resource_address(res),
                "mode": res.get("mode"),
                "type": res.get("type"),
                "name": res.get("name"),
                "module": res.get("module"),
                "instances": len(instances),
                "ids": [i for i in ids if i is not None],
                "dependencies": deps,
            }
        )
    outputs = state.get("outputs") or {}
    return {
        "loaded": True,
        "version": state.get("version"),
        "terraform_version": state.get("terraform_version"),
        "serial": state.get("serial"),
        "lineage": state.get("lineage"),
        "digest": state_digest(state),
        "resources": resources,
        "outputs": [
            {
                "name": k,
                "sensitive": bool((v or {}).get("sensitive")),
                "value": (v or {}).get("value"),
            }
            for k, v in outputs.items()
        ],
    }


def run_terraform(args, cwd: Path):
    """运行 terraform 子进程，返回 (returncode, combined_output)。"""
    env = os.environ.copy()
    env.update({"TF_IN_AUTOMATION": "1", "TF_INPUT": "0", "NO_COLOR": "1"})
    try:
        proc = subprocess.run(
            [TERRAFORM_BIN, *args],
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            timeout=TF_TIMEOUT,
        )
        return proc.returncode, (proc.stdout or "") + (proc.stderr or "")
    except FileNotFoundError:
        return 127, f"找不到 terraform 可执行文件：{TERRAFORM_BIN}（可用 TERRAFORM_BIN 指定）"
    except subprocess.TimeoutExpired:
        return 124, f"terraform {' '.join(args)} 超时（>{TF_TIMEOUT}s）"


@app.get("/")
def index():
    cfg = {
        "sample_moves": SAMPLE_MOVES,
        "seed_dir": str(SEED_CONFIG_DIR),
        "plan_dir": str(PLAN_CONFIG_DIR),
    }
    return render_template("index.html", app_config=cfg)


@app.get("/api/health")
def api_health():
    return jsonify({"ok": True, "loaded": store.get() is not None})


@app.get("/api/state")
def api_state():
    return jsonify(summarize(store.get()))


@app.post("/api/state")
def api_state_upload():
    body = request.get_json(silent=True)
    if body is None:
        return err(400, "请求体必须是 JSON（Terraform 状态内容）")
    state = body.get("state") if isinstance(body, dict) and "state" in body else body
    errors = validate_state(state)
    if errors:
        return err(422, "状态校验失败", errors)
    store.set(state)
    return jsonify({"ok": True, "summary": summarize(state)})


@app.get("/api/state/download")
def api_state_download():
    state = store.get()
    if state is None:
        return err(404, "尚未载入状态")
    payload = json.dumps(state, ensure_ascii=False, indent=2)
    return Response(
        payload,
        mimetype="application/json",
        headers={"Content-Disposition": "attachment; filename=terraform.tfstate"},
    )


@app.post("/api/state/seed")
def api_state_seed():
    """在样例 v1 配置目录执行 terraform init/apply，生成初始状态并载入。"""
    with _tf_lock:
        logs = []
        if not (SEED_CONFIG_DIR / "main.tf").exists():
            return err(500, f"样例配置不存在：{SEED_CONFIG_DIR}")
        if not (SEED_CONFIG_DIR / ".terraform").is_dir():
            rc, out = run_terraform(["init", "-input=false", "-no-color"], SEED_CONFIG_DIR)
            logs.append("$ terraform init\n" + out)
            if rc != 0:
                return err(500, "terraform init 失败", logs)
        rc, out = run_terraform(
            ["apply", "-auto-approve", "-input=false", "-no-color"], SEED_CONFIG_DIR
        )
        logs.append("$ terraform apply -auto-approve\n" + out)
        if rc != 0:
            return err(500, "terraform apply 失败", logs)
        tfstate = SEED_CONFIG_DIR / "terraform.tfstate"
        if not tfstate.exists():
            return err(500, "apply 后未找到 terraform.tfstate", logs)
        try:
            state = json.loads(tfstate.read_text(encoding="utf-8"))
        except ValueError as exc:
            return err(500, f"生成的状态不是合法 JSON：{exc}", logs)
        errors = validate_state(state)
        if errors:
            return err(422, "生成的状态不是 Terraform v4", errors)
        store.set(state)
    return jsonify({"ok": True, "logs": logs, "summary": summarize(state)})


@app.post("/api/preview")
def api_preview():
    body = request.get_json(silent=True)
    moves = body.get("moves") if isinstance(body, dict) else None
    with store.lock:
        state = store.get()
        if state is None:
            return err(409, "尚未载入状态")
        try:
            plan = plan_moves(state, moves)
        except MigrationError as exc:
            return err(422, "迁移校验失败，整批未执行", exc.errors)
        token = store.add_preview(moves=moves, digest=plan["state_digest"])
    plan.pop("move_map", None)  # 内部字段不下发
    return jsonify({"token": token, "plan": plan})


@app.post("/api/apply")
def api_apply():
    body = request.get_json(silent=True)
    token = body.get("token") if isinstance(body, dict) else None
    with store.lock:
        state = store.get()
        if state is None:
            return err(409, "尚未载入状态")
        preview = store.get_preview(token)
        if preview is None:
            return err(409, "预览不存在、已使用或已过期，请重新预览")
        current_digest = state_digest(state)
        if preview["state_digest"] != current_digest:
            return err(
                409,
                "预览后源状态已变化，整批拒绝；当前状态未改动，可照常下载",
                [
                    f"预览时摘要 {preview['state_digest'][:12]}…",
                    f"当前状态摘要 {current_digest[:12]}…",
                ],
            )
        try:
            new_state, stats = apply_moves(state, preview["moves"])
        except MigrationError as exc:
            return err(409, "应用前复核失败，整批拒绝；当前状态未改动", exc.errors)
        store.set(new_state)
        store.pop_preview(token)  # 令牌一次性使用
    return jsonify({"ok": True, "stats": stats, "summary": summarize(new_state)})


@app.post("/api/plan")
def api_plan():
    """把当前状态写入验证配置目录并运行 terraform plan，检查是否还有重建。"""
    with _tf_lock:
        state = store.get()
        if state is None:
            return err(409, "尚未载入状态")
        if not (PLAN_CONFIG_DIR / "main.tf").exists():
            return err(500, f"验证配置不存在：{PLAN_CONFIG_DIR}")
        logs = []
        tfstate = PLAN_CONFIG_DIR / "terraform.tfstate"
        if tfstate.exists():
            backup = PLAN_CONFIG_DIR / "terraform.tfstate.bak"
            shutil.copy2(tfstate, backup)
            logs.append(f"已备份原有 terraform.tfstate -> {backup.name}")
        tfstate.write_text(
            json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        logs.append(f"已写入当前状态 -> {tfstate}")
        if not (PLAN_CONFIG_DIR / ".terraform").is_dir():
            rc, out = run_terraform(["init", "-input=false", "-no-color"], PLAN_CONFIG_DIR)
            logs.append("$ terraform init\n" + out)
            if rc != 0:
                return err(500, "terraform init 失败", logs)
        rc, out = run_terraform(
            ["plan", "-input=false", "-no-color", "-detailed-exitcode"], PLAN_CONFIG_DIR
        )
        logs.append("$ terraform plan -detailed-exitcode\n" + out)
    verdict = {0: "no_changes", 2: "changes"}.get(rc, "error")
    return jsonify(
        {
            "exit_code": rc,
            "verdict": verdict,
            "forces_replacement": "forces replacement" in out,
            "plan_dir": str(PLAN_CONFIG_DIR),
            "logs": logs,
        }
    )


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    app.run(host="0.0.0.0", port=port, threaded=True)
