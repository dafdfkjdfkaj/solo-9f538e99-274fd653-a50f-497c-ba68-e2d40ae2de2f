"""Terraform v4 state 受管资源地址迁移核心逻辑。

纯函数实现，不依赖 Flask，便于单元测试。对应平台组的重构需求：

- 仅支持 managed（受管）资源；data 源不可迁移；
- 提交的地址不允许实例下标（``x[0]`` / ``module.x[0].y`` 等形式一律拒绝），
  即按"整个资源"迁移，其所有实例随地址一起走；
- 源/目标资源类型必须一致；
- 同一批次内目标地址可互换、可复用同批释放出来的地址；
- 迁移后的最终地址集合不得冲突（目标仍被未迁移资源占用 -> 整批拒绝）；
- 迁移保留资源 ID 与 outputs，并同步改写 instances[].dependencies 中的地址；
- serial 自增、lineage 保留，符合 Terraform 状态演进惯例。
"""
from __future__ import annotations

import copy
import hashlib
import json
import re
from dataclasses import dataclass

__all__ = [
    "Address",
    "MigrationError",
    "parse_address",
    "resource_address",
    "state_digest",
    "validate_state",
    "plan_moves",
    "apply_moves",
]

_MODULE_SEG = r"module\.[A-Za-z0-9_-]+"
_ADDR_RE = re.compile(
    rf"^(?P<module>(?:{_MODULE_SEG}\.)*)(?P<type>[A-Za-z0-9_]+)\.(?P<name>[A-Za-z0-9_-]+)$"
)


class MigrationError(Exception):
    """地址迁移校验/执行错误。errors 为面向用户的中文错误列表（整批拒绝）。"""

    def __init__(self, errors):
        self.errors = [str(e) for e in errors]
        super().__init__("; ".join(self.errors))


@dataclass(frozen=True)
class Address:
    """无实例下标的资源地址：可选模块路径 + 类型 + 名称。"""

    module: str | None  # 例如 "module.a.module.b"；根模块为 None
    type: str
    name: str

    def __str__(self) -> str:
        prefix = f"{self.module}." if self.module else ""
        return f"{prefix}{self.type}.{self.name}"


def parse_address(raw, *, field="地址"):
    """解析资源地址；拒绝实例下标与非法格式。成功返回 Address，失败抛 MigrationError。"""
    if not isinstance(raw, str) or not raw.strip():
        raise MigrationError([f"{field}不能为空"])
    text = raw.strip()
    if any(ch in text for ch in "[]\"'"):
        raise MigrationError(
            [f"{field} {text!r} 含实例下标或引号，仅支持无下标的整体资源地址"]
        )
    m = _ADDR_RE.match(text)
    if not m:
        raise MigrationError(
            [f"{field} {text!r} 不是合法的资源地址（形如 [module.x.]type.name）"]
        )
    module = m.group("module") or ""
    module = module[:-1] if module.endswith(".") else module
    return Address(module=module or None, type=m.group("type"), name=m.group("name"))


def resource_address(res) -> str:
    """由 state 中的 resource 对象还原完整地址字符串。"""
    module = res.get("module")
    prefix = f"{module}." if module else ""
    if res.get("mode") == "data":
        return f"{prefix}data.{res.get('type')}.{res.get('name')}"
    return f"{prefix}{res.get('type')}.{res.get('name')}"


