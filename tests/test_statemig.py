"""statemig 核心逻辑单元测试。"""
import pytest
from statemig import (
    MigrationError,
    apply_moves,
    parse_address,
    plan_moves,
    resource_address,
    state_digest,
)


def mv(frm, to):
    return {"from": frm, "to": to}


def addrs(state):
    return sorted(resource_address(r) for r in state["resources"])


# ---------- 地址解析 ----------

def test_parse_root_and_module_addresses():
    a = parse_address("terraform_data.web")
    assert (a.module, a.type, a.name) == (None, "terraform_data", "web")
    b = parse_address("module.a.module.b.terraform_data.web")
    assert b.module == "module.a.module.b"
    assert str(b) == "module.a.module.b.terraform_data.web"


@pytest.mark.parametrize(
    "bad",
    [
        "terraform_data.web[0]",                 # 资源实例下标
        'terraform_data.web["a"]',               # for_each 下标
        "module.pool[0].terraform_data.web",     # 模块实例下标
        "terraform_data.web.extra",              # 段数过多
        "terraform_data",                        # 段数不足
        "",                                      # 空
        "data.terraform_data.cfg",               # data 源写法不允许作为迁移地址
    ],
)
def test_parse_rejects_index_and_malformed(bad):
    with pytest.raises(MigrationError):
        parse_address(bad)


# ---------- 校验 ----------

def test_move_into_module_and_rename_ok(sample_state):
    plan = plan_moves(
        sample_state,
        [
            mv("terraform_data.web", "module.platform.terraform_data.web"),
            mv("terraform_data.legacy", "terraform_data.settings"),
        ],
    )
    assert [m["to"] for m in plan["moves"]] == [
        "module.platform.terraform_data.web",
        "terraform_data.settings",
    ]
    # db 依赖 terraform_data.web，应被预览到改写
    assert plan["dependency_rewrites"] == [
        {
            "resource": "terraform_data.db",
            "from": "terraform_data.web",
            "to": "module.platform.terraform_data.web",
        }
    ]


def test_swap_addresses_in_one_batch_ok(sample_state):
    plan = plan_moves(
        sample_state,
        [mv("terraform_data.web", "terraform_data.db"),
         mv("terraform_data.db", "terraform_data.web")],
    )
    statuses = {m["to"]: m["target_status"] for m in plan["moves"]}
    assert statuses == {
        "terraform_data.db": "同批释放",
        "terraform_data.web": "同批释放",
    }


def test_reuse_address_freed_in_same_batch_ok(sample_state):
    # web 挪进模块后，legacy 复用空出来的 terraform_data.web
    plan = plan_moves(
        sample_state,
        [mv("terraform_data.web", "module.platform.terraform_data.web"),
         mv("terraform_data.legacy", "terraform_data.web")],
    )
    assert all(m["target_status"] == "同批释放" for m in plan["moves"] if m["to"] == "terraform_data.web")


def test_target_occupied_by_unmoved_resource_rejected(sample_state):
    with pytest.raises(MigrationError) as exc:
        plan_moves(sample_state, [mv("terraform_data.web", "terraform_data.db")])
    assert any("冲突" in e and "terraform_data.db" in e for e in exc.value.errors)


def test_two_sources_to_same_target_rejected(sample_state):
    with pytest.raises(MigrationError) as exc:
        plan_moves(
            sample_state,
            [mv("terraform_data.web", "module.m.terraform_data.x"),
             mv("terraform_data.db", "module.m.terraform_data.x")],
        )
    assert any("冲突" in e for e in exc.value.errors)


def test_type_mismatch_rejected(sample_state):
    with pytest.raises(MigrationError) as exc:
        plan_moves(sample_state, [mv("terraform_data.web", "null_resource.web")])
    assert any("类型不一致" in e for e in exc.value.errors)


def test_missing_source_rejected(sample_state):
    with pytest.raises(MigrationError) as exc:
        plan_moves(sample_state, [mv("terraform_data.nope", "terraform_data.x")])
    assert any("不存在" in e for e in exc.value.errors)


