# 数据流拦截系统（Interceptor System）

> 状态：**已实现**。本文档描述 ws_gateway 的拦截器架构、所有后端、线协议和使用方式。

---

## 1. 概念

**拦截点** 是在网关数据通路上的两个钩子（hook），允许外部进程在数据流入和流出时检查、修改或丢弃数据包：

```
                          ┌── pre_route ──┐
UDP :9999 ──► decode() ──►│               │──► Router::route() ──► dispatch()
WS  :8080 ──► decode() ──►│  (入口拦截)     │                          │
                          └───────────────┘         ┌── post_route ──┐
                                                     │               │──► WS frame
                                                     │  (出口拦截)     │
                                                     └───────────────┘
```

| 拦截点 | 调用位置 | 拦截内容 | 调用频率 |
|--------|---------|---------|---------|
| **pre_route** | 解码后、路由前 | `(PacketHeader, Bytes payload)` | 每收到一个包一次 |
| **post_route** | 编码后、推入发送队列前 | 完整线格式 `Bytes` (header+payload) | 每发送给一个用户一次 |

**pre_route 让外部进程可以：** 鉴权（拒绝未授权发送者）、数据校验、格式转换、修改路由目标。

**post_route 让外部进程可以：** 按用户定制输出、AI 推理注入、审计日志、内容过滤。

---

## 2. 拦截器后端

### 2.1 NoopInterceptor（直通）

不启用任何拦截时的默认后端。编译为无操作，零开销。

```bash
# 不传任何 --intercept-* 参数即为直通模式
./gateway
```

### 2.2 UnixSocketInterceptor（本地 IPC）

通过 Unix domain socket 与本机另一个进程通信。

```bash
./gateway --intercept-socket /tmp/gateway_filter.sock
```

| 属性 | 值 |
|------|-----|
| 传输 | Unix domain socket (stream) |
| 延迟 | ~5–20 µs |
| 连接模型 | 每包新建连接（支持处理器随时重启） |
| 适用 | 本机 Python/Go/C++ 处理进程 |

**外部进程示例（Python）：**

```python
import socket, os, struct

os.unlink("/tmp/gateway_filter.sock")  # 清理旧文件
server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
server.bind("/tmp/gateway_filter.sock")
server.listen(128)

while True:
    conn, _ = server.accept()
    with conn.makefile("rwb") as f:
        # 读: [4B BE len][24B header][NB payload]
        total_len = struct.unpack("!I", f.read(4))[0]
        wire = f.read(total_len)
        
        # 处理（此处为 echo，可替换为任意逻辑）
        result = wire  # 原样返回
        
        # 写: [4B BE len][24B header][NB payload]
        f.write(struct.pack("!I", len(result)))
        f.write(result)
    conn.close()
```

### 2.3 TcpInterceptor（远程）

通过 TCP 连接本地或远程处理进程。

```bash
# 本机
./gateway --intercept-tcp 127.0.0.1:9000

# 远程 GPU 推理服务器
./gateway --intercept-tcp 10.0.0.5:9000
```

| 属性 | 值 |
|------|-----|
| 传输 | TCP stream（启用 TCP_NODELAY） |
| 延迟 | ~100 µs–1 ms（局域网） |
| 连接模型 | 每包新建连接 |
| 适用 | 远程 AI 推理、跨主机处理 |

**TCP 服务器示例：** 参考 `examples/intercept_echo.py --tcp 0.0.0.0:9000`

### 2.4 SubprocessInterceptor（子进程）

直接启动一个子进程，通过 stdin/stdout 通信。

```bash
./gateway --intercept-cmd python3 ai_filter.py
# 或带参数
./gateway --intercept-cmd /usr/local/bin/my_filter --verbose --mode fast
```

| 属性 | 值 |
|------|-----|
| 传输 | 子进程 stdin/stdout |
| 延迟 | ~10–50 µs |
| 连接模型 | 持久进程（崩溃自动重启） |
| 限制 | 所有请求串行经过一个进程实例 |
| 适用 | 简单场景，无需启动额外服务 |

**要点：** 子进程必须无限循环读取 stdin、处理、写入 stdout。

