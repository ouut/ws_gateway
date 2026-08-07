# ws_gateway 常见问题

## 1. 这个项目是做什么的？

一个用 Rust 编写的高性能二进制数据总线（Smart Gateway），用于在运动传感器、Web 前端和 AI 预测节点之间做实时消息路由。

**核心理念：**

- 所有参与者都是平等的客户端——传感器、浏览器、AI 节点地位相同
- 24 字节定长二进制包头 + 可变 payload，零拷贝路由
- 网关只解析包头中的路由字段，**不检查 payload 内容**

**监听端口：**

| 端口 | 协议 | 用途 |
|------|------|------|
| 8080 | HTTP / WebSocket | WS 连接 + 静态文件 |
| 9999 | UDP | 传感器数据摄入 |
| 9090 | HTTP | Prometheus 指标 |

### 快速上手

```bash
cd ws_gateway

# macOS（已有预编译二进制）
./gateway

# 或从源码编译
cargo build --release && ./target/release/gateway

# 自定义端口
./gateway --ws 0.0.0.0:3000 --metrics 0.0.0.0:3001
```

### 客户端连接

**WebSocket（浏览器 / AI 客户端）**：

```
ws://localhost:8080/ws?room=<房间名>&user=<用户名>
```

- `room`：房间 ID，最长 6 字节 ASCII
- `user`：用户 ID，最长 8 字节 ASCII
- 无认证（仅限可信局域网环境）

### Demo

启动网关后访问 `http://localhost:8080/`，可以看到：

- **Chat Demo**（`/chat.html`）——打开两个标签页即可测试多人实时聊天
- **JavaScript SDK**（`gateway_protocol.js`）——可直接下载协议库

### 性能

- P99 延迟：**29 µs**
- 吞吐量：**108,696 msg/s**（200 客户端 × 50 消息）

### 项目结构

| 目录/文件 | 说明 |
|-----------|------|
| `src/main.rs` | 入口，CLI 参数解析 |
| `src/routing.rs` | 路由核心（DashMap + 有界 channel） |
| `src/network.rs` | UDP 接收 + WS 服务器 + 心跳 |
| `src/observability.rs` | 日志 + Prometheus 指标 |
| `public/chat.html` | 多人聊天 Demo |
| `public/index.html` | 着陆页 |
| `public/gateway_protocol.js` | JS 客户端 SDK |
| `client_sdk/python/` | Python 客户端 SDK |
| `examples/stress.rs` | 压力测试 |
| `tests/integration_test.rs` | 集成测试（13 个） |

---

## 2. Room 和 User 是什么关系？

### 基本概念

网关的数据结构是一个**两级映射**：

```
rooms: DashMap<Room, DashMap<User, Channel>>
```

- **Room**：隔离域 / 命名空间，room 之间消息完全独立，互不干扰
- **User**：房间内的身份标识，用于路由消息

```
rooms
  ├── "lobby"
  │     ├── "alice" → [消息通道]
  │     └── "bob"   → [消息通道]
  └── "game1"
        ├── "alice" → [消息通道]
        └── "carol" → [消息通道]
```

### 关键行为

| 行为 | 说明 |
|------|------|
| 同 room 同 user 重复连接 | 旧的被踢掉（duplicate kick） |
| 最后一个 user 离开 | room 自动销毁 |
| 消息发到不存在的 room/user | 静默丢弃，不报错 |

### 连接示例

```
ws://localhost:8080/ws?room=ninja1&user=player_A
```

### 典型场景

```
# 游戏房间
# 玩家:  ws://host:8080/ws?room=ninja1&user=player_A
# AI:    ws://host:8080/ws?room=ninja1&user=ai_bot
# 传感器通过 UDP:9999 发 RawMotion，包头 room=ninja1

# 多房间隔离
# room=room1 的消息不会泄露到 room=room2
```

---

## 3. 怎么群发和单独发？

关键在协议头的两个字段：**`targetType`** 和 **`userId`**。

### 协议头结构（24 字节）

```
Offset: 0      1        2        3        4         10        18         22   24
      +------+--------+--------+--------+---------+---------+----------+------+
      |Ver(1)|PktTy(1)|TgtTy(1)|Resv(1) |RoomID(6)|UserID(8)|Seq(4,BE)|Len(2,BE)|
      +------+--------+--------+--------+---------+---------+----------+------+
```

