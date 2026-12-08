# Terraform 状态地址迁移工具

模块重构时，把既有资源绑定到新地址，避免下次 `terraform plan` 销毁重建。
本工具提供一个本地 Flask 页面：装入 Terraform **v4** 状态 → 提交**同类型、无实例下标**的受管资源地址改动 → **先预览再应用** → 迁移后在页面上对重构后配置实跑 `terraform plan`，确认无重建。

## 快速开始

```bash
docker compose up --build
# 打开 http://localhost:8080
```

页面演示动线（样例为 `terraform_data` 重构，内置提供者，无需联网/云凭证）：

1. **状态来源**：点「生成样例 v1 初始状态」（后台对 `sample/v1` 跑 `terraform init/apply` 并载入生成的状态），或上传自己的 `terraform.tfstate`（仅支持 v4）。
2. **地址迁移**：点「填入样例迁移」自动填入三条改动，点「预览」查看校验结果与依赖改写，再点「应用迁移」。
3. **验证**：点「运行 terraform plan（v2 配置）」。服务把 `sample/v2`（**含目录内本地子模块** `./modules/platform`）整体复制到一个临时**隔离工作区**，把当前状态写入工作区的 `terraform.tfstate`，在工作区内执行 `init`（**本地后端**）+ `plan -detailed-exitcode`；`exit=0 / No changes` 即迁移后无重建。

### 验证步骤的隔离与状态标识（重要）

- **原验证目录全程只读使用，不写入任何文件**：不再有"备份成 `.bak` 再覆盖"的逻辑。点两次 plan、`terraform init` 失败、或 plan 超时，原目录里的 `terraform.tfstate`、备份及其它文件都**原样保留**（按文件内容与权限位快照核对）。容器镜像内 `sample/v2` 本身就被 `chmod -R a-w` 设为只读，同样可正常验证。
- 每次验证都**重新复制配置、重新 init**：运维修改子模块后再次点验证，使用的一定是新配置。工作区在成功/失败/超时后都会清理，不在原目录或临时区留下 `.terraform` 残留。
- 页面为每次 plan 标注**所用状态身份**：`serial`、`lineage` 与状态内容 SHA-256 `digest`。
- 页面换入不同状态后，**旧结果一律标为「过期」**（包括验证进行中换状态、稍后才返回的结果）；判定基于 `digest`，因此即使两份状态 `serial` 相同，内容不同也会过期。新状态下产生的结果不带过期标记。

不用 Docker 的本地调试：`pip install -r app/requirements.txt && ./scripts/run_local.sh`（terraform 不在 PATH 时用 `TERRAFORM_BIN` 指定）。

## 样例重构（sample/）

| 资源 | v1（重构前） | v2（重构后） |
|---|---|---|
| web | `terraform_data.web` | `module.platform.terraform_data.web` |
| db | `terraform_data.db`（`depends_on` web） | `module.platform.terraform_data.db` |
| 设置 | `terraform_data.legacy_settings` | `terraform_data.settings`（改名） |

`db` 的 `depends_on` 会在状态中留下 `dependencies: ["terraform_data.web"]`，用于验证迁移时依赖地址被一并改对。

## 迁移规则（app/statemig.py）

- 仅 **managed** 资源；data 源不可作为迁移源。
- 地址**不允许实例下标**（`x[0]`、`module.x[0].y` 一律拒绝）；按整个资源迁移，其所有实例（count/for_each）随地址一起走。
- 源/目标**类型必须一致**；源地址必须存在、批内不重复；源≠目标。
- **互换与同批复用**：校验基于"迁移后最终地址集合必须唯一"——同批移走的地址自动释放，因此 `A→B, B→A` 互换、`A→B, C→A` 复用都合法；目标仍被未迁移资源占用、或两个源指向同一目标，都会因终态冲突**整批拒绝**。
- **先预览后应用**：预览时记录状态摘要（SHA-256）并签发一次性令牌；应用时若当前状态摘要与预览时不一致（预览后换入了不同的源状态），**整批拒绝**，当前状态不受影响、照常可下载。
- 迁移保留**资源 ID**（attributes 不动）与 **outputs**（不动），同步改写所有 `instances[].dependencies` 中匹配源地址的条目；`serial` 自增、`lineage` 保留。

## HTTP API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 页面 |
| GET | `/api/health` | 健康检查 |
| GET | `/api/state` | 当前状态摘要（地址/ID/依赖/输出） |
| POST | `/api/state` | 上传 v4 状态（JSON） |
| GET | `/api/state/download` | 下载当前状态（任何情况下可用） |
| POST | `/api/state/seed` | 对 `SEED_CONFIG_DIR` 跑 init/apply 并载入 |
| POST | `/api/preview` | `{moves:[{from,to}]}` → 校验 + 计划 + 令牌 |
| POST | `/api/apply` | `{token}` → 一致性复核后整批应用 |
| POST | `/api/plan` | 在隔离工作区对 `PLAN_CONFIG_DIR` 跑 init+plan；返回带 `state_digest/serial/lineage` 与 `stale` 的运行记录（失败/超时也返回 200 + 对应 verdict） |
| GET | `/api/plan/runs` | 历次 plan 记录及当前状态摘要；每条含 `stale`（该次状态与当前是否同一份） |

