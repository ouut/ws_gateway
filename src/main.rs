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

#[derive(Parser, Debug)]
#[command(name = "gateway", version, about = "Rust Smart Gateway — binary protocol data bus")]
struct Cli {
    /// UDP listen address (default: 0.0.0.0:9999)
    #[arg(long, default_value = "0.0.0.0:9999")]
    udp: SocketAddr,

    /// WebSocket + HTTP listen address (default: 0.0.0.0:8080)
    #[arg(long, default_value = "0.0.0.0:8080")]
    ws: SocketAddr,

    /// Prometheus metrics listen address (default: 0.0.0.0:9090)
    #[arg(long, default_value = "0.0.0.0:9090")]
    metrics: SocketAddr,

    /// Static files directory (default: ./public)
    #[arg(long, default_value = "./public")]
    public_dir: PathBuf,

    // -- interception backends (repeatable — they form a chain) ------------

    /// Unix-domain socket for external interceptor.
    /// Repeat to chain multiple processors (e.g. auth → transform).
    #[arg(long = "intercept-socket")]
    intercept_socket: Vec<String>,

    /// TCP address (host:port) for remote interceptor, e.g.
    /// `127.0.0.1:9000` or `10.0.0.5:9000`.
    /// Repeat to chain multiple TCP processors.
    #[arg(long = "intercept-tcp")]
    intercept_tcp: Vec<String>,

    /// Subprocess command for stdin/stdout interceptor.
    /// The command receives wire-format packets on stdin and must write
    /// processed packets to stdout (length-prefixed, same protocol).
    /// Example: `--intercept-cmd python3 ai_filter.py`
    #[arg(long = "intercept-cmd", num_args = 1.., allow_hyphen_values = true)]
    intercept_cmd: Vec<String>,

    /// Per-packet timeout for interceptor backends, in milliseconds
    /// (default: 100 ms).  Packets that take longer are dropped.
    #[arg(long, default_value = "100")]
    intercept_timeout_ms: u64,

    // -- lifecycle hooks (fire-and-forget control-plane events) -----------

    /// Unix-domain socket for lifecycle event notifications
    /// (user join/leave/kick, room destroy).
    #[arg(long = "lifecycle-socket")]
    lifecycle_socket: Option<String>,

    /// TCP address (host:port) for lifecycle event notifications.
    #[arg(long = "lifecycle-tcp")]
    lifecycle_tcp: Option<String>,

    /// Subprocess command for lifecycle event notifications via stdin.
    #[arg(long = "lifecycle-cmd", num_args = 1.., allow_hyphen_values = true)]
    lifecycle_cmd: Vec<String>,

    /// Timeout for lifecycle event delivery, in milliseconds (default: 200).
    #[arg(long, default_value = "200")]
    lifecycle_timeout_ms: u64,
}

