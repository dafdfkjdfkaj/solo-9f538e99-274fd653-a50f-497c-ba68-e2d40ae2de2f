"""Terraform 状态地址迁移工具 —— Flask 本地服务。

页面流程：载入 v4 状态 -> 提交地址改动 -> 预览 -> 应用 -> 运行 terraform plan 验证。
约束：先预览后应用；预览后若源状态被换入，应用时整批拒绝，当前状态照常可下载。
"""
from __future__ import annotations

import copy
import json
import os
import shutil
import signal
import stat
import subprocess
import tempfile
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
# plan 隔离工作区根目录（默认系统临时目录）；原验证目录只读时也必须可写
PLAN_WORKSPACE_ROOT = os.environ.get("PLAN_WORKSPACE_ROOT", "") or None
PLAN_RUN_HISTORY = int(os.environ.get("PLAN_RUN_HISTORY", "20"))  # 内存中保留的 plan 记录数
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


class PlanRunStore:
    """plan 运行记录（内存）。每条记录绑定发起时的状态摘要，用于标注过期。

    页面换入不同状态后，旧记录（包括尚未结束、稍后才返回的记录）都按
    ``state_digest != 当前摘要`` 判定为过期；serial 相同但内容不同也会过期。
    """

    def __init__(self, limit):
        self._lock = threading.RLock()
        self._runs = []  # 新记录在前
        self._limit = limit

    def add(self, record):
        with self._lock:
            self._runs.insert(0, record)
            del self._runs[self._limit:]
        return record

    def update(self, run_id, **changes):
        with self._lock:
            for run in self._runs:
                if run["id"] == run_id:
                    run.update(changes)
                    return run
            return None

    def list(self):
        with self._lock:
            return copy.deepcopy(self._runs)


store = StateStore(STATE_FILE)
plan_runs = PlanRunStore(PLAN_RUN_HISTORY)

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


def run_terraform(args, cwd: Path, timeout: int | None = None):
    """运行 terraform 子进程，返回 (returncode, combined_output)。

    超时时杀掉整个进程组（terraform 可能派生出子进程），返回 124。
    """
    env = os.environ.copy()
    env.update(
        {
            "TF_IN_AUTOMATION": "1",
            "TF_INPUT": "0",
            "NO_COLOR": "1",
            # 本地后端 + 隔离工作区：关掉联网检查与提示，超时/失败也不写回原目录
            "TF_CHECKPOINT": "0",
            "TF_CHECKPOINT_DISABLE": "1",
        }
    )
    timeout = TF_TIMEOUT if timeout is None else timeout
    try:
        proc = subprocess.Popen(
            [TERRAFORM_BIN, *args],
            cwd=str(cwd),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,  # 独立进程组，便于超时整组终止
        )
    except FileNotFoundError:
        return 127, f"找不到 terraform 可执行文件：{TERRAFORM_BIN}（可用 TERRAFORM_BIN 指定）"
    try:
        out, _ = proc.communicate(timeout=timeout)
        return proc.returncode, out or ""
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except ProcessLookupError:
            pass
        out, _ = proc.communicate(timeout=10)
        return 124, (out or "") + f"\nterraform {' '.join(args)} 超时（>{timeout}s），已终止"


def _plan_workspace_root() -> Path:
    """选择一个可写的 plan 工作区根目录（默认系统临时目录）。

    验证目录本身可能只读，因此工作区绝不落在验证目录内。
    """
    candidates = [PLAN_WORKSPACE_ROOT, tempfile.gettempdir(), "/tmp", str(DATA_DIR)]
    for cand in candidates:
        if not cand:
            continue
        path = Path(cand)
        try:
            path.mkdir(parents=True, exist_ok=True)
            probe = path / f".write-probe-{uuid.uuid4().hex}"
            probe.write_text("ok", encoding="utf-8")
            probe.unlink()
            return path
        except OSError:
            continue
    raise MigrationError(["找不到可写的 plan 工作区根目录（可用 PLAN_WORKSPACE_ROOT 指定）"])


def _copy_config_readonly_safe(src: Path, dst: Path):
    """把验证配置完整复制到隔离工作区，源目录只读也能复制。

    - 不复制 .terraform / .terraform.lock.hcl / 旧 tfstate：每次在工作区重新 init，
      运维对配置（含目录内本地子模块）的改动在下次验证时必然生效；
    - 复制后给工作区文件补写权限，保证非 root 用户也能 terraform init/plan。
    """

    def _ignore(_dir, names):
        return {
            n
            for n in names
            if n == ".terraform"
            or n.endswith(".tfstate")
            or n.startswith(".terraform.tfstate")
            or n == ".terraform.lock.hcl"
            or n == "crash.log"
        }

    shutil.copytree(src, dst, ignore=_ignore, symlinks=False)
    # 源目录可能只读：copytree 会保留只读权限，这里给工作区副本统一补成可写，
    # 保证非 root 用户也能 terraform init/plan（目录另需执行位才能进入）。
    for root, dirs, files in os.walk(dst):
        for name in dirs:
            target = Path(root) / name
            try:
                target.chmod(0o700)
            except OSError:
                pass
        for name in files:
            target = Path(root) / name
            try:
                target.chmod(0o600)
            except OSError:
                pass
    dst.chmod(0o700)