### TargetType 决定分发方式

| 值 | 常量 | 含义 | `userId` 的语义 |
|----|------|------|-----------------|
| `0x01` | `TGT_BROADCAST` | **群发**（房间内所有人） | 发送者署名 |
| `0x02` | `TGT_UNICAST` | **单独发**（指定一个人） | 目标接收人 |

### JavaScript 示例

```javascript
import { encode, PKT_AI_EVENT, TGT_BROADCAST, TGT_UNICAST } from './gateway_protocol.js';

// ── 群发：房间里所有人都收到 ──
ws.send(encode({
    version: 0x02,
    pktType: PKT_AI_EVENT,
    tgtType: TGT_BROADCAST,     // ← 广播
    roomId: 'lobby',
    userId: 'alice',            // 发送者
    seq: 1,
    payload: new TextEncoder().encode('大家好'),
}));

// ── 单独发：只有 bob 收到 ──
ws.send(encode({
    version: 0x02,
    pktType: PKT_AI_EVENT,
    tgtType: TGT_UNICAST,       // ← 单播
    roomId: 'lobby',
    userId: 'bob',              // ← 目标接收人
    seq: 2,
    payload: new TextEncoder().encode('只给你看'),
}));
```

### Python 示例

```python
from gateway_protocol import encode, TGT_BROADCAST, TGT_UNICAST, PKT_AI_EVENT

# 群发
ws.send(encode(
    version=0x02, pkt_type=PKT_AI_EVENT,
    tgt_type=TGT_BROADCAST,
    room_id="lobby", user_id="alice",
    seq=1, payload=b'hello everyone'
))

# 单独发
ws.send(encode(
    version=0x02, pkt_type=PKT_AI_EVENT,
    tgt_type=TGT_UNICAST,
    room_id="lobby", user_id="bob",   # 目标用户
    seq=2, payload=b'only for bob'
))
```

### 一句话总结

> **群发**：`tgtType: TGT_BROADCAST`，`userId` 只是签名，消息发给房间内所有人。  
> **单独发**：`tgtType: TGT_UNICAST`，`userId` 是目标接收人，只有那个人收到。  
> 两个模式用同一个 `encode()` 函数，只改 `tgtType` 和 `userId` 的语义。

---

## 4. 同一个 User ID 能出现在不同 Room 吗？

**可以。** 每个 room 内部维护独立的 user 表，不同 room 之间的 user 完全隔离，互不影响。

```
rooms
  ├── "lobby"
  │     ├── "alice" → channel
  │     └── "bob"   → channel
  └── "game1"
        ├── "alice" → channel   ← 同名，但和 lobby 的 alice 完全无关
        └── "carol" → channel
```

### 限制

- **同一个 room 内**不能有同名 user——后连的会踢掉先连的（duplicate kick）
- **跨 room** 没有任何限制，同名、同连接都行

### 示例：同一个客户端同时加入多个房间

```javascript
// 同一个 alice 同时加入两个房间
const ws1 = new WebSocket('ws://localhost:8080/ws?room=lobby&user=alice');
const ws2 = new WebSocket('ws://localhost:8080/ws?room=game1&user=alice');
```

两个 WebSocket 连接各自独立，消息互不串扰。

---

## 消息类型与丢包策略

网关根据消息类型采用不同的投递策略：

| 类型 | 策略 | 行为 |
|------|------|------|
| `RawMotion`（实时传感器数据） | 丢旧存新 | channel 满时丢弃最旧的帧，写入新帧 |
| `SystemCmd`（系统指令） | 可靠优先 | channel 满时重试 50ms，最终失败则断开该连接 |
| `AiEvent` / `Heartbeat` | 尽力而为 | channel 满时静默丢弃，记录 DEBUG 日志 |

---

## 5. 拦截系统是什么？怎么用？

### 一句话

拦截系统让你在数据进网关和出网关的时候**插入自己的处理逻辑**，比如 AI 推理、数据过滤、格式转换，不需要改网关源码。

### 能做什么？

- ✅ **AI 推理注入**：收到传感器数据 → 发给 AI 模型 → AI 预测结果追加到数据里再发送
- ✅ **鉴权过滤**：拒绝未授权的发送者，丢掉不符合条件的包
- ✅ **数据转换**：把一种 payload 格式转成另一种（比如压缩、编码转换）
- ✅ **审计日志**：把所有经过的数据写到日志或数据库

