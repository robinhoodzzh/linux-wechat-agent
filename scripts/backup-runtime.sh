#!/usr/bin/env bash
# Pack WeChatAgent + DM Agent runtime for offline restore.
# Usage: bash scripts/backup-runtime.sh [output_dir]
set -euo pipefail

OUT_DIR="${1:-$HOME/wechat-agent-backup}"
STAMP="$(date +%Y%m%d-%H%M%S)"
NAME="wechat-agent-runtime-${STAMP}"
STAGE="$(mktemp -d)/${NAME}"
ROOT_MAIN="${WECHAT_AGENT_ROOT:-/opt/linux-wechat-agent}"
ROOT_DM="${DM_AGENT_ROOT:-/opt/dm-agent}"

mkdir -p "${OUT_DIR}" "${STAGE}"

copy_if_exists() {
  local src="$1"
  local dst="$2"
  if [[ -e "${src}" ]]; then
    mkdir -p "$(dirname "${dst}")"
    cp -a "${src}" "${dst}"
    echo "OK  ${src}"
  else
    echo "SKIP ${src}"
  fi
}

echo "== packing into ${STAGE} =="

# Main project config / env / console / keys
copy_if_exists "${ROOT_MAIN}/.env" "${STAGE}/opt/linux-wechat-agent/.env"
copy_if_exists "${ROOT_MAIN}/config" "${STAGE}/opt/linux-wechat-agent/config"
copy_if_exists "${ROOT_MAIN}/runtime/agent-console" "${STAGE}/opt/linux-wechat-agent/runtime/agent-console"
copy_if_exists "${ROOT_MAIN}/runtime/wechat-decrypt/keys" "${STAGE}/opt/linux-wechat-agent/runtime/wechat-decrypt/keys"
copy_if_exists "${ROOT_MAIN}/runtime/wechat-decrypt/config.json" "${STAGE}/opt/linux-wechat-agent/runtime/wechat-decrypt/config.json"
copy_if_exists "${ROOT_MAIN}/runtime/wechat-decrypt/sync_state.json" "${STAGE}/opt/linux-wechat-agent/runtime/wechat-decrypt/sync_state.json"
copy_if_exists "${ROOT_MAIN}/agent_console/wechat_controller.py" "${STAGE}/opt/linux-wechat-agent/agent_console/wechat_controller.py"

# Optional but helpful for faster restore
if [[ "${BACKUP_INCLUDE_DECRYPTED:-1}" == "1" ]]; then
  copy_if_exists "${ROOT_MAIN}/runtime/wechat-decrypt/decrypted" "${STAGE}/opt/linux-wechat-agent/runtime/wechat-decrypt/decrypted"
fi

# DM agent
copy_if_exists "${ROOT_DM}/docker-compose.yml" "${STAGE}/opt/dm-agent/docker-compose.yml"
copy_if_exists "${ROOT_DM}/.env" "${STAGE}/opt/dm-agent/.env"
copy_if_exists "${ROOT_DM}/runtime" "${STAGE}/opt/dm-agent/runtime"
# Keep a code snapshot too (small) so restore does not depend only on git checkout timing
if [[ -d "${ROOT_DM}" ]]; then
  mkdir -p "${STAGE}/opt/dm-agent"
  rsync -a --delete \
    --exclude 'runtime/' \
    --exclude '__pycache__/' \
    --exclude '*.pyc' \
    "${ROOT_DM}/" "${STAGE}/opt/dm-agent/" || true
fi

# Manifest
{
  echo "stamp=${STAMP}"
  echo "host=$(hostname)"
  echo "date=$(date -Iseconds)"
  echo "root_main=${ROOT_MAIN}"
  echo "root_dm=${ROOT_DM}"
  docker ps --format '{{.Names}} {{.Image}} {{.Status}}' 2>/dev/null || true
} > "${STAGE}/MANIFEST.txt"

TGZ="${OUT_DIR}/${NAME}.tgz"
tar -C "$(dirname "${STAGE}")" -czf "${TGZ}" "$(basename "${STAGE}")"
( cd "${OUT_DIR}" && sha256sum "$(basename "${TGZ}")" > "${NAME}.sha256" )

rm -rf "$(dirname "${STAGE}")"
echo
echo "Wrote:"
echo "  ${TGZ}"
echo "  ${OUT_DIR}/${NAME}.sha256"
echo
echo "Restore example:"
echo "  tar -xzf ${TGZ} -C /"
echo "  # then docker compose up in ${ROOT_MAIN} and ${ROOT_DM}"
