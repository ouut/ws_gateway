//! Data-stream interception layer for the smart gateway.
//!
//! Provides pluggable intercept points at packet ingress (`pre_route`) and
//! egress (`post_route`) so external processes can inspect or transform data
//! flowing through the gateway.
//!
//! ## Intercept points
//!
//! - **pre_route** — called after `PacketHeader::decode`, before
//!   `Router::route`.  Receives the decoded `(PacketHeader, Bytes payload)`.
//!   The interceptor may modify either and return them, or return `None` to
//!   drop the packet.
//!
//! - **post_route** — called inside `Router::dispatch`, after
//!   `header.encode(payload)` but before pushing onto the per-user outbound
//!   channel.  Receives the full wire-format `Bytes` (24 B header + payload).
//!   The interceptor may return modified bytes, or `None` to silently drop.
//!
//! ## Backends
//!
//! | Backend                  | CLI flag               | Transport              | Latency    |
//! |--------------------------|------------------------|------------------------|------------|
//! | `NoopInterceptor`        | *(default)*            | —                      | 0          |
//! | `UnixSocketInterceptor`  | `--intercept-socket`   | Unix domain socket     | ~5-20 µs   |
//! | `TcpInterceptor`         | `--intercept-tcp`      | TCP (local or remote)  | ~100 µs+   |
//! | `SubprocessInterceptor`  | `--intercept-cmd`      | Child stdin/stdout     | ~10-50 µs  |
//!
//! ## Wire protocol (length-prefixed, shared by all backends)
//!
//! ```text
//! Request:  [4 B BE total_len][24 B header][N B payload]
//! Response: [4 B BE total_len][24 B header][N B payload]
//! ```
//!
//! - An empty response (`total_len == 0`) means **drop the packet**.
//! - The external process receives and returns complete wire-format packets so
//!   it can use the same `gateway-protocol` encode/decode routines.

use async_trait::async_trait;
use bytes::Bytes;
use gateway_protocol::PacketHeader;
use std::sync::Arc;
use std::time::Duration;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpStream;
#[cfg(unix)]
use tokio::net::UnixStream;
use tokio::sync::Mutex as TokioMutex;

// ---------------------------------------------------------------------------
// Interceptor trait
// ---------------------------------------------------------------------------

/// Pluggable hook for inspecting / transforming packets at the ingress and
/// egress boundaries of the routing core.
#[async_trait]
pub trait Interceptor: Send + Sync {
    /// Called **once per incoming packet** after successful decode, before
    /// `Router::route` dispatches to target users.
    ///
    /// Return `Some((header, payload))` to continue routing with (possibly
    /// modified) data, or `None` to silently drop the packet.
    async fn pre_route(
        &self,
        header: &PacketHeader,
        payload: &Bytes,
    ) -> Option<(PacketHeader, Bytes)>;

    /// Called **once per outgoing send** inside `Router::dispatch`, after the
    /// packet has been re-encoded for the wire (`header.encode(payload)`) but
    /// before it is pushed onto the target user's outbound channel.
    ///
    /// `packet` is the full 24-byte header + payload suitable for writing
    /// directly to a socket.
    ///
    /// Return `Some(bytes)` to deliver (possibly modified) bytes, or `None` to
    /// silently drop this delivery to this particular user.
    async fn post_route(&self, packet: &Bytes) -> Option<Bytes>;
}

// ---------------------------------------------------------------------------
// Shared wire-protocol helpers
// ---------------------------------------------------------------------------

/// Build a wire-format buffer from a decoded header + payload.
fn build_wire(header: &PacketHeader, payload: &Bytes) -> Vec<u8> {
    let hdr = header.encode_header();
    let mut data = Vec::with_capacity(hdr.len() + payload.len());
    data.extend_from_slice(&hdr);
    data.extend_from_slice(payload);
    data
}

