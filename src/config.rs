//! Configuration file support (TOML).
//!
//! All CLI options can also be set via a TOML config file:
//!   ./gateway --config gateway.toml
//!
//! CLI arguments **override** config file values.  Interceptor chains from
//! config and CLI are **merged** (config first, CLI appended).

use serde::Deserialize;

// ---------------------------------------------------------------------------
// TOML config structures
// ---------------------------------------------------------------------------

/// Root config file schema.
#[derive(Deserialize, Debug, Default)]
pub struct GatewayConfig {
    pub network: Option<NetworkSection>,
    /// Interceptor chain (array of tables in TOML).
    #[serde(default)]
    pub interceptors: Vec<InterceptorEntry>,
    /// Lifecycle hook (single, not chainable).
    pub lifecycle: Option<LifecycleSection>,
}

#[derive(Deserialize, Debug, Clone)]
pub struct NetworkSection {
    pub udp: Option<String>,
    pub ws: Option<String>,
    pub metrics: Option<String>,
    pub public_dir: Option<String>,
    #[serde(rename = "intercept_timeout_ms")]
    pub intercept_timeout_ms: Option<u64>,
    #[serde(rename = "lifecycle_timeout_ms")]
    pub lifecycle_timeout_ms: Option<u64>,
}

#[derive(Deserialize, Debug, Clone)]
pub struct InterceptorEntry {
    /// "unix", "tcp", or "subprocess"
    #[serde(rename = "type")]
    pub backend_type: String,
    /// Unix socket path or TCP addr (host:port)
    pub path: Option<String>,
    /// TCP addr alias (same as path)
    pub addr: Option<String>,
    /// Subprocess command
    pub cmd: Option<String>,
    /// Subprocess arguments
    #[serde(default)]
    pub args: Vec<String>,
}

#[derive(Deserialize, Debug, Clone)]
pub struct LifecycleSection {
    /// "unix", "tcp", or "subprocess"
    #[serde(rename = "type")]
    pub backend_type: String,
    pub path: Option<String>,
    pub addr: Option<String>,
    pub cmd: Option<String>,
    #[serde(default)]
    pub args: Vec<String>,
}

// ---------------------------------------------------------------------------
// Load
// ---------------------------------------------------------------------------

/// Load a TOML config file.  Returns an empty default on parse error (with a
/// warning log), never panics.
pub fn load_config(path: &str) -> GatewayConfig {
    match std::fs::read_to_string(path) {
        Ok(content) => match toml::from_str::<GatewayConfig>(&content) {
            Ok(cfg) => {
                tracing::info!("config loaded: {path}");
                cfg
            }
            Err(e) => {
                tracing::warn!("config parse error in {path}: {e}, using defaults");
                GatewayConfig::default()
            }
        },
        Err(e) => {
            tracing::warn!("cannot read config {path}: {e}, using defaults");
            GatewayConfig::default()
        }
    }
}
