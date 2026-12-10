# 边缘节点管理 agent

放在一台常开的 Windows 小主机上的管理服务：局域网内用 **HTTP + 令牌** 调用，
只做本机上的事 —— 查/启停计划任务、看端口与日志、查改防火墙、采集性能、
扫局域网、存取文件仓库。

- **只用 Python 标准库**，没有 Flask/FastAPI，也没有 psutil —— 性能数据是直接用
  `ctypes` 调 Win32 API 拿的
- 单文件 2400 行，`ThreadingHTTPServer` 一进程；打包成文件夹版 exe 常驻
- 令牌缺失时**直接拒绝服务**（fail-closed），不是"空令牌就放行"

```
python edge_agent.py          # 默认监听 0.0.0.0:8765，配置在同目录 配置.json
```

## 架构

```mermaid
graph LR
    C[桌面控制台<br/>本机看板] -- HTTP 8765<br/>X-Token --> A[edge_agent.py<br/>ThreadingHTTPServer]
    M[手机网页] -- HTTP 8765 --> A
    A -- schtasks / netsh<br/>subprocess --> W[Windows<br/>计划任务 / 防火墙]
    A -- ctypes<br/>kernel32 / iphlpapi --> K[性能计数器<br/>CPU / 内存 / 网卡]
    A -- socket / ARP / ICMP --> L[局域网设备]
    A -- 文件读写 --> R[(仓库目录)]
    A -. 可选代理 .-> X[智能家居 / 校园网模块]
```

设计上它是"**唯一一个有权限碰系统的进程**"：控制台和手机都只是客户端，
真正执行命令、读系统计数器、改防火墙的只有它。

## 接口一览（28 个）

| 分组 | 接口 | 作用 |
|---|---|---|
| 基础 | `GET /api/ping` | 存活 + 主机名/系统/时间/版本 |
| | `GET /api/status` | 运行时长、任务状态、站点与端口探测 |
| | `GET /api/perf` | CPU / 内存 / 磁盘 / 网卡速率（ctypes 采集） |
| | `GET /api/logs` | 读站点访问日志尾部 |
| | `GET /api/beep` | 响一声（找机器用） |
| 服务 | `POST /api/service` | 启停/重启站点计划任务 |
| | `POST /api/restart` | 重启 agent 自身 |
| 防火墙 | `GET /api/firewall` | 查规则（精确名 + 模糊匹配） |
| | `POST /api/firewall/open` | 放行端口 |
| 仓库 | `GET /api/fs/list` `GET /api/fs/get` | 列表 / 取文件 |
| | `POST /api/fs/put` `/api/fs/mkdir` `/api/fs/rename` `/api/fs/delete` | 收文件 / 建目录 / 改名 / 删除 |
| | `POST /api/warehouse` | 仓库服务（独立进程）的部署状态与启停 |
| 局域网 | `GET /api/lan/list` `POST /api/lan/scan` | 设备列表 / 触发扫描 |
| 设备备份 | `GET /api/device/list` `/api/device/scan` `/api/device/status` | 插着的盘、扫描、进度 |
| | `POST /api/device/backup` `/api/device/cancel` | 开始/取消备份 |
| 智能家居 | `GET /api/home/list` `POST /api/xiaomi` | 设备列表 / 米家控制（可选模块） |
| 校园网 | `POST /api/campus` | 账号查询与自动登录（可选模块） |
| 其他 | `POST /api/config` `POST /api/patch/log` | 改配置 / 给站点打访问日志补丁 |

## 安全设计

**1. 令牌校验，恒定时间比较**

```python
收到 = urllib.parse.unquote(self.headers.get("X-Token", "") or "")
if not hmac.compare_digest(收到.encode("utf-8"), 令牌.encode("utf-8")):
    return self._回({"ok": False, "错误": "令牌不对"}, 401)
```

用 `hmac.compare_digest` 而不是 `==`，避免逐字节比较提前返回的时序侧信道。

**2. 空令牌直接拒绝服务**

```python
if not 令牌:
    return self._回({"ok": False, "错误": "控制台没设令牌，拒绝服务"}, 401)
```

默认拒绝而不是默认放行 —— 一个能启停服务、改防火墙的接口，宁可配置不全时不可用。

**3. 不信任前端传来的路径**

仓库类接口进来的相对路径统一走 `仓库路径()`：规范化 → 拼到仓库根 → `realpath` 摊平 →
校验仍在根内，越界直接 400。

**4. 命令执行走参数数组**

`subprocess.run([...])` 而不是拼字符串 shell，避免参数注入；`creationflags` 隐藏窗口。

## 快速开始

```bash
cp 配置.example.json 配置.json      # Windows: copy
# 必填：令牌（随便一串长随机值）；其余按机器实际情况填

python edge_agent.py
```

启动会打印主机名、监听端口、任务名、站点目录、日志路径。
没有令牌时只打印一行警告并拒绝所有接口 —— 这是故意的。

## 实测

- 局域网扫描：**9.7 秒 / 19 台在线**（ICMP + ARP 双路，不用 `ping.exe`）
- 站点探测、性能快照、防火墙查询都在百毫秒级（本机实测）
- 常驻内存占用低，适合挂在没显示器的机器上

## 设计决策与踩坑

- [docs/DECISIONS.md](docs/DECISIONS.md)：为什么不用框架、为什么不用 psutil、为什么单文件 + onedir
- [docs/PITFALLS.md](docs/PITFALLS.md)：254 个 ping.exe、断网不接管、网段写死、captive portal 误判……

## 兼容性

面向 **Windows**（`schtasks` / `netsh` / `ctypes` Win32 / `winsound`）。
在 Linux 上只能跑起 HTTP 骨架，系统相关接口会失败 —— 这是设计取舍，不是 bug。

## 已知限制

- `/api/xiaomi`、`/api/campus` 依赖可选模块（`服务目录` 下的同名脚本），
  模块不存在时返回 500 并说明缺什么，不影响其它接口。
- `POST /api/config` 在写完配置后会重启自身，调用方会看到连接被断开 —— 属于预期行为，重连即可。
- 首次调用 `/api/perf` 拿到的 CPU 可能是 `null`：CPU 占用靠两次采样差值算，
  进程刚起来时还没有上一次的样本。
- 计划任务、防火墙、端口放行这些接口需要**管理员权限**运行 agent，
  否则返回"请求的操作需要提升"。

## 许可

MIT © 2026 张铭珅（verseink）
