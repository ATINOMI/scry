# Scry 使用参考

以下命令从仓库根目录运行。


Windows 上的 Cortex-M 小端 32 位只读采样工具。CLI 使用 Python 3.9+，内置 pyelftools 0.32，离线构建无需 pip、J-Link 或 Ozone。构建脚本编译检查全部模块并打包源码，产物需要 Python 解释器。

## 构建与纯离线验证

```powershell
python -B build.py
python -B tests/test_cli.py
python -B build/scry.pyz --json inspect --elf build/mock.elf 'root.arr[2]'
```

测试使用 CubeCLT 1.18.0 的 arm-none-eabi-gcc 编译 tests/fixture.c，可用环境变量 ARM_GCC 指定编译器绝对路径。仅连接测试自己绑定的本地随机端口。托管进程由 Mock 替代。mock.elf 仅用于离线测试。

## 后续接板使用

确认目标正在运行、地址属于可读 RAM。以下示例按 STM32F407 SRAM 演示，实际数据意义由固件决定。每次使用新的输出名。

```powershell
# 托管一次采样，连续五个字合并成 20 B
python build/scry.pyz --json capture --start --speed 8000 0x20000000:u32 0x20000004:u32 0x20000008:u32 0x2000000c:u32 0x20000010:u32 --count 2000 --merge-gap 0 --retries 2 --csv run.csv --wave run.html
# 已有 OpenOCD 的 Tcl 服务
python build/scry.pyz --json read --port 6666 0x20000000:u32
# 重绘已有文件，无需连接
python build/scry.pyz wave --csv run.csv --wave replay.html
```

托管优先使用 --openocd 指定的程序，其次读取 OPENOCD_PATH，最后在 PATH 中查找 openocd。可通过 --openocd、--interface、--target 更换路径。默认 interface/cmsis-dap.cfg + SWD + target/stm32f4x.cfg。只监听回环，默认临时端口，关闭 telnet 和 GDB，校验会话令牌，退出时终止所启动的进程。默认目标清空 examine-end 事件，避免本机该脚本改写调试寄存器。只发 init 和读取相关命令，无 halt/reset 请求。自定义脚本及外部服务的副作用须另行核查。调试总线占用及多次读之间的数据变化仍然存在。

外部 RSP 仅在确认服务端 gdb-attach、gdb-detach 事件不会改变目标运行状态后使用。连接本身即可触发服务端事件。命令为 `python build/scry.pyz read --rsp --live-rsp-confirmed --port 3333 0x20000000:u32`。仅支持标准 ACK 模式和普通十六进制 m 回包。

## 表达式与自动化

使用 --elf 指向与运行固件匹配的带 DWARF 和 .symtab 的 ELF。inspect 支持静态全局对象、成员和数组。read/capture 可用 'state.values[1]'、'head->next->value'、'*ptr'、'&state' 等表达式，每帧重新解析指针并缓存相同指针位置。拒绝空指针、越界数组、位域及歧义全局变量。无 ELF 时使用 0x地址:类型，支持 u/i 加 8、16、32、64 和 f32、f64。每次调用使用一种输入模式。

--json 输出单行 JSON，成功返回 0，失败返回 1。Time (s) 是主机收到完整帧后的相对时间。hz = (samples - 1) / (last_time - first_time) ，单帧为 0。startup_ms 从准备启动服务计至首帧完成。CSV 首帧时间为 0，之后的重连间隔计入 hz。 reads 统计成功帧的块读和指针读。非有限浮点值输出 null 或 CSV 空单元格。波形离线可缩放、选通道、查看游标。CSV 每 64 帧刷新，异常时关闭文件，至少一帧时尝试生成波形。--retries 为采集全程网络重连预算，默认 0，断线丢弃未完成帧，无法补回缺失时段。不会自动重启已退出的服务。

MCP stdio 启动示例为 `python -B tools/ocd_mcp.py --elf build/mock.elf`。默认只开放 inspect。使用真实 ELF 且显式提供 --live-port 6666 时开放 read。模型不能更换 ELF、托管进程或直接执行 Tcl。

## Windows 原生 CMSIS-DAP v1 HID