/// Build the interceptor stack from CLI flags.
///
/// Each `--intercept-*` flag adds one interceptor to a chain.
/// Flags can be mixed — they execute in the order they appear on the command
/// line.
///
/// Example chains:
/// ```text
/// --intercept-socket /tmp/auth.sock --intercept-tcp 10.0.0.5:9000
///   → Chain: [UnixSocket(/tmp/auth.sock), TCP(10.0.0.5:9000)]
///
/// --intercept-cmd python3 filter.py --intercept-socket /tmp/enrich.sock
///   → Chain: [Subprocess(python3 filter.py), UnixSocket(/tmp/enrich.sock)]
/// ```
fn build_interceptor(cli: &Cli) -> Arc<dyn Interceptor> {
    let mut chain: Vec<Arc<dyn Interceptor>> = Vec::new();
    let timeout = cli.intercept_timeout_ms;

    for path in &cli.intercept_socket {
        info!("intercept chain: UnixSocket({path})");
        chain.push(Arc::new(UnixSocketInterceptor::new(
            path.clone(),
            timeout,
        )));
    }

    for addr in &cli.intercept_tcp {
        info!("intercept chain: TCP({addr})");
        chain.push(Arc::new(TcpInterceptor::new(addr.clone(), timeout)));
    }

    if !cli.intercept_cmd.is_empty() {
        let cmd = &cli.intercept_cmd[0];
        let args: Vec<String> = if cli.intercept_cmd.len() > 1 {
            cli.intercept_cmd[1..].to_vec()
        } else {
            vec![]
        };
        info!("intercept chain: Subprocess({cmd} {})", args.join(" "));
        chain.push(Arc::new(SubprocessInterceptor::new(
            cmd.clone(),
            args,
            timeout,
        )));
    }

    match chain.len() {
        0 => {
            info!("intercept: pass-through (no --intercept-* flags)");
            Arc::new(NoopInterceptor)
        }
        1 => {
            // Single interceptor — no need for the chain wrapper.
            chain.into_iter().next().unwrap()
        }
        _ => {
            info!(
                "intercept: {} backends chained (timeout {} ms each)",
                chain.len(),
                timeout
            );
            Arc::new(ChainInterceptor::new(chain))
        }
    }
}

/// Build the lifecycle hook from CLI flags.
///
/// Only one lifecycle backend can be active at a time (events are
/// fire-and-forget, no chaining needed).
fn build_lifecycle_hook(cli: &Cli) -> Arc<dyn LifecycleHook> {
    if let Some(ref path) = cli.lifecycle_socket {
        info!("lifecycle hook: UnixSocket({path})");
        return Arc::new(UnixSocketLifecycle::new(
            path.clone(),
            cli.lifecycle_timeout_ms,
        ));
    }

    if let Some(ref addr) = cli.lifecycle_tcp {
        info!("lifecycle hook: TCP({addr})");
        return Arc::new(TcpLifecycle::new(
            addr.clone(),
            cli.lifecycle_timeout_ms,
        ));
    }

    if !cli.lifecycle_cmd.is_empty() {
        let cmd = &cli.lifecycle_cmd[0];
        let args: Vec<String> = if cli.lifecycle_cmd.len() > 1 {
            cli.lifecycle_cmd[1..].to_vec()
        } else {
            vec![]
        };
        info!("lifecycle hook: Subprocess({cmd} {})", args.join(" "));
        return Arc::new(SubprocessLifecycle::new(
            cmd.clone(),
            args,
            cli.lifecycle_timeout_ms,
        ));
    }

    info!("lifecycle hook: pass-through (no --lifecycle-* flags)");
    Arc::new(NoopLifecycleHook)
}

#[tokio::main]
async fn main() {
    let cli = Cli::parse();

    init_logging();
    info!("gateway starting — protocol v{}", gateway_protocol::PROTOCOL_VERSION);
    info!(
        "udp={} ws={} metrics={} public={}",
        cli.udp,
        cli.ws,
        cli.metrics,
        cli.public_dir.display()
    );

    // Type-consistency sentinel
    let _ = PacketHeader::new(PacketType::Heartbeat, TargetType::Broadcast, "sntnl", "sentinel", 0, 0);

    init_metrics(cli.metrics);

    let interceptor = build_interceptor(&cli);
    let lifecycle_hook = build_lifecycle_hook(&cli);

    let router = Arc::new(Router::new(interceptor, lifecycle_hook));
    info!("router initialised");

    let udp_handle = tokio::spawn(network::run_udp(Arc::clone(&router), cli.udp));
    info!("udp task spawned on {}", cli.udp);

    let ws_handle = tokio::spawn(network::run_ws(Arc::clone(&router), cli.ws, cli.public_dir));
    info!("ws + static server spawned on {}", cli.ws);

    shutdown_signal().await;

    info!("shutting down…");
    udp_handle.abort();
    ws_handle.abort();
    tokio::time::sleep(std::time::Duration::from_millis(500)).await;
    info!("gateway stopped");
}
