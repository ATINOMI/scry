<p align="center"><img src="assets/medieval_crystal_ball.png" alt="Scry" width="132"></p>

# Scry

洞察固件内部。

[English](README.md) · [完整使用参考](docs/guide.zh-CN.md)

在 Windows 上观测运行中的 32 位小端 Cortex-M。Scry 从 ELF/DWARF 解析变量、结构体和数组，借助 OpenOCD 或原生 CMSIS-DAP v1 HID 读取内存，导出 CSV 和离线 HTML 波形。无需在固件中添加日志代码。

## 安装与演示

Windows · Python 3.9+ · [下载发行版](https://github.com/ATINOMI/scry/releases) · [实机基准待测](docs/benchmarks.md)

```powershell
python -m pip install https://github.com/ATINOMI/scry/releases/download/v0.1.0/scry_mcu-0.1.0-py3-none-any.whl
scry demo
```

演示自带 ELF 和模拟内存后端，无需编译器、探针或开发板。启动后以 10 Hz 刷新八个模拟电机变量。**W** 暂停，**C** 录制，**T** 切换主题，**Q** 退出。

![Scry 工作台模拟电机数据](assets/demo.gif)

运行 `scry` 选择自己的 ELF。用 `scry inspect --elf firmware.elf 'state.values[1]'` 可离线解析表达式。

## 从源码运行

在项目根目录执行 `python -m pip install .` 即可安装。仅需无第三方依赖的 CLI 和基础 TUI 时，运行 `python -B build.py`，再执行 `python build/scry.pyz --help`。构建发行包前安装 build，使用 `python -I -m build` 避免与本地 build.py 重名。演示固件的重新生成命令见[英文说明](README.md)。

## 连接目标板

先核对固件版本、可读 RAM 地址和探针配置。CLI 默认连接已有的 OpenOCD Tcl 服务。下面以已确认 SRAM 可读的 STM32F407 为例，请使用新的输出文件名。

```powershell
scry read --port 6666 0x20000000:u32
scry capture --port 6666 --count 1000 --csv run.csv --wave run.html 0x20000000:u32
```

将 --port 6666 换为 --start 可托管 OpenOCD，按 --openocd、OPENOCD_PATH、PATH 的顺序查找程序。默认配置为 CMSIS-DAP、SWD 和 STM32F4。直接使用 HID 时先关闭占用探针的其他程序，将端口参数换为 --backend cmsis-dap。Textual 默认使用原生 HID。

Scry 不主动请求暂停或复位。调试脚本可能改变目标状态，读取外设可能产生副作用，多次读取也不保证原子性。总线负载和主机调度会影响时间测量。时间戳、采样指标、RSP 注意事项和默认离线的 MCP 入口见[使用参考](docs/guide.zh-CN.md)。

## 测试与许可

完成构建并安装可选依赖与 Arm 编译器后，运行 `python -B -m unittest discover -s tests`。测试使用本地夹具、模拟探针和回环端口，硬件兼容性需单独验证。

[Apache-2.0](LICENSE) · [第三方声明](THIRD_PARTY.md)