配置项（环境变量）：`PORT`、`DATA_DIR`（状态持久化）、`SEED_CONFIG_DIR`、`PLAN_CONFIG_DIR`、`TERRAFORM_BIN`、`TF_TIMEOUT`、`PREVIEW_TTL`、`SAMPLE_MOVES_JSON`、`INITIAL_STATE`（启动时自动载入）、`PLAN_WORKSPACE_ROOT`（隔离工作区根目录，默认系统临时目录）、`PLAN_RUN_HISTORY`（内存保留的 plan 记录条数，默认 20）。

## 实测结果（本机，Terraform 1.9.8 / Flask 3.1.3 / Python 3.11）

自动化：`pytest tests/` —— **40 passed**（核心逻辑 23 + API 7 + 真实 terraform 端到端 1 + plan 隔离 9）。

`tests/test_plan_isolation.py`（真实 terraform + 故障注入）覆盖：成功/有变更两种 plan 后原目录快照不变、`init` 失败后原目录不变且恢复后可重跑、原目录只读可跑、超时（124）杀进程且原目录不变、子模块改动下次验证生效、plan 记录状态身份与换状态后过期（含 serial 相同）、验证中途换状态时晚返回结果标过期、工作区清理。

针对**真实运行的 HTTP 服务**（非测试客户端）手工实测的关键结论：

```
== 预置原验证目录 tfstate + .bak，连点两次 plan ==
   verdict=changes exit=2（两次都是）
   原目录完全不变；tfstate = {"version":4,"lineage":"PREEXISTING"} | .bak = PREEXISTING-BACKUP
== 迁移后 plan ==
   verdict=no_changes, forces_replacement=False
== 破坏 main.tf 语法 -> init 失败 ==
   verdict=error exit=1；恢复配置后重跑 no_changes；原目录始终不变
== 原验证目录 chmod 只读（模拟容器内 a-w）==
   plan 正常 no_changes，目录内无 .terraform/tfstate 残留
== 改子模块 modules/platform/main.tf 后再验证 ==
   verdict=changes 且日志含 module.platform.terraform_data.web；恢复后回到 no_changes
== 换入 serial 相同、内容不同的状态 ==
   全部历史记录 stale=true；新状态下的新记录 stale=false，digest 与旧记录不同
== 验证进行中（plan 子进程阻塞）换入状态，随后放行 ==
   晚到结果 state_digest 为旧摘要、stale=true；/api/plan/runs 中同样标过期
```

即：原验证目录在成功、失败、超时、只读各种情形下都原样保留；每次 plan 标明所用状态；换入不同状态后旧结果（含晚返回结果）全部过期。

## 测试

```bash
pip install flask pytest
python -m pytest tests/                 # 单元 + API + 隔离 plan（有 terraform 时含全部真实 terraform 用例）
TF_BIN=/path/to/terraform python -m pytest tests/test_e2e_terraform.py tests/test_plan_isolation.py
```

端到端用例（`tests/test_e2e_terraform.py`）在临时目录复制样例，依次验证：v1 apply 生成状态 → 迁移前 plan 有重建（exit=2）→ 预览/应用 → 迁移后 plan 无变更（exit=0）→ ID/输出/依赖正确。`tests/test_plan_isolation.py` 专测隔离工作区与过期标注。无 terraform 时这两个文件自动跳过。

## 待补项 / 已知限制

- 本开发环境无 Docker 守护进程，`Dockerfile` / `docker-compose.yml` 未实际构建运行；已做静态核对，并用本机真实 HTTP 服务 + 只读目录模拟了容器内布局（`chmod -R a-w` 的 v2 目录可正常验证）。请在有 Docker 的机器上 `docker compose up --build` 复核。
- plan 运行记录保存在内存（默认保留最近 20 条，`PLAN_RUN_HISTORY` 可调），服务重启后历史记录清空；当前状态本身仍通过 `DATA_DIR` 持久化。
- 隔离工作区每次重新 `terraform init`：样例用内置 `terraform_data` 提供者，无需联网；若配置依赖外部提供者，建议挂载/配置 `TF_PLUGIN_CACHE_DIR` 以避免每次重新下载提供者。
- 依赖改写为**精确地址匹配**；`dependencies` 中若出现带模块实例下标的写法（如 `module.x[0].…`）不在改写范围（需求本身限定无下标地址）。
- 状态中的 `check_results` 未改写（Terraform 会重新计算，不影响 plan 结论）。
- 单实例内存态 + 文件持久化，不适用于多副本部署；预览令牌仅存内存，服务重启后需重新预览。
- 未做鉴权，定位是本地/内网工具，勿直接暴露公网。
- 超大状态（数万资源）未做性能测试；地址冲突检查为 O(n)，一般规模无压力。
