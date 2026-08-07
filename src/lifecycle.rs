//! Control-plane lifecycle hooks for the smart gateway.
//!
//! Unlike data-plane interceptors (which process every packet), lifecycle
//! hooks fire on connection-level events — user join, leave, kick, room
//! destroy.  These are **fire-and-forget**: the gateway spawns a task to
//! notify the external process and never waits for a response.
//!
//! ## Events
//!
//! | Event        | Code | Trigger                                  |
//! |--------------|------|------------------------------------------|
//! | UserJoined   | 0x01 | New WebSocket connection registered      |
//! | UserLeft     | 0x02 | Connection closed, user unregistered     |
//! | UserKicked   | 0x03 | Duplicate (room, user) — old evicted     |
//! | RoomDestroyed| 0x04 | Last user left, room entry removed       |
//!
//! ## Wire format (same length-prefixed framing as interceptors)
//!
//! ```text
//! Frame: [4 B BE total_len][1 B event_type][1 B room_len][room bytes][1 B user_len][user bytes]
//! ```
//!
//! - `user_len` is 0 for RoomDestroyed (no user_id).
//! - External process does NOT send a response — the gateway disconnects
//!   after sending.

use std::sync::Arc;
use std::time::Duration;
use tokio::io::AsyncWriteExt;
use tokio::net::TcpStream;
#[cfg(unix)]
use tokio::net::UnixStream;
use tokio::sync::Mutex as TokioMutex;

// ---------------------------------------------------------------------------
// Event types
// ---------------------------------------------------------------------------

/// Lifecycle event codes (on the wire).
pub mod event {
    pub const USER_JOINED: u8 = 0x01;
    pub const USER_LEFT: u8 = 0x02;
    pub const USER_KICKED: u8 = 0x03;
    pub const ROOM_CREATED: u8 = 0x04;
    pub const ROOM_DESTROYED: u8 = 0x05;
}

/// Build a wire-format event payload (everything after the 4-byte length
/// prefix).
fn build_event(event_type: u8, room_id: &str, user_id: Option<&str>) -> Vec<u8> {
    let room_bytes = room_id.as_bytes();
    let user_bytes = user_id.unwrap_or("").as_bytes();
    let user_len = if event_type == event::ROOM_CREATED
        || event_type == event::ROOM_DESTROYED
    {
        0u8
    } else {
        user_bytes.len() as u8
    };

    let mut buf = Vec::with_capacity(2 + room_bytes.len() + user_bytes.len());
    buf.push(event_type);
    buf.push(room_bytes.len() as u8);
    buf.extend_from_slice(room_bytes);
    buf.push(user_len);
    if user_len > 0 {
        buf.extend_from_slice(user_bytes);
    }
    buf
}

// ---------------------------------------------------------------------------
// LifecycleHook trait
// ---------------------------------------------------------------------------

/// Fire-and-forget notification hook for control-plane events.
///
/// All methods return immediately — the implementation spawns internal
/// tasks for I/O so the router's hot path is never blocked.
pub trait LifecycleHook: Send + Sync {
    fn notify(&self, event_type: u8, room_id: &str, user_id: Option<&str>);
}

// ---------------------------------------------------------------------------
// No-op hook
// ---------------------------------------------------------------------------

pub struct NoopLifecycleHook;

impl LifecycleHook for NoopLifecycleHook {
    fn notify(&self, _event_type: u8, _room_id: &str, _user_id: Option<&str>) {
        // nothing
    }
}

// ---------------------------------------------------------------------------
// Unix-socket notifier — unix only
// ---------------------------------------------------------------------------

#[cfg(unix)]
mod unix_socket_lifecycle {
    use super::*;

    pub struct UnixSocketLifecycle {
        pub socket_path: String,
        pub timeout: Duration,
    }

    impl UnixSocketLifecycle {
        pub fn new(socket_path: String, timeout_ms: u64) -> Self {
            Self {
                socket_path,
                timeout: Duration::from_millis(timeout_ms),
            }
        }
    }

