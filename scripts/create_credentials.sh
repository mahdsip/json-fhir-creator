#!/usr/bin/env bash
# Creates an access key for the salud-fhir IAM user and stores it as a profile in
# ~/.aws/credentials (mode 600).  The secret is piped, never printed nor passed as
# a command-line argument, and never lands in Terraform state or the repository.
#
# Usage: AWS_PROFILE=<admin-profile> scripts/create_credentials.sh [user-name] [profile-name]
set -euo pipefail
USER_NAME="${1:-salud-fhir-extractor}"
PROFILE="${2:-salud-fhir}"
CREDS_FILE="${AWS_SHARED_CREDENTIALS_FILE:-$HOME/.aws/credentials}"
HERE="$(cd "$(dirname "$0")" && pwd)"

if [ -f "$CREDS_FILE" ] && grep -q "^\[${PROFILE}\]" "$CREDS_FILE"; then
  echo "El perfil [${PROFILE}] ya existe en ${CREDS_FILE}; no lo sobrescribo." >&2
  exit 1
fi
mkdir -p "$(dirname "$CREDS_FILE")" && chmod 700 "$(dirname "$CREDS_FILE")"
# Check the writer before creating the key: a broken writer would lose the secret.
python3 -m py_compile "$HERE/write_credentials.py"
aws iam create-access-key --user-name "$USER_NAME" --output json | python3 "$HERE/write_credentials.py" "$CREDS_FILE" "$PROFILE"
