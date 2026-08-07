# ws_gateway Interceptor Examples

Python 参考处理器集合 — 演示所有拦截器后端和常见使用场景。

## 目录

| 文件 | 说明 | 使用场景 |
|------|------|---------|
| [`protocol.py`](protocol.py) | 共享协议库（header 编解码、I/O 工具、服务器框架） | 被所有示例导入 |
| [`echo.py`](echo.py) | 直通（echo）— 最简单起点 | 连通性测试、性能基线、模板 |
| [`auth_filter.py`](auth_filter.py) | 鉴权过滤器 — 按 room/user/type 允许/拒绝 | 接入控制、屏蔽未授权发送者 |
| [`ai_enrich.py`](ai_enrich.py) | AI 推理模拟 — 给数据包追加预测结果 | AI 动作识别、置信度打分 |
| [`audit_log.py`](audit_log.py) | 审计日志 — 记录所有经过的数据 | 调试、合规审计、数据分析 |
| [`transform.py`](transform.py) | 负载转换 — 压缩/编码/加密/截断 | 带宽优化、格式转换 |
| [`lifecycle_monitor.py`](lifecycle_monitor.py) | 生命周期监听 — 用户加入/离开/踢出/房间销毁 | 在线状态追踪、审计 |
| [`online_tracker.py`](online_tracker.py) | 在线状态追踪 — 维护所有房间和用户的实时状态 | 在线面板、房间监控 |
| [`chain_examples.py`](chain_examples.py) | 链式拦截示例 — 多个处理器串联 | 打印 5 个真实可运行的组合场景 |

## 快速开始

### 1. 最简单的测试：Echo

```bash
# 终端 1: 启动 TCP echo 服务器
python3 examples/interceptors/echo.py --tcp 127.0.0.1:9000

# 终端 2: 启动网关，所有包经过 echo
./gateway --intercept-tcp 127.0.0.1:9000
```

### 2. 三种后端模式

每个示例都支持三种运行模式，用 `--tcp`、`--unix` 或无参数控制：

```bash
# 模式 A: stdin/stdout 子进程（需要网关用 --intercept-cmd）
python3 examples/interceptors/echo.py
# 网关: ./gateway --intercept-cmd "python3 examples/interceptors/echo.py"

# 模式 B: TCP 服务器（需要网关用 --intercept-tcp）
python3 examples/interceptors/echo.py --tcp 127.0.0.1:9000
# 网关: ./gateway --intercept-tcp 127.0.0.1:9000

# 模式 C: Unix socket 服务器（需要网关用 --intercept-socket）
python3 examples/interceptors/echo.py --unix /tmp/gw.sock
# 网关: ./gateway --intercept-socket /tmp/gw.sock
```

## 示例详解

### echo.py — 直通（模板起点）

```bash
python3 echo.py --tcp 127.0.0.1:9000
./gateway --intercept-tcp 127.0.0.1:9000
```

所有数据原样返回。在此基础上改 `process()` 函数就是你的自定义拦截器。

---

### auth_filter.py — 鉴权过滤

```bash
# 只允许 ninja1 房间的数据通过
python3 auth_filter.py --allow-room ninja1 --tcp 127.0.0.1:9000

# 屏蔽所有心跳包 + 来自 guest 用户的数据
python3 auth_filter.py --block-type Heartbeat --block-user guest --tcp 127.0.0.1:9000

# 反转：屏蔽 ninja1 以外的所有
python3 auth_filter.py --allow-room ninja1 --invert --tcp 127.0.0.1:9000
```

被拒绝的包写零长度响应 → 网关静默丢弃。

---

### ai_enrich.py — AI 推理注入

```bash
# 本地 AI 处理
python3 ai_enrich.py --tcp 127.0.0.1:9000

# 远程 GPU 服务器
python3 ai_enrich.py --tcp 192.168.1.100:9000
```

行为：
- **RawMotion**：追加 `[1B action_id][4B float confidence][N B label]`
- **AiEvent**：追加 `[4B float confidence]`
- 其他类型：原样通过

生产环境替换 `predict_action()` 为真实模型（ONNX、PyTorch 等）。

---

### audit_log.py — 审计日志

```bash
# 人类可读格式输出到终端 stderr
python3 audit_log.py

# JSON 格式写入文件（适合 ELK / Splunk）
python3 audit_log.py --format json --output /tmp/audit.jsonl

# CSV 格式（适合 Excel）
python3 audit_log.py --format csv --output /tmp/audit.csv

# 只记录 AiEvent
python3 audit_log.py --type AiEvent
```

输出示例（text 模式）：
```
[000001] AiEvent      Broadcast   room=lobby  user=alice    seq=    1 payload=   15B  {"msg":"hello"}
[000002] RawMotion    Unicast     room=ninja1 user=sensor   seq=   42 payload= 2652B  bf32a1...
```

---

### transform.py — 负载转换

