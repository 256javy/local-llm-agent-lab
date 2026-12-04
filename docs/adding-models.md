# Agregar modelos

1. Copia un perfil existente bajo `config/profiles/`.
2. Asigna un `id` único y estable.
3. Fija el repositorio y revisión del runtime.
4. Declara modelo, drafter opcional, contexto, argumentos y requisitos.
5. Ejecuta `./bin/llm-lab profiles`.
6. Ejecuta las pruebas unitarias.
7. Construye con `./bin/llm-lab pull <perfil>`.
8. Completa smoke, tool calling y benchmark antes de cambiar el estado.

Un perfil nuevo del adaptador `llama-cpp` no debe requerir cambios en Python.

## GGUF divididos

Si el repositorio publica el modelo en varias partes (`-00001-of-0000N.gguf`),
declara `files` en lugar de `file` y `sha256`. Cada parte lleva su propio
checksum; todas se descargan al mismo directorio y la primera se pasa a `-m`,
de modo que `llama-server`, `llama-bench` y `llama-perplexity` abren el resto
solos:

```json
"model": {
  "repository": "unsloth/Qwen4-35B-A3B-GGUF",
  "revision": "742bc191ff171a5678cc369d5d82436612426e23",
  "files": [
    {"file": "UD-IQ3_XXS/Qwen4-35B-A3B-UD-IQ3_XXS-00001-of-00002.gguf", "sha256": "5dd9…"},
    {"file": "UD-IQ3_XXS/Qwen4-35B-A3B-UD-IQ3_XXS-00002-of-00002.gguf", "sha256": "419b…"}
  ]
}
```

`files` sirve para cualquier artefacto (`model`, `draftModel`,
`multimodalProjector`). Las partes deben tener nombres de archivo distintos.

Un adaptador LoRA se declara con `loraAdapter`: un único GGUF (sin `files`) con
revisión, sha256 y una `scale` opcional. `llm-lab pull` y el entrypoint lo
descargan junto al modelo y `llama-server` lo recibe con `--lora` (o
`--lora-scaled ruta:escala` si hay `scale`); no se repite `--lora` en
`server.arguments`. Para reutilizar el GGUF base de otro perfil sin duplicarlo
en disco, `modelDirectory` apunta al directorio de ese perfil bajo `models/`:

```json
"modelDirectory": "inkling-2-mini-q3kxl",
"loraAdapter": {
  "repository": "harness-hub/Inkling-2-Mini-pi-adapted-GGUF",
  "file": "Inkling-2-Mini-pi-adapted-lora-F16.gguf",
  "revision": "610e917bb610be98cbfd0873ad1f28c56775cea5",
  "sha256": "cb4e…"
}
```

`llama-bench` no admite LoRA: `llm-lab bench` mide el base y lo deja anotado en
el manifest (`loraApplied: false`); `llm-lab kld` sí aplica el adaptador.
Los checksums y revisiones deben completarse antes de marcar un perfil estable.