def state_digest(state) -> str:
    """状态的稳定摘要，用于"预览后状态是否被换入"的一致性校验。"""
    blob = json.dumps(state, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def validate_state(state):
    """校验载入的对象是 Terraform v4 状态。返回错误列表（空列表为通过）。"""
    if not isinstance(state, dict):
        return ["状态必须是 JSON 对象"]
    errors = []
    if state.get("version") != 4:
        errors.append(
            f"仅支持 Terraform state v4（当前 version={state.get('version')!r}）"
        )
    resources = state.get("resources")
    if resources is not None and not isinstance(resources, list):
        errors.append("resources 字段必须是数组")
    return errors


def _index_resources(state):
    """地址字符串 -> resource 对象（含 managed 与 data）。"""
    out = {}
    for res in state.get("resources", []) or []:
        out[resource_address(res)] = res
    return out


def plan_moves(state, moves):
    """校验一批地址迁移并生成执行计划；任何一条不合法即整批拒绝（抛 MigrationError）。

    moves: [{"from": "terraform_data.a", "to": "module.m.terraform_data.a"}, ...]
    返回计划 dict（含依赖改写预览与最终地址集合）。
    """
    errors = validate_state(state)
    if errors:
        raise MigrationError(errors)
    if not isinstance(moves, list) or not moves:
        raise MigrationError(["迁移批次为空"])

    resources = state.get("resources", []) or []
    by_addr = _index_resources(state)

    parsed = []  # (src_str, src_addr, dst_str, dst_addr, resource)
    seen_sources = set()
    for i, mv in enumerate(moves, 1):
        if not isinstance(mv, dict):
            errors.append(f'第{i}条：格式错误，应为 {{"from": "...", "to": "..."}}')
            continue
        try:
            src = parse_address(mv.get("from"), field=f"第{i}条源地址")
            dst = parse_address(mv.get("to"), field=f"第{i}条目标地址")
        except MigrationError as exc:
            errors.extend(exc.errors)
            continue
        src_s, dst_s = str(src), str(dst)
        if src_s == dst_s:
            errors.append(f"第{i}条：源地址与目标地址相同（{src_s}）")
            continue
        if src_s in seen_sources:
            errors.append(f"第{i}条：源地址 {src_s} 在批次中重复")
            continue
        seen_sources.add(src_s)
        res = by_addr.get(src_s)
        if res is None:
            errors.append(f"第{i}条：源地址 {src_s} 在状态中不存在")
            continue
        if res.get("mode") != "managed":
            errors.append(
                f"第{i}条：{src_s} 是 data 源，仅支持受管（managed）资源迁移"
            )
            continue
        if res.get("type") != dst.type:
            errors.append(
                f"第{i}条：类型不一致，{src_s} 是 {res.get('type')}，目标是 {dst.type}"
            )
            continue
        parsed.append((src_s, src, dst_s, dst, res))

    if errors:
        raise MigrationError(errors)

    move_map = {src_s: dst_s for src_s, _, dst_s, _, _ in parsed}

    # 终态地址冲突检查：迁移后所有资源（含 data 源）的地址必须唯一。
    # 同批移走的地址自动释放，因此"互换"与"复用"天然可行；
    # 目标仍被未迁移资源占用、或两个源指向同一目标，都会在这里产生冲突。
    final_addrs = {}
    collisions = []
    for res in resources:
        old = resource_address(res)
        new = move_map.get(old, old)
        if new in final_addrs:
            collisions.append(
                f"目标地址 {new} 冲突：{old} 与 {final_addrs[new]} 迁移后占用同一地址"
            )
        else:
            final_addrs[new] = old
    if collisions:
        raise MigrationError(collisions)

    # 依赖改写预览：instances[].dependencies 中精确匹配到源地址的条目
    dep_rewrites = []
    for res in resources:
        res_addr = resource_address(res)
        for inst in res.get("instances", []) or []:
            for dep in inst.get("dependencies", []) or []:
                if dep in move_map:
                    dep_rewrites.append(
                        {"resource": res_addr, "from": dep, "to": move_map[dep]}
                    )

    sources = set(move_map)
    plan_entries = []
    for src_s, src, dst_s, dst, res in parsed:
        if dst_s in by_addr:
            target_status = "同批释放" if dst_s in sources else "被占用"
        else:
            target_status = "空闲"
        plan_entries.append(
            {
                "from": src_s,
                "to": dst_s,
                "type": res.get("type"),
                "instances": len(res.get("instances", []) or []),
                "module_from": src.module,
                "module_to": dst.module,
                "target_status": target_status,
            }
        )

    return {
        "moves": plan_entries,
        "move_map": move_map,
        "dependency_rewrites": dep_rewrites,
        "final_addresses": sorted(final_addrs),
        "state_digest": state_digest(state),
    }


def apply_moves(state, moves):
    """校验并应用迁移。返回 (new_state, stats)；不修改入参。失败抛 MigrationError。"""
    plan = plan_moves(state, moves)  # 复核；失败则整批拒绝
    move_map = plan["move_map"]

    new_state = copy.deepcopy(state)

    # 1) 改地址：module / name（type 已校验一致）
    for res in new_state.get("resources", []) or []:
        old = resource_address(res)
        if old in move_map:
            dst = parse_address(move_map[old])
            if dst.module:
                res["module"] = dst.module
            else:
                res.pop("module", None)
            res["name"] = dst.name

    # 2) 改依赖：instances[].dependencies 中的地址一并改对
    dep_rewrite_count = 0
    for res in new_state.get("resources", []) or []:
        for inst in res.get("instances", []) or []:
            deps = inst.get("dependencies")
            if not isinstance(deps, list):
                continue
            new_deps = []
            for dep in deps:
                nd = move_map.get(dep, dep)
                if nd != dep:
                    dep_rewrite_count += 1
                new_deps.append(nd)
            inst["dependencies"] = new_deps

    # 3) 状态元数据：serial 自增，lineage / outputs / 资源属性（含 ID）原样保留
    new_state["serial"] = int(new_state.get("serial", 0) or 0) + 1

    stats = {
        "moved": len(plan["moves"]),
        "dependency_rewrites": dep_rewrite_count,
        "serial": new_state["serial"],
    }
    return new_state, stats