/// Perform a length-prefixed request/response exchange over a stream whose
/// read and write halves are split.
///
/// Returns `None` on I/O error, timeout, or explicit drop signal (zero-length
/// response).
async fn length_prefixed_exchange<W, R>(
    writer: &mut W,
    reader: &mut R,
    wire_bytes: &[u8],
) -> Result<Option<Bytes>, std::io::Error>
where
    W: AsyncWriteExt + Unpin,
    R: AsyncReadExt + Unpin,
{
    // Write: [4 B BE total_len][wire_bytes]
    let len_be = (wire_bytes.len() as u32).to_be_bytes();
    writer.write_all(&len_be).await?;
    writer.write_all(wire_bytes).await?;
    writer.flush().await?;

    // Read: [4 B BE total_len][response_bytes]
    let mut len_buf = [0u8; 4];
    reader.read_exact(&mut len_buf).await?;
    let resp_len = u32::from_be_bytes(len_buf) as usize;

    if resp_len == 0 {
        return Ok(None); // explicit drop signal
    }

    let mut resp = vec![0u8; resp_len];
    reader.read_exact(&mut resp).await?;
    Ok(Some(Bytes::from(resp)))
}

// ---------------------------------------------------------------------------
// No-op interceptor — zero-overhead pass-through
// ---------------------------------------------------------------------------

/// An interceptor that performs no transformation.
///
/// When no `--intercept-*` flag is given on the CLI the router uses this
/// implementation internally.  The compiler will inline / devirtualise the
/// calls away in release builds.
pub struct NoopInterceptor;

#[async_trait]
impl Interceptor for NoopInterceptor {
    #[inline]
    async fn pre_route(
        &self,
        _header: &PacketHeader,
        payload: &Bytes,
    ) -> Option<(PacketHeader, Bytes)> {
        Some((_header.clone(), payload.clone()))
    }

    #[inline]
    async fn post_route(&self, packet: &Bytes) -> Option<Bytes> {
        Some(packet.clone())
    }
}

// ---------------------------------------------------------------------------
// Unix-socket interceptor (local IPC) — unix only
// ---------------------------------------------------------------------------

/// Forwards each packet to an external process over a **Unix-domain socket**.
///
/// A new connection is established per packet — simple, robust against
/// processor restarts, and the connect() overhead is ~a few µs.
///
/// **Not available on Windows.**  Use the TCP or subprocess backends instead.
#[cfg(unix)]
mod unix_socket_backend {
    use super::*;

    pub struct UnixSocketInterceptor {
        pub socket_path: String,
        pub timeout: Duration,
    }

    impl UnixSocketInterceptor {
        pub fn new(socket_path: String, timeout_ms: u64) -> Self {
            Self {
                socket_path,
                timeout: Duration::from_millis(timeout_ms),
            }
        }

        pub async fn round_trip(&self, wire_bytes: &[u8]) -> Option<Bytes> {
            let result = tokio::time::timeout(self.timeout, async {
                let mut stream = UnixStream::connect(&self.socket_path).await?;
                let (mut rh, mut wh) = stream.split();
                length_prefixed_exchange(&mut wh, &mut rh, wire_bytes).await
            })
            .await;

            super::process_result(result, "Unix-socket", &self.socket_path, self.timeout).await
        }
    }

    #[async_trait]
    impl Interceptor for UnixSocketInterceptor {
    async fn pre_route(
        &self,
        header: &PacketHeader,
        payload: &Bytes,
    ) -> Option<(PacketHeader, Bytes)> {
        let data = build_wire(header, payload);
        let resp = self.round_trip(&data).await?;
        match PacketHeader::decode(resp) {
            Ok((new_header, new_payload)) => Some((new_header, new_payload)),
            Err(e) => {
                tracing::warn!("intercept pre_route: failed to decode response: {e}");
                None
            }
        }
    }

    async fn post_route(&self, packet: &Bytes) -> Option<Bytes> {
        self.round_trip(packet).await
    }
}
} // end mod unix_socket_backend

#[cfg(unix)]
pub use unix_socket_backend::UnixSocketInterceptor;

// ---------------------------------------------------------------------------
// TCP interceptor (local or remote)
// ---------------------------------------------------------------------------

/// Forwards each packet to an external process over a **TCP connection**.
///
/// Supports both localhost (`127.0.0.1:9000`) and remote hosts
/// (`192.168.1.100:9000`), e.g. a GPU server running AI inference.
///
/// Per-request connection model keeps things simple and auto-recovers from
/// peer disconnects.
pub struct TcpInterceptor {
    addr: String,
    timeout: Duration,
}