### 三种后端模式

```bash
# 方式 1: Unix socket — 最快，本机进程
./gateway --intercept-socket /tmp/my_filter.sock

# 方式 2: TCP — 本地或远程（比如 GPU 服务器）
./gateway --intercept-tcp 192.168.1.100:9000

# 方式 3: 子进程 — 最简单，不用启动额外服务
./gateway --intercept-cmd python3 my_filter.py
```

### 快速体验

```bash
# 终端 1: 启动一个 echo 处理器
python3 examples/intercept_echo.py --unix /tmp/gw.sock

# 终端 2: 启动网关，数据经过 Python 处理器
./gateway --intercept-socket /tmp/gw.sock

# 然后正常使用聊天 demo — 所有消息都经过了 Python 处理器
```

### 多个拦截器串起来（Chain）

```bash
# 数据先经过鉴权，再经过格式转换，最后给 AI 推理
./gateway \
  --intercept-socket /tmp/auth.sock \
  --intercept-cmd python3 normalize.py \
  --intercept-tcp 10.0.0.5:9000
```

执行顺序就是命令行顺序：auth.sock → normalize.py → 10.0.0.5:9000

### 两个拦截点

| 拦截点 | 调用时机 | 典型用途 |
|--------|---------|---------|
| **pre_route**（入口） | 收到数据后、路由前 | 鉴权、数据校验、修改路由目标 |
| **post_route**（出口） | 发送给用户前 | AI 推理注入、内容过滤、审计日志 |

默认情况下 CLI 启用的拦截器**同时作用于两个点**。

### 怎么让 pre_route 和 post_route 用不同的处理器？

用 `--intercept-pre-*` 和 `--intercept-post-*` 分开指定：

```bash
# pre_route → 鉴权, post_route → AI 推理
./gateway \
  --intercept-pre-socket /tmp/auth.sock \
  --intercept-post-tcp 10.0.0.5:9000
```

线协议完全相同，外部进程不需要改任何代码。

---

## 6. 拦截器和外部进程的通信协议是什么？

所有后端使用同一套**长度前缀（length-prefixed）二进制协议**：

```
请求:   [4 字节 大端序 总长度][24 字节 header][N 字节 payload]
响应:   [4 字节 大端序 总长度][24 字节 header][N 字节 payload]
```

| 响应 | 含义 |
|------|------|
| `[4B len][完整数据]` | 正常，网关用返回的数据继续处理 |
| `[0x00 0x00 0x00 0x00]` | **丢包**，网关静默丢弃 |

**关键点：**
- 外部进程收到的是完整线格式包（24 字节头 + payload），可以直接用 `gateway_protocol` 的 `decode()` 解析
- pre_route 返回的 header 会被重新 decode 验证，所以可以修改 room、user、target_type 等路由字段
- 不需要认证、不需要握手，纯数据流

**Python 最小实现：**

```python
import sys, struct

while True:
    # 读
    total_len = struct.unpack("!I", sys.stdin.buffer.read(4))[0]
    wire = sys.stdin.buffer.read(total_len)
    
    # 处理（这里原样返回）
    result = wire
    
    # 写
    sys.stdout.buffer.write(struct.pack("!I", len(result)))
    sys.stdout.buffer.write(result)
    sys.stdout.buffer.flush()
```

参考完整实现：`examples/intercept_echo.py`

---

## 7. 拦截器出错或超时会怎样？

网关**不会 panic、不会 crash、不会阻塞**。所有异常场景都有处理：

| 情况 | 行为 |
|------|------|
| 外部进程不响应 | 等待超时（默认 100ms）后**丢包** + WARN 日志 |
| 连接被拒绝（socket 不存在） | **丢包** + WARN 日志 |
| 外部进程中途崩溃 | **丢包** + WARN 日志 |
| 返回数据格式错误 | **丢包** + WARN 日志 |
| 子进程崩溃 | **自动重启** + 下次请求继续处理 |
| 什么都不拦截 | 一个 `if` 判断，零开销，不影响性能 |

### 超时设置

```bash
# 设置每个包最多等 200ms（默认 100ms）
./gateway --intercept-socket /tmp/filter.sock --intercept-timeout-ms 200
```
