# piconew

Pico SDK 工程生成器。单文件 Python 脚本，内置工具链安装器，生成可直接编译的 RP2040 / RP2350 工程。

## 特性

- 单文件，仅依赖 Python 标准库
- 支持 RP2040 / RP2350，ARM 与 RISC-V
- 生成 C / C++ 工程，可选 USB / UART 串口、常用外设库与起始模板
- SDK 与工具链统一安装到 `<PICO_ROOT>/.tools`，不修改系统 PATH
- 内置下载器：自动选择加速源，支持断点续传
- 生成的工程自带 `build.py`，负责编译、烧录、复位与串口监视

## 环境要求

| 依赖 | 版本 | 说明 |
|---|---|---|
| Python | 3.8+ | 必需 |
| pyserial | — | 可选，串口监视需要 |

CMake、Ninja、交叉编译器与 Pico SDK 由 `--install-tools` 安装，无需预装。

## 快速开始

```bash
# 生成工程（默认 Pico 2 / ARM / C++ / USB 串口 / 无附加库 / 空模板）
python piconew.py demo --default

# 安装 SDK 与工具链
python piconew.py --install-tools --with-sdk

# 编译
cd "D:/pico_project/demo"
python build.py

# 烧录并查看串口
python build.py flash
python build.py monitor
```

产物为 `build/demo.uf2`。

工程始终创建在 `PICO_ROOT` 下，默认为 `D:\pico_project`（Windows）或 `~/pico`（其他平台）。

## 用法

### 生成工程

```bash
python piconew.py                # 交互式
python piconew.py myproj         # 指定名称，其余交互
python piconew.py myproj --board pico2 --lang cpp --stdio usb --libs i2c,spi
python piconew.py myproj --default
```

交互流程第一步选择创建方案：复用上次配置、使用默认方案或逐项选择。

| 选项 | 取值 | 默认 |
|---|---|---|
| `--board` | `pico` `pico_w` `pico2` `pico2_w` | `pico2` |
| `--arch` | `arm` `riscv` | `arm` |
| `--lang` | `c` `cpp` | `cpp` |
| `--stdio` | `usb` `uart` `both` `none` | `usb` |
| `--libs` | `i2c` `spi` `pwm` `adc` `uart` `multicore` `float` `pio` | 空 |
| `--starter` | `blink` `serial` `pio` `empty` | `empty` |
| `--default` | 六项全默认，不提问 | — |

`--arch riscv` 仅适用于 RP2350 板型。`--default` 不能与其他选项同时使用。

其他命令：`--list-tools` 查看已装工具与缺失项，`--print-build-py` 输出 `build.py` 供已有工程升级。

起始模板：

| 模板 | 内容 |
|---|---|
| `blink` | LED 闪烁与串口计数 |
| `serial` | 初始化 stdio，循环回显输入 |
| `pio` | 一个 PIO 程序与状态机 |
| `empty` | 最小 `main()` |

### 安装工具

```bash
python piconew.py --install-tools                    # 编译所需组件
python piconew.py --install-tools --with-sdk         # 含 Pico SDK
python piconew.py --install-tools --with-openocd     # 含 OpenOCD
python piconew.py --install-tools --only ninja,cmake # 指定组件
python piconew.py --install-tools --dry-run          # 只列出下载计划
python piconew.py --list-tools                       # 查看已装与缺失
```

组件名：`sdk`、`arm-toolchain`、`riscv-toolchain`、`pico-sdk-tools`、`picotool`、`openocd`、`cmake`、`ninja`。

常用选项：

| 选项 | 说明 |
|---|---|
| `--dir PATH` | 安装目录，默认 `<PICO_ROOT>/.tools` |
| `--mirror auto` | `auto` 测速选源，`none` 直连，也可填自定义前缀 |
| `--sdk-version V` | 指定 SDK 版本 |
| `--retry N` | 下载重试次数，默认 2 |
| `--refresh` | 重新拉取版本清单 |
| `--force` | 重装已存在的组件 |
| `--rc` | 将工具路径写入 shell 配置 |

版本清单取自 Pico VS Code 扩展发布的元数据，缓存于 `.piconew/meta`；下载缓存位于 `.piconew/cache`。

工具路径默认不进入当前终端，需要时手动加载：

```powershell
. .\picorc.ps1      # PowerShell
```
```bash
. ./picorc          # bash / zsh
```

### 构建命令

在工程目录执行：

