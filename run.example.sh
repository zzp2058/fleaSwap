#!/usr/bin/env bash
set -euo pipefail

cd -- "$(dirname -- "${BASH_SOURCE[0]}")"

if [[ -z "${FEISHU_APP_SECRET:-}" ]]; then
    read -rsp '请输入 FEISHU_APP_SECRET：' FEISHU_APP_SECRET
    echo
    export FEISHU_APP_SECRET
fi

exec "$HOME/miniconda3/envs/flea/bin/python" -m app.main