impl TcpInterceptor {
    /// Create a new TCP interceptor.
    ///
    /// `addr` — `host:port` string, e.g. `"127.0.0.1:9000"` or
    /// `"10.0.0.5:9000"`.
    pub fn new(addr: String, timeout_ms: u64) -> Self {
        Self {
            addr,
            timeout: Duration::from_millis(timeout_ms),
        }
    }

    async fn round_trip(&self, wire_bytes: &[u8]) -> Option<Bytes> {
        let result = tokio::time::timeout(self.timeout, async {
            let mut stream = TcpStream::connect(&self.addr).await?;
            stream.set_nodelay(true)?;
            let (mut rh, mut wh) = stream.split();
            let resp = length_prefixed_exchange(&mut wh, &mut rh, wire_bytes).await?;
            let _ = wh.shutdown().await;
            Ok::<Option<Bytes>, std::io::Error>(resp)
        })
        .await;

        process_result(result, "TCP", &self.addr, self.timeout).await
    }
}

#[async_trait]
impl Interceptor for TcpInterceptor {
    async fn pre_route(
        &self,
        header: &PacketHeader,
        payload: &Bytes,
    ) -> Option<(PacketHeader, Bytes)> {
        let data = build_wire(header, payload);
        let resp = self.round_trip(&data).await?;
        match PacketHeader::decode(resp) {
            Ok((new_header, new_payload)) => Some((new_header, new_payload)),
            Err(e) => {
                tracing::warn!("intercept pre_route (TCP): failed to decode response: {e}");
                None
            }
        }
    }

    async fn post_route(&self, packet: &Bytes) -> Option<Bytes> {
        self.round_trip(packet).await
    }
}

// ---------------------------------------------------------------------------
// Subprocess interceptor (stdin/stdout child process)
// ---------------------------------------------------------------------------

/// Spawns a **persistent child process** and communicates with it via
/// stdin/stdout using the same length-prefixed wire protocol.
///
/// ## Advantages over socket-based backends
///
/// - No need to start a separate server — just pass a command.
/// - The process is automatically restarted if it crashes.
/// - Works everywhere (no Unix socket dependency on Windows).
///
/// ## Limitations
///
/// - All requests are **serialised** through one process instance.
///   For concurrent processing, use the Unix-socket or TCP backends and run
///   multiple workers behind the socket.
/// - The child process **must** implement the loop: read length, read packet,
///   process, write length, write packet — indefinitely.  See the Python
///   example in `examples/intercept_echo.py`.
pub struct SubprocessInterceptor {
    cmd: String,
    args: Vec<String>,
    timeout: Duration,
    /// Serialised access to the (stdin, stdout) pair of the running child.
    inner: Arc<TokioMutex<Option<SubprocessHandles>>>,
}

struct SubprocessHandles {
    stdin: tokio::process::ChildStdin,
    stdout: tokio::process::ChildStdout,
    child: tokio::process::Child,
}

impl SubprocessInterceptor {
    /// Create a new subprocess interceptor.
    ///
    /// `cmd` — path to the executable (e.g. `"python3"`).
    /// `args` — arguments, including the script path
    ///   (e.g. `vec!["ai_filter.py"]`).
    pub fn new(cmd: String, args: Vec<String>, timeout_ms: u64) -> Self {
        Self {
            cmd,
            args,
            timeout: Duration::from_millis(timeout_ms),
            inner: Arc::new(TokioMutex::new(None)),
        }
    }

    /// Check whether the child is still alive; if not, spawn a new one.
    async fn ensure_alive(
        handles: &mut Option<SubprocessHandles>,
        cmd: &str,
        args: &[String],
    ) -> Result<(), std::io::Error> {
        // Check current health.
        if let Some(h) = handles.as_mut() {
            match h.child.try_wait() {
                Ok(Some(status)) => {
                    tracing::warn!(
                        "intercept subprocess exited with {status}, restarting..."
                    );
                    *handles = None; // drop old handles
                }
                Ok(None) => return Ok(()), // still running
                Err(e) => {
                    tracing::warn!("intercept subprocess wait error: {e}, restarting...");
                    *handles = None;
                }
            }
        }

        // Spawn.
        let mut child = tokio::process::Command::new(cmd)
            .args(args)
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::piped())
            .stderr(std::process::Stdio::inherit())
            .kill_on_drop(true)
            .spawn()?;

