#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

VENV="${ROOT}/.venv-ci"
OVERLAYS=(dev qa stage prod)

bash -n create_project.sh infra/terraform/deploy.sh infra/terraform/destroy.sh scripts/ci-local.sh
python3 -m unittest discover -s tests -v

if ! command -v terraform >/dev/null 2>&1; then
  echo "error: terraform must be on PATH (install from https://developer.hashicorp.com/terraform/install)" >&2
  exit 1
fi

if ! command -v kubectl >/dev/null 2>&1; then
  echo "error: kubectl must be on PATH for 'kubectl kustomize' (install from https://kubernetes.io/docs/tasks/tools/)" >&2
  exit 1
fi

if command -v kubeconform >/dev/null 2>&1; then
  KUBECONFORM=(kubeconform)
elif command -v go >/dev/null 2>&1; then
  KUBECONFORM=(go run github.com/yannh/kubeconform/cmd/kubeconform@v0.8.0)
else
  echo "error: kubeconform (or go, to run it) must be on PATH (install from https://github.com/yannh/kubeconform/releases)" >&2
  exit 1
fi

python3 -m venv "${VENV}"
# pip goes first so the audit tools and service requirements install with the pinned resolver.
"${VENV}/bin/python" -m pip install --disable-pip-version-check --upgrade pip==26.2.1
"${VENV}/bin/python" -m pip install --disable-pip-version-check pip-audit==2.10.1 ruff==0.14.3
"${VENV}/bin/python" -m pip install --disable-pip-version-check \
  --requirement services/kafka_ingest/requirements.txt \
  --requirement services/ksqdb_connector/requirements.txt \
  --requirement services/python_stream_processor/requirements.txt
"${VENV}/bin/python" -c "import fastapi, kafka, requests, uvicorn"
"${VENV}/bin/pip-audit" --requirement services/kafka_ingest/requirements.txt
"${VENV}/bin/pip-audit" --requirement services/ksqdb_connector/requirements.txt
"${VENV}/bin/pip-audit" --requirement services/python_stream_processor/requirements.txt
# The per-file audits miss pip itself and the audit tooling; this covers the whole venv.
"${VENV}/bin/pip-audit"

terraform -chdir=infra/terraform fmt -check
terraform -chdir=infra/terraform init -backend=false -input=false
terraform -chdir=infra/terraform validate

# Render every overlay offline from a scratch copy so the checked-in templates stay untouched.
RENDER_DIR="$(mktemp -d)"
trap 'rm -rf "${RENDER_DIR}"' EXIT
cp -R infra services "${RENDER_DIR}/"
# terraform init above leaves third-party modules here whose own {{ }} templates are not ours.
rm -rf "${RENDER_DIR}/infra/terraform/.terraform"

python3 - "${RENDER_DIR}" <<'PY'
import re
import sys
from pathlib import Path

image = re.compile(r"\{\{ *([A-Z0-9_]+)_IMAGE *\}\}")
other = re.compile(r"\{\{ *([A-Z0-9_]+) *\}\}")
for path in Path(sys.argv[1]).rglob("*"):
    if not path.is_file():
        continue
    try:
        text = path.read_text()
    except UnicodeDecodeError:
        continue
    filled = image.sub(lambda m: "registry.example.com/" + m.group(1).lower(), text)
    filled = other.sub(lambda m: "example-" + m.group(1).lower(), filled)
    if filled != text:
        path.write_text(filled)
PY

if grep -rnI '{{' "${RENDER_DIR}/infra" "${RENDER_DIR}/services"; then
  echo "error: unfilled {{ }} placeholders remain after substitution" >&2
  exit 1
fi

for overlay in "${OVERLAYS[@]}"; do
  rendered="${RENDER_DIR}/${overlay}.yaml"
  kubectl kustomize "${RENDER_DIR}/infra/k8s/overlays/${overlay}" > "${rendered}"
  "${KUBECONFORM[@]}" -strict -ignore-missing-schemas -summary "${rendered}"
done