```python
import sys, struct

while True:
    # 读
    len_buf = sys.stdin.buffer.read(4)
    if not len_buf:
        break
    total_len = struct.unpack("!I", len_buf)[0]
    wire = sys.stdin.buffer.read(total_len)
    
    # 处理
    result = wire  # 你的逻辑
    
    # 写
    sys.stdout.buffer.write(struct.pack("!I", len(result)))
    sys.stdout.buffer.write(result)
    sys.stdout.buffer.flush()
```

---

## 3. 线协议

所有后端共享同一套长度前缀协议：

```
请求:   [4 字节 BE 总长度][24 字节 header][N 字节 payload]
响应:   [4 字节 BE 总长度][24 字节 header][N 字节 payload]
```

| 响应 | 含义 |
|------|------|
| `[4B len][data...]` | 正常返回，网关继续处理 |
| `[0x00 0x00 0x00 0x00]` | **丢包信号** — 网关静默丢弃此包 |

- 外部进程收到和返回的都是完整的线格式包，可以直接使用 `gateway-protocol` 的 encode/decode
- pre_route 响应中的 header 会被重新 decode，因此可以修改路由字段（如改 room_id、改 target_type）
- post_route 响应直接替换原数据包，不重新 decode

---

## 4. 组合器

### 4.1 ChainInterceptor（链式拦截）

多个拦截器按顺序串联。上一个的输出是下一个的输入。任一返回丢包则整条链中止。

```bash
# 鉴权 → 格式标准化 → AI 推理
./gateway \
  --intercept-socket /tmp/auth.sock \
  --intercept-tcp 192.168.1.100:9000 \
  --intercept-cmd python3 format_converter.py
```

执行顺序：`auth.sock` → `192.168.1.100:9000` → `format_converter.py`

每种 `--intercept-*` 参数可以在命令行出现多次：

```bash
./gateway \
  --intercept-socket /tmp/a.sock \
  --intercept-socket /tmp/b.sock \
  --intercept-socket /tmp/c.sock
```

### 4.2 SplitInterceptor（方向分离拦截）

**CLI 和代码 API 均支持。** 允许 `pre_route` 和 `post_route` 使用不同的拦截器。

**CLI 方式（零协议变更）：**

```bash
# pre_route → 鉴权 + 格式校验
# post_route → AI 推理
./gateway \
  --intercept-pre-socket /tmp/auth.sock \
  --intercept-pre-cmd "python3 validate.py" \
  --intercept-post-tcp 10.0.0.5:9000
```

数据流：
```
UDP/WS ──► pre_route ──► /tmp/auth.sock → validate.py ──► Router
                                                              │
Client ◄── post_route ◄── 10.0.0.5:9000 ◄── dispatch ◄───────┘
```

**代码 API 方式：**

```rust
use intercept::{SplitInterceptor, UnixSocketInterceptor, TcpInterceptor};

let interceptor = SplitInterceptor::new(
    // pre_route: 校验传感器数据
    Arc::new(ChainInterceptor::new(vec![
        Arc::new(UnixSocketInterceptor::new("/tmp/auth.sock", 50)),
    ])),
    // post_route: 给下游加入 AI 预测
    Arc::new(TcpInterceptor::new("10.0.0.5:9000", 200)),
);
```

**关键规则：**
- `--intercept-pre-*` 和 `--intercept-post-*` 启用方向分离模式
- 方向模式下，无前缀的 `--intercept-*` 被忽略
- 外部进程**不需要改代码** — 线协议完全相同
- Windows 上 `--intercept-*-socket` 打印 warning 并跳过

---

## 5. CLI 参数参考

| 参数 | 类型 | 方向 | 说明 |
|------|------|------|------|
| `--intercept-socket <PATH>` | 可重复 | **双向** | Unix domain socket 路径 |
| `--intercept-tcp <HOST:PORT>` | 可重复 | **双向** | TCP 地址 |
| `--intercept-cmd <CMD> [ARGS...]` | — | **双向** | 子进程命令 |
| `--intercept-pre-socket <PATH>` | 可重复 | pre_route | Unix socket — 仅入口 |
| `--intercept-pre-tcp <HOST:PORT>` | 可重复 | pre_route | TCP — 仅入口 |
| `--intercept-pre-cmd <CMD> [ARGS...]` | — | pre_route | 子进程 — 仅入口 |
| `--intercept-post-socket <PATH>` | 可重复 | post_route | Unix socket — 仅出口 |
| `--intercept-post-tcp <HOST:PORT>` | 可重复 | post_route | TCP — 仅出口 |
| `--intercept-post-cmd <CMD> [ARGS...]` | — | post_route | 子进程 — 仅出口 |
| `--intercept-timeout-ms <MS>` | u64 | — | 单个包的超时时间（默认 100ms） |

