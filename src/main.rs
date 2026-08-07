//! Gateway — main entry point.
//!
//! Topology:
//!   init_logging() + init_metrics(:9090)
//!   → Router::new()
//!   → spawn run_udp(router)  (:9999)
//!   → spawn run_ws(router)   (:8080, WS + static files)
//!   → shutdown_signal().await

use std::net::SocketAddr;
use std::path::PathBuf;
use std::sync::Arc;

use clap::Parser;
use gateway_protocol::{PacketHeader, PacketType, TargetType};
use tracing::info;

mod routing;
mod network;
mod observability;
mod static_files;
mod intercept;
mod lifecycle;
mod config;

use observability::{init_logging, init_metrics, shutdown_signal};
use routing::Router;
use intercept::{
    ChainInterceptor, Interceptor, NoopInterceptor,
    SubprocessInterceptor, TcpInterceptor, UnixSocketInterceptor,
};
use lifecycle::{
    LifecycleHook, NoopLifecycleHook,
    UnixSocketLifecycle, TcpLifecycle, SubprocessLifecycle,
};
use config::GatewayConfig;

// ---------------------------------------------------------------------------
// CLI (all fields optional — merged with config file)
// ---------------------------------------------------------------------------

#[derive(Parser, Debug)]
#[command(name = "gateway", version, about = "Rust Smart Gateway — binary protocol data bus")]
struct Cli {
    /// TOML config file path.  CLI flags override config values.
    #[arg(long)]
    config: Option<String>,

    // -- network -----------------------------------------------------------

    /// UDP listen address
    #[arg(long)]
    udp: Option<SocketAddr>,

    /// WebSocket + HTTP listen address
    #[arg(long)]
    ws: Option<SocketAddr>,

    /// Prometheus metrics listen address
    #[arg(long)]
    metrics: Option<SocketAddr>,

    /// Static files directory
    #[arg(long)]
    public_dir: Option<PathBuf>,

    // -- data-plane interception -------------------------------------------

    /// Unix-domain socket for external interceptor (repeatable → chain).
    #[arg(long = "intercept-socket")]
    intercept_socket: Vec<String>,

    /// TCP address for remote interceptor (repeatable → chain).
    #[arg(long = "intercept-tcp")]
    intercept_tcp: Vec<String>,

    /// Subprocess command for stdin/stdout interceptor.
    /// Example: `--intercept-cmd python3 ai_filter.py`
    #[arg(long = "intercept-cmd", num_args = 1.., allow_hyphen_values = true)]
    intercept_cmd: Vec<String>,

    /// Per-packet timeout for interceptor backends, in milliseconds.
    #[arg(long)]
    intercept_timeout_ms: Option<u64>,

    // -- control-plane lifecycle hooks -------------------------------------

    /// Unix-domain socket for lifecycle event notifications.
    #[arg(long = "lifecycle-socket")]
    lifecycle_socket: Option<String>,

    /// TCP address for lifecycle event notifications.
    #[arg(long = "lifecycle-tcp")]
    lifecycle_tcp: Option<String>,

    /// Subprocess command for lifecycle event notifications.
    #[arg(long = "lifecycle-cmd", num_args = 1.., allow_hyphen_values = true)]
    lifecycle_cmd: Vec<String>,

    /// Timeout for lifecycle event delivery, in milliseconds.
    #[arg(long)]
    lifecycle_timeout_ms: Option<u64>,
}

// ---------------------------------------------------------------------------
// Defaults (single source of truth)
// ---------------------------------------------------------------------------

const DEFAULT_UDP: &str = "0.0.0.0:9999";
const DEFAULT_WS: &str = "0.0.0.0:8080";
const DEFAULT_METRICS: &str = "0.0.0.0:9090";
const DEFAULT_PUBLIC_DIR: &str = "./public";
const DEFAULT_INTERCEPT_TIMEOUT_MS: u64 = 100;
const DEFAULT_LIFECYCLE_TIMEOUT_MS: u64 = 200;

// ---------------------------------------------------------------------------
// Resolved settings (CLI > config > defaults)
// ---------------------------------------------------------------------------

struct Resolved {
    udp: SocketAddr,
    ws: SocketAddr,
    metrics: SocketAddr,
    public_dir: PathBuf,
    intercept_timeout_ms: u64,
    lifecycle_timeout_ms: u64,
    // Interceptor chain entries (config first, then CLI appended).
    interceptor_chain: Vec<InterceptorChainEntry>,
    lifecycle: Option<LifecycleChainEntry>,
}

enum InterceptorChainEntry {
    UnixSocket { path: String },
    Tcp { addr: String },
    Subprocess { cmd: String, args: Vec<String> },
}

enum LifecycleChainEntry {
    UnixSocket { path: String },
    Tcp { addr: String },
    Subprocess { cmd: String, args: Vec<String> },
}

