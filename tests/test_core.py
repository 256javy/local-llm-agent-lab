from __future__ import annotations

import json
import os
import pathlib
import tempfile
import unittest
from unittest import mock

from llm_lab.core import LabError, artifact_files, lora_server_arguments, model_directory, model_path, wait_for_health, compose_env, data_mount_problem, require_data_mount, docker_project_running, http_json, load_profiles, load_settings, parse_env_file, port_available, validate_profile


ROOT = pathlib.Path(__file__).resolve().parents[1]


class EnvironmentTests(unittest.TestCase):
    def test_parse_env_file(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = pathlib.Path(temporary) / ".env"
            path.write_text("# comment\nA=one\nB=\"two\"\nEMPTY=\n", encoding="utf-8")
            self.assertEqual(parse_env_file(path), {"A": "one", "B": "two", "EMPTY": ""})

    def test_environment_overrides_file(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary)
            (root / ".env").write_text("LLM_LAB_PORT=19000\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"LLM_LAB_PORT": "19001"}):
                settings = load_settings(root)
            self.assertEqual(settings.port, 19001)

    def test_archive_directory_is_optional_and_resolved(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            with mock.patch.dict(os.environ, {"LLM_LAB_ARCHIVE_DIR": temporary}, clear=False):
                settings = load_settings(ROOT)
            self.assertEqual(settings.archive_dir, pathlib.Path(temporary).resolve())

    def test_data_mount_requires_data_dir_inside_mounted_path(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            outside = {"LLM_LAB_DATA_DIR": temporary, "LLM_LAB_DATA_MOUNT": "/proc"}
            with mock.patch.dict(os.environ, outside, clear=False):
                settings = load_settings(ROOT)
            self.assertIn("no está bajo", data_mount_problem(settings))
            unmounted = {"LLM_LAB_DATA_DIR": f"{temporary}/data", "LLM_LAB_DATA_MOUNT": temporary}
            with mock.patch.dict(os.environ, unmounted, clear=False):
                settings = load_settings(ROOT)
            self.assertIn("no está montado", data_mount_problem(settings))
            with self.assertRaises(LabError):
                require_data_mount(settings)
        with mock.patch.dict(os.environ, {"LLM_LAB_DATA_DIR": "/proc/self", "LLM_LAB_DATA_MOUNT": "/proc"}, clear=False):
            self.assertIsNone(data_mount_problem(load_settings(ROOT)))
        with mock.patch.dict(os.environ, {"LLM_LAB_DATA_MOUNT": ""}, clear=False):
            self.assertIsNone(data_mount_problem(load_settings(ROOT)))

    def test_cuda_architecture_override_replaces_profile_default(self) -> None:
        with mock.patch.dict(os.environ, {"LLM_LAB_CUDA_ARCHITECTURES": "89"}, clear=False):
            settings = load_settings(ROOT)
        profile = load_profiles(ROOT)["gemma-4-12b-qat-mtp"]
        arguments = compose_env(settings, profile)["LLM_LAB_RUNTIME_CMAKE_ARGS"]
        self.assertIn("-DCMAKE_CUDA_ARCHITECTURES=89", arguments)
        self.assertNotIn("-DCMAKE_CUDA_ARCHITECTURES=120", arguments)

    def test_invalid_port_fails(self) -> None:
        with mock.patch.dict(os.environ, {"LLM_LAB_PORT": "99999"}):
            with self.assertRaises(LabError) as raised:
                load_settings(ROOT)
        self.assertEqual(raised.exception.exit_code, 2)


class HealthTests(unittest.TestCase):
    def test_wait_for_health_stops_when_container_exits(self) -> None:
        settings = load_settings(ROOT)
        with mock.patch("llm_lab.core.http_json", side_effect=LabError("Connection refused")), \
                mock.patch("llm_lab.core.docker_container_running", return_value=False), \
                mock.patch("llm_lab.core.time.sleep") as sleep:
            with self.assertRaisesRegex(LabError, "terminó antes"):
                wait_for_health(settings)
        sleep.assert_not_called()


class ProfileTests(unittest.TestCase):
    def test_repository_profiles_are_valid(self) -> None:
        profiles = load_profiles(ROOT)
        self.assertEqual(set(profiles), {"gemma-4-12b-q6kxl-mtp", "gemma-4-12b-q80-mtp", "gemma-4-12b-qat-mtp", "gemma-4-26b-a4b-iq4xs-mtp", "gemma-4-26b-a4b-q3kxl-mtp", "gemma-4-26b-a4b-qat-mtp", "gemma-4-31b-iq3xxs-mtp", "gemma-4-e4b-q80-mtp", "gemma-4-e4b-qat-mtp", "inkling-2-mini-iq3xxs", "inkling-2-mini-q3kxl", "inkling-2-mini-pi-preview-q3kxl", "inkling-2-mini-pi-q3kxl", "qwen-4-35b-a3b-iq3xxs-mtp", "qwen-3.8-27b-iq3s-mtp", "qwen-3.8-27b-iq3xxs-mtp", "qwen-3.8-27b-iq4xs-mtp", "qwen-3.8-27b-q3kxl-mtp"})

    def test_repository_profiles_pin_llama_cpp_for_sm120(self) -> None:
        profiles = load_profiles(ROOT)
        revisions = {profile["runtime"]["revision"] for profile in profiles.values()}
        self.assertEqual(revisions, {"74e7f44650e264c311e777cd894e24f9847dc050"})
        cmake_args = {tuple(profile["runtime"]["cmakeArgs"]) for profile in profiles.values()}
        self.assertEqual(len(cmake_args), 1)
        for profile in profiles.values():
            self.assertIn("-DCMAKE_CUDA_ARCHITECTURES=120", profile["runtime"]["cmakeArgs"])

    def test_docker_runtime_uses_cuda_13(self) -> None:
        dockerfile = (ROOT / "docker/llama-cpp/Dockerfile").read_text(encoding="utf-8")
        self.assertIn("nvidia/cuda:13.0.3-devel-ubuntu24.04", dockerfile)
        self.assertIn("nvidia/cuda:13.0.3-runtime-ubuntu24.04", dockerfile)
        self.assertIn("LLAMA_USE_PREBUILT_UI=OFF", dockerfile)
        self.assertIn("--target llama-server llama-bench", dockerfile)
        self.assertIn("/usr/local/bin/llama-bench", dockerfile)
        self.assertNotIn("LLAMA_BUILD_WEBUI", dockerfile)

    def test_missing_fields_are_reported(self) -> None:
        errors = validate_profile({"id": "broken"})
        self.assertTrue(errors)
        self.assertIn("faltan campos", errors[0])

    def test_split_model_files_are_validated(self) -> None:
        source = json.loads((ROOT / "config/profiles/gemma-4-12b-qat-mtp.json").read_text(encoding="utf-8"))
        sha = "a" * 64
        source["model"] = {
            "repository": "o/r",
            "revision": "abc",
            "files": [{"file": "Q/m-00001-of-00002.gguf", "sha256": sha}, {"file": "Q/m-00002-of-00002.gguf", "sha256": sha}],
        }
        self.assertEqual(validate_profile(source), [])
        self.assertEqual(artifact_files(source["model"])[0]["file"], "Q/m-00001-of-00002.gguf")
        settings = load_settings(ROOT)
        self.assertEqual(model_path(settings, source).name, "m-00001-of-00002.gguf")

        cases = {
            "no ambos": {**source["model"], "file": "x.gguf"},
            "lista no vacía": {**source["model"], "files": []},
            "files[1].sha256 inválido": {**source["model"], "files": [{"file": "a.gguf"}, {"file": "b.gguf", "sha256": "zz"}]},
            "repite el nombre": {**source["model"], "files": [{"file": "A/m.gguf"}, {"file": "B/m.gguf"}]},
            "solo file y sha256": {**source["model"], "files": [{"file": "a.gguf", "url": "x"}]},
        }
        for message, artifact in cases.items():
            with self.subTest(message):
                errors = validate_profile({**source, "model": artifact})
                self.assertTrue(any(message in error for error in errors), errors)

    def test_single_file_artifact_is_still_supported(self) -> None:
        source = json.loads((ROOT / "config/profiles/gemma-4-12b-qat-mtp.json").read_text(encoding="utf-8"))
        self.assertEqual(artifact_files(source["draftModel"]), [{"file": source["draftModel"]["file"], "sha256": source["draftModel"]["sha256"]}])
        self.assertIn("draftModel.file es obligatorio", validate_profile({**source, "draftModel": {"repository": "o/r"}})[0])

    def test_lora_profiles_share_the_base_gguf(self) -> None:
        profiles = load_profiles(ROOT)
        base = profiles["inkling-2-mini-q3kxl"]
        settings = load_settings(ROOT)
        for profile_id in ("inkling-2-mini-pi-preview-q3kxl", "inkling-2-mini-pi-q3kxl"):
            with self.subTest(profile_id):
                profile = profiles[profile_id]
                self.assertEqual(profile["model"], base["model"])
                self.assertEqual(model_directory(profile), base["id"])
                self.assertEqual(model_path(settings, profile), model_path(settings, base))
                self.assertTrue(profile["loraAdapter"]["sha256"])
                self.assertEqual(lora_server_arguments(profile, "/models/x"), ["--lora", f"/models/x/{profile['loraAdapter']['file']}"])
        self.assertEqual(model_directory(base), base["id"])
        self.assertEqual(lora_server_arguments(base, "/models/x"), [])

    def test_lora_adapter_is_validated(self) -> None:
        source = json.loads((ROOT / "config/profiles/inkling-2-mini-pi-q3kxl.json").read_text(encoding="utf-8"))
        scaled = {**source, "loraAdapter": {**source["loraAdapter"], "scale": 0.5}}
        self.assertEqual(validate_profile(scaled), [])
        self.assertEqual(lora_server_arguments(scaled, "/m")[0], "--lora-scaled")
        self.assertTrue(lora_server_arguments(scaled, "/m")[1].endswith(".gguf:0.5"))
        lora = source["loraAdapter"]
        cases = {
            "loraAdapter.scale": {**lora, "scale": 0},
            "loraAdapter.sha256 inválido": {**lora, "sha256": "zz"},
            "loraAdapter usa file, no files": {"repository": lora["repository"], "files": [{"file": "a.gguf"}]},
            "loraAdapter.file es obligatorio": {"repository": lora["repository"]},
        }
        for message, adapter in cases.items():
            with self.subTest(message):
                errors = validate_profile({**source, "loraAdapter": adapter})
                self.assertTrue(any(message in error for error in errors), errors)
        self.assertTrue(any("loraAdapter.scale" in e for e in validate_profile({**source, "loraAdapter": {**lora, "scale": True}})))
        duplicated = {**source, "server": {**source["server"], "arguments": [*source["server"]["arguments"], "--lora", "x.gguf"]}}
        self.assertTrue(any("--lora" in error for error in validate_profile(duplicated)))

    def test_model_directory_is_validated(self) -> None:
        source = json.loads((ROOT / "config/profiles/inkling-2-mini-pi-q3kxl.json").read_text(encoding="utf-8"))
        for directory in ("../escape", "a/b", "", "Upper"):
            with self.subTest(directory):
                self.assertTrue(any("modelDirectory" in error for error in validate_profile({**source, "modelDirectory": directory})))

    def test_duplicate_profile_ids_fail(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = pathlib.Path(temporary)
            directory = root / "config/profiles"
            directory.mkdir(parents=True)
            source = json.loads((ROOT / "config/profiles/gemma-4-12b-qat-mtp.json").read_text(encoding="utf-8"))
            (directory / "a.json").write_text(json.dumps(source), encoding="utf-8")
            (directory / "b.json").write_text(json.dumps(source), encoding="utf-8")
            with self.assertRaises(LabError):
                load_profiles(root)


class NetworkTests(unittest.TestCase):
    def test_ephemeral_loopback_port_is_available(self) -> None:
        self.assertTrue(port_available("127.0.0.1", 0))

    def test_connection_reset_is_reported_as_endpoint_unavailable(self) -> None:
        with mock.patch(
            "urllib.request.urlopen", side_effect=ConnectionResetError("reinicio durante la carga")
        ):
            with self.assertRaisesRegex(LabError, "Endpoint no disponible"):
                http_json("http://127.0.0.1:18080/health")

    @mock.patch("llm_lab.core.run")
    def test_project_container_detection_uses_compose_label(self, mocked_run: mock.Mock) -> None:
        mocked_run.return_value.returncode = 0
        mocked_run.return_value.stdout = "container-id\n"
        self.assertTrue(docker_project_running())
        command = mocked_run.call_args.args[0]
        self.assertIn("label=com.docker.compose.project=local-llm-agent-lab", command)


if __name__ == "__main__":
    unittest.main()
