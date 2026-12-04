//! Carga y validación de perfiles declarativos.
//!
//! Refleja `llm_lab.core.load_profiles` y `validate_profile` para mantener
//! el mismo contrato: el directorio `config/profiles/*.json` contiene un
//! perfil por archivo, validado contra un esquema mínimo obligatorio.

use std::collections::BTreeMap;
use std::fs;
use std::path::{Path, PathBuf};

use color_eyre::Result;
use color_eyre::eyre::eyre;
use serde::Deserialize;

use crate::config::Settings;

#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct RuntimeSpec {
    pub adapter: String,
    pub repository: String,
    #[allow(dead_code)]
    pub revision: String,
    #[serde(default)]
    pub cmake_args: Vec<String>,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ArtifactSpec {
    pub repository: String,
    /// Archivo único; alternativa a `files`.
    #[serde(default)]
    pub file: Option<String>,
    #[serde(default)]
    pub sha256: Option<String>,
    /// GGUF dividido: todas las partes; la primera es la que se carga.
    #[serde(default)]
    pub files: Option<Vec<ArtifactFile>>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct LoraSpec {
    pub repository: String,
    #[serde(default)]
    pub file: String,
    #[serde(default)]
    pub sha256: Option<String>,
    #[serde(default)]
    pub scale: Option<f64>,
    #[serde(default)]
    pub files: Option<serde_json::Value>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct ArtifactFile {
    #[serde(default)]
    pub file: String,
    #[serde(default)]
    pub sha256: Option<String>,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct ServerSpec {
    pub context_size: u64,
    pub parallel: u64,
    pub arguments: Vec<String>,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Requirements {
    #[serde(alias = "recommendedVramGiB")]
    pub recommended_vram_gib: u32,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase")]
pub struct Profile {
    pub id: String,
    pub display_name: String,
    pub runtime: RuntimeSpec,
    pub model: ArtifactSpec,
    #[serde(default)]
    pub draft_model: Option<ArtifactSpec>,
    #[serde(default)]
    pub multimodal_projector: Option<ArtifactSpec>,
    /// Adaptador LoRA de un solo archivo (`--lora`/`--lora-scaled`).
    #[serde(default)]
    pub lora_adapter: Option<LoraSpec>,
    /// Subdirectorio de `models/` compartido con otro perfil; por defecto el id.
    #[serde(default)]
    pub model_directory: Option<String>,
    pub server: ServerSpec,
    pub requirements: Requirements,
    pub status: String,
    #[serde(skip)]
    pub path: PathBuf,
}

impl Profile {
    pub fn gpu_label(&self) -> String {
        format!("{} GiB", self.requirements.recommended_vram_gib)
    }
}

pub fn load(settings: &Settings) -> Result<BTreeMap<String, Profile>> {
    let dir = settings.profiles_dir();
    if !dir.exists() {
        return Err(eyre!("directorio de perfiles inexistente: {}", dir.display()));
    }
    let mut profiles = BTreeMap::new();
    let mut errors = Vec::new();
    let entries = collect_files(&dir)?;
    for path in entries {
        let source = path.display().to_string();
        let raw = match fs::read_to_string(&path) {
            Ok(v) => v,
            Err(e) => {
                errors.push(format!("{source}: {e}"));
                continue;
            }
        };
        let mut profile: Profile = match serde_json::from_str(&raw) {
            Ok(v) => v,
            Err(e) => {
                errors.push(format!("{source}: {e}"));
                continue;
            }
        };
        if let Err(msgs) = validate(&profile) {
            for msg in msgs {
                errors.push(format!("{source}: {msg}"));
            }
            continue;
        }
        profile.path = path.clone();
        if profiles.insert(profile.id.clone(), profile).is_some() {
            errors.push(format!("ID de perfil duplicado: {}", source));
        }
    }
    if !errors.is_empty() {
        return Err(eyre!("Perfiles inválidos:\n- {}", errors.join("\n- ")));
    }
    if profiles.is_empty() {
        return Err(eyre!("No se encontraron perfiles en {}", dir.display()));
    }
    Ok(profiles)
}

pub fn get(settings: &Settings, id: &str) -> Result<Profile> {
    let profiles = load(settings)?;
    profiles
        .get(id)
        .cloned()
        .context_eyre_or(format!("Perfil desconocido: {id}"))
}

fn collect_files(dir: &Path) -> Result<Vec<PathBuf>> {
    let mut files: Vec<PathBuf> = fs::read_dir(dir)?
        .filter_map(|entry| entry.ok())
        .map(|entry| entry.path())
        .filter(|path| path.extension().and_then(|s| s.to_str()) == Some("json"))
        .collect();
    files.sort();
    Ok(files)
}

fn validate(profile: &Profile) -> Result<(), Vec<String>> {
    let mut errors = Vec::new();
    match profile.status.as_str() {
        "stable" | "candidate" | "experimental" => {}
        _ => errors.push("status inválido".to_string()),
    }
    if profile.runtime.adapter != "llama-cpp" {
        errors.push(format!("adaptador no soportado: {}", profile.runtime.adapter));
    }
    if profile.runtime.repository.is_empty() {
        errors.push("runtime.repository es obligatorio".to_string());
    }
    if profile.runtime.revision.is_empty() {
        errors.push("runtime.revision es obligatorio".to_string());
    }
    validate_artifact(&profile.model, "model", &mut errors);
    if let Some(ref draft) = profile.draft_model {
        validate_artifact(draft, "draftModel", &mut errors);
    }
    if let Some(ref projector) = profile.multimodal_projector {
        validate_artifact(projector, "multimodalProjector", &mut errors);
    }
    if let Some(ref lora) = profile.lora_adapter {
        if lora.repository.is_empty() || !lora.repository.contains('/') {
            errors.push("loraAdapter.repository inválido".to_string());
        }
        if lora.files.is_some() {
            errors.push("loraAdapter usa file, no files".to_string());
        }
        if lora.file.is_empty() {
            errors.push("loraAdapter.file es obligatorio".to_string());
        }
        validate_sha(lora.sha256.as_deref(), "loraAdapter", &mut errors);
        if lora.scale.is_some_and(|scale| scale <= 0.0) {
            errors.push("loraAdapter.scale debe ser un número mayor que cero".to_string());
        }
    }
    if let Some(ref directory) = profile.model_directory {
        let valid = directory
            .chars()
            .next()
            .is_some_and(|c| c.is_ascii_lowercase() || c.is_ascii_digit())
            && directory
                .chars()
                .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '.' || c == '-');
        if !valid {
            errors.push("modelDirectory debe ser un nombre de directorio como un id de perfil".to_string());
        }
    }
    if profile.server.context_size < 1024 {
        errors.push("server.contextSize inválido".to_string());
    }
    if profile.server.parallel < 1 {
        errors.push("server.parallel inválido".to_string());
    }
    if profile.server.arguments.is_empty() {
        errors.push("server.arguments debe ser una lista de strings".to_string());
    }
    if errors.is_empty() { Ok(()) } else { Err(errors) }
}

fn validate_artifact(artifact: &ArtifactSpec, label: &str, errors: &mut Vec<String>) {
    if artifact.repository.is_empty() || !artifact.repository.contains('/') {
        errors.push(format!("{label}.repository inválido"));
    }
    if let Some(ref files) = artifact.files {
        if artifact.file.is_some() || artifact.sha256.is_some() {
            errors.push(format!("{label} usa files o file/sha256, no ambos"));
        }
        if files.is_empty() {
            errors.push(format!("{label}.files debe ser una lista no vacía"));
        }
        for (index, entry) in files.iter().enumerate() {
            if entry.file.is_empty() {
                errors.push(format!("{label}.files[{index}].file es obligatorio"));
            }
            validate_sha(entry.sha256.as_deref(), &format!("{label}.files[{index}]"), errors);
        }
        return;
    }
    if artifact.file.as_deref().unwrap_or_default().is_empty() {
        errors.push(format!("{label}.file es obligatorio"));
    }
    validate_sha(artifact.sha256.as_deref(), label, errors);
}

fn validate_sha(sha: Option<&str>, label: &str, errors: &mut Vec<String>) {
    if let Some(sha) = sha {
        if sha.len() != 64 || !sha.chars().all(|c| c.is_ascii_hexdigit()) {
            errors.push(format!("{label}.sha256 inválido"));
        }
    }
}

trait OptionExt<T> {
    fn context_eyre_or(self, msg: impl Into<String>) -> Result<T>;
}

impl<T> OptionExt<T> for Option<T> {
    fn context_eyre_or(self, msg: impl Into<String>) -> Result<T> {
        self.ok_or_else(|| eyre!(msg.into()))
    }
}
