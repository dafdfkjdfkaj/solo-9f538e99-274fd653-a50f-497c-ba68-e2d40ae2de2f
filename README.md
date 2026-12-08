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
3. **验证**：点「运行 terraform plan（v2 配置）」，当前状态会写入 `sample/v2/terraform.tfstate`（原文件备份为 `.bak`）并执行 `plan -detailed-exitcode`；`exit=0 / No changes` 即迁移后无重建。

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
| POST | `/api/plan` | 当前状态写入 `PLAN_CONFIG_DIR` 并跑 plan |

配置项（环境变量）：`PORT`、`DATA_DIR`（状态持久化）、`SEED_CONFIG_DIR`、`PLAN_CONFIG_DIR`、`TERRAFORM_BIN`、`TF_TIMEOUT`、`PREVIEW_TTL`、`SAMPLE_MOVES_JSON`、`INITIAL_STATE`（启动时自动载入）。

## 实测结果（本机，Terraform 1.9.8 / Flask 3.1.3 / Python 3.11）

自动化：`pytest tests/` —— **30 passed**（核心逻辑 19 + API 10 + 真实 terraform 端到端 1）。

手动 HTTP 全流程（真实服务 + 真实 terraform）关键输出：

```
=== v1 状态资源 ===
  terraform_data.db                id=['4fe4ed99-...'] deps=['terraform_data.web']
  terraform_data.legacy_settings   id=['645a171d-...'] deps=[]
  terraform_data.web               id=['43fe3131-...'] deps=[]

=== 迁移前 plan: verdict=changes exit=2 ===
  # module.platform.terraform_data.db will be created
  # terraform_data.db will be destroyed
  ...
  Plan: 3 to add, 0 to change, 3 to destroy.        # 不迁移就会重建

=== 目标被占用预览 -> HTTP 422 ===
  目标地址 terraform_data.db 冲突：terraform_data.web 与 terraform_data.db 迁移后占用同一地址

=== 换入不同源状态后应用 -> HTTP 409 ===
  预览后源状态已变化，整批拒绝；当前状态未改动，可照常下载
  拒绝后当前状态照常可下载: serial= 41 首个资源 id= id-TAMPERED (未被迁移)

=== 应用迁移 -> HTTP 200 ===
  {"ok": true, "stats": {"dependency_rewrites": 1, "moved": 3, "serial": 5}}

=== 迁移后 plan: verdict=no_changes exit=0 forces_replacement=False ===
  No changes. Your infrastructure matches the configuration.

=== 迁移后状态 ===
  module.platform.terraform_data.db   id=['4fe4ed99-...'] deps=['module.platform.terraform_data.web']
  terraform_data.settings             id=['645a171d-...']
  module.platform.terraform_data.web  id=['43fe3131-...']
  outputs 与 lineage 原样保留
```

即：ID 全部保留、输出不变、依赖地址改对、迁移后 plan 无重建。

## 测试

```bash
pip install flask pytest
python -m pytest tests/                 # 单元 + API
TF_BIN=/path/to/terraform python -m pytest tests/test_e2e_terraform.py   # 端到端
```

端到端用例（`tests/test_e2e_terraform.py`）在临时目录复制样例，依次验证：v1 apply 生成状态 → 迁移前 plan 有重建（exit=2）→ 预览/应用 → 迁移后 plan 无变更（exit=0）→ ID/输出/依赖正确。无 terraform 时自动跳过。

## 待补项 / 已知限制

- 本开发环境无 Docker 守护进程，`Dockerfile` / `docker-compose.yml` 未实际构建运行（已做静态核对与本地等效流程自测）；请在有 Docker 的机器上 `docker compose up --build` 复核。
- 依赖改写为**精确地址匹配**；`dependencies` 中若出现带模块实例下标的写法（如 `module.x[0].…`）不在改写范围（需求本身限定无下标地址）。
- 状态中的 `check_results` 未改写（Terraform 会重新计算，不影响 plan 结论）。
- 单实例内存态 + 文件持久化，不适用于多副本部署；预览令牌仅存内存，服务重启后需重新预览。
- 未做鉴权，定位是本地/内网工具，勿直接暴露公网。
- 超大状态（数万资源）未做性能测试；地址冲突检查为 O(n)，一般规模无压力。