        let stdin = child.stdin.take().expect("stdin not captured");
        let stdout = child.stdout.take().expect("stdout not captured");

        tracing::info!(
            cmd = %cmd,
            args = ?args,
            pid = child.id(),
            "intercept subprocess spawned"
        );

        *handles = Some(SubprocessHandles {
            stdin,
            stdout,
            child,
        });
        Ok(())
    }

    async fn round_trip(&self, wire_bytes: &[u8]) -> Option<Bytes> {
        // Lock the inner mutex — this serialises all requests through the
        // single child process.  The lock is held for the full round-trip.
        let mut guard = self.inner.lock().await;

        // Ensure the process is alive (or spawn it).
        if let Err(e) =
            Self::ensure_alive(&mut guard, &self.cmd, &self.args).await
        {
            tracing::error!("intercept subprocess: failed to spawn: {e}");
            return None;
        }

        let handles = guard.as_mut().expect("just ensured alive");

        let result = tokio::time::timeout(self.timeout, async {
            length_prefixed_exchange(
                &mut handles.stdin,
                &mut handles.stdout,
                wire_bytes,
            )
            .await
        })
        .await;

        drop(guard); // unlock before processing result

        process_result(result, "subprocess", &self.cmd, self.timeout).await
    }
}

#[async_trait]
impl Interceptor for SubprocessInterceptor {
    async fn pre_route(
        &self,
        header: &PacketHeader,
        payload: &Bytes,
    ) -> Option<(PacketHeader, Bytes)> {
        let data = build_wire(header, payload);
        let resp = self.round_trip(&data).await?;
        match PacketHeader::decode(resp) {
            Ok((new_header, new_payload)) => Some((new_header, new_payload)),
            Err(e) => {
                tracing::warn!(
                    "intercept pre_route (subprocess): failed to decode response: {e}"
                );
                None
            }
        }
    }

    async fn post_route(&self, packet: &Bytes) -> Option<Bytes> {
        self.round_trip(packet).await
    }
}

// ---------------------------------------------------------------------------
// Result processing helper
// ---------------------------------------------------------------------------

/// Unwrap the nested `Result<Option<Bytes>>` from a timed I/O exchange,
/// logging appropriate warnings on failure.
async fn process_result(
    result: Result<Result<Option<Bytes>, std::io::Error>, tokio::time::error::Elapsed>,
    backend: &str,
    target: &str,
    timeout: Duration,
) -> Option<Bytes> {
    match result {
        Ok(Ok(Some(bytes))) => Some(bytes),
        Ok(Ok(None)) => {
            tracing::debug!(
                "intercept ({backend}): external processor dropped packet"
            );
            None
        }
        Ok(Err(e)) => {
            tracing::warn!(
                backend,
                target,
                error = %e,
                "intercept: I/O error, dropping packet"
            );
            None
        }
        Err(_elapsed) => {
            tracing::warn!(
                backend,
                target,
                timeout_ms = timeout.as_millis(),
                "intercept: timeout, dropping packet"
            );
            None
        }
    }
}

// ---------------------------------------------------------------------------
// Chain interceptor — pipeline multiple interceptors sequentially
// ---------------------------------------------------------------------------

/// Runs a list of interceptors **in order** for each hook.
///
/// `pre_route` chains the output of interceptor *i* as the input to
/// interceptor *i+1*.  If any interceptor returns `None` the chain stops
/// and the packet is dropped.  `post_route` behaves identically.
///
/// Useful for composing independent concerns:
/// ```ignore
/// ChainInterceptor::new(vec![
///     Arc::new(auth_filter),      // 1. drop unauthorised senders
///     Arc::new(format_converter), // 2. normalise payload
///     Arc::new(ai_predictor),     // 3. enrich with AI
/// ])
/// ```
pub struct ChainInterceptor {
    chain: Vec<Arc<dyn Interceptor>>,
}