fn resolve(cli: &Cli) -> Resolved {
    // Load config file if provided.
    let cfg = match &cli.config {
        Some(path) => config::load_config(path),
        None => GatewayConfig::default(),
    };

    // -- network: CLI > config > defaults ---------------------------------
    let net = cfg.network.as_ref();

    let udp: SocketAddr = cli.udp.or_else(|| {
        net.and_then(|n| n.udp.as_deref()?.parse().ok())
    }).unwrap_or_else(|| DEFAULT_UDP.parse().unwrap());

    let ws: SocketAddr = cli.ws.or_else(|| {
        net.and_then(|n| n.ws.as_deref()?.parse().ok())
    }).unwrap_or_else(|| DEFAULT_WS.parse().unwrap());

    let metrics: SocketAddr = cli.metrics.or_else(|| {
        net.and_then(|n| n.metrics.as_deref()?.parse().ok())
    }).unwrap_or_else(|| DEFAULT_METRICS.parse().unwrap());

    let public_dir: PathBuf = cli.public_dir.clone().or_else(|| {
        net.and_then(|n| n.public_dir.clone().map(PathBuf::from))
    }).unwrap_or_else(|| PathBuf::from(DEFAULT_PUBLIC_DIR));

    // -- timeouts: CLI > config > defaults ---------------------------------
    let intercept_timeout_ms = cli.intercept_timeout_ms
        .or_else(|| net.and_then(|n| n.intercept_timeout_ms))
        .unwrap_or(DEFAULT_INTERCEPT_TIMEOUT_MS);

    let lifecycle_timeout_ms = cli.lifecycle_timeout_ms
        .or_else(|| net.and_then(|n| n.lifecycle_timeout_ms))
        .unwrap_or(DEFAULT_LIFECYCLE_TIMEOUT_MS);

    // -- interceptor chain: config entries first, then CLI entries ---------
    let mut chain: Vec<InterceptorChainEntry> = Vec::new();

    for entry in &cfg.interceptors {
        match entry.backend_type.as_str() {
            "unix" => {
                let path = entry.path.as_deref()
                    .or(entry.addr.as_deref())
                    .unwrap_or("/tmp/gateway_intercept.sock");
                chain.push(InterceptorChainEntry::UnixSocket {
                    path: path.to_string(),
                });
            }
            "tcp" => {
                let addr = entry.addr.as_deref()
                    .or(entry.path.as_deref())
                    .unwrap_or("127.0.0.1:9000");
                chain.push(InterceptorChainEntry::Tcp {
                    addr: addr.to_string(),
                });
            }
            "subprocess" => {
                let cmd = entry.cmd.as_deref().unwrap_or("cat");
                chain.push(InterceptorChainEntry::Subprocess {
                    cmd: cmd.to_string(),
                    args: entry.args.clone(),
                });
            }
            other => {
                tracing::warn!("config: unknown interceptor type '{other}', skipping");
            }
        }
    }

    for path in &cli.intercept_socket {
        chain.push(InterceptorChainEntry::UnixSocket { path: path.clone() });
    }
    for addr in &cli.intercept_tcp {
        chain.push(InterceptorChainEntry::Tcp { addr: addr.clone() });
    }
    if !cli.intercept_cmd.is_empty() {
        let cmd = cli.intercept_cmd[0].clone();
        let args = if cli.intercept_cmd.len() > 1 {
            cli.intercept_cmd[1..].to_vec()
        } else {
            vec![]
        };
        chain.push(InterceptorChainEntry::Subprocess { cmd, args });
    }

    // -- lifecycle: CLI > config -------------------------------------------
    let lifecycle = if cli.lifecycle_socket.is_some()
        || cli.lifecycle_tcp.is_some()
        || !cli.lifecycle_cmd.is_empty()
    {
        // CLI takes full precedence.
        if let Some(ref path) = cli.lifecycle_socket {
            Some(LifecycleChainEntry::UnixSocket { path: path.clone() })
        } else if let Some(ref addr) = cli.lifecycle_tcp {
            Some(LifecycleChainEntry::Tcp { addr: addr.clone() })
        } else if !cli.lifecycle_cmd.is_empty() {
            let cmd = cli.lifecycle_cmd[0].clone();
            let args = if cli.lifecycle_cmd.len() > 1 {
                cli.lifecycle_cmd[1..].to_vec()
            } else {
                vec![]
            };
            Some(LifecycleChainEntry::Subprocess { cmd, args })
        } else {
            None
        }
    } else if let Some(ref lc) = cfg.lifecycle {
        match lc.backend_type.as_str() {
            "unix" => {
                let path = lc.path.as_deref()
                    .or(lc.addr.as_deref())
                    .unwrap_or("/tmp/gateway_lifecycle.sock");
                Some(LifecycleChainEntry::UnixSocket { path: path.to_string() })
            }
            "tcp" => {
                let addr = lc.addr.as_deref()
                    .or(lc.path.as_deref())
                    .unwrap_or("127.0.0.1:9000");
                Some(LifecycleChainEntry::Tcp { addr: addr.to_string() })
            }
            "subprocess" => {
                let cmd = lc.cmd.as_deref().unwrap_or("cat");
                Some(LifecycleChainEntry::Subprocess {
                    cmd: cmd.to_string(),
                    args: lc.args.clone(),
                })
            }
            other => {
                tracing::warn!("config: unknown lifecycle type '{other}', skipping");
                None
            }
        }
    } else {
        None
    };

    Resolved {
        udp,
        ws,
        metrics,
        public_dir,
        intercept_timeout_ms,
        lifecycle_timeout_ms,
        interceptor_chain: chain,
        lifecycle,
    }
}

