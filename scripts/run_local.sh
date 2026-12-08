#!/usr/bin/env bash
# 本地启动（不用 Docker 时的调试方式）。
# 依赖：pip install -r app/requirements.txt；terraform 在 PATH 或用 TERRAFORM_BIN 指定。
set -euo pipefail
cd "$(dirname "$0")/.."
export DATA_DIR="${DATA_DIR:-$PWD/data}"
export SEED_CONFIG_DIR="${SEED_CONFIG_DIR:-$PWD/sample/v1}"
export PLAN_CONFIG_DIR="${PLAN_CONFIG_DIR:-$PWD/sample/v2}"
export PORT="${PORT:-8080}"
cd app
exec python3 server.py