默认仍为 `--backend openocd`。原生模式只依赖 Python 标准库和 Windows 系统 DLL。以下命令会访问硬件，离线测试不执行它们。首次连接请先关闭占用同一探针的 OpenOCD 和 IDE，核实目标为小端 Cortex-M、AP0 为兼容的 AHB-AP，示例地址为可读 SRAM。

```powershell
python -B build/scry.pyz --json probe
python -B build/scry.pyz --json capture --backend cmsis-dap --pipeline auto --burst auto --banked --metrics --async-csv --count 30000 --csv fast.csv 0x20000000:u32 0x20000004:u32 0x20000008:u32 0x2000000c:u32
python -B build/scry.pyz --json capture --backend cmsis-dap --pipeline auto --burst 4 --count 101 --csv burst.csv 0x20000000:u32
python -B build/scry.pyz --json read --backend cmsis-dap --pipeline 1 --speed 1000 0x20000000:u32
python -B build/scry.pyz --json capture --backend cmsis-dap --speed 8000 --pipeline 16 --count 1000 --csv native.csv 0x20000000:u32 0x20000010:u32
```

- 按产品字符串 CMSIS-DAP 匹配，必须唯一。可加 `--dap-serial ABC`、`--dap-vid 0x1234`、`--dap-pid 42` 精确筛选。不要同时传入 OpenOCD 会话参数。MCP 仍只使用原有接口。
- `probe` 直接打开 Windows HID，只发送 DAP_Info。它不清空 HID 队列，不发送 DAP_Connect 或 DAP_Disconnect，不访问 SWD 或目标内存。JSON 包含厂商、产品、序列号、协议与固件版本、能力位掩码及各位布尔值、时间戳时钟（Hz）、SWO 缓冲区大小（字节）、包数和包大小。`hid_rx`、`hid_tx` 是含报告 ID 的字节数。缺失的字符串或数值返回 null。
- `--pipeline auto` 按编译后的请求选择窗口。单块单包且响应数据不超过 32 B 时选 16，其余选 4，均受探针包数限制。启用 burst 时按整包数据量判断。JSON 的 `pipeline` 始终给出实际整数。省略选项仍默认 16。
- `--burst auto` 只用于原生固定地址 capture。单块单包 SRAM 按常规请求、响应和操作数上限装填，最多 15 帧，其他布局用 1 帧。256 B 包可装下 15 帧 16 B 或 5 帧 48 B。JSON 的 `burst` 为实际选值。需要 `--health-every` 时请明确指定整数 burst。自动装填偏向吞吐，不能保证均匀采样。
- `--banked` 可选。仅支持原生固定地址 capture，不能配合 sequence。单个 SRAM 块从 16 B 对齐地址开始且不超过 16 B 时，每段先用 TAR+DRW 和 BD 各试读一帧，比对全部物理字节。通过后仅用 BD0～BD3 连续读，排空后恢复 AP Bank 0。试读计入启动耗时，不计入采样行和流式包数。JSON 的 `banked` 表示末段是否启用。布局不符、试读不同或可恢复的协议错误会回退并给出 `banked_fallback`（layout、mismatch、transfer）。快速变化的值也可能触发回退。状态异常或流中出错时中止该段。比对无法证明全零窗口的字序，也不保证跨字原子性。
- `--burst K` 默认 1。K 大于 1 时只支持原生后端的固定地址 capture，JSON 会包含 `burst`。K 份完整读取必须同时满足单包请求长度、响应长度和 255 次操作上限。末包只读取剩余帧，例如 101 帧按 4 帧一包会发 25 个整包和 1 个单帧包。包内各帧按顺序读取，共用主机收到该包的时间。CSV 中相同的时间戳不能用于推算包内采样间隔，只有一包时 hz 为 0。
- 原生 read 和 capture 连接会执行 SWD 切换、清除 DP 粘滞错误、请求调试和系统域上电，并配置 SELECT、CSW、TAR。不写目标内存，不请求停机或复位。读取外设可能触发副作用，避免读取有清除语义的寄存器。退出时断开 DAP，不还原调试端口原状态。
- 通过 Windows 重叠 I/O 按 FIFO 收发。JSON 的 backend、packet_size、packet_count 和 pipeline 给出后端、协议包字节数、探针槽数和有效包窗口。窗口为请求值（默认 16，最小 1）与探针槽数的较小值。固定地址可跨帧排队，动态指针逐帧解析。时间戳为主机取齐并验证帧的时间，多包读取不保证同一时刻的快照。
- DAP_Transfer 同包携带 TAR 和 DRW，可拼装多个散块。64 B 包最多读 15 个字。SRAM 向外对齐，其他非对齐区间按字节读。每逢 1 KiB 边界重写 TAR。状态、命令或计数异常时丢弃未完成帧并排空队列。设备失联时取消未完成 I/O。
- 原生后端面向 AP0 为 ADIv5 AHB-AP 的设备。连接时校验 AP IDR、CSW 的 DeviceEn/AddrInc/Size 和 DP CTRL/STAT，协议校验失败时最多重试一次。每次完整数据流（含单次读取）在交付末帧前复查 CSW、上电应答和粘滞错误。若检查失败，已写入 CSV 的行也应视为待核实。状态正常时允许合法全零数据，末帧检查无法排除已恢复的瞬态故障或探针错误填零。
- 无线 CMSIS-DAP 可先试多个窗口。以 2.4 GHz、256 B 包、16 个槽的探针为例，大帧多块读取可能在 `--pipeline 4` 到 `--pipeline 8` 附近达到峰值，小帧单块读取可尝试 `--pipeline 16`。用已知变化的变量验证数据，再比较采样率。
- 首测建议从单槽、低速和已知变量开始，再逐步提高 SWD 时钟和窗口。离线测试模拟 1.5 ms 往返延迟，不包含真实 USB 轮询、无线链路和 SWD 执行成本，不能据此预测实机频率。

