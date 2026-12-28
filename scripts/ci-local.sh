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

# pip-audit 2.10.1 builds --requirement scratch venvs via venv.EnvBuilder(with_pip=True), which
# defaults symlinks=False; copied python-build-standalone binaries (mise, uv) then fail to load
# libpython via @executable_path/../lib or $ORIGIN/../lib. A .pth hook is used instead of
# sitecustomize.py because Homebrew and Debian/Ubuntu ship a stdlib sitecustomize.py earlier on
# sys.path than the venv's site-packages.
enable_posix_venv_symlinks() {
  "${VENV}/bin/python" - <<'PY'
import sysconfig
from pathlib import Path

purelib = Path(sysconfig.get_path("purelib"))
(purelib / "_ci_venv_symlinks.py").write_text(
    """import inspect
import os
import venv

_init = venv.EnvBuilder.__init__
_signature = inspect.signature(_init)


def _init_with_posix_symlinks(self, *args, **kwargs):
    bound = _signature.bind_partial(self, *args, **kwargs)
    if os.name != "nt" and "symlinks" not in bound.arguments:
        kwargs["symlinks"] = True
    _init(self, *args, **kwargs)


if "symlinks" in _signature.parameters:
    venv.EnvBuilder.__init__ = _init_with_posix_symlinks
""",
    encoding="utf-8",
)
(purelib / "_ci_venv_symlinks.pth").write_text("import _ci_venv_symlinks\n", encoding="utf-8")
PY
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
  enable_posix_venv_symlinks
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
  # Local tool output (terraform init modules, service virtualenvs from the README demo,
  # bytecode caches) holds third-party {{ }} text that is not ours to fill.
  find "${render_dir}" -type d \( -name .terraform -o -name .venv -o -name __pycache__ \) \
    -prune -exec rm -rf {} +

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
