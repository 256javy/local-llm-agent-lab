# Papercuts

Problemas que frenaron el desarrollo en este repo y cómo se resolvieron. Agrega al final una línea `- YYYY-MM-DD · host · síntoma · fix`; si necesita detalle, líneas siguientes indentadas con dos espacios. Busca aquí con `grep -i` ante una falla rara de build, tests o CI.

- 2026-10-11 · local · `unittest` falla con `assertEqual(x, 5)` reportando `5 != 4`: `.pyc` obsoleto, porque el `.py` se editó en el mismo segundo y con el mismo tamaño (Python invalida por mtime en segundos + tamaño) · `touch` al `.py` o `PYTHONDONTWRITEBYTECODE=1`
- 2026-10-18 · local · un perfil gemma 31B IQ3_XXS con MTP abortaba en `pi-agent-bench` con `CUDA error: the launch timed out` (watchdog de la GPU compartida con el display, prompt de ~18K) · pendiente: probar con la GPU sin escritorio (X apagado) o con `--ubatch-size`/contexto menores; el perfil ya no está en `config/profiles/`
- 2026-12-03 · pop-os · `llm-lab stop`/`bench` fallan con «La VRAM no volvió al nivel previo» o «Detén el perfil activo» con un state viejo cuya línea base de VRAM no contaba contenedores de otros usuarios · `llm-lab start <perfil>` reescribe la línea base y luego `llm-lab stop` limpia el state
- 2026-12-04 · pop-os · Qwen4 35B-A3B decodifica a 5 t/s (0,4 con `--lazy-mode off`): con mmap, la tabla engram de 11,5 GB se relee del HDD en cada token · `--load-mode none` (carga en RAM, ~14 GB) → 68 t/s