> 使用 `--intercept-pre-*` 或 `--intercept-post-*` 时，无前缀的 `--intercept-*` 被忽略。

```bash
# 查看完整帮助
./gateway --help
```

---

## 6. 参考实现

`examples/intercept_echo.py` 是一个功能完整的 Python 参考实现，支持三种模式：

```bash
# stdin/stdout 模式（用于 --intercept-cmd）
python3 examples/intercept_echo.py

# TCP 服务器模式（用于 --intercept-tcp）
python3 examples/intercept_echo.py --tcp 0.0.0.0:9000

# Unix socket 服务器模式（用于 --intercept-socket）
python3 examples/intercept_echo.py --unix /tmp/gw.sock
```

内置功能：
- 默认 echo（原样返回）
- `--transform` — 给 AiEvent payload 追加标记字节，演示数据修改
- `--drop type=Heartbeat` — 丢弃指定类型的包，演示过滤

---

## 7. 性能考量

| 场景 | 额外延迟 | 说明 |
|------|---------|------|
| NoopInterceptor（无拦截） | 0 µs | `Option<Arc<dyn Interceptor>>` 为 None，编译后 devirtualize |
| Unix socket（空操作 echo） | ~10–30 µs | connect + send + recv |
| TCP localhost（空操作 echo） | ~50–200 µs | 三次握手 + Nagle |
| 子进程 stdin/stdout | ~20–100 µs | 进程间 pipe |
| 远程 TCP（局域网） | ~200–1000 µs | 网络往返 |

> **基准：** 网关无拦截时 P99 = 29 µs。即使加上 Unix socket 拦截，P99 仍在 50 µs 以内，远低于 PRD 目标 500 µs。

**建议：**
- 实时传感器数据（RawMotion）优先用 Unix socket 或子进程，保持低延迟
- AI 推理（AiEvent）可用 TCP 远程，处理时间本身远超网络延迟
- 链式拦截注意每个环节都会增加延迟

---

## 8. 错误处理

| 情况 | 行为 |
|------|------|
| 外部进程无响应 | 等待 `--intercept-timeout-ms` 后**丢包** + WARN 日志 |
| 连接被拒绝 | **丢包** + WARN 日志 |
| 外部进程中途断开 | **丢包** + WARN 日志 |
| 返回数据格式错误（pre_route 无法 decode） | **丢包** + WARN 日志 |
| 返回空数据（len=0） | **丢包** + DEBUG 日志 |
| 子进程崩溃 | 下次请求时**自动重启** + WARN 日志 |
| 子进程无法启动 | **丢包** + ERROR 日志 |

所有情况下网关**不会 panic、不会 crash、不会阻塞**。

---

## 9. 扩展

### 添加新后端

实现 `Interceptor` trait：

```rust
use async_trait::async_trait;
use intercept::Interceptor;

struct MyCustomInterceptor { /* ... */ }

#[async_trait]
impl Interceptor for MyCustomInterceptor {
    async fn pre_route(&self, header: &PacketHeader, payload: &Bytes)
        -> Option<(PacketHeader, Bytes)> {
        // 你的入口逻辑
    }

    async fn post_route(&self, packet: &Bytes) -> Option<Bytes> {
        // 你的出口逻辑
    }
}
```

### 未来可能的后端

- `GrpcInterceptor` — 通过 protobuf 调用远程 gRPC 服务
- `WasmInterceptor` — 内嵌 WASM 沙箱执行用户提交的过滤逻辑
- `NatsInterceptor` — 发布到 NATS 主题，异步处理
- `WebhookInterceptor` — HTTP POST 到云函数