def snapshot_tree(root: Path):
    """目录快照：相对路径 -> (类型, 权限位, 内容 sha256)，用于核对目录原样保留。"""
    import hashlib

    snap = {}
    for path in sorted(root.rglob("*")):
        rel = str(path.relative_to(root))
        st = path.lstat()
        if path.is_symlink():
            kind, digest = "link", os.readlink(path)
        elif path.is_dir():
            kind, digest = "dir", ""
        else:
            kind = "file"
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
        snap[rel] = (kind, stat.S_IMODE(st.st_mode), digest)
    return snap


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


def _plan_record_payload(record, current_digest):
    payload = dict(record)
    payload["stale"] = record["state_digest"] != current_digest
    return payload


@app.get("/api/plan/runs")
def api_plan_runs():
    """历次 plan 记录；stale=true 表示该次使用的状态与当前页面状态不是同一份。"""
    current_digest = state_digest(store.get()) if store.get() is not None else None
    return jsonify(
        {
            "current_digest": current_digest,
            "runs": [_plan_record_payload(r, current_digest) for r in plan_runs.list()],
        }
    )


@app.post("/api/plan")
def api_plan():
    """在隔离工作区对 v2 配置实跑 terraform plan。

    流程：复制 PLAN_CONFIG_DIR（含目录内本地子模块）到临时工作区 -> 把当前状态
    写入工作区的 terraform.tfstate -> init（本地后端）-> plan -detailed-exitcode。
    原验证目录全程只读使用：成功、失败或超时，其内容（含原 tfstate 与备份）都
    原样保留；每次都重新复制配置，运维改动子模块后再次验证即用新配置。
    """
    with _tf_lock:
        state = store.get()
        if state is None:
            return err(409, "尚未载入状态")
        if not (PLAN_CONFIG_DIR / "main.tf").exists():
            return err(500, f"验证配置不存在：{PLAN_CONFIG_DIR}")

        run_id = uuid.uuid4().hex[:12]
        digest = state_digest(state)
        started = time.time()
        record = {
            "id": run_id,
            "started_at": started,
            "finished_at": None,
            "status": "running",  # running / no_changes / changes / error / timeout
            "exit_code": None,
            "verdict": None,
            "forces_replacement": False,
            "plan_dir": str(PLAN_CONFIG_DIR),
            "workspace": None,
            "logs": [],
            "state_serial": state.get("serial"),
            "state_lineage": state.get("lineage"),
            "state_digest": digest,
        }
        plan_runs.add(record)

        logs = []
        workdir = None
        try:
            root = _plan_workspace_root()
            workspace = Path(
                tempfile.mkdtemp(prefix=f"tfplan-{run_id}-", dir=str(root))
            )
            workdir = workspace / "config"
            record["workspace"] = str(workspace)
            try:
                _copy_config_readonly_safe(PLAN_CONFIG_DIR, workdir)
                logs.append(
                    f"已复制验证配置到隔离工作区（原目录 {PLAN_CONFIG_DIR} 不写入）：{workdir}"
                )
            except OSError as exc:
                logs.append(f"复制验证配置失败：{exc}")
                failed = plan_runs.update(
                    run_id,
                    status="error",
                    exit_code=1,
                    verdict="error",
                    logs=logs,
                    finished_at=time.time(),
                )
                return jsonify(_plan_record_payload(failed, digest))

            # 当前状态只写入工作区副本，原目录的 terraform.tfstate / .bak 不受影响
            tfstate = workdir / "terraform.tfstate"
            tfstate.write_text(
                json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            logs.append("已把当前状态写入工作区 terraform.tfstate（本地后端）")

            rc, out = run_terraform(["init", "-input=false", "-no-color"], workdir)
            logs.append("$ terraform init -input=false -no-color\n" + out)
            if rc != 0:
                init_verdict = "timeout" if rc == 124 else "error"
                failed = plan_runs.update(
                    run_id,
                    status=init_verdict,
                    exit_code=rc,
                    verdict=init_verdict,
                    logs=logs,
                    finished_at=time.time(),
                )
                return jsonify(_plan_record_payload(failed, digest))

            rc, out = run_terraform(
                ["plan", "-input=false", "-no-color", "-detailed-exitcode"], workdir
            )
            logs.append("$ terraform plan -input=false -no-color -detailed-exitcode\n" + out)
        finally:
            # 无论成功、失败还是超时：清理整个工作区，原验证目录保持原样
            if workdir is not None:
                shutil.rmtree(workdir.parent, ignore_errors=True)

        if rc == 124:
            status, verdict = "timeout", "timeout"
        else:
            verdict = {0: "no_changes", 2: "changes"}.get(rc, "error")
            status = verdict
        updated = plan_runs.update(
            run_id,
            status=status,
            exit_code=rc,
            verdict=verdict,
            forces_replacement="forces replacement" in out,
            logs=logs,
            finished_at=time.time(),
        )
    # stale 以响应时刻的当前状态为准：若验证中途换入了别的状态，本次立即标过期
    return jsonify(_plan_record_payload(updated, state_digest(store.get())))


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8080"))
    app.run(host="0.0.0.0", port=port, threaded=True)