def test_data_source_as_source_rejected(sample_state):
    with pytest.raises(MigrationError) as exc:
        # 注意：data 源在状态里的地址是 data.terraform_data.cfg，
        # 用户即使绕过地址格式校验也匹配不到 managed 资源
        plan_moves(sample_state, [mv("terraform_data.cfg", "terraform_data.cfg2")])
    assert any("不存在" in e or "data" in e for e in exc.value.errors)


def test_same_from_and_to_rejected(sample_state):
    with pytest.raises(MigrationError) as exc:
        plan_moves(sample_state, [mv("terraform_data.web", "terraform_data.web")])
    assert any("相同" in e for e in exc.value.errors)


def test_duplicate_source_rejected(sample_state):
    with pytest.raises(MigrationError) as exc:
        plan_moves(
            sample_state,
            [mv("terraform_data.web", "module.m.terraform_data.a"),
             mv("terraform_data.web", "module.m.terraform_data.b")],
        )
    assert any("重复" in e for e in exc.value.errors)


def test_empty_batch_rejected(sample_state):
    with pytest.raises(MigrationError):
        plan_moves(sample_state, [])


def test_malformed_move_entry_rejected(sample_state):
    with pytest.raises(MigrationError) as exc:
        plan_moves(sample_state, ["not-a-dict", None])
    assert any("格式错误" in e for e in exc.value.errors)


def test_non_v4_state_rejected(sample_state):
    sample_state["version"] = 3
    with pytest.raises(MigrationError) as exc:
        plan_moves(sample_state, [mv("terraform_data.web", "terraform_data.x")])
    assert any("v4" in e for e in exc.value.errors)


# ---------- 应用 ----------

def test_apply_moves_addresses_and_rewrites_dependencies(sample_state):
    before_digest = state_digest(sample_state)
    new_state, stats = apply_moves(
        sample_state,
        [
            mv("terraform_data.web", "module.platform.terraform_data.web"),
            mv("terraform_data.db", "module.platform.terraform_data.db"),
            mv("terraform_data.legacy", "terraform_data.settings"),
        ],
    )
    assert stats["moved"] == 3
    assert stats["dependency_rewrites"] == 1
    assert stats["serial"] == 8  # 7 + 1
    # 原状态不被修改
    assert state_digest(sample_state) == before_digest
    # 地址已改
    assert "module.platform.terraform_data.web" in addrs(new_state)
    assert "module.platform.terraform_data.db" in addrs(new_state)
    assert "terraform_data.settings" in addrs(new_state)
    assert "terraform_data.web" not in addrs(new_state)
    # 资源 ID 保留
    ids = {
        resource_address(r): [i["attributes"]["id"] for i in r["instances"]]
        for r in new_state["resources"]
        if r["mode"] == "managed"
    }
    assert ids["module.platform.terraform_data.web"] == ["id-web"]
    assert ids["module.platform.terraform_data.db"] == ["id-db"]
    assert ids["terraform_data.settings"] == ["id-legacy"]
    # 依赖地址已改对
    db = next(
        r for r in new_state["resources"]
        if resource_address(r) == "module.platform.terraform_data.db"
    )
    assert db["instances"][0]["dependencies"] == ["module.platform.terraform_data.web"]
    # 输出与 lineage 保留
    assert new_state["outputs"] == sample_state["outputs"]
    assert new_state["lineage"] == sample_state["lineage"]
    # module 字段正确设置/清除
    web = next(
        r for r in new_state["resources"]
        if resource_address(r) == "module.platform.terraform_data.web"
    )
    assert web["module"] == "module.platform"
    settings = next(
        r for r in new_state["resources"]
        if resource_address(r) == "terraform_data.settings"
    )
    assert "module" not in settings


def test_apply_swap_keeps_all_instances(sample_state):
    # 多实例（for_each）资源整体迁移，所有实例随地址一起走
    new_state, _ = apply_moves(
        sample_state,
        [mv("module.old.terraform_data.pool", "module.new.terraform_data.pool")],
    )
    pool = next(
        r for r in new_state["resources"]
        if resource_address(r) == "module.new.terraform_data.pool"
    )
    assert sorted(i["index_key"] for i in pool["instances"]) == ["a", "b"]
    assert sorted(i["attributes"]["id"] for i in pool["instances"]) == [
        "id-pool-a",
        "id-pool-b",
    ]