impl ChainInterceptor {
    pub fn new(chain: Vec<Arc<dyn Interceptor>>) -> Self {
        assert!(!chain.is_empty(), "ChainInterceptor requires at least one interceptor");
        Self { chain }
    }
}

#[async_trait]
impl Interceptor for ChainInterceptor {
    async fn pre_route(
        &self,
        header: &PacketHeader,
        payload: &Bytes,
    ) -> Option<(PacketHeader, Bytes)> {
        let mut state = (header.clone(), payload.clone());
        for ic in &self.chain {
            state = ic.pre_route(&state.0, &state.1).await?;
        }
        Some(state)
    }

    async fn post_route(&self, packet: &Bytes) -> Option<Bytes> {
        let mut state = packet.clone();
        for ic in &self.chain {
            state = ic.post_route(&state).await?;
        }
        Some(state)
    }
}

// ---------------------------------------------------------------------------
// Split interceptor — different backends for pre_route vs post_route
// ---------------------------------------------------------------------------

/// Delegates `pre_route` and `post_route` to **different** interceptors.
///
/// This lets you route incoming data and outgoing data through distinct
/// processing pipelines:
///
/// ```ignore
/// SplitInterceptor::new(
///     // pre_route: validate and normalise raw sensor data
///     Arc::new(UnixSocketInterceptor::new("/tmp/motion_filter.sock", 50)),
///     // post_route: add AI predictions before delivery
///     Arc::new(TcpInterceptor::new("10.0.0.5:9000", 200)),
/// )
/// ```
///
/// Either side can be `NoopInterceptor` to skip interception at that point.
pub struct SplitInterceptor {
    pre: Arc<dyn Interceptor>,
    post: Arc<dyn Interceptor>,
}

impl SplitInterceptor {
    /// Create a split interceptor.
    ///
    /// `pre` — used for `pre_route` (ingress).
    /// `post` — used for `post_route` (egress, per-delivery).
    pub fn new(pre: Arc<dyn Interceptor>, post: Arc<dyn Interceptor>) -> Self {
        Self { pre, post }
    }
}

#[async_trait]
impl Interceptor for SplitInterceptor {
    async fn pre_route(
        &self,
        header: &PacketHeader,
        payload: &Bytes,
    ) -> Option<(PacketHeader, Bytes)> {
        self.pre.pre_route(header, payload).await
    }

    async fn post_route(&self, packet: &Bytes) -> Option<Bytes> {
        self.post.post_route(packet).await
    }
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;
    use gateway_protocol::{PacketType, TargetType, HEADER_LEN};

    // -- NoopInterceptor ----------------------------------------------------

    #[tokio::test]
    async fn noop_pre_route_passes_through() {
        let ic = NoopInterceptor;
        let header = PacketHeader::new(
            PacketType::AiEvent,
            TargetType::Broadcast,
            "room1",
            "user1",
            42,
            5,
        )
        .unwrap();
        let payload = Bytes::from_static(b"hello");

        let result = ic.pre_route(&header, &payload).await;
        assert!(result.is_some());
        let (h, p) = result.unwrap();
        assert_eq!(h, header);
        assert_eq!(p, payload);
    }

    #[tokio::test]
    async fn noop_post_route_passes_through() {
        let ic = NoopInterceptor;
        let header = PacketHeader::new(
            PacketType::AiEvent,
            TargetType::Broadcast,
            "room1",
            "user1",
            42,
            5,
        )
        .unwrap();
        let packet = header.encode(b"hello");

        let result = ic.post_route(&packet).await;
        assert_eq!(result, Some(packet));
    }

    // -- Wire helpers -------------------------------------------------------

    #[test]
    fn build_wire_roundtrips() {
        let header = PacketHeader::new(
            PacketType::SystemCmd,
            TargetType::Unicast,
            "room1",
            "user1",
            1,
            3,
        )
        .unwrap();
        let payload = Bytes::from_static(b"abc");
        let wire = build_wire(&header, &payload);
        assert_eq!(wire.len(), HEADER_LEN + 3);
        let decoded = PacketHeader::decode(Bytes::from(wire)).unwrap();
        assert_eq!(decoded.0, header);
        assert_eq!(decoded.1.as_ref(), b"abc");
    }

    // -- UnixSocketInterceptor (unix only) ----------------------------------

