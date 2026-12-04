from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import pathlib
import re
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Iterator


class LabError(RuntimeError):
    def __init__(self, message: str, exit_code: int = 1):
        super().__init__(message)
        self.exit_code = exit_code


@dataclass(frozen=True)
class Settings:
    repo_dir: pathlib.Path
    host: str
    port: int
    data_dir: pathlib.Path
    archive_dir: pathlib.Path | None
    cuda_architectures: str
    default_profile: str
    api_key: str
    start_timeout: int
    stop_timeout: int
    data_mount: pathlib.Path | None = None

    @property
    def endpoint(self) -> str:
        return f"http://{self.host}:{self.port}/v1"

    @property
    def state_dir(self) -> pathlib.Path:
        base = pathlib.Path(os.environ.get("XDG_STATE_HOME", pathlib.Path.home() / ".local/state"))
        return base / "local-llm-agent-lab"

    @property
    def state_file(self) -> pathlib.Path:
        return self.state_dir / "state.json"

    @property
    def lock_file(self) -> pathlib.Path:
        return self.state_dir / "control.lock"


def parse_env_file(path: pathlib.Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.exists():
        return values
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


def load_settings(repo_dir: pathlib.Path) -> Settings:
    file_values = parse_env_file(repo_dir / ".env")

    def value(name: str, default: str) -> str:
        return os.environ.get(name, file_values.get(name, default))

    data_raw = value("LLM_LAB_DATA_DIR", "")
    data_dir = pathlib.Path(data_raw).expanduser() if data_raw else pathlib.Path(
        os.environ.get("XDG_DATA_HOME", pathlib.Path.home() / ".local/share")
    ) / "local-llm-agent-lab"
    archive_raw = value("LLM_LAB_ARCHIVE_DIR", "")
    archive_dir = pathlib.Path(archive_raw).expanduser().resolve() if archive_raw else None
    mount_raw = value("LLM_LAB_DATA_MOUNT", "")
    data_mount = pathlib.Path(mount_raw).expanduser().resolve() if mount_raw else None
    try:
        port = int(value("LLM_LAB_PORT", "18080"))
        start_timeout = int(value("LLM_LAB_START_TIMEOUT", "900"))
        stop_timeout = int(value("LLM_LAB_STOP_TIMEOUT", "60"))
    except ValueError as exc:
        raise LabError(f"Configuración numérica inválida: {exc}", 2) from exc
    if not 1 <= port <= 65535:
        raise LabError(f"Puerto fuera de rango: {port}", 2)
    return Settings(
        repo_dir=repo_dir,
        host=value("LLM_LAB_HOST", "127.0.0.1"),
        port=port,
        data_dir=data_dir.resolve(),
        archive_dir=archive_dir,
        cuda_architectures=value("LLM_LAB_CUDA_ARCHITECTURES", ""),
        default_profile=value("LLM_LAB_DEFAULT_PROFILE", "qwen-3.8-27b-iq3xxs-mtp"),
        api_key=value("LLM_LAB_API_KEY", ""),
        start_timeout=start_timeout,
        stop_timeout=stop_timeout,
        data_mount=data_mount,
    )


def data_mount_problem(settings: Settings) -> str | None:
    """Devuelve el motivo por el que dataDir incumple LLM_LAB_DATA_MOUNT, o None."""
    if settings.data_mount is None:
        return None
    if settings.data_mount != settings.data_dir and settings.data_mount not in settings.data_dir.parents:
        return f"{settings.data_dir} no está bajo LLM_LAB_DATA_MOUNT={settings.data_mount}"
    if not os.path.ismount(settings.data_mount):
        return f"{settings.data_mount} no está montado; los modelos caerían en otro disco"
    return None


def require_data_mount(settings: Settings) -> None:
    problem = data_mount_problem(settings)
    if problem:
        raise LabError(problem, 2)


def profile_files(repo_dir: pathlib.Path) -> list[pathlib.Path]:
    return sorted((repo_dir / "config/profiles").glob("*.json"))


def is_template_name(value: Any) -> bool:
    return isinstance(value, str) and value.endswith(".jinja") and value == pathlib.PurePath(value).name and not value.startswith(".")


PROFILE_ID_PATTERN = re.compile(r"[a-z0-9][a-z0-9.-]*")
ARTIFACT_KEYS = ("model", "draftModel", "multimodalProjector", "loraAdapter")
LORA_SERVER_FLAGS = ("--lora", "--lora-scaled")


def model_directory(profile: dict[str, Any]) -> str:
    """Subdirectorio de models/ con los artefactos del perfil; `modelDirectory` permite compartir un GGUF base."""
    return profile.get("modelDirectory") or profile["id"]


def lora_server_arguments(profile: dict[str, Any], directory: str) -> list[str]:
    """Flags de llama-server para `loraAdapter`, con la ruta del adaptador bajo `directory`."""
    adapter = profile.get("loraAdapter")
    if not adapter:
        return []
    path = f"{directory}/{pathlib.PurePath(adapter['file']).name}"
    if "scale" in adapter:
        return ["--lora-scaled", f"{path}:{adapter['scale']}"]
    return ["--lora", path]


def artifact_files(artifact: dict[str, Any]) -> list[dict[str, Any]]:
    """Archivos de un artefacto: `file` único o lista `files` (GGUF divididos); el primero es el que se carga."""
    if "files" in artifact:
        return list(artifact["files"])
    return [{"file": artifact["file"], "sha256": artifact.get("sha256")}]


def is_sha256(value: Any) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(char in "0123456789abcdefABCDEF" for char in value)


def validate_artifact(artifact: Any, artifact_name: str, source: str) -> list[str]:
    if not isinstance(artifact, dict):
        return [f"{source}: {artifact_name} debe ser un objeto"]
    errors: list[str] = []
    if not artifact.get("repository") or "/" not in artifact.get("repository", ""):
        errors.append(f"{source}: {artifact_name}.repository inválido")
    if "files" in artifact:
        if "file" in artifact or "sha256" in artifact:
            errors.append(f"{source}: {artifact_name} usa files o file/sha256, no ambos")
        files = artifact["files"]
        if not isinstance(files, list) or not files:
            return errors + [f"{source}: {artifact_name}.files debe ser una lista no vacía"]
        names: set[str] = set()
        for index, entry in enumerate(files):
            label = f"{artifact_name}.files[{index}]"
            if not isinstance(entry, dict) or set(entry) - {"file", "sha256"}:
                errors.append(f"{source}: {label} debe tener solo file y sha256")
                continue
            if not isinstance(entry.get("file"), str) or not entry["file"]:
                errors.append(f"{source}: {label}.file es obligatorio")
                continue
            basename = pathlib.PurePath(entry["file"]).name
            if basename in names:
                errors.append(f"{source}: {label}.file repite el nombre {basename}")
            names.add(basename)
            if entry.get("sha256") is not None and not is_sha256(entry["sha256"]):
                errors.append(f"{source}: {label}.sha256 inválido")
        return errors
    if not artifact.get("file"):
        errors.append(f"{source}: {artifact_name}.file es obligatorio")
    checksum = artifact.get("sha256")
    if checksum and not is_sha256(checksum):
        errors.append(f"{source}: {artifact_name}.sha256 inválido")
    return errors


def validate_lora_adapter(adapter: Any, source: str) -> list[str]:
    """Un LoRA es un único GGUF (llama.cpp no abre adaptadores divididos) con escala opcional."""
    if not isinstance(adapter, dict):
        return [f"{source}: loraAdapter debe ser un objeto"]
    errors = validate_artifact({key: value for key, value in adapter.items() if key != "scale"}, "loraAdapter", source)
    if "files" in adapter:
        errors.append(f"{source}: loraAdapter usa file, no files")
    scale = adapter.get("scale")
    if "scale" in adapter and (isinstance(scale, bool) or not isinstance(scale, (int, float)) or scale <= 0):
        errors.append(f"{source}: loraAdapter.scale debe ser un número mayor que cero")
    return errors


def validate_profile(profile: dict[str, Any], source: str = "perfil") -> list[str]:
    errors: list[str] = []
    required = {"id", "displayName", "runtime", "model", "server", "requirements", "capabilities", "status"}
    missing = sorted(required - profile.keys())
    if missing:
        errors.append(f"{source}: faltan campos: {', '.join(missing)}")
        return errors
    if profile["status"] not in {"stable", "candidate", "experimental"}:
        errors.append(f"{source}: status inválido")
    runtime = profile.get("runtime", {})
    for field in ("adapter", "repository", "revision"):
        if not runtime.get(field):
            errors.append(f"{source}: runtime.{field} es obligatorio")
    if runtime.get("adapter") != "llama-cpp":
        errors.append(f"{source}: adaptador no soportado: {runtime.get('adapter')}")
    for artifact_name in ARTIFACT_KEYS:
        artifact = profile.get(artifact_name)
        if artifact is not None:
            if artifact_name == "loraAdapter":
                errors.extend(validate_lora_adapter(artifact, source))
            else:
                errors.extend(validate_artifact(artifact, artifact_name, source))
    directory = profile.get("modelDirectory")
    if directory is not None and not (isinstance(directory, str) and PROFILE_ID_PATTERN.fullmatch(directory)):
        errors.append(f"{source}: modelDirectory debe ser un nombre de directorio como un id de perfil")
    server = profile.get("server", {})
    if not isinstance(server.get("contextSize"), int) or server.get("contextSize", 0) < 1024:
        errors.append(f"{source}: server.contextSize inválido")
    if not isinstance(server.get("parallel"), int) or server.get("parallel", 0) < 1:
        errors.append(f"{source}: server.parallel inválido")
    if not isinstance(server.get("arguments"), list) or not all(isinstance(arg, str) for arg in server.get("arguments", [])):
        errors.append(f"{source}: server.arguments debe ser una lista de strings")
    elif profile.get("loraAdapter") is not None and any(arg in LORA_SERVER_FLAGS for arg in server["arguments"]):
        errors.append(f"{source}: con loraAdapter no se declara --lora/--lora-scaled en server.arguments")
    chat_template = profile.get("chatTemplate")
    if chat_template is not None:
        toggle = chat_template.get("thinkingToggleKwarg") if isinstance(chat_template, dict) else None
        if not isinstance(chat_template, dict) or set(chat_template) - {"thinkingToggleKwarg", "file"} or (toggle is not None and (not isinstance(toggle, str) or not toggle)):
            errors.append(f"{source}: chatTemplate inválido")
        elif "file" in chat_template and not is_template_name(chat_template["file"]):
            errors.append(f"{source}: chatTemplate.file debe ser un nombre .jinja dentro de config/templates")
    return errors


def load_profiles(repo_dir: pathlib.Path) -> dict[str, dict[str, Any]]:
    profiles: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    for path in profile_files(repo_dir):
        try:
            profile = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            errors.append(f"{path}: {exc}")
            continue
        errors.extend(validate_profile(profile, str(path)))
        template = profile.get("chatTemplate", {}).get("file") if isinstance(profile.get("chatTemplate"), dict) else None
        if is_template_name(template) and not (repo_dir / "config/templates" / template).is_file():
            errors.append(f"{path}: plantilla inexistente: config/templates/{template}")
        profile_id = profile.get("id")
        if profile_id in profiles:
            errors.append(f"ID de perfil duplicado: {profile_id}")
        elif profile_id:
            profile["_path"] = str(path.resolve())
            profiles[profile_id] = profile
    if errors:
        raise LabError("Perfiles inválidos:\n- " + "\n- ".join(errors), 2)
    return profiles


def model_path(settings: Settings, profile: dict[str, Any]) -> pathlib.Path:
    """Ruta en el host del GGUF que se pasa a `-m` (la primera parte si el modelo está dividido)."""
    primary = artifact_files(profile["model"])[0]["file"]
    return settings.data_dir / "models" / model_directory(profile) / pathlib.PurePath(primary).name


def get_profile(settings: Settings, profile_id: str) -> dict[str, Any]:
    profiles = load_profiles(settings.repo_dir)
    if profile_id not in profiles:
        raise LabError(f"Perfil desconocido: {profile_id}", 2)
    return profiles[profile_id]


def run(command: list[str], *, cwd: pathlib.Path | None = None, env: dict[str, str] | None = None,
        check: bool = True, capture: bool = False, timeout: int | None = None) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            command,
            cwd=cwd,
            env=env,
            check=check,
            text=True,
            stdout=subprocess.PIPE if capture else None,
            stderr=subprocess.PIPE if capture else None,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise LabError(f"Comando no disponible: {command[0]}", 3) from exc
    except subprocess.TimeoutExpired as exc:
        raise LabError(f"Timeout ejecutando: {' '.join(command)}", 1) from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip() if capture else ""
        suffix = f": {detail}" if detail else ""
        raise LabError(f"Falló el comando {' '.join(command)}{suffix}", 1) from exc


def compose_env(settings: Settings, profile: dict[str, Any]) -> dict[str, str]:
    cmake_args = list(profile["runtime"].get("cmakeArgs", []))
    if settings.cuda_architectures:
        cmake_args = [arg for arg in cmake_args if not arg.startswith("-DCMAKE_CUDA_ARCHITECTURES=")]
        cmake_args.append(f"-DCMAKE_CUDA_ARCHITECTURES={settings.cuda_architectures}")
    env = os.environ.copy()
    env.update({
        "LLM_LAB_HOST": settings.host,
        "LLM_LAB_PORT": str(settings.port),
        "LLM_LAB_DATA_DIR": str(settings.data_dir),
        "LLM_LAB_PROFILE_FILE": profile["_path"],
        "LLM_LAB_RUNTIME_REPOSITORY": profile["runtime"]["repository"],
        "LLM_LAB_RUNTIME_REVISION": profile["runtime"]["revision"],
        "LLM_LAB_RUNTIME_CMAKE_ARGS": " ".join(cmake_args),
        "LLM_LAB_RUNTIME_IMAGE": f"local/local-llm-agent-lab:{profile['id']}",
        "LLM_LAB_API_KEY": settings.api_key,
    })
    return env


def compose_command(settings: Settings, *args: str) -> list[str]:
    return ["docker", "compose", "-p", "local-llm-agent-lab", "-f", str(settings.repo_dir / "compose.yaml"), *args]


@contextlib.contextmanager
def control_lock(settings: Settings) -> Iterator[None]:
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    with settings.lock_file.open("a+", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise LabError("Otra operación de control está en curso", 1) from exc
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def read_state(settings: Settings) -> dict[str, Any] | None:
    if not settings.state_file.exists():
        return None
    try:
        return json.loads(settings.state_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"state": "unknown", "reason": "state-file-invalid"}


def write_state(settings: Settings, state: dict[str, Any]) -> None:
    settings.state_dir.mkdir(parents=True, exist_ok=True)
    temporary = settings.state_file.with_suffix(".tmp")
    temporary.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(settings.state_file)


def clear_state(settings: Settings) -> None:
    if settings.state_file.exists():
        settings.state_file.unlink()


def port_available(host: str, port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((host, port))
        except OSError:
            return False
    return True


def http_json(url: str, api_key: str = "", timeout: float = 5) -> tuple[int, Any]:
    headers = {"Accept": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read().decode("utf-8")
            return response.status, json.loads(body) if body else None
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            payload: Any = json.loads(body)
        except json.JSONDecodeError:
            payload = body
        return exc.code, payload
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError, json.JSONDecodeError) as exc:
        raise LabError(f"Endpoint no disponible: {exc}", 6) from exc


def wait_for_health(settings: Settings) -> dict[str, Any]:
    deadline = time.monotonic() + settings.start_timeout
    last_error = "sin respuesta"
    while time.monotonic() < deadline:
        try:
            code, payload = http_json(f"http://{settings.host}:{settings.port}/health", settings.api_key, 3)
            if code == 200:
                return payload if isinstance(payload, dict) else {"status": "ok"}
            last_error = f"HTTP {code}: {payload}"
        except LabError as exc:
            last_error = str(exc)
            # Un contenedor que terminó no va a responder; no esperar el timeout completo.
            if not docker_container_running():
                raise LabError(
                    f"El servidor terminó antes de quedar saludable: {last_error}; revisa `llm-lab logs`", 6
                ) from exc
        time.sleep(2)
    raise LabError(f"El servidor no quedó saludable: {last_error}", 6)


def docker_container_running() -> bool:
    result = run(
        ["docker", "inspect", "-f", "{{.State.Running}}", "local-llm-agent-lab-server"],
        check=False,
        capture=True,
    )
    return result.returncode == 0 and result.stdout.strip() == "true"


def docker_project_running() -> bool:
    result = run(
        ["docker", "ps", "-q", "--filter", "label=com.docker.compose.project=local-llm-agent-lab"],
        check=False,
        capture=True,
    )
    return result.returncode == 0 and bool(result.stdout.strip())


def gpu_info() -> dict[str, Any] | None:
    if not shutil.which("nvidia-smi"):
        return None
    result = run(
        ["nvidia-smi", "--query-gpu=name,driver_version,memory.used,memory.total,compute_cap", "--format=csv,noheader,nounits"],
        check=False,
        capture=True,
    )
    if result.returncode != 0 or not result.stdout.strip():
        return None
    name, driver, used, total, compute = [part.strip() for part in result.stdout.splitlines()[0].split(",", 4)]
    return {"name": name, "driverVersion": driver, "vramUsedMiB": int(used), "vramTotalMiB": int(total), "computeCapability": compute}


def file_sha256(path: pathlib.Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()