    impl LifecycleHook for UnixSocketLifecycle {
        fn notify(&self, event_type: u8, room_id: &str, user_id: Option<&str>) {
            let payload = super::build_event(event_type, room_id, user_id);
            let path = self.socket_path.clone();
            let timeout = self.timeout;

            tokio::spawn(async move {
                let result = tokio::time::timeout(timeout, async {
                    let mut stream = UnixStream::connect(&path).await?;
                    let len_be = (payload.len() as u32).to_be_bytes();
                    stream.write_all(&len_be).await?;
                    stream.write_all(&payload).await?;
                    stream.shutdown().await?;
                    Ok::<(), std::io::Error>(())
                })
                .await;

                if let Err(_elapsed) = result {
                    tracing::warn!("lifecycle Unix-socket: send timeout");
                } else if let Err(e) = result.unwrap() {
                    tracing::warn!("lifecycle Unix-socket: I/O error: {e}");
                }
            });
        }
    }
}

#[cfg(unix)]
pub use unix_socket_lifecycle::UnixSocketLifecycle;

// ---------------------------------------------------------------------------
// TCP notifier
// ---------------------------------------------------------------------------

pub struct TcpLifecycle {
    addr: String,
    timeout: Duration,
}

impl TcpLifecycle {
    pub fn new(addr: String, timeout_ms: u64) -> Self {
        Self {
            addr,
            timeout: Duration::from_millis(timeout_ms),
        }
    }
}

impl LifecycleHook for TcpLifecycle {
    fn notify(&self, event_type: u8, room_id: &str, user_id: Option<&str>) {
        let payload = build_event(event_type, room_id, user_id);
        let addr = self.addr.clone();
        let timeout = self.timeout;

        tokio::spawn(async move {
            let result = tokio::time::timeout(timeout, async {
                let mut stream = TcpStream::connect(&addr).await?;
                stream.set_nodelay(true)?;
                let len_be = (payload.len() as u32).to_be_bytes();
                stream.write_all(&len_be).await?;
                stream.write_all(&payload).await?;
                stream.shutdown().await?;
                Ok::<(), std::io::Error>(())
            })
            .await;

            if let Err(_elapsed) = result {
                tracing::warn!("lifecycle TCP: send timeout");
            } else if let Err(e) = result.unwrap() {
                tracing::warn!("lifecycle TCP: I/O error: {e}");
            }
        });
    }
}

// ---------------------------------------------------------------------------
// Subprocess notifier
// ---------------------------------------------------------------------------

/// Sends events to a persistent child process via stdin.
///
/// The process is spawned once and kept alive; stdin writes are serialised
/// through a mutex.  If the process dies it is NOT automatically restarted
/// (lifecycle events are best-effort).
pub struct SubprocessLifecycle {
    cmd: String,
    args: Vec<String>,
    timeout: Duration,
    inner: Arc<TokioMutex<Option<tokio::process::ChildStdin>>>,
}

impl SubprocessLifecycle {
    pub fn new(cmd: String, args: Vec<String>, timeout_ms: u64) -> Self {
        Self {
            cmd,
            args,
            timeout: Duration::from_millis(timeout_ms),
            inner: Arc::new(TokioMutex::new(None)),
        }
    }

    async fn ensure_spawned(inner: &TokioMutex<Option<tokio::process::ChildStdin>>,
                            cmd: &str, args: &[String]) {
        let mut guard = inner.lock().await;
        if guard.is_some() {
            return;
        }

        match tokio::process::Command::new(cmd)
            .args(args)
            .stdin(std::process::Stdio::piped())
            .stdout(std::process::Stdio::null())
            .stderr(std::process::Stdio::inherit())
            .kill_on_drop(true)
            .spawn()
        {
            Ok(mut child) => {
                let stdin = child.stdin.take().expect("stdin not captured");
                tracing::info!(
                    cmd = %cmd, args = ?args, pid = child.id(),
                    "lifecycle subprocess spawned"
                );
                // Detach the child — we only need stdin.
                tokio::spawn(async move {
                    let _ = child.wait().await;
                    tracing::warn!("lifecycle subprocess exited");
                });
                *guard = Some(stdin);
            }
            Err(e) => {
                tracing::error!("lifecycle subprocess: failed to spawn: {e}");
            }
        }
    }
}

