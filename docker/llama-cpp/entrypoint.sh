#!/usr/bin/env bash
set -euo pipefail

profile_file="${LLM_LAB_PROFILE_FILE:-/opt/llm-lab/profile.json}"
[[ -r "${profile_file}" ]] || { echo "ERROR: perfil no legible: ${profile_file}" >&2; exit 2; }

profile_id="$(jq -r '.id' "${profile_file}")"
# `modelDirectory` permite que varios perfiles compartan el GGUF base (p. ej. con LoRA distintos).
model_dir="/models/$(jq -r '.modelDirectory // .id' "${profile_file}")"
mkdir -p "${model_dir}"

# Un artefacto declara `file` + `sha256` o una lista `files` (GGUF dividido).
# Se descargan todos los archivos al mismo directorio y se imprime la ruta del
# primero, que es el que recibe llama.cpp; las demás partes las abre solo.
download_artifact() {
  local selector="$1"
  local repository revision entries file checksum primary=""
  repository="$(jq -r "${selector}.repository" "${profile_file}")"
  revision="$(jq -r "${selector}.revision // \"main\"" "${profile_file}")"
  entries="$(jq -r "${selector} | (.files // [{file, sha256}])[] | [.file, (.sha256 // \"\")] | @tsv" "${profile_file}")"
  while IFS=$'\t' read -r file checksum; do
    download_file "${repository}" "${revision}" "${file}" "${checksum}"
    [[ -n "${primary}" ]] || primary="${model_dir}/$(basename "${file}")"
  done <<< "${entries}"
  printf '%s\n' "${primary}"
}

download_file() {
  local repository="$1" revision="$2" file="$3" checksum="$4"
  local destination temporary url
  destination="${model_dir}/$(basename "${file}")"
  temporary="${destination}.part"
  url="https://huggingface.co/${repository}/resolve/${revision}/${file}"
  if [[ ! -f "${destination}" ]]; then
    echo "Descargando ${repository}/${file} (${revision})..."
    curl_args=(--fail --location --retry 5 --retry-delay 2 --continue-at - --output "${temporary}")
    if [[ -n "${HF_TOKEN:-}" ]]; then curl_args+=(--header "Authorization: Bearer ${HF_TOKEN}"); fi
    curl "${curl_args[@]}" "${url}"
    mv "${temporary}" "${destination}"
  fi
  if [[ -n "${checksum}" ]]; then
    echo "${checksum}  ${destination}" | sha256sum --check --status \
      || { echo "ERROR: checksum inválido para ${destination}" >&2; exit 5; }
  fi
}

model_path="$(download_artifact '.model' | tail -n 1)"

args=(
  --host 0.0.0.0
  --port 8080
  --alias "${profile_id}"
  --ctx-size "$(jq -r '.server.contextSize' "${profile_file}")"
  --parallel "$(jq -r '.server.parallel' "${profile_file}")"
  --model "${model_path}"
)

if jq -e '.draftModel != null' "${profile_file}" >/dev/null; then
  draft_path="$(download_artifact '.draftModel' | tail -n 1)"
  args+=(--model-draft "${draft_path}")
fi

if jq -e '.multimodalProjector != null' "${profile_file}" >/dev/null; then
  mmproj_path="$(download_artifact '.multimodalProjector' | tail -n 1)"
  args+=(--mmproj "${mmproj_path}")
fi

if jq -e '.loraAdapter != null' "${profile_file}" >/dev/null; then
  lora_path="$(download_artifact '.loraAdapter' | tail -n 1)"
  lora_scale="$(jq -r '.loraAdapter.scale // ""' "${profile_file}")"
  if [[ -n "${lora_scale}" ]]; then
    args+=(--lora-scaled "${lora_path}:${lora_scale}")
  else
    args+=(--lora "${lora_path}")
  fi
fi

if [[ "${LLM_LAB_MODE:-serve}" == "pull" ]]; then
  echo "Artefactos preparados para ${profile_id}"
  exit 0
fi

if [[ -n "${LLM_LAB_API_KEY:-}" ]]; then
  args+=(--api-key "${LLM_LAB_API_KEY}")
fi

template_file="$(jq -r '.chatTemplate.file // ""' "${profile_file}")"
if [[ -n "${template_file}" ]]; then
  template_path="/opt/llm-lab/templates/${template_file}"
  [[ -r "${template_path}" ]] || { echo "ERROR: plantilla no legible: ${template_path}" >&2; exit 2; }
  args+=(--chat-template-file "${template_path}")
fi

while IFS= read -r arg; do args+=("${arg}"); done < <(jq -r '.server.arguments[]' "${profile_file}")

exec llama-server "${args[@]}"