| 命令 | 说明 |
|---|---|
| `python build.py` | 编译 |
| `python build.py flash` | 编译并烧录 |
| `python build.py reset` | 复位到 BOOTSEL |
| `python build.py monitor` | 串口监视，`Ctrl+C` 退出 |
| `python build.py check` | 检查编译依赖 |
| `python build.py info` | 显示工程信息 |
| `python build.py clean` | 清理构建目录 |
| `python build.py rename NAME` | 改工程名（只改 `PROJECT_NAME`，文件夹名自己改） |

编译前检查 SDK、CMake、Ninja 与对应架构的交叉编译器。烧录优先使用 `picotool`，不可用时回退为复制 UF2 到设备卷。复位优先使用 `picotool`，失败则回退为 1200 波特率触发。

`rename` 会先校验当前目录确实是本工具生成的工程（`CMakeLists.txt` 含 `project()` 与 `set(PROJECT_NAME ...)`、存在 `src/` 源文件），任何一项不满足都不会改动。它改两处：`CMakeLists.txt` 的 `PROJECT_NAME`，以及 `README.md` 的一级标题（只认行首的 `# 旧名`，正文里同名文字不动）。文件夹名不移动——目录名涉及终端窗口、快捷方式和 git 远端路径，交给用户自己改。改名后若存在旧的 `build/`，先 `python build.py clean` 再编译。

CMake 配置失败时，完整输出写在 `build/cmake-configure.log`，终端只回显最后 20 行并给出最常见的成因判断。工具目录（`.tools`）找不到时直接报一条总账，不再等到 CMake 才失败：可以设 `PICO_TOOLS_ROOT`，或把 `piconew.py` 放到工程所在目录跑 `--install-tools`。

更新已有工程的 `build.py`：

```bash
python piconew.py --print-build-py > 你的工程/build.py
```

## 目录结构

```
<PICO_ROOT>
├─ piconew.py            生成器
├─ picorc / picorc.ps1   终端环境脚本
├─ .piconew/
│   ├─ meta/             版本清单缓存
│   └─ cache/            下载缓存
├─ .tools/               工具根目录
│   ├─ cmake/<版本>/
│   ├─ ninja/<版本>/
│   ├─ picotool/<版本>/
│   ├─ pioasm/<版本>/
│   ├─ openocd/<版本>/
│   ├─ sdk/<版本>/
│   └─ toolchain/
│       ├─ 15_2_Rel1/             ARM（目录名取自版本清单）
│       └─ RISCV_PICO_2_3_1_0/    RISC-V
└─ demo/                 生成的工程
```

工具链目录名只是版本清单里的键，改名不影响识别：是否已安装按目录中是否存在对应编译器判断。

## 配置

| 环境变量 | 默认值 | 说明 |
|---|---|---|
| `PICO_ROOT` | `D:\pico_project` / `~/pico` | 工程与工具的根目录 |
| `PICO_SDK_PATH` | `<工具根>/sdk/<版本>` | SDK 路径 |
| `PICO_TOOLS_ROOT` | 自动查找的 `.tools` | 工具根目录 |
| `PICO_ALLOW_SYSTEM_TOOLCHAIN` | 未设置 | 设为 `1` 时允许使用系统全局工具链 |

## 常见问题

**启动时提示找不到 SDK**

执行 `python piconew.py --install-tools --with-sdk`，或通过 `PICO_SDK_PATH` 指定已有 SDK。

**提示找不到编译器，但系统已安装**

默认仅使用 `.tools` 内的工具。执行 `--install-tools`，或设置 `PICO_ALLOW_SYSTEM_TOOLCHAIN=1`。

**下载速度慢**

默认已自动测速选源。可分批安装（`--only`），中断后重新执行会继续下载。

**串口监视中按键无响应**

stdin 不是终端时无法读取按键，此时仅显示输出，可用 `Ctrl+C` 退出。

## 许可证

[GNU General Public License v3.0](LICENSE)

Copyright (C) 2026 WangYanbo51

本程序是自由软件：你可以依据自由软件基金会发布的 GNU 通用公共许可证第 3 版（或你选择的任何更新版本）的条款重新分发和/或修改它。

本程序分发时希望它有用，但不提供任何担保，甚至不提供适销性或特定用途适用性的默示担保。详见 GNU 通用公共许可证。

你应该已随本程序收到一份 GNU 通用公共许可证副本。如果没有，见 <https://www.gnu.org/licenses/>。