## 目标端计时

原生固定地址 capture 默认仍为 `--timestamp host`。目标计时在每帧数据后追加独立、按顺序读取的计数器，不合并这些 MMIO 读。不写目标寄存器，不读取有清零副作用的 SysTick CTRL。请先确认寄存器和时钟配置。计时读会增加 SWD 事务，无法同时保留单窗口 BD 路径。建议单个 SRAM 块使用 `--burst auto --pipeline auto`。不支持动态指针、sequence 或自动重连。

- `--timestamp systick` 读取 LOAD 和 VAL，按 LOAD+1 向下计数。默认假定每 1 ms 重装一次，JSON 标记 `assumed_1ms`。其他配置用 `--timer-hz` 指定实际计数频率。可用 `--tick-address` 指定对齐的 SRAM u32，在每次重装时递增一次。按 tick、VAL、tick 顺序读取，跨边界时根据 VAL 所在半周期选择对应 tick。该计数必须与 SysTick 同源且更新延迟短，不能直接代入独立的 HAL 时基。中断延迟、暂停调度等仍可能造成误差。
- `--timestamp timer --timer-address 0x40000C24 --timer-hz 84000000 --timer-bits 16` 为示例。指定无副作用的 32 位对齐计数寄存器，按有效模数 2^bits 展开，默认 32 位向上计数，向下用 `--timer-down`。此例 ARR 为 65535。非二次幂周期请勿使用该模式。
- `--timestamp dwt --timer-hz 168000000` 要求 CYCCNT 已开启，频率为实际内核时钟。检测到未开启即报错。
- 目标模式 CSV 首列为相对目标时间，追加 `counter_raw`，有节拍校验时还会输出 `tick_before` 和 `tick_after`。使用 `--metadata` 保留主机收包时间。目标时间对应计数器读取时刻，不能证明变量同时更新。JSON 的 `hz` 基于目标时间，`host_hz` 基于主机时间。
- 无节拍校验时，包内按相邻帧小于一个周期处理，包间按主机累计时间就近估计整圈数。无线延迟变化超过半周期可能产生整圈误差，尤其是毫秒级短周期。查看 `wrap_method` 和 `host_assisted_boundaries`。需要独立时间轴时优先使用长周期自由运行计数器或同源节拍校验。
- `--metrics` 的 `target_gap_us`、`intra_burst_gap_us`、`inter_burst_gap_us` 分别统计最近 8192 个整体、包内、跨包相邻帧间隔，缺失时为 null。跨包间隔包含读操作。另报零间隔、跨节拍次数。至少 1 秒后，对节拍校验或周期至少 1 秒的计数器，用各包首帧相对首包的时间估算 `clock_drift_ppm`，包含主机调度和传输延迟变化，不宜用于晶振校准。