```bash
# 压缩 RawMotion 数据（2652 → ~800 字节）
python3 transform.py --compress

# 简单 XOR 混淆
python3 transform.py --xor 0x5A

# 链式转换：先压缩，再 Base64
python3 transform.py --compress --base64

# 截断到 100 字节
python3 transform.py --truncate 100

# 添加 AI 标记前缀
python3 transform.py --prefix aabbcc
```

转换按命令行顺序依次执行。

---

### chain_examples.py — 链式拦截

```bash
# 查看所有链式示例
python3 chain_examples.py
```

打印 5 个真实场景：
1. **Auth → Audit**: 过滤 + 记录
2. **Transform → AI**: 压缩 + AI 推理
3. **Local + Remote**: Unix socket + 远程 TCP 混用
4. **Debug 链**: 日志 → 转换 → Echo 三元链
5. **Subprocess 链**: 无需外部服务器的纯子进程方案

### lifecycle_monitor.py — 生命周期事件监听

```bash
# 监控所有房间的用户进出
python3 lifecycle_monitor.py --tcp 127.0.0.1:9000
./gateway --lifecycle-tcp 127.0.0.1:9000
```

输出示例（text 模式）：
```
🟢 [00001] user_joined      room=ninja1   user=alice
🟢 [00002] user_joined      room=ninja1   user=bob
👢 [00003] user_kicked      room=ninja1   user=alice      (重复连接被踢)
🔴 [00004] user_left        room=ninja1   user=bob
💥 [00005] room_destroyed   room=ninja1   user=-
```

事件类型：
| 图标 | 事件 | 触发条件 |
|------|------|---------|
| 🟢 | `user_joined` | WebSocket 连接建立 |
| 🔴 | `user_left` | 连接关闭 / 心跳超时 / SystemCmd 强制断开 |
| 👢 | `user_kicked` | 同一 room+user 重复连接，旧连接被踢 |
| 💥 | `room_destroyed` | 房间内最后一个用户离开 |

支持 text / json / csv 三种输出格式，与 `audit_log.py` 一致。

---

### online_tracker.py — 在线状态追踪

```bash
python3 online_tracker.py --tcp 127.0.0.1:9000
./gateway --lifecycle-tcp 127.0.0.1:9000
```

与 `lifecycle_monitor.py` 不同，`online_tracker.py` 维护**内存中的完整状态**：

```
🟢 [00001] joined           room=ninja1   user=alice      | rooms=1 users=1
   [ninja1] (1): alice
🟢 [00002] joined           room=ninja1   user=bob        | rooms=1 users=2
   [ninja1] (2): alice, bob
🏠 [00003] room_created     room=lobby    user=-          | rooms=2 users=2
🔴 [00004] left             room=ninja1   user=alice      | rooms=2 users=1
💥 [00005] room_destroyed   room=ninja1   user=-          | rooms=1 users=0
```

输出格式：text（带房间成员列表）或 JSON（含完整 rooms 状态快照）。

---

**与数据面拦截的区别：**
- 数据面 (`--intercept-*`)：每个数据包都会触发，同步请求-响应
- 控制面 (`--lifecycle-*`)：仅连接事件触发，fire-and-forget 单向通知

```bash
# 数据面 + 控制面同时使用
./gateway \
  --intercept-cmd "python3 examples/interceptors/ai_enrich.py" \
  --lifecycle-socket /tmp/lifecycle.sock
```

## 网关 CLI 映射

| 处理器运行方式 | 网关参数 | 适用场景 |
|--------------|---------|---------|
| `python3 proc.py` | `--intercept-cmd python3 proc.py` | 最简单，无需额外步骤 |
| `python3 proc.py --tcp H:P` | `--intercept-tcp H:P` | TCP 服务器（本地或远程） |
| `python3 proc.py --unix PATH` | `--intercept-socket PATH` | Unix socket，性能最优 |
| 多个处理器 | 重复 `--intercept-*` | 链式拦截，按顺序执行 |

## 自己写处理器

最小示例（10 行）：

```python
import sys, os, struct
sys.path.insert(0, os.path.dirname(__file__))

from protocol import decode_packet, read_packet, write_packet, write_drop

while True:
    packet = read_packet(sys.stdin.buffer)
    if packet is None:
        break
    hdr, payload = decode_packet(packet)

    # ===== 你的处理逻辑 =====
    result = packet  # 原样返回
    # result = None  # 丢包

    if result is None:
        write_drop(sys.stdout.buffer)
    else:
        write_packet(sys.stdout.buffer, result)
```

或者基于 `server_main` 框架（推荐）：

```python
from protocol import decode_packet, server_main

def process(wire: bytes) -> bytes | None:
    hdr, payload = decode_packet(wire)
    # 你的逻辑...
    return wire  # 或 None 丢包

server_main(args, process)
```

## 线协议参考

```
请求:   [4 字节 BE 总长度][24 字节 header][N 字节 payload]
响应:   [4 字节 BE 总长度][24 字节 header][N 字节 payload]
        → 写 0 长度 = 丢包信号
```

详见 `protocol.py` 的注释和 `doc/intercept.md`。