// ---------------------------------------------------------------------------
// Builder helpers
// ---------------------------------------------------------------------------

fn build_interceptor(resolved: &Resolved) -> Arc<dyn Interceptor> {
    let timeout = resolved.intercept_timeout_ms;
    let mut chain: Vec<Arc<dyn Interceptor>> = Vec::new();

    for entry in &resolved.interceptor_chain {
        match entry {
            InterceptorChainEntry::UnixSocket { path } => {
                info!("intercept chain: UnixSocket({path})");
                chain.push(Arc::new(UnixSocketInterceptor::new(
                    path.clone(),
                    timeout,
                )));
            }
            InterceptorChainEntry::Tcp { addr } => {
                info!("intercept chain: TCP({addr})");
                chain.push(Arc::new(TcpInterceptor::new(addr.clone(), timeout)));
            }
            InterceptorChainEntry::Subprocess { cmd, args } => {
                info!("intercept chain: Subprocess({cmd} {})", args.join(" "));
                chain.push(Arc::new(SubprocessInterceptor::new(
                    cmd.clone(),
                    args.clone(),
                    timeout,
                )));
            }
        }
    }

    match chain.len() {
        0 => {
            info!("intercept: pass-through");
            Arc::new(NoopInterceptor)
        }
        1 => chain.into_iter().next().unwrap(),
        _ => {
            info!("intercept: {} backends chained (timeout {timeout} ms each)", chain.len());
            Arc::new(ChainInterceptor::new(chain))
        }
    }
}

fn build_lifecycle_hook(resolved: &Resolved) -> Arc<dyn LifecycleHook> {
    match &resolved.lifecycle {
        Some(LifecycleChainEntry::UnixSocket { path }) => {
            info!("lifecycle hook: UnixSocket({path})");
            Arc::new(UnixSocketLifecycle::new(path.clone(), resolved.lifecycle_timeout_ms))
        }
        Some(LifecycleChainEntry::Tcp { addr }) => {
            info!("lifecycle hook: TCP({addr})");
            Arc::new(TcpLifecycle::new(addr.clone(), resolved.lifecycle_timeout_ms))
        }
        Some(LifecycleChainEntry::Subprocess { cmd, args }) => {
            info!("lifecycle hook: Subprocess({cmd} {})", args.join(" "));
            Arc::new(SubprocessLifecycle::new(
                cmd.clone(),
                args.clone(),
                resolved.lifecycle_timeout_ms,
            ))
        }
        None => {
            info!("lifecycle hook: pass-through");
            Arc::new(NoopLifecycleHook)
        }
    }
}

// ---------------------------------------------------------------------------
// main
// ---------------------------------------------------------------------------

#[tokio::main]
async fn main() {
    let cli = Cli::parse();
    let resolved = resolve(&cli);

    init_logging();
    info!("gateway starting — protocol v{}", gateway_protocol::PROTOCOL_VERSION);
    info!(
        "udp={} ws={} metrics={} public={}",
        resolved.udp,
        resolved.ws,
        resolved.metrics,
        resolved.public_dir.display()
    );
    if cli.config.is_some() {
        info!("config file loaded, CLI args override");
    }

    // Type-consistency sentinel
    let _ = PacketHeader::new(PacketType::Heartbeat, TargetType::Broadcast, "sntnl", "sentinel", 0, 0);

    init_metrics(resolved.metrics);

    let interceptor = build_interceptor(&resolved);
    let lifecycle_hook = build_lifecycle_hook(&resolved);

    let router = Arc::new(Router::new(interceptor, lifecycle_hook));
    info!("router initialised");

    let udp_handle = tokio::spawn(network::run_udp(Arc::clone(&router), resolved.udp));
    info!("udp task spawned on {}", resolved.udp);

    let ws_handle = tokio::spawn(network::run_ws(
        Arc::clone(&router),
        resolved.ws,
        resolved.public_dir,
    ));
    info!("ws + static server spawned on {}", resolved.ws);

    shutdown_signal().await;

    info!("shutting down…");
    udp_handle.abort();
    ws_handle.abort();
    tokio::time::sleep(std::time::Duration::from_millis(500)).await;
    info!("gateway stopped");
}
