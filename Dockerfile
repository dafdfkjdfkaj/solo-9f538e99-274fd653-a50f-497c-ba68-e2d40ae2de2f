# syntax=docker/dockerfile:1
# Terraform 状态地址迁移工具：Flask + Terraform（terraform_data 内置提供者，运行期无需联网）
FROM python:3.12-slim

ARG TF_VERSION=1.9.8
ARG TARGETARCH=amd64

RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl \
 && rm -rf /var/lib/apt/lists/*

# 安装 Terraform（用镜像内 python 解压，免去 unzip 依赖）
RUN set -eux; \
    arch="${TARGETARCH}"; \
    curl -fsSL "https://releases.hashicorp.com/terraform/${TF_VERSION}/terraform_${TF_VERSION}_linux_${arch}.zip" -o /tmp/terraform.zip; \
    python -c "import zipfile; zipfile.ZipFile('/tmp/terraform.zip').extractall('/usr/local/bin')"; \
    rm /tmp/terraform.zip; \
    chmod +x /usr/local/bin/terraform; \
    terraform version

WORKDIR /srv/app
COPY app/requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ ./
COPY sample/ /srv/sample/

ENV PORT=8080 \
    DATA_DIR=/data \
    SEED_CONFIG_DIR=/srv/sample/v1 \
    PLAN_CONFIG_DIR=/srv/sample/v2 \
    TERRAFORM_BIN=/usr/local/bin/terraform \
    PYTHONUNBUFFERED=1

RUN useradd --system --uid 10001 --home /srv/app app \
 && mkdir -p /data \
 && chown -R app:app /data /srv/sample /srv/app \
 && chmod -R a-w /srv/sample/v2   # 验证目录只读：plan 只在隔离工作区写，原目录必须原样保留
USER app

EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
  CMD python -c "import os,urllib.request;urllib.request.urlopen('http://127.0.0.1:'+os.environ.get('PORT','8080')+'/api/health', timeout=3)"

CMD ["python", "server.py"]