## 模块和性能边界

- src/backend.py 定义 IDebugBackend.read(address, size) 精确字节读取契约。默认使用 OpenOCD，另可选 src/cmsis_dap.py 原生 Windows HID 后端。
- src/sampler.py 排序合并重叠及相邻区间，--merge-gap 单位为字节，块上限 1024 B。间隙也会被读，勿跨外设或未映射区。多块数据不保证原子一致。
- Tcl 持久 TCP 连接使用 TCP_NODELAY 和 0x1A 分帧。对齐的整字块使用 read_memory 32 位传输，在 [0x20000000, 0x20100000) 常规 SRAM 窗口内可向外对齐至整字再截取原区间，请确认完整字可读。扩展超过 1024 B 或窗口外的非对齐块按字节读取。每次 Tcl 请求最多合并四块，reads 仍按逻辑块计数。20 B 连续数据只需一次请求、五个结果。RSP 使用 m 批量读并验证校验和。两者都是文本协议。实际频率需上板测量。
- src/symbols.py、src/waveform.py 从参考工程的 Python 检查器和波形渲染器移植。src/elftools 是随项目分发的解析依赖，许可见 src/pyelftools-LICENSE。src/__main__.py 负责 CLI、CSV 和断连处理。


## 可选的采集校验和性能观测

原有命令默认使用 fast、同步 CSV 和全量波形。以下选项均可通过 --help 查看。

- read / capture 的 `--consistency verify-pointer` 在数据读完后重新读取本帧缓存的每个指针。发现变化即失败，当前帧不交付。无法检测指针变更后又恢复的 ABA 情况。
- `--consistency sequence --sequence-address 0x20000000` 要求固件在指定的四字节对齐地址提供 u32 版本号。单写者更新前发布奇数，完成后发布下一偶数，并保证内存可见顺序。主机仅接收前后版本相同且为偶数的帧。版本忙或变化时立即报 target_state，不重试。地址仅作示例，必须与固件约定。此模式逐帧读，要求 burst=1。校验读计入 reads。
- 原生 capture 的 `--health-every N` 按 N 帧划分数据流，N 必须为 burst 的正整数倍。每段末端排空流水线并执行原有健康检查，末段可以更短，重连重新分段。last_checked_sample 为最后通过检查的零基样本编号，缺失表示无已确认分段。失败时其后的行均应复核。检查无法排除瞬态异常。动态或 sequence 采集仍会逐次检查原生读取。
- capture 的 `--metadata` 在数据列后追加 sample_index、session_index、batch_index、batch_offset、host_time_ns。编号从 0 开始，session_index 为连接尝试编号，重连失败时可能跳号。batch_index 为会话内的逻辑批次，多包帧也算一批。host_time_ns 由主机单调时钟转换，包内共享时间，不表示目标采样间隔或纳秒精度。波形自动忽略这组保留后缀列。
- `--async-csv` 使用单写线程，64 行一批，最多 4 批已提交任务和一批正在填充的行。队列满时阻塞，重连与退出前等待写完。写入失败停止后续批次，不触发通信重试。异步失败时 samples 和 reads 只计已成功 flush 的整批，文件末尾可能有部分行。flush 不保证物理落盘。
- `--metrics` 输出 metrics。host_gap_ms 给出最近 8192 个不同主机时间戳间隔的 P50/P95/P99，max_gap_ms 覆盖全程，包括重连等待。packets 是原生数据流接收尝试次数，mean_pending 是各次接收前在途数均值，未使用原生数据流时为 null。csv_ms 统计数据写入时间，异步时可与采集重叠。测量本身有开销。
- wave 或 capture 配合 `--wave FILE.html --overview 1000` 可按样本序号分为至多 1000 桶。两遍顺序读取同一个静态 CSV，保留每桶首尾和各通道极值所在的完整行，按原始顺序去重。samples 为原始行数，plotted 为保留行数。C 个通道每桶最多 2C+2 行，内存随桶数与通道数增长。概览可能省略缺失值和中间变化，请保留原 CSV。