impl LifecycleHook for SubprocessLifecycle {
    fn notify(&self, event_type: u8, room_id: &str, user_id: Option<&str>) {
        let payload = build_event(event_type, room_id, user_id);
        let inner = Arc::clone(&self.inner);
        let cmd = self.cmd.clone();
        let args = self.args.clone();
        let timeout = self.timeout;

        tokio::spawn(async move {
            Self::ensure_spawned(&inner, &cmd, &args).await;

            let mut guard = inner.lock().await;
            let mut write_ok = true;

            if let Some(stdin) = guard.as_mut() {
                let len_be = (payload.len() as u32).to_be_bytes();
                let result = tokio::time::timeout(timeout, async {
                    stdin.write_all(&len_be).await?;
                    stdin.write_all(&payload).await?;
                    Ok::<(), std::io::Error>(())
                })
                .await;

                match result {
                    Ok(Ok(())) => { /* delivered */ }
                    Ok(Err(e)) => {
                        tracing::warn!("lifecycle subprocess: write error: {e}");
                        write_ok = false;
                    }
                    Err(_elapsed) => {
                        tracing::warn!("lifecycle subprocess: write timeout");
                        write_ok = false;
                    }
                }
            }

            if !write_ok {
                *guard = None; // drop broken handle
            }
        });
    }
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn build_event_user_joined() {
        let payload = build_event(event::USER_JOINED, "ninja1", Some("alice"));
        // [event_type=1B][room_len=1B][room=6B][user_len=1B][user=5B] = 14
        assert_eq!(payload.len(), 14);
        assert_eq!(payload[0], event::USER_JOINED);
        assert_eq!(payload[1], 6); // room_len
        assert_eq!(&payload[2..8], b"ninja1");
        assert_eq!(payload[8], 5); // user_len
        assert_eq!(&payload[9..14], b"alice");
    }

    #[test]
    fn build_event_room_destroyed() {
        let payload = build_event(event::ROOM_DESTROYED, "lobby", None);
        assert_eq!(payload[0], event::ROOM_DESTROYED);
        assert_eq!(payload[1], 5); // room_len
        assert_eq!(&payload[2..7], b"lobby");
        assert_eq!(payload[7], 0); // user_len = 0
        assert_eq!(payload.len(), 8);
    }

    #[test]
    fn build_event_room_created() {
        let payload = build_event(event::ROOM_CREATED, "ninja1", None);
        assert_eq!(payload[0], event::ROOM_CREATED);
        assert_eq!(payload[1], 6); // room_len
        assert_eq!(&payload[2..8], b"ninja1");
        assert_eq!(payload[8], 0); // user_len = 0
        assert_eq!(payload.len(), 9);
    }

    #[test]
    fn build_event_user_kicked() {
        let payload = build_event(event::USER_KICKED, "room1", Some("bob"));
        assert_eq!(payload[0], event::USER_KICKED);
    }

    #[test]
    fn build_event_user_left() {
        let payload = build_event(event::USER_LEFT, "test", Some("carol"));
        assert_eq!(payload[0], event::USER_LEFT);
    }

    #[test]
    fn build_event_short_room_name() {
        let payload = build_event(event::USER_JOINED, "r1", Some("u1"));
        assert_eq!(payload[1], 2); // room_len = 2
        // Layout: [event:1][room_len:1][room:2][user_len:1][user:2]
        assert_eq!(payload[2 + 2], 2); // user_len at offset 4
    }

    #[test]
    fn noop_hook_does_nothing() {
        let hook = NoopLifecycleHook;
        hook.notify(event::USER_JOINED, "room", Some("user"));
        hook.notify(event::USER_LEFT, "room", Some("user"));
        hook.notify(event::USER_KICKED, "room", Some("user"));
        hook.notify(event::ROOM_DESTROYED, "room", None);
        // No panic = pass
    }

    #[cfg(unix)]
    #[test]
    fn unix_lifecycle_creation() {
        let hook = UnixSocketLifecycle::new("/tmp/lc.sock".into(), 100);
        assert_eq!(hook.socket_path, "/tmp/lc.sock");
    }

    #[test]
    fn tcp_lifecycle_creation() {
        let hook = TcpLifecycle::new("127.0.0.1:9999".into(), 100);
        assert_eq!(hook.addr, "127.0.0.1:9999");
    }

    #[test]
    fn subprocess_lifecycle_creation() {
        let hook = SubprocessLifecycle::new("cat".into(), vec![], 200);
        assert_eq!(hook.cmd, "cat");
        assert!(hook.args.is_empty());
    }
}