    #[cfg(unix)]
    #[test]
    fn unix_interceptor_creation() {
        let ic = UnixSocketInterceptor::new("/tmp/test.sock".into(), 100);
        assert_eq!(ic.socket_path, "/tmp/test.sock");
        assert_eq!(ic.timeout, Duration::from_millis(100));
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn unix_interceptor_missing_socket_returns_none() {
        let ic = UnixSocketInterceptor::new(
            "/tmp/ws_gateway_definitely_missing.sock".into(),
            200,
        );
        let header = PacketHeader::new(
            PacketType::Heartbeat,
            TargetType::Broadcast,
            "r1",
            "u1",
            0,
            0,
        )
        .unwrap();
        let result = ic.pre_route(&header, &Bytes::new()).await;
        assert!(result.is_none(), "missing socket should return None");
    }

    // -- TcpInterceptor -----------------------------------------------------

    #[test]
    fn tcp_interceptor_creation() {
        let ic = TcpInterceptor::new("127.0.0.1:9000".into(), 200);
        assert_eq!(ic.addr, "127.0.0.1:9000");
        assert_eq!(ic.timeout, Duration::from_millis(200));
    }

    #[tokio::test]
    async fn tcp_interceptor_connection_refused_returns_none() {
        // Connect to a port nothing is listening on.
        let ic = TcpInterceptor::new("127.0.0.1:19999".into(), 300);
        let header = PacketHeader::new(
            PacketType::Heartbeat,
            TargetType::Broadcast,
            "r1",
            "u1",
            0,
            0,
        )
        .unwrap();
        let result = ic.pre_route(&header, &Bytes::new()).await;
        assert!(result.is_none(), "refused connection should return None");
    }

    // -- SubprocessInterceptor ----------------------------------------------

    #[test]
    fn subprocess_interceptor_creation() {
        let ic = SubprocessInterceptor::new(
            "python3".into(),
            vec!["filter.py".into()],
            500,
        );
        assert_eq!(ic.cmd, "python3");
        assert_eq!(ic.args, vec!["filter.py"]);
        assert_eq!(ic.timeout, Duration::from_millis(500));
    }

    // -- ChainInterceptor ---------------------------------------------------

    #[tokio::test]
    async fn chain_runs_all_pre_route() {
        // Two noop interceptors chained — data passes through both.
        let chain = ChainInterceptor::new(vec![
            Arc::new(NoopInterceptor),
            Arc::new(NoopInterceptor),
        ]);
        let header = PacketHeader::new(
            PacketType::AiEvent,
            TargetType::Broadcast,
            "room1",
            "user1",
            1,
            4,
        )
        .unwrap();
        let payload = Bytes::from_static(b"data");

        let result = chain.pre_route(&header, &payload).await;
        assert!(result.is_some());
        let (h, p) = result.unwrap();
        assert_eq!(h, header);
        assert_eq!(p, payload);
    }

    #[tokio::test]
    async fn chain_runs_all_post_route() {
        let chain = ChainInterceptor::new(vec![
            Arc::new(NoopInterceptor),
            Arc::new(NoopInterceptor),
        ]);
        let header = PacketHeader::new(
            PacketType::AiEvent,
            TargetType::Broadcast,
            "room1",
            "user1",
            1,
            5,
        )
        .unwrap();
        let packet = header.encode(b"hello");

        let result = chain.post_route(&packet).await;
        assert_eq!(result, Some(packet));
    }

    // -- SplitInterceptor ---------------------------------------------------

    #[tokio::test]
    async fn split_pre_and_post_are_separate() {
        let split = SplitInterceptor::new(
            Arc::new(NoopInterceptor),  // pre: pass-through
            Arc::new(NoopInterceptor),  // post: pass-through
        );
        let header = PacketHeader::new(
            PacketType::SystemCmd,
            TargetType::Unicast,
            "room1",
            "user1",
            1,
            3,
        )
        .unwrap();
        let payload = Bytes::from_static(b"abc");
        let packet = header.encode(&payload);

        let pre = split.pre_route(&header, &payload).await;
        assert!(pre.is_some());

        let post = split.post_route(&packet).await;
        assert_eq!(post, Some(packet));
    }
}