失败 JSON 增加 error_type，常见值为 output、timeout、transport、protocol、target_state、validation、interrupt 和 internal。capture 的连接、接收或断开 I/O 失败可带 stage。断开失败返回非零，不增加虚假重连次数。RSP 单次读取使用 3 秒事务预算，允许最多 256 个附加控制台包，单个响应体最多 65536 字节。

离线回归使用 `python build.py` 和 `python -B tests/test_cli.py`。运行 `python -B tests/benchmark.py` 测量 MockDAP 单通道采集与解码，或在命令末尾追加可信旧版 src 目录进行交替对照。基准复用当前公共后端及 Mock，分别加载两个版本的 sampler.py 与 cmsis_dap.py，每组 7 轮、每轮 16384 帧，报告中位数。结果不含 CSV 和真实硬件延迟。


## Windows 交互工作台

在 Windows Terminal 或传统控制台中运行，支持 PowerShell 5.1。沿用单文件 pyz 和内置 elftools，无需 pip。
先构建并生成离线夹具，下面的 demo 使用合成字节，不枚举或访问探针。数值只用于演示界面，不能解释为固件运行结果。

```powershell
python -B build.py
$env:ARM_GCC = (Get-Command arm-none-eabi-gcc).Source
python -B tests/test_cli.py
python -B tests/test_workspace.py
python -B tests/benchmark.py
python -B build/scry.pyz tui --demo --elf build/multi.elf
```

测试需要 ARM GCC，运行 pyz 不需要。工作台测试包含三个编译单元、extern 声明引用、同名 static 冲突、数组分页、错误分类、预设、命令往返、状态切换、内存屏幕、重定向、MockDAP 会话复用和取消。benchmark 仅衡量 MockDAP 和采样解码，不能推算硬件速率或界面帧率。

普通入口为 `python -B build/scry.pyz tui [--elf FILE]`。可选 `--backend openocd|cmsis-dap`、`--port N` 或 `--dap-serial SERIAL`。默认使用已有 OpenOCD Tcl 服务。仅浏览 ELF 不建立连接，首次观察或录制时才建立会话。状态栏是本进程会话状态，不表示实时设备枚举。实机兼容性尚待验证。

| 键 | 操作 |
|---|---|
| F2 | 输入 ELF 路径，Enter 确认 |
| / | 全局变量名模糊过滤，清空输入显示全部 |
| 上下、左右、Enter | 移动、折叠、展开。数组按最多 32 个子项分组 |
| Space、Tab、Delete | 勾选标量、切换面板、从观察列表移除 |
| Ctrl+S、F3 | 按名称保存或加载预设，默认名 default，同名保存会替换 |
| W、D | 启停观察，暂停后 D 释放连接。编辑通道前先暂停 |
| C | 编辑采样数并按 Enter 录制，Esc 取消。成功后恢复此前的观察状态 |
| A、O | 切换自动打开 HTML、打开上一次成功的 HTML |
| Y、R | 复制等效 capture 或 read PowerShell 命令。即便在 demo 下，复制的命令也指向真实 CLI 后端，不会自动执行 |
| Q | 退出并关闭连接，输入框内先按 Esc |

录制在当前工作目录创建带时间戳的 CSV 和 HTML。取消后可能保留部分 CSV，不生成完整波形。观察表极值按最近 120 次观察计算，趋势使用最后 16 项，录制期间暂停刷新。暂停或断开后显示的值是历史数据。建议窗口至少 100 × 24。VT 不可用时使用 Basic，设置 `$env:OCDCLI_BASIC='1'` 可强制 Basic。标准输入或输出被重定向时拒绝进入 TUI，脚本请继续使用原有 CLI。

最近一次打开的 ELF、通道和采样数位于 `%LOCALAPPDATA%\ocdcli\recent.json`，命名预设在同目录的 `presets` 下。保存表达式和 ELF 路径，重新加载时重新解析，缺失项需移除。更换固件后请用 F2 重新加载。后端选择由本次启动参数决定。普通 CLI 和 MCP 不加载这些配置。

代码入口由 src/__main__.py 分派，cli.py 与 tui/app.py 共用 models.py 的 Request 和 service.py 的操作。session.py 管理工作台连接，symbol_catalog.py 只在展开时创建下一级节点。ELF 索引在工作线程完成后开放搜索。输入 ELF 缺失返回 validation，变量定义可继承声明的名称和类型，多个独立定义仍报告歧义。
