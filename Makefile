.DEFAULT_GOAL := help

# Python 製のツール（pytest、cfn-lint）は uv のイメージの中で動かす。版は uv.lock で固定する。CI も同じイメージを使う
UV_IMAGE ?= ghcr.io/astral-sh/uv:0.10.2-python3.13-trixie-slim
# root で動くコンテナが、作業ツリーに Python のキャッシュや venv を残さないようにする（venv は /tmp に置く）
DOCKER_RUN := docker run --rm -e PYTHONDONTWRITEBYTECODE=1 -e UV_PROJECT_ENVIRONMENT=/tmp/venv -e UV_PYTHON_DOWNLOADS=never -v "$(CURDIR)":/work -w /work $(UV_IMAGE)

.PHONY: help test lint

help: ## ターゲットの一覧
	@awk 'BEGIN {FS = ":.*## "} /^[a-zA-Z_-]+:.*## / {printf "\033[36m%-30s\033[0m: %s\n", $$1, $$2}' $(MAKEFILE_LIST)

test: ## CIDR Allocator のテストを実行する
	$(DOCKER_RUN) uv run --locked python -m pytest -q -p no:cacheprovider tests

lint: ## CloudFormation テンプレートを cfn-lint で検査する
	$(DOCKER_RUN) uv run --locked cfn-lint cfn/*.yaml
