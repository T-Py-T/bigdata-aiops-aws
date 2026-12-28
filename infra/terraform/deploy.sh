#!/bin/bash
set -euo pipefail

usage() {
  echo "Usage: $0 [deploy|destroy]" >&2
}

if [ "$#" -ne 1 ]; then
  usage
  exit 1
fi

command="$1"

case "$command" in
  deploy | destroy) ;;
  *)
    echo "Unknown command: $command" >&2
    usage
    exit 1
    ;;
esac

terraform_directory="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

terraform -chdir="$terraform_directory" init

if [ "$command" = "deploy" ]; then
  echo "Planning deployment..."
  terraform -chdir="$terraform_directory" plan -out=tfplan
  echo "Applying plan..."
  terraform -chdir="$terraform_directory" apply -auto-approve tfplan
else
  echo "Destroying infrastructure..."
  terraform -chdir="$terraform_directory" destroy -auto-approve
fi
