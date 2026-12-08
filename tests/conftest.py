import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "app"))


@pytest.fixture()
def sample_state():
    """一份带依赖、data 源、模块资源与多实例资源的 v4 状态。"""
    return {
        "version": 4,
        "terraform_version": "1.9.8",
        "serial": 7,
        "lineage": "11111111-2222-3333-4444-555555555555",
        "outputs": {
            "web_id": {"value": "id-web", "type": "string"},
            "db_id": {"value": "id-db", "type": "string"},
        },
        "resources": [
            {
                "mode": "managed",
                "type": "terraform_data",
                "name": "web",
                "provider": 'provider["terraform.io/builtin/terraform"]',
                "instances": [
                    {
                        "schema_version": 0,
                        "attributes": {
                            "id": "id-web",
                            "input": "web-v1",
                            "output": "web-v1",
                        },
                    }
                ],
            },
            {
                "mode": "managed",
                "type": "terraform_data",
                "name": "db",
                "provider": 'provider["terraform.io/builtin/terraform"]',
                "instances": [
                    {
                        "schema_version": 0,
                        "attributes": {"id": "id-db", "input": "db-v1"},
                        "dependencies": ["terraform_data.web"],
                    }
                ],
            },
            {
                "mode": "managed",
                "type": "terraform_data",
                "name": "legacy",
                "provider": 'provider["terraform.io/builtin/terraform"]',
                "instances": [
                    {"schema_version": 0, "attributes": {"id": "id-legacy"}}
                ],
            },
            {
                "mode": "data",
                "type": "terraform_data",
                "name": "cfg",
                "provider": 'provider["terraform.io/builtin/terraform"]',
                "instances": [
                    {"schema_version": 0, "attributes": {"id": "id-cfg"}}
                ],
            },
            {
                "module": "module.old",
                "mode": "managed",
                "type": "terraform_data",
                "name": "pool",
                "provider": 'provider["terraform.io/builtin/terraform"]',
                "instances": [
                    {
                        "index_key": "a",
                        "schema_version": 0,
                        "attributes": {"id": "id-pool-a"},
                    },
                    {
                        "index_key": "b",
                        "schema_version": 0,
                        "attributes": {"id": "id-pool-b"},
                    },
                ],
            },
        ],
    }
