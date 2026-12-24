#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VENV="${ROOT}/.venv-ci"
OVERLAYS=(dev qa stage prod)

check_shell_syntax() {
  bash -n create_project.sh infra/terraform/deploy.sh infra/terraform/destroy.sh scripts/ci-local.sh
}

run_unit_tests() {
  python3 -m unittest discover -s tests -v
}

require_tools() {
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
}

create_venv() {
  python3 -m venv "${VENV}"
  # pip goes first so the audit tools and service requirements install with the pinned resolver.
  "${VENV}/bin/python" -m pip install --disable-pip-version-check --upgrade pip==26.2.1
  "${VENV}/bin/python" -m pip install --disable-pip-version-check pip-audit==2.10.1 ruff==0.14.3
  "${VENV}/bin/python" -m pip install --disable-pip-version-check \
    --requirement services/kafka_ingest/requirements.txt \
    --requirement services/ksqdb_connector/requirements.txt \
    --requirement services/python_stream_processor/requirements.txt
  "${VENV}/bin/python" -c "import fastapi, kafka, requests, uvicorn"
}

lint_python() {
  "${VENV}/bin/ruff" check services infra/airflow tests
}

audit_dependencies() {
  "${VENV}/bin/pip-audit" --requirement services/kafka_ingest/requirements.txt
  "${VENV}/bin/pip-audit" --requirement services/ksqdb_connector/requirements.txt
  "${VENV}/bin/pip-audit" --requirement services/python_stream_processor/requirements.txt
  # The per-file audits miss pip itself and the audit tooling; this covers the whole venv.
  "${VENV}/bin/pip-audit"
}

validate_terraform() {
  terraform -chdir=infra/terraform fmt -check
  terraform -chdir=infra/terraform init -backend=false -input=false
  terraform -chdir=infra/terraform validate
}

# Copies infra and services into $1 and fills every {{ }} placeholder there, so the
# checked-in templates stay untouched.
fill_placeholders() {
  local render_dir="$1"
  cp -R infra services "${render_dir}/"
  # terraform init leaves third-party modules here whose own {{ }} templates are not ours.
  rm -rf "${render_dir}/infra/terraform/.terraform"

  python3 - "${render_dir}" <<'PY'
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

  if grep -rnI '{{' "${render_dir}/infra" "${render_dir}/services"; then
    echo "error: unfilled {{ }} placeholders remain after substitution" >&2
    exit 1
  fi
}

render_overlays() {
  local render_dir="$1" overlay rendered warnings
  for overlay in "${OVERLAYS[@]}"; do
    rendered="${render_dir}/${overlay}.yaml"
    warnings="${render_dir}/${overlay}.stderr"
    if ! kubectl kustomize "${render_dir}/infra/k8s/overlays/${overlay}" >"${rendered}" 2>"${warnings}"; then
      cat "${warnings}" >&2
      echo "error: kubectl kustomize failed for the ${overlay} overlay" >&2
      exit 1
    fi
    # Kustomize still renders and exits 0 on deprecated fields, so any stderr output
    # is the only signal that an overlay drifted back to a deprecated shape (issue #42).
    if [[ -s "${warnings}" ]]; then
      cat "${warnings}" >&2
      echo "error: kubectl kustomize wrote to stderr for the ${overlay} overlay; it must render without warnings" >&2
      exit 1
    fi
    "${KUBECONFORM[@]}" -strict -ignore-missing-schemas -summary "${rendered}"
  done
}

main() {
  cd "${ROOT}"
  check_shell_syntax
  run_unit_tests
  require_tools
  create_venv
  lint_python
  audit_dependencies
  validate_terraform

  RENDER_DIR="$(mktemp -d)"
  trap 'rm -rf "${RENDER_DIR}"' EXIT
  fill_placeholders "${RENDER_DIR}"
  render_overlays "${RENDER_DIR}"
}

# Sourcing the script only defines the steps, so the tests can run one step at a time.
if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  main "$@"
fi
