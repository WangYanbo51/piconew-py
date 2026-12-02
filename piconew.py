#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 WangYanbo51
# =============================================================
#  piconew —— Pico SDK 工程生成器（Python 版）
#  交互式创建带选项的工程骨架，生成即可编译
#
#  与 bash 版的区别：工程内的构建脚本由 build.sh 换成 build.py，
#  Windows / Linux / macOS 用同一套代码，只依赖 Python 3.8+ 标准库。
# =============================================================
import configparser
import json
import os
import platform as platform_module
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

VERSION = "2.0"

HOME = Path.home()


def _default_root():
    # Windows 上工程统一放 D:\pico_project；其他平台沿用 ~/pico
    return Path("D:/pico_project") if os.name == "nt" else HOME / "pico"


# 工程根目录：所有工程建在它下面
PICO_ROOT = Path(os.environ.get("PICO_ROOT") or _default_root())

# 所有工具只放这一个地方，工程根目录下不再散落 cmake/ ninja/ 之类的文件夹：
#   .tools/cmake/<版本>/bin      .tools/ninja/<版本>
#   .tools/picotool/<版本>/picotool   .tools/pioasm/<版本>/pioasm
#   .tools/toolchain/<triple>/bin     .tools/sdk/<版本>
TOOLS_DIR = PICO_ROOT / ".tools"


def detect_sdk():
    """SDK 位置：环境变量 → .tools/sdk/<版本> → <根>/sdk/<版本> → <根>/pico-sdk

    优先选真正带 pico_sdk_init.cmake 的那一个，空目录不算，
    否则装到 .tools/sdk/<版本> 后还会被空的 pico-sdk 目录挡住。
    """
    env = os.environ.get("PICO_SDK_PATH")
    if env:
        return Path(env)
    plain = PICO_ROOT / "pico-sdk"
    if (plain / "pico_sdk_init.cmake").is_file():
        return plain

    def newest(base):
        vers = [p for p in base.glob("*") if (p / "pico_sdk_init.cmake").is_file()]
        if not vers:
            return None
        vers.sort(key=lambda p: [int(n) if n.isdigit() else 0 for n in re.split(r"[.\-_]", p.name)])
        return vers[-1]

    for base in (TOOLS_DIR / "sdk", PICO_ROOT / "sdk", HOME / ".pico-sdk" / "sdk"):
        hit = newest(base)
        if hit:
            return hit
    return plain


# SDK 默认取 <工程根目录>/pico-sdk，这样 D:\pico_project 下就是 pico-sdk + 各个工程
SDK_PATH = detect_sdk()

# 官方 pico-sdk-tools 的落点：工具装进 <PICO_ROOT>/.tools 里的各个子目录
TOOLKIT_DIR = TOOLS_DIR / "toolchain"

# ---------------- 下载源（GitHub 加速前缀） ----------------
# 官方安装器所有下载都指向 GitHub（api / raw / releases / git clone），
# 直连常常只有几十 KB/s。这里用「前缀代理」把域名换写成
# <前缀>https://github.com/... 的形式，安装器代码一行都不用改。
# 只改 URL 的拼接函数，不碰逻辑，所以官方脚本升级后依然有效。
MIRRORS = (
    ("gh-proxy", "https://gh-proxy.org/"),
    ("ghfast", "https://ghfast.top/"),
    ("moeyy", "https://github.moeyy.xyz/"),
    ("ghproxy.net", "https://ghproxy.net/"),
)
# 探测用的对象：一个真实的 GitHub release 资产（约 270KB）。
# 用小文件测不出吞吐，测 ping 又反映不了下载速度，所以干脆下几百 KB 看实际速度。
MIRROR_PROBE_ASSET = (
    "https://github.com/ninja-build/ninja/releases/download/v1.12.1/ninja-win.zip"
)


def _mirror_url(prefix, url):
    return prefix + url if prefix else url


def probe_mirror(prefix, timeout=6, want=512 * 1024):
    """下一小段真实资产，返回 (秒, 字节/秒)；失败返回 (None, None)"""
    url = _mirror_url(prefix, MIRROR_PROBE_ASSET)
    t0 = time.time()
    got = 0
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "piconew"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            while got < want:
                buf = resp.read(64 * 1024)
                if not buf:
                    break
                got += len(buf)
                if time.time() - t0 > timeout:
                    break
        dt = max(time.time() - t0, 1e-3)
        if got < 20000:  # 不到 20KB 就当不可用，免得把卡死的源排到前面
            return None, None
        return dt, got / dt
    except Exception:
        return None, None


def pick_mirror(choice):
    """决定用哪个下载源

    choice: auto（默认，逐个测速挑最快的）| none/direct（直连）| 自定义前缀
    返回 (前缀, 名称)；前缀为空串表示直连
    """
    if choice in ("none", "direct", "off", "0"):
        return "", "直连"
    if choice and choice != "auto":
        p = choice if choice.endswith("/") else choice + "/"
        return p, "自定义"

    cands = list(MIRRORS) + [("direct", "")]
    print("探测下载源（直连 GitHub 通常只有几十 KB/s）：")
    results = {}

    def work(item):
        name, prefix = item
        return name, prefix, probe_mirror(prefix)

    # 并发探测，避免一个一个等超时
    try:
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=len(cands)) as pool:
            for name, prefix, (dt, speed) in pool.map(work, cands):
                results[name] = (prefix, dt, speed)
    except Exception:
        for item in cands:
            name, prefix, (dt, speed) = work(item)
            results[name] = (prefix, dt, speed)

    best = None
    for name, _ in cands:
        prefix, dt, speed = results.get(name, ("", None, None))
        if speed is None:
            print("  %-12s 不可用" % name)
            continue
        print("  %-12s %6.0f KB/s  %.2fs" % (name, speed / 1024, dt))
        # 速度差不多时优先加速源：直连还要打 GitHub API，未登录 60 次/小时，
        # 撞满额度会直接 403，而走代理时额度是代理的，不受影响。
        score = speed * (0.8 if not prefix else 1.0)
        if best is None or score > best[3]:
            best = (prefix, name, speed, score)

    if not best:
        warn("所有加速源都探测失败，改回直连（如果很慢，可以用 --mirror 指定自己的前缀）")
        return "", "直连"
    print("  → 使用 %s（%.0f KB/s）" % (best[1], best[2] / 1024))
    return best[0], best[1]


def _conf_file():
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg) / "piconew" / "last.conf"
    if os.name == "nt":
        appdata = os.environ.get("APPDATA")
        if appdata:
            return Path(appdata) / "piconew" / "last.conf"
    return HOME / ".config" / "piconew" / "last.conf"


CONF_FILE = _conf_file()

# 默认方案：Pico 2 / ARM / C++ / USB 串口 / 不选功能库 / 空模板
DEF_BOARD = "pico2"
DEF_ARCH = "arm"
DEF_LANG = "cpp"
DEF_STDIO = "usb"
DEF_LIBS = ""
DEF_STARTER = "empty"

LIB_MAP = {
    "i2c": "hardware_i2c",
    "spi": "hardware_spi",
    "pwm": "hardware_pwm",
    "adc": "hardware_adc",
    "uart": "hardware_uart",
    "multicore": "pico_multicore",
    "float": "pico_float",
    "pio": "hardware_pio",
}

SUPPORTED_BOARDS = ("pico2", "pico2_w", "pico", "pico_w")

# ---------------- 终端输出 ----------------
_ANSI = False


def _ansi_on():
    if not sys.stdout.isatty():
        return False
    if os.name != "nt":
        return True
    try:
        import ctypes

        k = ctypes.windll.kernel32
        k.SetConsoleMode(k.GetStdHandle(-11), 7)
        return True
    except Exception:
        return False


def _paint(code, text):
    return "\033[%sm%s\033[0m" % (code, text) if _ANSI else text


def die(msg):
    print(_paint("31", "错误：" + msg), file=sys.stderr)
    sys.exit(1)


def info(msg):
    print(_paint("36", msg))


def ok(msg):
    print(_paint("32", msg))


def warn(msg):
    print(_paint("33", msg))


def fail(msg):
    # 不退出，只报一行红字，用于「就地重输」的场合
    print(_paint("31", "错误：" + msg), file=sys.stderr, flush=True)


# ---------------- 方案持久化 ----------------
def read_last():
    """读上次的方案，返回六元组或 None"""
    if not CONF_FILE.is_file():
        return None
    vals = {"BOARD": "", "ARCH": "", "LANG": "", "STDIO": "", "LIBS": "", "STARTER": ""}
    try:
        text = CONF_FILE.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    for line in text.splitlines():
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        if k.strip() in vals:
            vals[k.strip()] = v.strip()
    if not (vals["BOARD"] and vals["LANG"] and vals["STDIO"] and vals["STARTER"]):
        return None
    # 旧版五键配置里没有 ARCH 行，按 ARM 处理
    if not vals["ARCH"]:
        vals["ARCH"] = DEF_ARCH
    return tuple(vals[k] for k in ("BOARD", "ARCH", "LANG", "STDIO", "LIBS", "STARTER"))


def save_last(board, arch, lang, stdio, libs, starter):
    try:
        CONF_FILE.parent.mkdir(parents=True, exist_ok=True)
        CONF_FILE.write_text(
            "BOARD=%s\nARCH=%s\nLANG=%s\nSTDIO=%s\nLIBS=%s\nSTARTER=%s\n"
            % (board, arch, lang, stdio, libs, starter),
            encoding="utf-8",
        )
    except OSError as e:
        warn("方案没能保存（不影响工程）：%s" % e)


# ---------------- 交互 ----------------
def ask(prompt):
    try:
        return input(prompt)
    except EOFError:
        die("输入结束")


def choose_one(title, items):
    """items 为 [(key, label), ...]，返回选中的 key"""
    print("\n%s" % title, file=sys.stderr)
    for i, (_, label) in enumerate(items, 1):
        print("  %d) %s" % (i, label), file=sys.stderr)
    while True:
        ans = ask("请选择 [1-%d]: " % len(items)).strip()
        if ans.isdigit() and 1 <= int(ans) <= len(items):
            return items[int(ans) - 1][0]
        print("  无效输入，请重试", file=sys.stderr)


def choose_many(title, items):
    """返回选中的 key 列表；直接回车表示都不选"""
    print("\n%s" % title, file=sys.stderr)
    for i, (_, label) in enumerate(items, 1):
        print("  %d) %s" % (i, label), file=sys.stderr)
    ans = ask("可多选，用逗号分隔编号（例如 1,3），直接回车表示都不选: ")
    picked = []
    for part in ans.replace(" ", "").split(","):
        if part.isdigit() and 1 <= int(part) <= len(items):
            key = items[int(part) - 1][0]
            if key not in picked:
                picked.append(key)
    return picked


def board_name(code):
    return {
        "pico2": "Pico 2",
        "pico2_w": "Pico 2 W",
        "pico": "Pico",
        "pico_w": "Pico W",
    }.get(code, code)


def arch_name(code):
    return "RISC-V" if code == "riscv" else "ARM"


def lang_name(code):
    return {"cpp": "C++", "c": "C"}.get(code, code)


def stdio_name(code):
    return {
        "usb": "USB 串口",
        "uart": "UART",
        "both": "USB+UART",
        "none": "无串口",
    }.get(code, code)


def scheme_desc(board, arch, lang, stdio, libs, starter):
    """把六项拼成一行给人看（RP2040 板不显示架构，它只有 ARM）"""
    head = board_name(board)
    if board in ("pico2", "pico2_w"):
        head += " / " + arch_name(arch)
    return "%s / %s / %s / %s / %s" % (
        head,
        lang_name(lang),
        stdio_name(stdio),
        libs or "无库",
        starter or "empty",
    )


# ---------------- 工程内的 build.py ----------------
# 这段字符串就是生成到工程里的 build.py，是它唯一的来源；
# --print-build-py 直接打印，所以与生成结果永远一致。
BUILD_PY = r'''#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright (C) 2026 WangYanbo51
# =============================================================
#  build.py —— Pico 工程构建 / 烧录 / 串口工具
#  Windows / Linux / macOS 通用，只依赖 Python 3.8+ 标准库
#
#    python build.py            编译
#    python build.py flash      编译并烧录（板子不在 BOOTSEL 会自动复位）
#    python build.py reset      只把板子复位进 BOOTSEL，不编译
#    python build.py monitor    打开串口看输出（Ctrl+C 退出）
#    python build.py info       打印当前工程信息（板型、平台、工具链、产物等）
#    python build.py check      检查编译依赖是否齐全（cmake / ninja / 工具链 / SDK）
#    python build.py clean      清理 build 目录（保留 compile_commands.json）
#    python build.py rename 新名  改工程名：只改 CMakeLists 的 PROJECT_NAME，目录名自己改
#
#  monitor 与 1200 波特率复位需要 pyserial：pip install pyserial
# =============================================================
import os
import re
import shutil
import struct
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
BUILD_DIR = ROOT / "build"
BOOTSEL_TIMEOUT = 20
PICO_VID = 0x2E8A
BAUD = 115200
IS_WIN = os.name == "nt"
IS_MAC = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")


TOOLS_DIRNAME = ".tools"


def expected_sdk():
    # 平台约定的默认位置，同时也是找不到时的兜底：<工程根>/.tools/sdk
    return ROOT.parent / TOOLS_DIRNAME / "sdk"


def toolkit_root():
    """本地工具的安装根目录，没装返回 None

    所有工具都收在 <工程根>/.tools 这一个地方（不碰系统 PATH）：
      .tools/toolchain/<triple>/bin   .tools/cmake/<版本>/bin   .tools/ninja/<版本>
      .tools/picotool/<版本>/picotool .tools/pioasm/<版本>/pioasm   .tools/sdk/<版本>

    查找顺序：PICO_TOOLS_ROOT → 从工程目录逐级往上找 .tools（一直找到盘符根）
    → 工程目录自己 → ~/.pico-sdk。逐级往上而不是只认上一级，是为了工程被挪到
    子目录里（projects/xxx/工程名）之后仍然找得到同一份工具。
    """
    env = os.environ.get("PICO_TOOLS_ROOT")
    if env:
        p = Path(env)
        if p.is_dir():
            return p
    bases = []
    cur = ROOT
    while cur.parent != cur:  # ROOT, ROOT.parent, ... 一直到盘符根
        bases.append(cur)
        cur = cur.parent
    bases.append(Path.home() / ".pico-sdk")
    for c in bases:
        t = c / TOOLS_DIRNAME
        if _looks_like_toolkit(t):
            return t
    for c in bases:  # 旧布局：工具直接散在工程根目录下
        if _looks_like_toolkit(c):
            return c
    return None


def _looks_like_toolkit(c):
    """装过至少一个组件就算（只有 sdk/ 也算，方便 --only sdk）"""
    for d in ("toolchain", "sdk", "cmake", "ninja", "picotool", "pioasm", "tools"):
        p = c / d
        try:
            if p.is_dir() and any(p.iterdir()):
                return True
        except OSError:
            pass
    return False


RISCV_TRIPLES = (
    "riscv32-pico-elf",
    "riscv32-unknown-elf",
    "riscv32-corev-elf",
    "riscv-none-elf",
    "riscv64-unknown-elf",
)


def local_toolchain_dirs(root=None):
    """本地工具链的各个 <triple> 目录（含 bin 的那一层）"""
    root = root or toolkit_root()
    if not root:
        return []
    return sorted(p for p in (root / "toolchain").glob("*") if (p / "bin").is_dir())


def local_compiler_of(exe, root=None):
    """在本地工具链目录里找某个可执行文件（尊重 Windows 的 PATHEXT）"""
    for d in local_toolchain_dirs(root):
        p = shutil.which(exe, path=str(d / "bin"))
        if p:
            return p
    return ""


def local_compiler(arch, root=None):
    """只在工具链目录里找编译器；找不到返回 None（不会去看系统 PATH）"""
    names = [t + "-gcc" for t in RISCV_TRIPLES] if arch == "riscv" else ["arm-none-eabi-gcc"]
    for n in names:
        p = local_compiler_of(n, root)
        if p:
            return Path(p)
    return None


def system_compiler(arch):
    """系统全局装的那一份，只用来提示，不参与编译"""
    names = [t + "-gcc" for t in RISCV_TRIPLES] if arch == "riscv" else ["arm-none-eabi-gcc"]
    for n in names:
        p = shutil.which(n)
        if p:
            return p
    return None


def local_exe(rel, exe):
    """在本地安装目录里找可执行文件；rel 形如 'cmake/*/bin'。找不到返回空串"""
    root = toolkit_root()
    if not root:
        return ""
    for d in sorted(root.glob(rel)):
        if not d.is_dir():
            continue
        for name in (exe, exe + ".exe"):
            p = d / name
            if p.is_file():
                return str(p)
    return ""


def find_cmake():
    """cmake：只认本地装的，想用系统那份得开 PICO_ALLOW_SYSTEM_TOOLCHAIN"""
    p = local_exe("cmake/*/bin", "cmake")
    if p:
        return p
    return shutil.which("cmake") or "" if allow_system_toolchain() else ""


def find_ninja():
    p = local_exe("ninja/*", "ninja")
    if p:
        return p
    return shutil.which("ninja") or "" if allow_system_toolchain() else ""


def find_picotool():
    return local_exe("picotool/*/picotool", "picotool")


def find_pioasm():
    return local_exe("pioasm/*/pioasm", "pioasm")


def version_key(path):
    return [int(n) if n.isdigit() else 0 for n in re.split(r"[.\-_]", path.name)]


def local_tools(root):
    """按官方布局收集要加进 PATH 的目录和配套环境变量"""
    paths, envs = [], {}

    def add(p, env_name=None, env_path=None):
        if not p.is_dir():
            return
        paths.append(p)
        if env_name:
            q = env_path or p
            if q.is_dir():
                envs[env_name] = q

    for p in sorted(root.glob("toolchain/*/bin")):
        add(p)
    for p in sorted(root.glob("picotool/*/picotool")):
        add(p, "picotool_DIR")
    for p in sorted(root.glob("pioasm/*/pioasm")):
        add(p, "pioasm_DIR")
    for p in sorted(root.glob("openocd/*")):
        add(p, "OPENOCD_SCRIPTS", p / "scripts")
    for p in sorted(root.glob("cmake/*/bin")):
        add(p)
    for p in sorted(root.glob("ninja/*")):
        add(p)
    return paths, envs


TOOLS_ROOT = None


def apply_local_tools():
    """把本地装的工具接到 PATH 上，不改系统环境变量也能编译"""
    global SDK_DIR, TOOLS_ROOT
    root = toolkit_root()
    if not root:
        return None
    paths, envs = local_tools(root)
    if paths:
        old = os.environ.get("PATH", "")
        os.environ["PATH"] = os.pathsep.join(
            [str(p) for p in paths] + ([old] if old else [])
        )
    for name, value in envs.items():
        os.environ.setdefault(name, str(value))
    if not os.environ.get("CMAKE_GENERATOR") and local_exe("ninja/*", "ninja"):
        os.environ["CMAKE_GENERATOR"] = "Ninja"
    if not os.environ.get("PICO_SDK_PATH"):
        vers = [p for p in (root / "sdk").glob("*") if (p / "pico_sdk_init.cmake").is_file()]
        if vers:
            vers.sort(key=version_key)
            os.environ["PICO_SDK_PATH"] = str(vers[-1])
    TOOLS_ROOT = root
    SDK_DIR = default_sdk()
    return root


def default_sdk():
    # 环境变量 > 与工程同级的 pico-sdk > 本地工具目录里的 sdk/<版本> > 平台默认
    env = os.environ.get("PICO_SDK_PATH")
    if env:
        return Path(env)
    cands = [ROOT.parent / "pico-sdk"]
    root = toolkit_root()
    if root:
        vers = [p for p in (root / "sdk").glob("*") if (p / "pico_sdk_init.cmake").is_file()]
        vers.sort(key=version_key, reverse=True)
        cands += vers
    cands.append(expected_sdk())
    for c in cands:
        if (c / "pico_sdk_init.cmake").is_file():
            return c
    for c in cands:
        if c.is_dir():
            return c
    return expected_sdk()


SDK_DIR = default_sdk()

_ANSI = False


def ansi_on():
    global _ANSI
    if not sys.stdout.isatty():
        return
    if IS_WIN:
        try:
            import ctypes

            k = ctypes.windll.kernel32
            k.SetConsoleMode(k.GetStdHandle(-11), 7)
        except Exception:
            return
    _ANSI = True


def paint(code, text):
    return "\033[%sm%s\033[0m" % (code, text) if _ANSI else text


def info(t):
    print(paint("36", t))


def ok(t):
    print(paint("32", t))


def warn(t):
    print(paint("33", t))


def err(t):
    print(paint("31", t), file=sys.stderr, flush=True)


def human_size(n):
    if n < 1024:
        return "%dB" % n
    for unit in ("K", "M", "G"):
        n /= 1024.0
        if n < 1024 or unit == "G":
            return "%.1f%s" % (n, unit)


# ---------------- 板子发现 ----------------
def find_bootsel():
    # BOOTSEL 会挂成一个 FAT 卷，卷标是 RP2350 / RPI-RP2
    labels = ("RP2350", "RPI-RP2")

    if IS_WIN:
        import ctypes

        k = ctypes.windll.kernel32
        buf = ctypes.create_unicode_buffer(261)
        for letter in "ABCDEFGHIJKLMNOPQRSTUVWXYZ":
            root = letter + ":\\"
            # 没插卡/没就绪的盘符会直接失败，正好过滤掉
            if not k.GetVolumeInformationW(
                ctypes.c_wchar_p(root), buf, 261, None, None, None, None, 0
            ):
                continue
            if buf.value.upper().startswith(labels):
                return Path(root)
        return None

    if IS_MAC:
        base = Path("/Volumes")
        if base.is_dir():
            for c in sorted(base.iterdir()):
                if c.name.upper().startswith(labels):
                    return c
        return None

    import getpass

    try:
        user = getpass.getuser()
    except Exception:
        user = ""
    bases = []
    if user:
        bases += [Path("/run/media") / user, Path("/media") / user]
    bases += [Path("/run/media"), Path("/media"), Path("/mnt")]
    for base in bases:
        if not base.is_dir():
            continue
        for c in sorted(base.iterdir()):
            if c.is_dir() and c.name.upper().startswith(labels):
                return c
    return None


def serial_module():
    try:
        import serial  # noqa: F401

        return serial
    except ImportError:
        return None


def _win_serial_ports():
    """Windows 上不依赖 pyserial 也能列出 COM 口（读注册表 SERIALCOMM）"""
    try:
        import winreg
    except ImportError:
        return []
    out = []
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"HARDWARE\DEVICEMAP\SERIALCOMM") as k:
            i = 0
            while True:
                try:
                    _, val, _ = winreg.EnumValue(k, i)
                except OSError:
                    break
                s = str(val)
                if s.upper().startswith("COM"):
                    out.append(s)
                i += 1
    except OSError:
        pass
    return sorted(set(out))


def find_serial():
    serial = serial_module()
    if serial is not None:
        # 靠 USB VID 2e8a 识别，避免抓错蓝牙、USB-TTL 之类的串口
        from serial.tools import list_ports

        for p in list_ports.comports():
            if p.vid == PICO_VID:
                return p.device
        return None

    # 没装 pyserial 时退回系统枚举
    if IS_WIN:
        # 注册表看不出 VID，只能信「唯一的那个 COM 口」
        ports = _win_serial_ports()
        if len(ports) == 1:
            return ports[0]
        return None
    if IS_LINUX:
        for dev in sorted(Path("/dev").glob("ttyACM*")):
            vidf = Path("/sys/class/tty") / dev.name / "device" / ".." / "idVendor"
            try:
                if vidf.read_text().strip().lower() == "2e8a":
                    return str(dev)
            except OSError:
                continue
    if IS_MAC:
        devs = sorted(Path("/dev").glob("cu.usbmodem*"))
        if devs:
            return str(devs[0])
    return None


def reset_with_picotool():
    """先用 picotool 试一次；返回 True 只代表命令被接受，不代表已经进了 BOOTSEL"""
    picotool = find_picotool() or shutil.which("picotool")
    if not picotool:
        return False
    print("  尝试 picotool reboot -f -u ...", file=sys.stderr)
    try:
        r = subprocess.run(
            [picotool, "reboot", "-f", "-u"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=20,
        )
        if r.returncode == 0:
            print("  picotool 已发出复位命令", file=sys.stderr)
            return True
    except Exception:
        pass
    print("  picotool 没能复位", file=sys.stderr)
    return False


def reset_with_1200(port):
    """用 1200 波特率戳一下 USB CDC，让板子重新枚举进 BOOTSEL

    要点：这条路**本来就建立不起有效连接**。Pico SDK 的 CDC 一看到
    「以 1200 波特率打开」，立刻软复位并断开 USB，pyserial 往往当场抛
    SerialException / PermissionError(13)（Windows: 连到系统上的设备没有发挥作用）。
    那是设备正在重启的表现，不是「串口被别的程序占用」。
    所以这里的异常一律不当失败，成不成由后面 wait_bootsel() 看卷出没出来决定。
    """
    serial = serial_module()
    if serial is None:
        print("  没装 pyserial，跳过 1200 波特率复位：pip install pyserial", file=sys.stderr)
        return False

    print("  用 1200 波特率触发复位: %s" % port, file=sys.stderr)
    try:
        s = serial.Serial(port, 1200, timeout=0.1)
        try:
            s.dtr = False
            s.rts = False
        except Exception:
            pass
        s.close()
        print("  已发出 1200 波特率复位", file=sys.stderr)
    except Exception as e:
        print("  端口当场断开（设备正在重启，属正常）：%s" % type(e).__name__, file=sys.stderr)
    return True


def wait_bootsel(seconds):
    deadline = time.time() + seconds
    while time.time() < deadline:
        m = find_bootsel()
        if m:
            return m
        time.sleep(0.3)
    return None


def ensure_bootsel():
    m = find_bootsel()
    if m:
        print("板子已在 BOOTSEL: %s" % m, file=sys.stderr)
        return m

    port = find_serial()
    if not port:
        print("没找到板子：既没有 BOOTSEL 卷，也没有串口设备", file=sys.stderr)
        print("请检查 USB 线，或按住 BOOTSEL 键插上", file=sys.stderr)
        if IS_LINUX:
            print("若已插入但没自动挂载，在文件管理器里点一下，或手动 mount 后再试", file=sys.stderr)
        return None

    print("检测到板子在运行模式（%s），不是 BOOTSEL" % port, file=sys.stderr)

    # 复位是「尽力而为」：两条路都发一遍，最终以 BOOTSEL 卷出没出来为准
    if reset_with_picotool():
        print("  等待 RP2350/RPI-RP2 卷出现，最多 6s ...", file=sys.stderr)
        m = wait_bootsel(6)
        if m:
            print("  已进入 BOOTSEL: %s" % m, file=sys.stderr)
            return m
        print("  picotool 没能让它进 BOOTSEL，改用 1200 波特率", file=sys.stderr)

    sent = reset_with_1200(port)
    # 没装 pyserial 就什么都没发出去，没必要干等满 20 秒
    wait = BOOTSEL_TIMEOUT if sent else 3
    print("  等待 RP2350/RPI-RP2 卷出现，最多 %ds ..." % wait, file=sys.stderr)
    m = wait_bootsel(wait)
    if m:
        print("  已进入 BOOTSEL: %s" % m, file=sys.stderr)
        return m

    # 两种方式都没成：这时才值得怀疑端口被占用
    still = find_serial()
    if still:
        print("  串口 %s 还在，复位命令没被接受。" % still, file=sys.stderr)
        print("  多半是别的程序占着它（串口助手、Arduino 监视器、上一次的 monitor），关掉再试。", file=sys.stderr)
    else:
        print("  串口已断开但没等到卷：可能还在枚举，等两秒重跑；或者程序卡死了，", file=sys.stderr)
        print("  按住 BOOTSEL 键重新插一次 USB。", file=sys.stderr)
    return None


# ---------------- 工程信息 ----------------
def read_cmake():
    p = ROOT / "CMakeLists.txt"
    if not p.is_file():
        return ""
    return p.read_text(encoding="utf-8", errors="replace")


def cmake_value(key, text=None):
    if text is None:
        text = read_cmake()
    m = re.search(r"set\(\s*" + re.escape(key) + r"\s+([^\)\s]+)", text)
    return m.group(1).strip() if m else ""


def project_platform():
    # 判断这个工程编给哪个平台；没写 PICO_PLATFORM 时按开发板推导
    text = read_cmake()
    platform = cmake_value("PICO_PLATFORM", text)
    if platform:
        return platform
    board = cmake_value("PICO_BOARD", text)
    if board in ("pico2", "pico2_w"):
        return "rp2350-arm-s"
    if board in ("pico", "pico_w"):
        return "rp2040"
    return ""


def sdk_version():
    vf = SDK_DIR / "pico_sdk_version.cmake"
    if not vf.is_file():
        return ""
    nums = re.findall(
        r"set\(PICO_SDK_VERSION_(?:MAJOR|MINOR|REVISION)\s+(\d+)",
        vf.read_text(encoding="utf-8", errors="replace"),
    )
    return ".".join(nums)


def generator_py():
    """生成器 piconew.py 在哪儿？找不到就返回 None（工程可能已经被单独拷走）"""
    for c in (ROOT.parent, ROOT.parent.parent, ROOT):
        p = c / "piconew.py"
        if p.is_file():
            return p
    return None


def hint_local_tools():
    root = toolkit_root() or ROOT.parent
    gen = generator_py()
    if gen:
        # piconew 自带下载器，一条命令装齐，优先推荐这条
        return (
            "一键装齐（自动选最快的下载源，带断点续传）：\n"
            '        python "%s" --install-tools\n'
            "        工具会落到 %s，build.py 会自动找到" % (gen, root)
        )
    # 工程被单独拷走了：生成器不在附近，只能靠环境变量或系统工具兜底
    return (
        "找不到工具目录，按顺序试：\n"
        "        1) 设 PICO_TOOLS_ROOT 指向已有 .tools 的绝对路径\n"
        '        2) 把 piconew.py 拷到 %s，跑 python piconew.py --install-tools\n'
        "        3) 装系统版 cmake/ninja/编译器，再设 PICO_ALLOW_SYSTEM_TOOLCHAIN=1"
        % ROOT.parent
    )


def hint_cmake():
    if IS_WIN:
        tail = "或 winget install Kitware.CMake"
    elif IS_MAC:
        tail = "或 brew install cmake"
    else:
        tail = "或 sudo pacman -S cmake  /  sudo apt install cmake"
    return hint_local_tools() + "\n        " + tail


def hint_ninja():
    if IS_WIN:
        tail = "或 winget install Ninja-build.Ninja"
    elif IS_MAC:
        tail = "或 brew install ninja"
    else:
        tail = "或 sudo pacman -S ninja  /  sudo apt install ninja-build"
    return hint_local_tools() + "\n        " + tail


def hint_arm():
    return (
        hint_local_tools()
        + "\n        本工程只认工具链目录里的编译器；确实想用系统已装的那一份，"
        "设 PICO_ALLOW_SYSTEM_TOOLCHAIN=1 再跑"
    )


def hint_riscv():
    return (
        hint_local_tools()
        + "\n        本工程只认工具链目录里的编译器；确实想用系统已装的那一份，"
        "设 PICO_ALLOW_SYSTEM_TOOLCHAIN=1 再跑"
    )


def hint_sdk():
    return (
        "git clone --recurse-submodules https://github.com/raspberrypi/pico-sdk.git %s"
        % expected_sdk()
    )


def allow_system_toolchain():
    return os.environ.get("PICO_ALLOW_SYSTEM_TOOLCHAIN", "").strip().lower() not in (
        "",
        "0",
        "false",
        "no",
    )


def find_riscv_toolchain():
    """本地工具链目录里的 RISC-V 编译器；开了 PICO_ALLOW_SYSTEM_TOOLCHAIN 才看系统"""
    for triple in RISCV_TRIPLES:
        p = local_compiler_of(triple + "-gcc")
        if p:
            return triple, p
    if allow_system_toolchain():
        for triple in RISCV_TRIPLES:
            gcc = shutil.which(triple + "-gcc")
            if gcc:
                return triple, gcc
    return "", ""


def find_arm_toolchain():
    p = local_compiler_of("arm-none-eabi-gcc")
    if p:
        return p
    if allow_system_toolchain():
        return shutil.which("arm-none-eabi-gcc") or ""
    return ""


def preflight():
    """编译前把所有依赖一次查清：缺什么全列出来，而不是编到一半才报。"""
    platform = project_platform()
    riscv = "riscv" in platform
    desc = platform or "未设置（按 ARM 处理）"
    problems = []

    root = toolkit_root()
    if not root:
        # 连工具目录都没有，逐项报只会报出一堆相同的话，直接给一条总账
        problems.append(
            ("没找到工具目录 .tools —— cmake / ninja / 编译器 / SDK 都在里面", hint_local_tools())
        )
        err("编译前检查没通过：")
        for i, (msg, hint) in enumerate(problems, 1):
            print("  %d) %s" % (i, msg), file=sys.stderr, flush=True)
            print("     → %s" % hint, file=sys.stderr, flush=True)
        print("", file=sys.stderr, flush=True)
        print("工程 %s，平台 %s。" % (cmake_value("PROJECT_NAME") or ROOT.name, desc), file=sys.stderr)
        return False

    # 1) SDK
    if not SDK_DIR.is_dir():
        problems.append(("找不到 Pico SDK：%s" % SDK_DIR, hint_sdk()))
    elif not (SDK_DIR / "pico_sdk_init.cmake").is_file():
        problems.append(("%s 里没有 pico_sdk_init.cmake，不是完整的 SDK" % SDK_DIR, hint_sdk()))
    else:
        ver = sdk_version()
        if platform.startswith("rp2350") and ver and not ver.startswith("2"):
            problems.append(
                (
                    "Pico SDK %s 不支持 RP2350，本工程需要 2.x" % ver,
                    "在 SDK 目录切到 2.x：git checkout master && git submodule update --init",
                )
            )

    # 2) 构建工具：只认工具目录里的，缺了就照实报，别拿系统那份蒙混过关
    if not find_cmake():
        msg = "工具目录里没有 cmake"
        if shutil.which("cmake"):
            msg += "（系统里有 %s，但按约定不用）" % shutil.which("cmake")
        problems.append((msg, hint_cmake()))
    if not find_ninja():
        if shutil.which("ninja"):
            problems.append(
                (
                    "工具目录里没有 ninja（系统里有 %s，但按约定不用）" % shutil.which("ninja"),
                    hint_ninja(),
                )
            )
        elif IS_WIN:
            problems.append(("没找到 ninja", hint_ninja()))
        else:
            warn("没找到 ninja，将使用 CMake 默认生成器")

    # 3) 工具链：只认工具链目录，按工程平台决定查哪一套
    if riscv:
        triple, _ = find_riscv_toolchain()
        if not triple:
            msg = "本工程平台是 %s，工具链目录里没有 riscv32 编译器" % desc
            if system_compiler("riscv"):
                msg += "（系统里有一份，但按约定不用）"
            problems.append((msg, hint_riscv()))
    else:
        if not find_arm_toolchain():
            msg = "本工程按 ARM 编译（平台 %s），工具链目录里没有 arm-none-eabi-gcc" % desc
            if system_compiler("arm"):
                msg += "（系统里有一份，但按约定不用）"
            problems.append((msg, hint_arm()))

    if not problems:
        return True

    err("编译前检查没通过：")
    for i, (msg, hint) in enumerate(problems, 1):
        print("  %d) %s" % (i, msg), file=sys.stderr, flush=True)
        print("     → %s" % hint, file=sys.stderr, flush=True)
    print("", file=sys.stderr, flush=True)
    print("  工具目录  %s" % root, file=sys.stderr, flush=True)
    print(
        "工程 %s，平台 %s，缺 %d 项。装好后再执行一次即可。"
        % (cmake_value("PROJECT_NAME") or ROOT.name, desc, len(problems)),
        file=sys.stderr,
        flush=True,
    )
    return False


def uf2_family(path):
    # UF2 每个 512 字节块的第 0x1C 字节起是芯片标识，小端存放。
    # 只统计非 ABS 块（flags 的 0x1 位），ABS 块的 family 与芯片无关。
    data = path.read_bytes()
    counts = {}
    order = []
    for off in range(0, len(data) - 511, 512):
        block = data[off : off + 512]
        if block[:4] != b"UF2\n" or struct.unpack("<I", block[4:8])[0] != 0x9E5D5157:
            continue
        flags = struct.unpack("<I", block[8:12])[0]
        if flags & 0x1:
            continue
        fam = struct.unpack("<I", block[28:32])[0]
        key = "0x%08x" % fam
        if key not in counts:
            counts[key] = 0
            order.append(key)
        counts[key] += 1
    if not counts:
        return "0x00000000"
    return max(order, key=lambda k: counts[k])


def dumpversion(gcc):
    try:
        r = subprocess.run([gcc, "-dumpversion"], capture_output=True, text=True, timeout=20)
        return r.stdout.strip()
    except Exception:
        return "?"


def cmd_info():
    text = read_cmake()
    name = cmake_value("PROJECT_NAME", text)
    if not name:
        err("没能从 CMakeLists.txt 读到 PROJECT_NAME（当前目录是工程根目录吗？）")
        return 1

    board = cmake_value("PICO_BOARD", text)
    platform = cmake_value("PICO_PLATFORM", text)

    # 没写 PICO_PLATFORM 的老工程，按 SDK 的默认推导规则补上
    derived = platform
    if not derived:
        if board in ("pico2", "pico2_w"):
            derived = "rp2350-arm-s"
        elif board in ("pico", "pico_w"):
            derived = "rp2040"
    arch = "RISC-V" if "riscv" in derived else "ARM"

    def stdio_flag(fn):
        m = re.search(r"pico_enable_stdio_%s\(\$\{PROJECT_NAME\}\s+([01])" % fn, text)
        return m.group(1) if m else "0"

    usb, uart = stdio_flag("usb") == "1", stdio_flag("uart") == "1"
    if usb and uart:
        stdio = "USB + UART"
    elif usb:
        stdio = "USB"
    elif uart:
        stdio = "UART"
    else:
        stdio = "无"

    libs = []
    m = re.search(r"target_link_libraries\([^\)]*\)", text, re.S)
    if m:
        for line in m.group(0).splitlines()[1:]:
            s = line.strip()
            if s and s != ")":
                libs.append(s)

    srcs = [p.name for p in (list(ROOT.glob("src/*.c")) + list(ROOT.glob("src/*.cpp")))]
    pios = [p.name for p in ROOT.glob("src/*.pio")]

    sdkver = sdk_version()

    tc = ""
    if "riscv" in derived:
        for triple in ("riscv32-pico-elf", "riscv32-unknown-elf", "riscv32-corev-elf", "riscv-none-elf"):
            g = shutil.which(triple + "-gcc")
            if g:
                tc = "%s-gcc %s" % (triple, dumpversion(g))
                break
    else:
        g = shutil.which("arm-none-eabi-gcc")
        if g:
            tc = "arm-none-eabi-gcc %s" % dumpversion(g)

    print("工程：%s" % name)
    print("路径：%s" % ROOT)
    print("开发板：%s" % (board or "未设置（SDK 默认 pico / RP2040）"))
    if not platform:
        print("平台：%s（%s，CMakeLists 未显式设置，按开发板默认）" % (derived or "未设置", arch))
    else:
        print("平台：%s（%s）" % (platform, arch))
    print("串口：%s" % stdio)
    print("链接库：%s" % (" ".join(libs) or "无"))
    print("源文件：%s" % (" ".join(srcs) or "无"))
    if pios:
        print("PIO 文件：%s" % " ".join(pios))
    print("SDK：%s%s" % (SDK_DIR, "（%s）" % sdkver if sdkver else ""))
    print("工具链：%s" % (tc or "未找到"))

    uf2 = BUILD_DIR / (name + ".uf2")
    if uf2.is_file():
        st = uf2.stat()
        fam = uf2_family(uf2)
        chip = {
            "0xe48bff56": "RP2040",
            "0xe48bff57": "绝对地址（ABS 块）",
            "0xe48bff59": "RP2350 ARM-S",
            "0xe48bff5a": "RP2350 RISC-V",
        }.get(fam, "未知标识")
        print(
            "产物：%s（%s，%s，%s）"
            % (
                "build/" + uf2.name,
                human_size(st.st_size),
                chip,
                time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime)),
            )
        )
        if "riscv" in derived:
            expect = "0xe48bff5a"
        elif derived.startswith("rp2350"):
            expect = "0xe48bff59"
        elif derived.startswith("rp2040"):
            expect = "0xe48bff56"
        else:
            expect = ""
        if expect and fam != expect:
            warn("警告：产物芯片标识与平台不一致（期望 %s，实际 %s），build/ 可能是旧的，先执行 clean" % (expect, fam))
    else:
        print("产物：未编译（没找到 build/%s.uf2）" % name)

    dev = find_serial()
    print("串口设备：%s" % (dev or "未检测到（没插板子，或板子在 BOOTSEL 模式）"))
    return 0


# ---------------- 编译 ----------------
def gen_cdb():
    # CMake 导出的 compile_commands.json 原样给 clangd 用不了，原因有三：
    #   1) 没有 --target，clangd 按宿主 x86_64 解析，-mcpu=cortex-m33 直接报错
    #   2) newlib / libstdc++ 的头路径由 gcc 驱动隐式提供，数据库里没有，<cstdio> 找不到
    #   3) RISC-V 的 -mcpu=hazard3-rp2350 是 GCC 专有 CPU 名，clang 不认
    # 逐条重写：补 --target、删掉 clang 不认的参数、把驱动提供的系统头写成显式 -isystem
    import json
    import shlex

    src = BUILD_DIR / "compile_commands.json"
    if not src.is_file():
        return
    try:
        db = json.loads(src.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return
    if not db:
        return

    def argv_of(entry):
        args = entry.get("arguments")
        if args:
            return list(args)
        cmd = entry.get("command") or ""
        if IS_WIN:
            # posix=False 保留 Windows 路径里的反斜杠，但可能带引号，去掉
            parts = shlex.split(cmd, posix=False)
            return [p[1:-1] if len(p) > 1 and p[0] == p[-1] == '"' else p for p in parts]
        return shlex.split(cmd)

    first = argv_of(db[0])
    if not first:
        return
    compiler = first[0]
    triple = "riscv32-unknown-elf" if "riscv" in os.path.basename(compiler).lower() else "arm-none-eabi"

    sysinc = []
    try:
        r = subprocess.run(
            [compiler, "-E", "-v", "-x", "c++", "-"],
            input="",
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            timeout=60,
        )
        lines = r.stderr.splitlines()
        a = next(i for i, l in enumerate(lines) if "search starts here" in l)
        b = next(i for i, l in enumerate(lines) if "End of search list" in l)
        sysinc = [os.path.normpath(l.strip()) for l in lines[a + 1 : b] if l.strip()]
    except Exception:
        sysinc = []

    out = []
    for entry in db:
        args = argv_of(entry)
        keep = []
        i = 0
        while i < len(args):
            a = args[i]
            if a == "-o":  # -o 输出文件与 -c 对 clangd 无用
                i += 2
                continue
            if a == "-c":
                i += 1
                continue
            if a.startswith("-mcpu=hazard3"):
                i += 1
                continue
            keep.append(a)
            i += 1
        if not keep:
            continue
        args = [keep[0], "--target=" + triple] + keep[1:]
        for d in sysinc:
            args += ["-isystem", d]
        out.append(
            {
                "directory": entry.get("directory", str(ROOT)),
                "file": entry["file"],
                "arguments": args,
            }
        )

    try:
        (ROOT / "compile_commands.json").write_text(
            json.dumps(out, indent=1, ensure_ascii=False), encoding="utf-8"
        )
        print("编译数据库：compile_commands.json（%d 条，target=%s）" % (len(out), triple))
    except Exception as e:
        print("编译数据库写入失败（不影响固件）：%s" % e)


def local_mark(path):
    # 标出这个工具是本地安装目录里的，还是系统里装的
    if not path or not TOOLS_ROOT:
        return ""
    try:
        p = str(Path(path).resolve()).lower()
        r = str(Path(TOOLS_ROOT).resolve()).lower()
        if p == r or p.startswith(r + os.sep):
            return "（本地）"
    except Exception:
        pass
    return ""


def cmd_check():
    # 只查依赖不编译，用来确认环境是否就绪
    if not preflight():
        return 1

    platform = project_platform()
    riscv = "riscv" in platform
    ver = sdk_version()
    ok("环境检查通过")
    print("  平台      %s（%s）" % (platform or "未设置", "RISC-V" if riscv else "ARM"))
    if TOOLS_ROOT:
        print("  工具目录  %s" % TOOLS_ROOT)
    print("  SDK       %s%s%s" % (SDK_DIR, "（%s）" % ver if ver else "", local_mark(SDK_DIR)))
    cmake = find_cmake()
    print("  cmake     %s" % (cmake + local_mark(cmake) if cmake else "未安装"))
    ninja = find_ninja()
    print("  ninja     %s" % (ninja + local_mark(ninja) if ninja else "未安装"))
    if riscv:
        triple, gcc = find_riscv_toolchain()
        print("  工具链    %s-gcc %s%s" % (triple, dumpversion(gcc), local_mark(gcc)))
    else:
        gcc = find_arm_toolchain()
        print("  工具链    arm-none-eabi-gcc %s%s" % (dumpversion(gcc), local_mark(gcc)))
    picotool = find_picotool()
    print("  picotool  %s" % (picotool + local_mark(picotool) if picotool else "未安装"))
    pioasm = find_pioasm()
    print("  pioasm    %s" % (pioasm + local_mark(pioasm) if pioasm else "未安装"))
    if not allow_system_toolchain():
        print("  约定      只用安装目录里的工具（系统 PATH 里的不参与）")
    return 0


def stale_cache():
    """build/ 是不是别的目录留下的（工程改名或整体搬家之后就会出现）"""
    cache = BUILD_DIR / "CMakeCache.txt"
    if not cache.is_file():
        return None
    try:
        text = cache.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    m = re.search(r"^CMAKE_HOME_DIRECTORY:\w+=(.+)$", text, re.M)
    if not m:
        return None
    try:
        old = Path(m.group(1).strip()).resolve()
        if old != ROOT.resolve():
            return old
    except OSError:
        return None
    return None


# CMake 的报错五花八门，这里只认最常见的几种，命中就给一句人话
_CMAKE_ERRORS = (
    (
        "No CMAKE_C_COMPILER could be found",
        "找不到 C 编译器。工具链没接上：确认 .tools/toolchain/*/bin 里有 arm-none-eabi-gcc，"
        "或用 PICO_TOOLCHAIN_PATH 指过去",
    ),
    (
        "No CMAKE_CXX_COMPILER could be found",
        "找不到 C++ 编译器。同上，看工具链目录是否完整（要含 g++）",
    ),
    (
        "is not able to compile a simple test program",
        "编译器跑不起来。多半是工具链文件不全（少了 binutils / libc），重装工具链",
    ),
    (
        "Could not find toolchain file",
        "SDK 路径不对。PICO_SDK_PATH 指向的目录里没有 external/pico_sdk_import.cmake",
    ),
    (
        "does not appear to contain CMakeLists.txt",
        "没找到 CMakeLists.txt。build.py 放错目录了？",
    ),
    (
        'build program corresponding to "Ninja"',
        "ninja 不在工具目录里。用 piconew.py --install-tools 装上，或先 clean 再试",
    ),
    (
        "Could not create named generator",
        "CMake 生成器不可用（通常还是 ninja 没装好）。装好后执行 python build.py clean",
    ),
    (
        "Unknown PICO_PLATFORM",
        "SDK 不认这个平台：SDK 版本太旧，RP2350 需要 2.x",
    ),
    (
        "not supported by this SDK",
        "SDK 不认这个平台或板型：SDK 版本太旧，RP2350 需要 2.x",
    ),
)


def diagnose_cmake(text):
    hits = []
    for key, tip in _CMAKE_ERRORS:
        if key.lower() in text.lower() and tip not in hits:
            hits.append(tip)
    return hits


def cmd_build():
    if not preflight():
        return 1

    old_home = stale_cache()
    if old_home is not None:
        err("build/ 是 %s 留下的缓存，路径已经变了" % old_home)
        print("  先清理：python build.py clean")
        return 1

    cmake = find_cmake()
    env = os.environ.copy()
    env["PICO_SDK_PATH"] = str(SDK_DIR)

    # 明确告诉 SDK 去哪儿找编译器，避免它悄悄回落到系统 PATH 里的那一份
    platform = project_platform()
    triple = ""
    if "riscv" in platform:
        triple, gcc = find_riscv_toolchain()
    else:
        gcc = find_arm_toolchain()
    if gcc:
        env["PICO_TOOLCHAIN_PATH"] = str(Path(gcc).parent.parent)
        if "riscv" in platform:
            env["PICO_RISCV_TOOLCHAIN_PATH"] = env["PICO_TOOLCHAIN_PATH"]
        else:
            env["PICO_ARM_TOOLCHAIN_PATH"] = env["PICO_TOOLCHAIN_PATH"]

    cmd = [cmake, "-S", str(ROOT), "-B", str(BUILD_DIR), "-DCMAKE_EXPORT_COMPILE_COMMANDS=ON"]
    if not (BUILD_DIR / "CMakeCache.txt").exists():
        if find_ninja():
            cmd += ["-G", "Ninja"]
        elif IS_WIN:
            warn("没装 ninja，交给 CMake 挑默认生成器；报错就用 --install-tools 装上")

    print("配置 ...", flush=True)
    # 输出全进日志：配置成功时没必要刷屏，失败时才有东西可查
    BUILD_DIR.mkdir(parents=True, exist_ok=True)
    log = BUILD_DIR / "cmake-configure.log"
    try:
        with open(str(log), "w", encoding="utf-8", errors="replace") as f:
            f.write("> %s\n\n" % " ".join(cmd))
            f.flush()
            rc = subprocess.run(cmd, env=env, stdout=f, stderr=subprocess.STDOUT).returncode
    except OSError as e:
        err("起不了 cmake：%s" % e)
        print("  cmake  %s" % (cmake or "（没找到）"))
        return 1
    if rc != 0:
        text = ""
        try:
            text = log.read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass
        err("CMake 配置失败（退出码 %d）" % rc)
        tail = [l for l in text.splitlines() if l.strip()][-20:]
        if tail:
            print("  --- cmake 最后 20 行 ---", file=sys.stderr)
            for l in tail:
                print("  " + l, file=sys.stderr)
        tips = diagnose_cmake(text)
        if tips:
            print("  --- 判断 ---", file=sys.stderr)
            for t in tips:
                print("  ! %s" % t, file=sys.stderr)
        print("  完整日志：%s" % log, file=sys.stderr)
        print("  依赖自检：python build.py check", file=sys.stderr)
        return 1

    gen_cdb()

    jobs = str(os.cpu_count() or 4)
    print("编译（%s 路并行）..." % jobs)
    if subprocess.run([cmake, "--build", str(BUILD_DIR), "--parallel", jobs], env=env).returncode != 0:
        err("编译失败")
        return 1

    name = cmake_value("PROJECT_NAME") or ROOT.name
    uf2 = BUILD_DIR / (name + ".uf2")
    if not uf2.is_file():
        err("没找到 %s" % uf2)
        return 1

    st = uf2.stat()
    print()
    ok("编译完成：%s" % uf2)
    print(
        "  %s  %s"
        % (human_size(st.st_size), time.strftime("%Y-%m-%d %H:%M", time.localtime(st.st_mtime)))
    )
    return 0


def cmd_flash():
    name = cmake_value("PROJECT_NAME") or ROOT.name
    uf2 = BUILD_DIR / (name + ".uf2")
    if not uf2.is_file():
        err("还没编译出 build/%s.uf2" % name)
        return 1

    print()
    mount = ensure_bootsel()
    if not mount:
        return 1

    print("写入 %s ..." % mount)
    try:
        shutil.copyfile(str(uf2), str(mount / uf2.name))
    except Exception as e:
        err("写入失败：%s" % e)
        print("板子可能已经重启、卷消失了；确认一下串口输出：python build.py monitor")
        return 1

    # 固件被接收后板子会重启，卷随之消失
    for _ in range(20):
        time.sleep(0.25)
        if not find_bootsel():
            break

    ok("完成，板子会自动重启运行新固件")
    print()
    print("看串口：python build.py monitor")
    return 0


def cmd_reset():
    """只把板子复位进 BOOTSEL，不编译也不烧录（手动拖 uf2 时用）"""
    mount = ensure_bootsel()
    if not mount:
        return 1
    print()
    ok("板子在 BOOTSEL：%s" % mount)
    print("  手动烧录：把 build/*.uf2 拖进去")
    print("  命令行烧录：python build.py flash")
    return 0



class _KeyReader:
    """跨平台取单个按键，非阻塞

    平台差异只到这一层为止：Windows 用 msvcrt 轮询，POSIX 把 tty 设成 raw
    再非阻塞读。上面的主循环和退出判定由两个平台共用同一份代码。

    stdin 不是终端（管道、重定向、被 IDE 接管）时 poll() 恒返回 None，
    等于只能看输出不能敲键，静默降级，不报错也不影响串口输出。
    """

    def __init__(self):
        self.fd = None
        self._old = None

    def __enter__(self):
        if not IS_WIN:
            try:
                import termios
                import tty

                fd = sys.stdin.fileno()
                old = termios.tcgetattr(fd)
                tty.setraw(fd)
                os.set_blocking(fd, False)
                self.fd, self._old = fd, old
            except Exception:
                self.fd = None
        return self

    def __exit__(self, *exc):
        if self._old is not None:
            try:
                import termios

                termios.tcsetattr(self.fd, termios.TCSADRAIN, self._old)
            except Exception:
                pass
        return False

    def poll(self):
        """有按键就返回一个字节，没有返回 None"""
        if IS_WIN:
            import msvcrt

            if not msvcrt.kbhit():
                return None
            ch = msvcrt.getch()
            # 方向键 / F 键是两字节序列（0x00 或 0xe0 打头），整组吃掉，
            # 否则第二字节会被当成普通字符发给板子
            if ch in (b"\x00", b"\xe0"):
                if msvcrt.kbhit():
                    msvcrt.getch()
                return None
            return ch

        if self.fd is None:
            return None
        try:
            data = os.read(self.fd, 1)
        except (BlockingIOError, OSError):
            return None
        return data or None


def cmd_monitor():
    port = find_serial()
    if not port:
        err("没找到 Pico 的串口（VID 2e8a 的设备）")
        print("板子插上了吗？程序在跑吗？（在 BOOTSEL 里是不会出串口的）")
        if IS_WIN:
            print("Windows 上识别串口需要 pyserial：pip install pyserial")
        return 1

    serial = serial_module()
    if serial is None:
        err("没装 pyserial：pip install pyserial")
        return 1

    print("串口 %s，波特率 %d" % (port, BAUD))
    print("退出：Ctrl+C")
    print()

    try:
        ser = serial.Serial(port, BAUD, timeout=0)
    except Exception as e:
        err("打不开 %s：%s" % (port, e))
        print("串口被别的程序占用了吗？")
        return 1

    ser.timeout = 0.02
    # 关键：写也要有超时。板子要是不读串口（CDC 缓冲满了），
    # ser.write() 默认会一直等下去，整个 monitor 就僵在那儿、按键也没反应。
    ser.write_timeout = 0.5

    def send(data):
        # 写不进去（板子没读、CDC 满、已拔掉）就丢掉这几个字符，
        # 不打断串口输出、也不弹提示——monitor 本身继续跑
        try:
            ser.write(data)
        except Exception:
            pass

    # 退出键就是 Ctrl+C：
    #   · Windows / 正常终端：系统把 Ctrl+C 变成中断，由下面的 except 收走
    #   · POSIX 的 raw 终端：Ctrl+C 不再是信号，变成 0x03，这里自己判
    try:
        with _KeyReader() as keys:
            while True:
                n = ser.in_waiting
                if n:
                    sys.stdout.buffer.write(ser.read(n))
                    sys.stdout.buffer.flush()
                ch = keys.poll()
                if ch is None:
                    time.sleep(0.005)
                    continue
                if ch == b"\x03":  # Ctrl+C
                    break
                send(ch)
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        ser.close()
        print()
    return 0


def cmd_clean():
    if BUILD_DIR.is_dir():
        shutil.rmtree(BUILD_DIR, ignore_errors=True)
    # 工程根目录的 compile_commands.json 刻意保留，清理后 clangd 仍可解析
    print("已清理（保留了 compile_commands.json）")
    return 0


# 工程名允许的字符，和生成器保持一致
NAME_RE = re.compile(r"[A-Za-z0-9_-]+")


def _project_problems():
    """确认 build.py 确实待在一个工程目录里。有问题就不许动手改名。

    返回 (CMakeLists 里的工程名, 问题列表)；问题非空表示不安全。
    """
    problems = []
    cmake = ROOT / "CMakeLists.txt"
    text = ""
    if not cmake.is_file():
        problems.append("没有 CMakeLists.txt")
    else:
        text = read_cmake()
        if not text.strip():
            problems.append("CMakeLists.txt 是空的")
        elif not re.search(r"\bproject\s*\(", text):
            problems.append("CMakeLists.txt 里没有 project(...)")

    name = cmake_value("PROJECT_NAME", text) if text else ""
    if text and not name:
        problems.append("CMakeLists.txt 里没有 set(PROJECT_NAME ...)")
    elif name and not NAME_RE.fullmatch(name):
        problems.append("PROJECT_NAME 不是合法工程名：%s" % name)
    elif name and not re.search(r"project\s*\(\s*(\$\{PROJECT_NAME\}|%s)(?=\s|\))" % re.escape(name), text):
        problems.append("project() 没用 ${PROJECT_NAME}，不像是本工具生成的工程")

    src = ROOT / "src"
    if not src.is_dir():
        problems.append("没有 src/ 目录")
    else:
        try:
            sources = [p for p in src.iterdir() if p.suffix.lower() in (".c", ".cpp")]
        except OSError:
            sources = []
        if not sources:
            problems.append("src/ 下没有 .c / .cpp 源文件")

    if not (ROOT / "build.py").is_file():
        problems.append("没有 build.py")

    if ROOT.parent == ROOT:
        problems.append("当前目录是根目录，拒绝改工程名")
    return name, problems


def _readme_with_new_title(text, old, new):
    """把 README 的一级标题从旧名换成新名，返回 (新全文, 替换次数)

    只认第一处行首的「# 旧名」。正文里出现的同名文字可能是硬件型号或普通措辞
    （工程叫 oled，正文里写「OLED 屏」），跟着一起替换就是破坏内容。
    """
    pat = re.compile(r"^#[ \t]+" + re.escape(old) + r"(?=\s|$)", re.M)
    return re.subn(pat, "# " + new, text, count=1)


def cmd_rename(new):
    """改 CMakeLists.txt 里的 PROJECT_NAME，并同步 README 的一级标题

    文件夹名不动：它可能有快捷方式、终端窗口、git 远端路径指着，
    工具悄悄搬目录只会让人找不到东西。
    """
    if not new:
        err("用法：python build.py rename 新工程名")
        return 2

    print("验证工程目录：%s" % ROOT)
    old, problems = _project_problems()
    if problems:
        for p in problems:
            print("  ✗ %s" % p)
        err("这不是一个完整的工程目录，未做任何修改")
        return 1
    print("  ✓ CMakeLists.txt / src/ / build.py 齐全")
    print("  ✓ PROJECT_NAME = %s" % old)

    if not NAME_RE.fullmatch(new):
        err("新工程名只能包含字母、数字、下划线和连字符")
        return 2
    if new == old:
        print("工程名已经是 %s，不用改" % new)
        return 0

    text = read_cmake()
    new_text, n = re.subn(
        r"set\(\s*PROJECT_NAME\s+[^\)\s]+\s*\)", "set(PROJECT_NAME %s)" % new, text, count=1
    )
    if n != 1:
        err("CMakeLists.txt 里的 set(PROJECT_NAME ...) 替换失败，未做任何修改")
        return 1

    readme = ROOT / "README.md"
    readme_new, readme_hit = "", 0
    if readme.is_file():
        try:
            rtext = readme.read_text(encoding="utf-8", errors="replace")
        except OSError:
            rtext = ""
        if rtext:
            readme_new, readme_hit = _readme_with_new_title(rtext, old, new)

    print()
    print("要改的文件：")
    print("  CMakeLists.txt  PROJECT_NAME   %s -> %s" % (old, new))
    if readme_hit:
        print("  README.md       标题           # %s -> # %s" % (old, new))
    elif readme.is_file():
        print("  README.md       没有「# %s」标题，跳过" % old)
    else:
        print("  README.md       没有这个文件，跳过")
    if ROOT.name == new:
        print("  文件夹名        %s（本来就一致，不动）" % ROOT.name)
    else:
        print("  文件夹名        %s（不动，要改请自己重命名目录）" % ROOT.name)

    try:
        with open(str(ROOT / "CMakeLists.txt"), "w", encoding="utf-8", newline="\n") as f:
            f.write(new_text)
    except OSError as e:
        err("写 CMakeLists.txt 失败：%s" % e)
        return 1

    if readme_hit:
        try:
            with open(str(readme), "w", encoding="utf-8", newline="\n") as f:
                f.write(readme_new)
        except OSError as e:
            # 工程名已经落到 CMakeLists 里了，README 只是文字，别让整个命令算失败
            warn("README.md 写不进去：%s（CMakeLists.txt 已经改好）" % e)

    print()
    ok("PROJECT_NAME 已改为 %s" % new)
    if readme_hit:
        print("  README.md 标题同步改成 %s" % new)
    if (ROOT / "build").is_dir():
        print("  build/ 里还留着旧名字的产物，编译前先清掉：")
        print("    python build.py clean")
    else:
        print("  接着编译：python build.py")
    return 0


def print_usage():
    print(
        """build.py —— 编译 / 烧录 / 串口

命令：
  python build.py            编译
  python build.py flash      编译并烧录
  python build.py reset      复位进 BOOTSEL
  python build.py monitor    串口监视（Ctrl+C 退出）
  python build.py info       工程信息
  python build.py check      检查编译依赖
  python build.py clean      清理 build/
  python build.py rename NAME  改工程名（只改 PROJECT_NAME，目录名自己改）

环境变量：
  PICO_SDK_PATH                SDK 路径，默认 <工具根>/sdk/<版本>
  PICO_TOOLS_ROOT              工具根目录，默认向上找到的 .tools
  PICO_ALLOW_SYSTEM_TOOLCHAIN=1
                               允许用系统全局的 cmake / ninja / 编译器

可选依赖：pyserial（monitor 用；没装也能烧录，复位改用 picotool）
缺工具：python piconew.py --install-tools"""
    )


def main(argv):
    ansi_on()
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass
    # 允许从别的目录调用，构建产物始终落在工程目录里
    os.chdir(ROOT)
    # 工具装在 <工程根目录>/toolchain 时，直接把 PATH 和 SDK 指过去
    apply_local_tools()

    cmd = argv[1].lower() if len(argv) > 1 else ""
    if cmd in ("-h", "--help", "help"):
        print_usage()
        return 0
    if cmd in ("", "build", "make"):
        return cmd_build()
    if cmd == "flash":
        rc = cmd_build()
        if rc:
            return rc
        return cmd_flash()
    if cmd == "reset":
        return cmd_reset()
    if cmd in ("monitor", "mon", "serial"):
        return cmd_monitor()
    if cmd == "info":
        return cmd_info()
    if cmd in ("check", "doctor"):
        return cmd_check()
    if cmd == "clean":
        return cmd_clean()
    if cmd in ("rename", "mv"):
        return cmd_rename(argv[2] if len(argv) > 2 else "")

    err("未知命令：%s（用 python build.py help 查看用法）" % cmd)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
'''


# ---------------- 生成内容 ----------------
CMAKE_TEMPLATE = """cmake_minimum_required(VERSION 3.13)

# 目标开发板 —— 必须在 include SDK 之前设，否则不生效
# （SDK 的 pico_sdk_import.cmake 会顺带加载平台配置，那时就把板子定成默认的 pico 了）
if(NOT PICO_BOARD)
    set(PICO_BOARD @@BOARD@@)
endif()

# 目标平台 —— 同样必须在 include SDK 之前设，否则板子对应的默认平台会被先定下来
#   RP2350: rp2350-arm-s（Cortex-M33）/ rp2350-riscv（Hazard3）
#   RP2040: rp2040
if(NOT PICO_PLATFORM)
    set(PICO_PLATFORM @@PLATFORM@@)
endif()

# 引入 Pico SDK（依赖环境变量 PICO_SDK_PATH）
include($ENV{PICO_SDK_PATH}/external/pico_sdk_import.cmake)

set(PROJECT_NAME @@NAME@@)

project(${PROJECT_NAME} C CXX ASM)
set(CMAKE_C_STANDARD 11)
set(CMAKE_CXX_STANDARD 17)

pico_sdk_init()

# 自动收集 src/ 下的所有源文件，新增 .c/.cpp 不用改这里
file(GLOB SOURCES
    ${CMAKE_CURRENT_LIST_DIR}/src/*.c
    ${CMAKE_CURRENT_LIST_DIR}/src/*.cpp
)

add_executable(${PROJECT_NAME} ${SOURCES})
@@PIO_DIRECTIVE@@
target_link_libraries(${PROJECT_NAME}
@@LIBS@@
)

pico_add_extra_outputs(${PROJECT_NAME})
@@STDIO@@"""

PIO_FILE = """; 产生方波：从 FIFO 取一个数作为半周期计数，配合 clkdiv 调节频率
.program square_wave
    pull block
    mov y, osr
.wrap_target
    set pins, 1
    mov x, y
delay_hi:
    jmp x-- delay_hi
    set pins, 0
    mov x, y
delay_lo:
    jmp x-- delay_lo
.wrap

% c-sdk {
#include "hardware/clocks.h"

static inline void square_wave_program_init(PIO pio, uint sm, uint offset,
                                            uint pin, uint half_ticks, uint32_t freq_hz) {
    pio_gpio_init(pio, pin);
    pio_sm_set_consecutive_pindirs(pio, sm, pin, 1, true);

    pio_sm_config c = square_wave_program_get_default_config(offset);
    sm_config_set_set_pins(&c, pin, 1);

    float div = (float)clock_get_hz(clk_sys) / ((float)freq_hz * (float)half_ticks * 4.0f);
    sm_config_set_clkdiv(&c, div);

    pio_sm_init(pio, sm, offset, &c);
    pio_sm_set_enabled(pio, sm, true);
    pio_sm_put_blocking(pio, sm, half_ticks - 1);
}
%}
"""

STARTER_BLINK = """@@INC@@
#include "pico/stdlib.h"

// 板载 LED：官方 Pico / Pico 2 是 GP25
#ifndef PICO_DEFAULT_LED_PIN
#define PICO_DEFAULT_LED_PIN 25
#endif

int main() {
    stdio_init_all();

    const uint LED_PIN = PICO_DEFAULT_LED_PIN;
    gpio_init(LED_PIN);
    gpio_set_dir(LED_PIN, GPIO_OUT);

    int count = 0;
    while (true) {
        gpio_put(LED_PIN, 1);
        printf("LED ON   (%d)\\n", ++count);
        sleep_ms(500);

        gpio_put(LED_PIN, 0);
        printf("LED OFF  (%d)\\n", count);
        sleep_ms(500);
    }
    return 0;
}
"""

STARTER_SERIAL = """@@INC@@
#include "pico/stdlib.h"

int main() {
    stdio_init_all();

    printf("串口就绪，输入字符会回显；输入 q 退出循环\\n");

    int count = 0;
    while (true) {
        int c = getchar_timeout_us(0);   // 非阻塞读一个字符
        if (c != PICO_ERROR_TIMEOUT) {
            if (c == 'q') break;
            printf("收到: %c  (累计 %d 个)\\n", c, ++count);
        }
        sleep_ms(10);
    }

    printf("循环结束，继续闪灯\\n");
    const uint LED_PIN = PICO_DEFAULT_LED_PIN;
    gpio_init(LED_PIN);
    gpio_set_dir(LED_PIN, GPIO_OUT);
    while (true) {
        gpio_put(LED_PIN, 1); sleep_ms(200);
        gpio_put(LED_PIN, 0); sleep_ms(200);
    }
    return 0;
}
"""

STARTER_PIO = """@@INC@@
#include "pico/stdlib.h"
#include "hardware/pio.h"
#include "square_wave.pio.h"     // 由 CMake 在编译时自动生成

#define OUT_PIN 15
#define FREQ_HZ 1000

int main() {
    stdio_init_all();
    sleep_ms(1500);               // 等 USB 串口枚举完成

    PIO pio = pio0;
    uint sm = pio_claim_unused_sm(pio, true);
    uint offset = pio_add_program(pio, &square_wave_program);

    square_wave_program_init(pio, sm, offset, OUT_PIN, 16, FREQ_HZ);

    printf("方波已启动: GP%d, %d Hz\\n", OUT_PIN, FREQ_HZ);
    printf("状态机 %u，指令偏移 %u\\n", sm, offset);

    while (true) {
        tight_loop_contents();
    }
    return 0;
}
"""

STARTER_EMPTY = """@@INC@@
#include "pico/stdlib.h"

int main() {
    stdio_init_all();

    printf("Hello from Pico\\n");

    while (true) {
        tight_loop_contents();
    }
    return 0;
}
"""

GITIGNORE = """build/
*.uf2
*.elf
*.bin
*.hex
*.dis
*.map
"""

USAGE = """piconew —— 创建 Pico SDK 工程、管理本地工具链

选项：
  -h, --help          显示本帮助
  --install-tools     安装或补齐工具（加 --help 看安装选项）
  --list-tools        列出已装工具与缺失项
  --print-build-py    输出 build.py 到 stdout（升级已有工程用）

生成参数：
  --board BOARD       开发板    pico2 | pico2_w | pico | pico_w       默认 pico2
  --arch ARCH         内核      arm | riscv                          默认 arm
  --lang LANG         语言      c | cpp                              默认 cpp
  --stdio MODE        串口      usb | uart | both | none             默认 usb
  --libs LIST         功能库    逗号分隔，可为空                      默认空
  --starter NAME      起始代码  blink | serial | pio | empty         默认 empty
  --default           六项全用默认值、不提问（不能与上面六项同用）

用法：
  python piconew.py                                 交互式创建
  python piconew.py demo --default                  六项全默认
  python piconew.py demo --board pico --lang c      只给部分，其余交互
  python piconew.py demo --board pico2 --arch riscv --libs i2c,spi
  python piconew.py --install-tools                 装工具
  python piconew.py --list-tools                    看装了哪些工具
  python piconew.py --print-build-py > demo/build.py

libs 可选：i2c spi pwm adc uart multicore float pio
riscv 仅 RP2350（pico2 / pico2_w）可用；工程建在 PICO_ROOT 下。
工具只从 <PICO_ROOT>/.tools 取，不用系统全局装的那份。

环境变量：
  PICO_ROOT        工程根目录，默认 D:\\pico_project / ~/pico
  PICO_SDK_PATH    SDK 路径，默认 <PICO_ROOT>/.tools/sdk/<版本>
  PICO_TOOLS_ROOT  工具根目录，默认 <PICO_ROOT>/.tools
  PICO_ALLOW_SYSTEM_TOOLCHAIN=1
                   允许用系统全局装的编译器（默认只用 .tools 里的）
"""


# ---------------- 生成逻辑 ----------------
def check_dir_free(name):
    d = PICO_ROOT / name
    if d.exists():
        die("目录已存在：%s\n换个工程名，或先把它删掉/移走再重试。" % d)


def build_cmakelists(name, board, platform, libs, pio_template, stdio):
    pio_directive = ""
    if pio_template:
        pio_directive = (
            "\n# 编译期由 SDK 调用 pioasm 生成头文件\n"
            "pico_generate_pio_header(${PROJECT_NAME} ${CMAKE_CURRENT_LIST_DIR}/src/square_wave.pio)\n"
        )

    if stdio == "usb":
        stdio_lines = (
            "\npico_enable_stdio_usb(${PROJECT_NAME} 1)\n"
            "pico_enable_stdio_uart(${PROJECT_NAME} 0)\n"
        )
    elif stdio == "uart":
        stdio_lines = (
            "\npico_enable_stdio_usb(${PROJECT_NAME} 0)\n"
            "pico_enable_stdio_uart(${PROJECT_NAME} 1)\n"
        )
    elif stdio == "both":
        stdio_lines = (
            "\npico_enable_stdio_usb(${PROJECT_NAME} 1)\n"
            "pico_enable_stdio_uart(${PROJECT_NAME} 1)\n"
        )
    else:
        stdio_lines = (
            "\npico_enable_stdio_usb(${PROJECT_NAME} 0)\n"
            "pico_enable_stdio_uart(${PROJECT_NAME} 0)\n"
        )

    text = CMAKE_TEMPLATE
    text = text.replace("@@PIO_DIRECTIVE@@", pio_directive)
    text = text.replace("@@BOARD@@", board)
    text = text.replace("@@PLATFORM@@", platform)
    text = text.replace("@@NAME@@", name)
    text = text.replace("@@LIBS@@", "\n".join("    " + lib for lib in libs))
    text = text.replace("@@STDIO@@", stdio_lines)
    return text


def starter_source(starter, lang):
    inc = "#include <cstdio>" if lang == "cpp" else "#include <stdio.h>"
    body = {
        "blink": STARTER_BLINK,
        "serial": STARTER_SERIAL,
        "pio": STARTER_PIO,
        "empty": STARTER_EMPTY,
    }[starter]
    return body.replace("@@INC@@", inc)


def readme_text(name, board, arch, platform, lang, stdio, libs, starter):
    return """# %(name)s

Pico SDK 工程，由 piconew 生成。

## 配置

| 项目 | 值 |
|---|---|
| 开发板 | `%(board)s` |
| 内核架构 | `%(arch)s`（平台 `%(platform)s`） |
| 语言 | `%(lang)s` |
| 串口 | `%(stdio)s` |
| 功能库 | `%(libs)s` |
| 起始代码 | `%(starter)s` |

## 常用命令

```bash
python build.py            # 编译
python build.py flash      # 编译并烧录
python build.py monitor    # 看串口输出
python build.py info       # 打印当前工程信息
python build.py check      # 检查编译依赖是否齐全
python build.py clean      # 清理
python build.py rename 新名  # 只改工程名（目录名自己改）
```

编译只用 `<工程根目录>/toolchain` 里的编译器，系统全局装的 arm-none-eabi-gcc
不参与（想改回来设 `PICO_ALLOW_SYSTEM_TOOLCHAIN=1`）。缺工具时可以先装：

```bash
python <生成器目录>/piconew.py --install-tools
```

Linux / macOS 下 `./build.py` 也能直接跑（已加可执行位）。

看串口输出用 `python build.py monitor`（退出：Ctrl+C）。需要 pyserial：
`pip install pyserial`。

## 加代码

往 `src/` 里丢 `.c` 或 `.cpp` 文件即可，CMake 会自动收集，不用改 CMakeLists。
""" % {
        "name": name,
        "board": board,
        "arch": arch,
        "platform": platform,
        "lang": lang,
        "stdio": stdio,
        "libs": libs or "无",
        "starter": starter,
    }


def write_text(path, text, executable=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    # 固定 LF，避免 Windows 上生成 CRLF 让 CMake / git 记录变化
    with open(path, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    if executable and os.name != "nt":
        try:
            path.chmod(path.stat().st_mode | 0o111)
        except OSError:
            pass


def _yes(prompt_text, default=True):
    """Y/n 询问；stdin 不是终端（管道、CI）时直接返回默认值，不卡住"""
    if not sys.stdin.isatty():
        return default
    while True:
        ans = ask(prompt_text).strip().lower()
        if not ans:
            return default
        if ans in ("y", "yes", "是", "好", "要"):
            return True
        if ans in ("n", "no", "否", "不", "不用"):
            return False
        print("  输入 y 或 n")


# ---------------- 本地工具链定位（生成器这一侧，用来判断要不要装） ----------------
RISCV_TRIPLES = (
    "riscv32-pico-elf",
    "riscv32-unknown-elf",
    "riscv32-corev-elf",
    "riscv-none-elf",
    "riscv64-unknown-elf",
)

# 组件名（顺序即安装顺序），与官方目录布局一一对应
COMPONENTS = (
    "sdk",
    "arm-toolchain",
    "riscv-toolchain",
    "pico-sdk-tools",
    "picotool",
    "openocd",
    "cmake",
    "ninja",
)

PLATFORMS = ("win32_x64", "darwin_x64", "darwin_arm64", "linux_x64", "linux_arm64")

# pico-sdk-tools 发布里的资产后缀
TOOLS_SUFFIX = {
    "win32_x64": "x64-win.zip",
    "darwin_x64": "mac.zip",
    "darwin_arm64": "mac.zip",
    "linux_x64": "x86_64-lin.tar.gz",
    "linux_arm64": "aarch64-lin.tar.gz",
}

NINJA_ASSET = {
    "win32_x64": "ninja-win.zip",
    "darwin_x64": "ninja-mac.zip",
    "darwin_arm64": "ninja-mac.zip",
    "linux_x64": "ninja-linux.zip",
    "linux_arm64": "ninja-linux-aarch64.zip",
}

CMAKE_ASSET = {
    "win32_x64": "cmake-{v}-windows-x86_64.zip",
    "darwin_x64": "cmake-{v}-macos-universal.tar.gz",
    "darwin_arm64": "cmake-{v}-macos-universal.tar.gz",
    "linux_x64": "cmake-{v}-linux-x86_64.tar.gz",
    "linux_arm64": "cmake-{v}-linux-aarch64.tar.gz",
}

PICO_VSCODE_REPO = "raspberrypi/pico-vscode"
PICO_SDK_TOOLS_REPO = "raspberrypi/pico-sdk-tools"
PICO_SDK_REPO = "raspberrypi/pico-sdk"
NINJA_REPO = "ninja-build/ninja"
CMAKE_REPO = "Kitware/CMake"

# GitHub API 不通时退回的元数据目录名（版本信息本身很小，缓存到本地就够用）
DATA_VERSION_FALLBACK = "0.22.0"
USER_AGENT = "piconew/%s" % VERSION

# 这些文件在就说明 SDK 的 submodule 拉全了
SDK_SUBMODULE_MARKERS = (
    "lib/tinyusb/src/portable/raspberrypi/rp2040",
    "lib/cyw43-driver/src/cyw43.h",
    "lib/lwip/src/Filelists.cmake",
    "lib/btstack/src/bluetooth.h",
    "lib/mbedtls/library/aes.c",
)

# 只有这些域名才走加速前缀；armkeil 之类换了前缀反而打不开
_GH_HOSTS = (
    "https://github.com/",
    "https://api.github.com/",
    "https://raw.githubusercontent.com/",
)


def toolkit_candidates():
    """工具可能装在哪几个地方，按优先级排（先看 .tools，再兼容老的散装布局）"""
    out = []
    env = os.environ.get("PICO_TOOLS_ROOT")
    if env:
        out.append(Path(env).expanduser())
    out.append(TOOLS_DIR)
    out.append(PICO_ROOT)  # 旧布局：cmake/ ninja/ 直接躺在工程根目录下
    legacy = HOME / ".pico-sdk"  # 官方 VS Code 扩展的老落点，认但不主动用
    try:
        if legacy.resolve() != PICO_ROOT.resolve():
            out.append(legacy)
    except OSError:
        out.append(legacy)
    seen, uniq = set(), []
    for p in out:
        k = str(p)
        if k not in seen:
            seen.add(k)
            uniq.append(p)
    return uniq


def _looks_like_toolkit(c):
    """装过至少一个组件就算（只有 sdk/ 也算，方便 --only sdk）"""
    for d in ("toolchain", "sdk", "cmake", "ninja", "picotool", "pioasm", "tools", "openocd"):
        p = c / d
        try:
            if p.is_dir() and any(p.iterdir()):
                return True
        except OSError:
            pass
    return False


def toolkit_root():
    """真正放着工具的根目录；哪儿都没有返回 None

    只认 <工程根目录>（和 ~/.pico-sdk 这个老位置），
    系统 PATH 里装的东西一律不算「已就绪」。
    """
    for c in toolkit_candidates():
        if _looks_like_toolkit(c):
            return c
    return None


def local_toolchain_dirs(root=None):
    """本地工具链的各个 <triple> 目录（含 bin 的那一层）"""
    roots = [Path(root)] if root else toolkit_candidates()
    out = []
    for r in roots:
        try:
            for p in sorted((r / "toolchain").glob("*")):
                if (p / "bin").is_dir():
                    out.append(p)
        except OSError:
            pass
    return out


def local_compiler_of(exe, root=None):
    """在本地工具链目录里找某个可执行文件（尊重 Windows 的 PATHEXT）"""
    for d in local_toolchain_dirs(root):
        p = shutil.which(exe, path=str(d / "bin"))
        if p:
            return p
    return ""


def local_compiler(arch, root=None):
    """只在工具链目录里找编译器，找不到返回 None（不看系统 PATH）"""
    names = [t + "-gcc" for t in RISCV_TRIPLES] if arch == "riscv" else ["arm-none-eabi-gcc"]
    for n in names:
        p = local_compiler_of(n, root)
        if p:
            return Path(p)
    return None


def system_compiler(arch):
    """系统全局装的那一份，只用来提示，不参与编译"""
    names = [t + "-gcc" for t in RISCV_TRIPLES] if arch == "riscv" else ["arm-none-eabi-gcc"]
    for n in names:
        p = shutil.which(n)
        if p:
            return p
    return None


# 组件 → (相对目录通配, 可执行文件名)
_LOCAL_LAYOUT = {
    "cmake": ("cmake/*/bin", "cmake"),
    "ninja": ("ninja/*", "ninja"),
    "picotool": ("picotool/*/picotool", "picotool"),
    "pico-sdk-tools": ("pioasm/*/pioasm", "pioasm"),
    "openocd": ("openocd/*", "openocd"),
}


def find_local(component):
    """在本地安装目录里找某个工具的可执行文件，找不到返回 None（绝不看 PATH）"""
    rel, exe = _LOCAL_LAYOUT[component]
    for r in toolkit_candidates():
        for d in sorted(r.glob(rel)):
            if not d.is_dir():
                continue
            for name in (exe, exe + ".exe"):
                p = d / name
                if p.is_file():
                    return p
    return None


def _missing_items(arch):
    """列出缺的组件：返回 [(组件名, 给人看的说明)]

    全部只看本地目录：系统里装了 cmake / ninja / arm-none-eabi-gcc 也不算数，
    免得"检查通过"却在编译时用到系统那份、或者反过来明明装了本地却说缺。
    """
    items = []
    root = toolkit_root() or PICO_ROOT
    if not (SDK_PATH / "pico_sdk_init.cmake").is_file():
        items.append(("sdk", "Pico SDK：%s" % SDK_PATH))
    if local_compiler(arch) is None:
        items.append(
            (
                "arm-toolchain" if arch == "arm" else "riscv-toolchain",
                "%s 工具链：%s" % ("ARM" if arch == "arm" else "RISC-V", root / "toolchain"),
            )
        )
    # 编译还要 pioasm（生成 PIO 头文件）和 picotool（读 UF2 信息）
    if find_local("pico-sdk-tools") is None:
        items.append(("pico-sdk-tools", "pioasm：%s" % (root / "pioasm")))
    if find_local("picotool") is None:
        items.append(("picotool", "picotool：%s" % (root / "picotool")))
    if find_local("cmake") is None:
        items.append(("cmake", "cmake：%s" % (root / "cmake")))
    if find_local("ninja") is None:
        items.append(("ninja", "ninja：%s" % (root / "ninja")))
    return items


_DECLINED_INSTALL = False
_REPORTED_MISSING = None


def ensure_ready(arch, ask_install=True):
    """启动时先看 SDK / 本地工具链，缺了就当场问要不要装

    本工具的约定：编译只用 <工程根目录> 里的工具链和工具，
    系统全局装的那份不参与，所以这里一律查目录，不查 PATH。
    """
    global SDK_PATH, _DECLINED_INSTALL, _REPORTED_MISSING
    items = _missing_items(arch)
    if not items:
        return

    # 生成流程里会查两次（问选项前 / 定下架构后），同样的清单不重复刷屏
    key = tuple(c for c, _ in items)
    if key == _REPORTED_MISSING:
        return
    _REPORTED_MISSING = key

    root = toolkit_root() or PICO_ROOT
    warn("检测到还缺这些东西（都在 %s 下）：" % root)
    for _, desc in items:
        print("  " + desc)
    sys_gcc = system_compiler(arch)
    if sys_gcc and not local_compiler(arch):
        print("  注：系统里已有 %s，但按本工具约定只用安装目录里的编译器" % sys_gcc)

    if _DECLINED_INSTALL:
        print("  刚才选择了不装；要装的话：python piconew.py --install-tools")
        return

    # 非交互（脚本、管道、CI）不自动下载，免得卡在几百 MB 的下载里
    if not ask_install or not sys.stdin.isatty():
        print("  装好后即可编译：python piconew.py --install-tools")
        return

    if not _yes("现在下载安装？[Y/n] ", True):
        _DECLINED_INSTALL = True
        print("  先跳过。生成工程不受影响，编译前在生成器目录执行：python piconew.py --install-tools")
        return

    only = [c for c, _ in items]
    # SDK 装在 <root>/sdk/<版本>，装完立刻重新定位
    code = do_install(TOOLS_DIR, only=only, quiet_banner=True)
    SDK_PATH = detect_sdk()

    left = _missing_items(arch)
    if left:
        warn("还有 %d 项没装好：%s" % (len(left), "、".join(c for c, _ in left)))
        print("  可以重跑：python piconew.py --install-tools --only " + ",".join(c for c, _ in left))
    elif code == 0:
        ok("编译环境已就绪")


# =============================================================
#  工具链安装：自带下载器（不 exec 官方脚本，只借用它的版本清单）
# =============================================================
def host_platform():
    """这台机器对应哪个平台键"""
    machine = platform_module.machine().lower()
    sysname = sys.platform
    if sysname == "win32":
        # Windows 只有 x64 版的工具，Arm64 的机器也跑 x64
        if machine in ("amd64", "x86_64", "arm64", "aarch64"):
            return "win32_x64"
    elif sysname == "darwin":
        if machine in ("arm64", "aarch64"):
            return "darwin_arm64"
        if machine in ("x86_64", "amd64"):
            return "darwin_x64"
    elif sysname.startswith("linux"):
        if machine in ("x86_64", "amd64"):
            return "linux_x64"
        if machine in ("aarch64", "arm64"):
            return "linux_arm64"
    die(
        "认不出这个平台（%s/%s），请用 --platform 指定：%s"
        % (sysname, machine or "?", "、".join(PLATFORMS))
    )


def _is_github(url):
    return url.startswith(_GH_HOSTS)


def try_urls(url, prefix=""):
    """同一个文件要依次尝试的地址：加速源在前，直连兜底

    加速前缀只代理 GitHub，armkeil 之类的地址加了前缀只会 404，
    所以这里先判断域名。
    """
    out = []
    if prefix and _is_github(url):
        out.append(prefix + url)
    if not out or out[0] != url:
        out.append(url)
    return out


def http_text(url, prefix="", timeout=60):
    last = None
    for u in try_urls(url, prefix):
        try:
            req = urllib.request.Request(u, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read().decode("utf-8", "replace")
        except Exception as e:
            last = e
    raise RuntimeError("取不到 %s：%s" % (url, last))


def http_json(url, prefix="", timeout=60):
    text = http_text(url, prefix, timeout)
    try:
        return json.loads(text)
    except ValueError:
        raise RuntimeError("%s 返回的不是 JSON（多半被代理拦了）" % url)


def _api_asset_url(url, prefix=""):
    """releases/latest/download/<资产> 打不开时，用 API 查确切地址兜底"""
    m = re.match(r"https://github\.com/([^/]+/[^/]+)/releases/latest/download/(.+)$", url)
    if not m:
        return ""
    repo, asset = m.group(1), m.group(2)
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    req = urllib.request.Request(
        "https://api.github.com/repos/%s/releases/latest" % repo,
        headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"},
    )
    if token:
        req.add_header("Authorization", "Bearer %s" % token)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code in (403, 429):
            warn("GitHub API 限流了（%d）。设 GITHUB_TOKEN 或等一小时再试" % e.code)
        return ""
    except Exception:
        return ""
    for a in data.get("assets", []):
        if a.get("name") == asset:
            return a.get("browser_download_url", "")
    return ""


def _human(n):
    n = float(n)
    if n < 1024:
        return "%dB" % n
    for u in ("K", "M", "G"):
        n /= 1024.0
        if n < 1024 or u == "G":
            return "%.1f%s" % (n, u)
    return "%.0f" % n


class _Partial(Exception):
    """下到一半断了；已写入的字节留着，重跑接着下"""


def _download_one(url, dest, timeout=60):
    """单个地址的下载（带 Range 续传）。返回最终文件大小"""
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    have = dest.stat().st_size if dest.is_file() else 0
    headers = {"User-Agent": USER_AGENT}
    if have:
        headers["Range"] = "bytes=%d-" % have
    try:
        resp = urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout)
    except urllib.error.HTTPError as e:
        if e.code == 416 and have:
            return have  # 文件已经完整
        raise RuntimeError("HTTP %s %s" % (e.code, e.reason))
    except Exception as e:
        raise _Partial("连不上：%s" % e)

    ctype = (resp.headers.get("Content-Type") or "").lower()
    if "text/html" in ctype:
        resp.close()
        raise RuntimeError("返回的是网页不是文件，这个源拦了下载")
    # 服务器不认 Range（返回 200 而不是 206）就只能从头来
    if have and getattr(resp, "status", 200) != 206:
        have = 0
    total = have + int(resp.headers.get("Content-Length") or 0)

    done = have
    t0 = time.time()
    tty = sys.stdout.isatty()
    shown = 0.0
    try:
        with dest.open("ab" if have else "wb") as out:
            while True:
                try:
                    buf = resp.read(1 << 20)
                except Exception as e:
                    raise _Partial("传输中断：%s" % e)
                if not buf:
                    break
                out.write(buf)
                done += len(buf)
                now = time.time()
                if tty and now - shown > 0.3:
                    speed = (done - have) / max(now - t0, 1e-6)
                    if total:
                        sys.stdout.write(
                            "\r    %5.1f%%  %s/%s  %s/s   "
                            % (done * 100.0 / total, _human(done), _human(total), _human(speed))
                        )
                    else:
                        sys.stdout.write("\r    %s  %s/s   " % (_human(done), _human(speed)))
                    sys.stdout.flush()
                    shown = now
    finally:
        resp.close()
        if shown:
            sys.stdout.write("\n")
            sys.stdout.flush()

    size = dest.stat().st_size if dest.is_file() else done
    if total and size < total:
        raise _Partial("只下到 %s/%s" % (_human(size), _human(total)))
    return size


def download(url, dest, prefix="", attempts=2):
    """按「加速源 → 直连」下；断了保留断点，重试会接着下"""
    last = None
    for _ in range(max(1, attempts)):
        for u in try_urls(url, prefix):
            try:
                size = _download_one(u, dest)
                print("    完成 %s" % _human(size))
                return size
            except _Partial as e:
                last = e  # 文件留着，下一个源可以续传
            except Exception as e:
                last = e
                try:
                    Path(dest).unlink()
                except OSError:
                    pass
    raise RuntimeError("%s" % last)


def _archive_suffix(url):
    seg = url.split("/")[-1].split("?")[0].lower()
    for s in (".tar.gz", ".tar.xz", ".tar.bz2", ".tar", ".zip"):
        if seg.endswith(s):
            return s
    return ".zip"


def _flatten(target):
    """压缩包只套了一层目录时，把内容提上来（和官方扩展的行为一致）"""
    entries = list(target.iterdir())
    if len(entries) != 1 or not entries[0].is_dir():
        return
    sub = entries[0]
    for item in list(sub.iterdir()):
        shutil.move(str(item), str(target / item.name))
    sub.rmdir()


def _extract(archive, target):
    archive = Path(archive)
    target.mkdir(parents=True, exist_ok=True)
    low = archive.name.lower()
    if low.endswith(".zip"):
        with zipfile.ZipFile(archive) as zf:
            for info in zf.infolist():
                out = Path(zf.extract(info, str(target)))
                mode = info.external_attr >> 16
                if mode and stat.S_ISLNK(mode):
                    # macOS/Linux 的 zip 里可能有符号链接，尽量还原
                    try:
                        link = out.read_text()
                        out.unlink()
                        out.symlink_to(link)
                    except OSError:
                        pass
                elif mode:
                    try:
                        out.chmod(mode & 0o7777)
                    except OSError:
                        pass
    elif low.endswith((".tar.gz", ".tar.xz", ".tar.bz2", ".tar")):
        with tarfile.open(str(archive), "r:*") as tf:
            if hasattr(tarfile, "data_filter"):
                tf.extractall(str(target), filter="data")
            else:
                tf.extractall(str(target))
    else:
        raise RuntimeError("不认识的压缩格式：%s" % archive.name)
    _flatten(target)


def _rmtree(p):
    def onerr(func, path, exc):
        try:
            os.chmod(path, stat.S_IWRITE)
            func(path)
        except OSError:
            pass

    shutil.rmtree(str(p), onerror=onerr)


def _has_tool(folder, names):
    """目录里有这几个可执行文件之一（Windows 上 .exe 后缀可有可无）"""
    d = Path(folder)
    if not d.is_dir():
        return False
    want = {n.lower() for n in names}
    try:
        for p in d.iterdir():
            n = p.name.lower()
            if n.endswith(".exe"):
                n = n[:-4]
            if n in want:
                return True
    except OSError:
        pass
    return False


# 工具链装在 toolchain/<清单键>/ 下，而清单键（如 15_2_Rel1）会随 SDK 版本变，
# 目录也可能被人手动改过名。所以判断"装没装"只看目录里有没有编译器。
_TOOLCHAIN_PROBE = {
    "arm-toolchain": lambda d: _has_tool(d / "bin", ["arm-none-eabi-gcc"]),
    "riscv-toolchain": lambda d: _has_tool(
        d / "bin",
        [
            "riscv32-pico-elf-gcc",
            "riscv32-unknown-elf-gcc",
            "riscv-none-elf-gcc",
            "riscv32-corev-elf-gcc",
        ],
    ),
}


def existing_toolchain(root, comp):
    """已经装过这个架构的编译器就返回那个目录，不看目录名是否与清单键一致"""
    probe = _TOOLCHAIN_PROBE.get(comp)
    if not probe:
        return None
    base = Path(root) / "toolchain"
    if not base.is_dir():
        return None
    for d in sorted(base.iterdir()):
        if d.is_dir() and probe(d):
            return d
    return None


def install_archive(label, url, target, cache_dir, force=False, attempts=2, prefix="", name=""):
    """下下来解到 target。返回 True 表示这次真的装了东西"""
    print("%s:" % label)
    print("  %s" % url)
    print("  -> %s" % target)

    target = Path(target)
    present = target.is_dir() and any(target.iterdir())
    if present and not force:
        print("  已经装好了，跳过（--force 重装）")
        return False
    if present:
        _rmtree(target)

    cache_dir = Path(cache_dir)
    cache_dir.mkdir(parents=True, exist_ok=True)
    # 缓存文件名用组件名，别用中文标题，免得在奇怪的文件系统上翻车
    slug = (name or label).lower().replace(" ", "-")
    archive = cache_dir / (slug + _archive_suffix(url))

    last = None
    urls = try_urls(url, prefix)
    resolved = ""
    for _ in range(max(1, attempts)):
        for u in urls:
            try:
                download(u, archive, "", attempts=1)
                _extract(archive, target)
                try:
                    archive.unlink()
                except OSError:
                    pass
                print("  装好了")
                return True
            except _Partial as e:
                last = e  # 断点留着，下一轮续传
            except Exception as e:
                last = e
                try:
                    archive.unlink()
                except OSError:
                    pass
                if target.is_dir():
                    _rmtree(target)
        if not resolved:
            # latest/download 打不开（资产不在最新 release 里）时查一次 API
            resolved = _api_asset_url(url, prefix)
            if resolved:
                urls = try_urls(resolved, prefix)
    raise RuntimeError(str(last))


def _run(cmd, cwd=None):
    proc = subprocess.run(cmd, cwd=str(cwd) if cwd else None)
    if proc.returncode != 0:
        raise RuntimeError("命令失败（%d）：%s" % (proc.returncode, " ".join(cmd[:3])))


def install_sdk(version, target, force=False, prefix=""):
    """git clone 指定 tag 的 SDK，并拉齐 submodule"""
    print("pico-sdk %s:" % version)
    print("  %s @ %s" % (_mirror_path(prefix, "https://github.com/%s.git" % PICO_SDK_REPO), version))
    print("  -> %s" % target)

    target = Path(target)
    git = shutil.which("git")
    present = target.is_dir() and any(target.iterdir())

    if present and not force:
        missing = [m for m in SDK_SUBMODULE_MARKERS if not (target / m).exists()]
        if not missing:
            print("  已经装好了，跳过（--force 重装）")
            return False
        if not git:
            warn("%s 缺 submodule，但没装 git，补不了" % target)
            return False
        print("  已存在，补 %d 个缺的 submodule" % len(missing))
        _run(_git(args=["submodule", "update", "--init", "--depth", "1"], prefix=prefix), cwd=target)
        return True

    if not git:
        raise RuntimeError("没装 git，SDK 只能手动 clone 到 %s" % target)

    if present:
        _rmtree(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    _run(
        [
            git,
            "-c",
            "advice.detachedHead=false",
            "clone",
            "--depth",
            "1",
            "--branch",
            version,
            _mirror_path(prefix, "https://github.com/%s.git" % PICO_SDK_REPO),
            str(target),
        ]
    )
    _run(_git(args=["submodule", "update", "--init", "--depth", "1"], prefix=prefix), cwd=target)
    print("  装好了")
    return True


def _mirror_path(prefix, url):
    return prefix + url if prefix and _is_github(url) else url


def _git(args, prefix=""):
    """git 命令行；有加速源时把 submodule 的 github 地址也一起改写"""
    cmd = [shutil.which("git") or "git"]
    if prefix:
        cmd += ["-c", "url.%shttps://github.com/.insteadOf=https://github.com/" % prefix]
    return cmd + args


def latest_sdk(bundles):
    """版本清单里最新的 SDK（按数字比，2.10.0 排在 2.9.0 后面）"""

    def key(v):
        return tuple(int(p) if p.isdigit() else -1 for p in str(v).split("."))

    return max(bundles, key=key)


def meta_dir(root):
    return Path(root) / ".piconew" / "meta"


def cache_dir(root):
    return Path(root) / ".piconew" / "cache"


def data_version(root, prefix="", refresh=False):
    """元数据目录名（如 0.22.0）。取一次就缓存，之后不再打 GitHub API"""
    cache = meta_dir(root) / "data-version.txt"
    if cache.is_file() and not refresh:
        v = cache.read_text(encoding="utf-8").strip()
        if v:
            return v
    version = ""
    try:
        entries = http_json(
            "https://api.github.com/repos/%s/contents/data" % PICO_VSCODE_REPO, prefix, timeout=30
        )
        cands = []
        for e in entries if isinstance(entries, list) else []:
            name = e.get("name", "")
            if e.get("type") == "dir" and all(p.isdigit() for p in name.split(".")):
                cands.append((tuple(int(p) for p in name.split(".")), name))
        if cands:
            version = max(cands)[1]
    except Exception as e:
        warn("查不到最新的版本清单（%s），用内置的 %s" % (e, DATA_VERSION_FALLBACK))
        version = DATA_VERSION_FALLBACK
    try:
        cache.parent.mkdir(parents=True, exist_ok=True)
        cache.write_text(version, encoding="utf-8")
    except OSError:
        pass
    return version


def load_version_data(root, prefix="", refresh=False):
    """返回 (版本清单 dict, 工具链 ini 文本, 元数据目录名)"""
    ver = data_version(root, prefix, refresh)
    base = "https://raw.githubusercontent.com/%s/main/data/%s" % (PICO_VSCODE_REPO, ver)
    md = meta_dir(root)
    md.mkdir(parents=True, exist_ok=True)
    bpath = md / ("versionBundles-%s.json" % ver)
    ipath = md / ("supportedToolchains-%s.ini" % ver)

    if refresh or not bpath.is_file():
        print("  版本清单 %s" % bpath.name)
        bpath.write_text(http_text(base + "/versionBundles.json", prefix), encoding="utf-8")
    if refresh or not ipath.is_file():
        print("  工具链清单 %s" % ipath.name)
        ipath.write_text(http_text(base + "/supportedToolchains.ini", prefix), encoding="utf-8")

    bundles = json.loads(bpath.read_text(encoding="utf-8"))
    return bundles, ipath.read_text(encoding="utf-8"), ver


def ini_url(ini_text, section, platform_key):
    """从 supportedToolchains.ini 里取 [section] platform = url"""
    cp = configparser.ConfigParser()
    try:
        cp.read_string(ini_text)
    except configparser.Error:
        return ""
    if not cp.has_section(section):
        return ""
    return cp.get(section, platform_key, fallback="").strip()


def build_plan(root, platform_key, sdk_version, want, bundles, ini_text, prefix=""):
    """决定装什么、从哪下、装到哪

    want 是组件名集合；返回 [(组件, 标题, 版本, URL, 目标目录)]，
    SDK 的 URL 留空（走 git clone）。
    """
    root = Path(root)
    if sdk_version:
        if sdk_version not in bundles:
            die(
                "SDK 版本 %s 不在清单里，可选：%s"
                % (sdk_version, "、".join(sorted(bundles, key=str)))
            )
    else:
        sdk_version = latest_sdk(bundles)

    bundle = dict(bundles[sdk_version])
    bundle.update((bundle.get("modifiers") or {}).get(platform_key, {}))

    arm_key = bundle.get("toolchain", "")
    riscv_key = bundle.get("riscvToolchain") or "NONE"
    picotool_ver = bundle.get("picotool", "")
    cmake_ver = bundle.get("cmake", "")
    ninja_ver = bundle.get("ninja", "")
    suffix = TOOLS_SUFFIX[platform_key]
    tools_base = "https://github.com/%s/releases/latest/download/" % PICO_SDK_TOOLS_REPO

    plan = []

    if "sdk" in want:
        plan.append(("sdk", "pico-sdk", sdk_version, "", root / "sdk" / sdk_version))

    if "arm-toolchain" in want:
        url = ini_url(ini_text, arm_key, platform_key)
        if not url:
            raise RuntimeError("工具链清单里没有 [%s] %s 的下载地址" % (arm_key, platform_key))
        plan.append(("arm-toolchain", "ARM 工具链", arm_key, url, root / "toolchain" / arm_key))

    if "riscv-toolchain" in want and riscv_key.upper() != "NONE":
        url = ini_url(ini_text, riscv_key, platform_key)
        if not url:
            raise RuntimeError("工具链清单里没有 [%s] %s 的下载地址" % (riscv_key, platform_key))
        plan.append(
            ("riscv-toolchain", "RISC-V 工具链", riscv_key, url, root / "toolchain" / riscv_key)
        )

    if "pico-sdk-tools" in want:
        plan.append(
            (
                "pico-sdk-tools",
                "pioasm",
                sdk_version,
                tools_base + "pico-sdk-tools-%s-%s" % (sdk_version, suffix),
                root / "pioasm" / sdk_version,
            )
        )

    if "picotool" in want:
        plan.append(
            (
                "picotool",
                "picotool",
                picotool_ver,
                tools_base + "picotool-%s-%s" % (picotool_ver, suffix),
                root / "picotool" / picotool_ver,
            )
        )

    if "openocd" in want:
        url, ocd_ver = "", ""
        try:
            rel = http_json(
                "https://api.github.com/repos/%s/releases/latest" % PICO_SDK_TOOLS_REPO,
                prefix,
                timeout=30,
            )
            pat = re.compile(r"openocd-(.+)-" + re.escape(suffix) + "$")
            for a in rel.get("assets", []):
                m = pat.match(a.get("name", ""))
                if m:
                    ocd_ver = m.group(1)
                    url = a.get("browser_download_url", "")
                    break
        except Exception as e:
            warn("查不到 OpenOCD 版本（%s）" % e)
        if not url:
            warn("这次跳过 OpenOCD（不影响编译，只在调试时用）")
        else:
            plan.append(("openocd", "OpenOCD", ocd_ver, url, root / "openocd" / ocd_ver))

    if "cmake" in want:
        asset = CMAKE_ASSET[platform_key].format(v=str(cmake_ver).lstrip("v"))
        plan.append(
            (
                "cmake",
                "cmake",
                cmake_ver,
                "https://github.com/%s/releases/download/%s/%s" % (CMAKE_REPO, cmake_ver, asset),
                root / "cmake" / str(cmake_ver),
            )
        )

    if "ninja" in want:
        plan.append(
            (
                "ninja",
                "ninja",
                ninja_ver,
                "https://github.com/%s/releases/download/%s/%s"
                % (NINJA_REPO, ninja_ver, NINJA_ASSET[platform_key]),
                root / "ninja" / str(ninja_ver),
            )
        )

    return plan, sdk_version


def picorc_entries(root, sdk_version):
    """按装好的目录生成 PATH 与配套环境变量"""
    root = Path(root)
    tools = root / ".tools"
    if _looks_like_toolkit(tools):
        root = tools  # 工具全在 <工程根>/.tools 里
    paths, envs = [], []

    def add(p, env_name=None, env_path=None):
        p = Path(p)
        if not p.exists():
            return
        paths.append(p)
        if env_name:
            q = Path(env_path) if env_path else p
            envs.append((env_name, q))

    for d in sorted((root / "toolchain").glob("*/bin")):
        add(d)
    for d in sorted((root / "pioasm").glob("*/pioasm")):
        add(d, "pioasm_DIR", d)
    for d in sorted((root / "picotool").glob("*/picotool")):
        add(d, "picotool_DIR", d)
    for d in sorted((root / "openocd").glob("*")):
        add(d, "OPENOCD_SCRIPTS", d / "scripts")
    for d in sorted((root / "cmake").glob("*/bin")):
        add(d)
    for d in sorted((root / "ninja").glob("*")):
        add(d)

    sdk = root / "sdk" / sdk_version
    if (sdk / "pico_sdk_init.cmake").is_file():
        envs.insert(0, ("PICO_SDK_PATH", sdk))
    if paths and any((root / "ninja").glob("*/ninja*")):
        envs.append(("CMAKE_GENERATOR", "Ninja"))
    for d in sorted((root / "toolchain").glob("*")):
        if (d / "bin").is_dir():
            # 目录名可能是 RISCV_PICO_2_3_1_0 这种全大写，比较得忽略大小写
            name = "PICO_RISCV_TOOLCHAIN_PATH" if "riscv" in d.name.lower() else "PICO_ARM_TOOLCHAIN_PATH"
            envs.append((name, d))
    return paths, envs


def _write_lf(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(str(path), "w", encoding="utf-8", newline="\n") as f:
        f.write(text)


RC_BEGIN = "# >>> pico tools (piconew) >>>"
RC_END = "# <<< pico tools (piconew) <<<"


def _include_in_rc(rc_file, line):
    """把一行 include 塞进 shell 配置，用标记块包起来（重复运行只更新不重复追加）"""
    try:
        old = rc_file.read_text(encoding="utf-8") if rc_file.is_file() else ""
    except OSError:
        return ""
    block = "\n".join([RC_BEGIN, line, RC_END])
    if RC_BEGIN in old and RC_END in old:
        s = old.index(RC_BEGIN)
        e = old.index(RC_END) + len(RC_END)
        if old[s:e] == block:
            return "已经是最新的"
        new, status = old[:s] + block + old[e:], "已更新"
    else:
        pre = old
        if pre and not pre.endswith("\n"):
            pre += "\n"
        if pre:
            pre += "\n"
        new, status = pre + block + "\n", "已添加"
    try:
        rc_file.parent.mkdir(parents=True, exist_ok=True)
        _write_lf(rc_file, new)
    except OSError as e:
        return "写不进去（%s）" % e
    return status


def rc_targets():
    """要改哪些配置文件：Windows 找各个 PowerShell 的用户 profile，其他平台用 bashrc/zshrc"""
    out = []
    if os.name == "nt":
        for exe in ("pwsh", "powershell"):
            p = shutil.which(exe)
            if not p:
                continue
            try:
                r = subprocess.run(
                    [p, "-NoProfile", "-Command", "$PROFILE.CurrentUserAllHosts"],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                s = (r.stdout or "").strip()
                if s:
                    out.append(Path(s))
            except Exception:
                pass
        return out
    name = ".zshrc" if sys.platform == "darwin" else ".bashrc"
    out.append(Path(os.environ.get("ZDOTDIR") or HOME) / name)
    return out


def _sh_path(p):
    """PATH 里该用的写法：Windows 盘符要转成 MSYS 的 /d/xxx

    bash 按冒号切 PATH，"D:/x/y" 会被切成 "D" 和 "/x/y" 两条废路径，
    所以 git bash 里只有 /d/x/y 认得；但 export 给 CMake 的变量反过来
    只能留 D:/x/y，cmake.exe 不认 /d 开头。
    """
    s = str(p).replace("\\", "/")
    m = re.match(r"^([A-Za-z]):(/.*)$", s)
    if m and os.name == "nt":
        return "/%s%s" % (m.group(1).lower(), m.group(2))
    return s


def write_picorc(root, sdk_version, platform_key, out_dir=None):
    """写 picorc / picorc.ps1，让当前终端也能直接用这些工具

    root 是工具根（.tools），路径按它算；脚本本身默认落在 out_dir，
    也就是工程根目录 —— 不然 --install-tools 会把 picorc 塞进 .tools 里，
    和生成工程时写的位置不一致。
    """
    paths, envs = picorc_entries(root, sdk_version)
    root = Path(out_dir or root)

    sh = [
        "# Pico 工具环境（piconew 生成，重跑 --install-tools 会覆盖）",
        "# SDK %s / %s" % (sdk_version, platform_key),
        "",
        "_picorc_prepend() {",
        '    [ -d "$1" ] || return 0',
        '    case ":${PATH}:" in',
        '        *":$1:"*) ;;',
        '        *) PATH="$1${PATH:+:${PATH}}" ;;',
        "    esac",
        "}",
        "",
    ]
    for p in reversed(paths):
        sh.append('_picorc_prepend "%s"' % _sh_path(p))
    sh += ["", "export PATH", "unset -f _picorc_prepend", ""]
    for name, value in envs:
        sh.append('export %s="%s"' % (name, str(value).replace("\\", "/")))
    sh.append("")
    p_sh = root / "picorc"
    _write_lf(p_sh, "\n".join(sh))
    out = [p_sh]

    if platform_key == "win32_x64":
        ps = [
            "# Pico 工具环境（piconew 生成，重跑 --install-tools 会覆盖）",
            "# SDK %s / %s" % (sdk_version, platform_key),
            "",
            "function picorc_PrependPath($Dir) {",
            "    if (-not (Test-Path -LiteralPath $Dir)) { return }",
            "    $sep = [IO.Path]::PathSeparator",
            "    if (($env:PATH -split $sep) -notcontains $Dir) {",
            "        $env:PATH = $Dir + $sep + $env:PATH",
            "    }",
            "}",
            "",
        ]
        for p in reversed(paths):
            ps.append('picorc_PrependPath "%s"' % str(p).replace("\\", "/"))
        ps += ["", "Remove-Item function:picorc_PrependPath", ""]
        for name, value in envs:
            ps.append('$env:%s = "%s"' % (name, str(value).replace("\\", "/")))
        ps.append("")
        p_ps1 = root / "picorc.ps1"
        _write_lf(p_ps1, "\n".join(ps))
        out.append(p_ps1)
    return out


INSTALL_USAGE = """piconew --install-tools —— 安装编译工具到 .tools

选项：
  --only LIST        只装这些组件，逗号分隔
  --with-sdk         连 Pico SDK 一起装
  --with-openocd     连 OpenOCD 一起装
  --no-COMPONENT     跳过某个组件，如 --no-sdk
  --sdk-version V    SDK 版本，默认取清单里最新的
  --dir PATH         安装目录，默认 %s
  --mirror MODE      auto（测速挑最快，默认）| none | 加速前缀
  --direct           等同 --mirror none
  --platform KEY     平台：%s
  --retry N          下载重试次数，默认 2
  --refresh          重新拉版本清单，不用缓存
  --force            已装的也重装
  --dry-run          只列计划，不下载
  --rc               同时把工具写进 shell 配置
  -h, --help         显示本帮助

组件：sdk arm-toolchain riscv-toolchain pico-sdk-tools picotool openocd cmake ninja

用法：
  python piconew.py --install-tools                              装齐
  python piconew.py --install-tools --with-sdk                   连 SDK
  python piconew.py --install-tools --only arm-toolchain,ninja   只装指定组件
  python piconew.py --install-tools --dry-run                    先看要下什么
  python piconew.py --install-tools --force --only cmake         重装 cmake

装到 %s，build.py 会自动接进 PATH。
已装的会跳过，中断后重跑从断点续传；用 --force 强制重装。
""" % (TOOLS_DIR, "、".join(PLATFORMS), TOOLS_DIR)


def cmd_install_tools(argv):
    root = TOOLS_DIR
    only = []
    with_sdk = False
    with_openocd = False
    skip = set()
    want_rc = False
    refresh = False
    force = False
    dry_run = False
    retries = 2
    mirror_choice = "auto"
    sdk_version = ""
    platform_key = ""
    quiet = False

    value_opts = ("--dir", "--sdk-version", "--retry", "--mirror", "--platform", "--github-token", "--only")
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("-h", "--help"):
            print(INSTALL_USAGE)
            return 0
        if a in value_opts:
            if i + 1 >= len(argv):
                die("%s 缺少参数值" % a)
            v = argv[i + 1]
            if a == "--dir":
                root = Path(v).expanduser()
            elif a == "--sdk-version":
                sdk_version = v
            elif a == "--retry":
                try:
                    retries = max(0, int(v))
                except ValueError:
                    die("--retry 需要一个整数")
            elif a == "--mirror":
                mirror_choice = v
            elif a == "--platform":
                if v not in PLATFORMS:
                    die("--platform 只能是：%s" % "、".join(PLATFORMS))
                platform_key = v
            elif a == "--github-token":
                os.environ["GITHUB_TOKEN"] = v
            elif a == "--only":
                for name in v.replace(",", " ").split():
                    if name not in COMPONENTS:
                        die("--only 里有不认识的组件：%s（可用：%s）" % (name, "、".join(COMPONENTS)))
                    if name not in only:
                        only.append(name)
            i += 2
            continue
        if a == "--with-sdk":
            with_sdk = True
        elif a == "--with-openocd":
            with_openocd = True
        elif a == "--no-openocd":
            skip.add("openocd")
        elif a == "--no-sdk":
            skip.add("sdk")
        elif a.startswith("--no-") and a[5:] in COMPONENTS:
            skip.add(a[5:])
        elif a == "--rc":
            want_rc = True
        elif a == "--refresh":
            refresh = True
        elif a == "--force":
            force = True
        elif a == "--dry-run":
            dry_run = True
        elif a in ("--direct", "--no-mirror"):
            mirror_choice = "none"
        elif a in ("--quiet", "-q"):
            quiet = True
        elif a in ("--list", "--status"):
            die("--list 已独立成单独选项：python piconew.py --list-tools")
        else:
            die("不认识的参数：%s（用 --help 看用法）" % a)
        i += 1

    if not only:
        only = [c for c in COMPONENTS if c not in skip]
        if not with_sdk:
            only = [c for c in only if c != "sdk"]
        if not with_openocd:
            only = [c for c in only if c != "openocd"]
    else:
        only = [c for c in only if c not in skip]

    return do_install(
        root,
        only=only,
        want_rc=want_rc,
        refresh=refresh,
        retries=retries,
        mirror_choice=mirror_choice,
        sdk_version=sdk_version,
        platform_key=platform_key,
        force=force,
        dry_run=dry_run,
        quiet_banner=quiet,
    )


def cmd_tools_status(root):
    """列出本地装了什么、还缺什么（全部只看目录，不看 PATH）"""
    root = Path(root)
    print("安装目录：%s" % root)
    rows = (
        ("sdk", "sdk/*"),
        ("toolchain", "toolchain/*/bin"),
        ("pioasm", "pioasm/*/pioasm"),
        ("picotool", "picotool/*/picotool"),
        ("openocd", "openocd/*"),
        ("cmake", "cmake/*/bin"),
        ("ninja", "ninja/*"),
    )
    for label, pat in rows:
        hits = [p for p in sorted(root.glob(pat)) if p.is_dir()]
        if hits:
            for p in hits:
                print("  %-10s %s" % (label, p))
        else:
            print("  %-10s 未安装" % label)
    print("  编译器：")
    for arch, name in (("arm", "ARM"), ("riscv", "RISC-V")):
        gcc = local_compiler(arch)
        print("    %-8s %s" % (name, gcc if gcc else "未安装"))
        sysg = system_compiler(arch)
        if sysg and not gcc:
            print("    %-8s 系统里有 %s，按约定不用" % ("", sysg))
    return 0


def do_install(
    root,
    only=None,
    want_rc=False,
    refresh=False,
    retries=2,
    mirror_choice="auto",
    sdk_version="",
    platform_key="",
    force=False,
    dry_run=False,
    quiet_banner=False,
):
    """装工具链：读版本清单 → 出下载计划 → 逐个下载解压 → 写 picorc

    only 给定时只装列出的组件（sdk / arm-toolchain / riscv-toolchain /
    pico-sdk-tools / picotool / openocd / cmake / ninja）。
    """
    root = Path(root).expanduser()
    platform_key = platform_key or host_platform()

    if not quiet_banner:
        print("安装目录：%s" % root)
        print("  平台      %s" % platform_key)
        print("  SDK       %s" % (root / "sdk"))
        print("  工具链    %s" % (root / "toolchain"))
        print("  cmake / ninja / picotool / pioasm / openocd 都在这个目录下")
        print()

    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        die("建不了安装目录 %s：%s" % (root, e))

    prefix, mirror_name = pick_mirror(mirror_choice)
    print()

    print("读取版本清单 ...")
    try:
        bundles, ini_text, data_ver = load_version_data(root, prefix, refresh)
    except Exception as e:
        die("拿不到版本清单：%s\n（可以用 --mirror 换个源，或稍后重试）" % e)
    print("  清单版本 %s" % data_ver)

    want = set(only or COMPONENTS)
    try:
        plan, sdk_ver = build_plan(root, platform_key, sdk_version, want, bundles, ini_text, prefix)
    except Exception as e:
        die("拼不出下载计划：%s" % e)

    print()
    print("  SDK     %s" % sdk_ver)
    print("  下载源  %s" % mirror_name)
    print("  将安装：")
    for comp, label, ver, url, target in plan:
        print("    %-16s %-14s %s" % (label, str(ver), target))
    skipped = [c for c in COMPONENTS if c not in want]
    if skipped:
        print("  跳过：%s" % "、".join(skipped))
    print()

    if dry_run:
        print("(--dry-run：只列了清单，什么都没下)")
        for comp, label, ver, url, target in plan:
            if url:
                print("  %-16s %s" % (label, url))
        return 0

    cache = cache_dir(root)
    failures = []
    for comp, label, ver, url, target in plan:
        print()
        if not force and comp in _TOOLCHAIN_PROBE:
            have = existing_toolchain(root, comp)
            if have is not None:
                print("%s:" % label)
                print("  已经装好了：%s" % have)
                print("  跳过（--force 重装）")
                continue
        try:
            if comp == "sdk":
                install_sdk(ver, target, force=force, prefix=prefix)
            else:
                install_archive(
                    label,
                    url,
                    target,
                    cache,
                    force=force,
                    attempts=retries + 1,
                    prefix=prefix,
                    name=comp,
                )
        except KeyboardInterrupt:
            print()
            fail("已中断（已下载的部分会保留，重跑会从断点继续）")
            return 130
        except Exception as e:
            fail("%s 没装成：%s" % (label, e))
            failures.append(comp)

    # 缓存目录空了就删掉，别在工程根目录留个空壳
    try:
        if cache.is_dir() and not any(cache.iterdir()):
            cache.rmdir()
    except OSError:
        pass

    print()
    files = write_picorc(root, sdk_ver, platform_key, out_dir=PICO_ROOT)
    print("已生成 %s" % "、".join(str(f) for f in files))
    if want_rc:
        sh_rc = files[0]
        ps_rc = files[1] if len(files) > 1 else None
        targets = rc_targets()
        if not targets:
            print("  没找到可写的 shell 配置，手动加一行吧： . %s" % sh_rc)
        for target in targets:
            if platform_key == "win32_x64" and ps_rc:
                line = 'if (Test-Path "%s") { . "%s" }' % (ps_rc, ps_rc)
            else:
                line = '. "%s"' % str(sh_rc).replace("\\", "/")
            print("  %s：%s" % (target, _include_in_rc(target, line)))

    if failures:
        fail("有 %d 项没装好：%s" % (len(failures), "、".join(failures)))
        print("重跑会跳过装好的，只补没装完的；已下载的会从断点续传。")
        return 1

    rows = []
    for label, pat in (
        ("toolchain", "toolchain/*/bin"),
        ("pioasm", "pioasm/*/pioasm"),
        ("picotool", "picotool/*/picotool"),
        ("openocd", "openocd/*"),
        ("cmake", "cmake/*/bin"),
        ("ninja", "ninja/*"),
        ("sdk", "sdk/*"),
    ):
        for p in sorted(root.glob(pat)):
            if p.is_dir():
                rows.append((label, p))
    if rows:
        ok("已装好：")
        for label, p in rows:
            print("  %-9s %s" % (label, p))
    else:
        warn("跑完了，但没在 %s 下找到工具，看一下上面的输出" % root)

    print()
    print("build.py 会自动找到并使用这些工具，不需要改系统环境变量。")
    print("  检查：在工程目录执行 python build.py check")
    if not (SDK_PATH / "pico_sdk_init.cmake").is_file():
        print("  还没 Pico SDK：python piconew.py --install-tools --with-sdk")
    ps1 = root / "picorc.ps1"
    if ps1.is_file():
        print("  想让当前 PowerShell 也能直接用 cmake/ninja/picotool：")
        print('    . "%s"' % ps1)
        if not want_rc:
            print("  想以后每次开终端都生效：加 --rc 重跑一次（会写进 PowerShell profile）")
    sh_rc = root / "picorc"
    if sh_rc.is_file() and os.name != "nt":
        print("  当前 shell： . %s" % sh_rc)
        if not want_rc:
            print("  想以后每次开终端都生效：加 --rc 重跑一次（会写进 shell 配置）")
    return 0


# ---------------- 参数解析 ----------------
def parse_args(argv):
    name = ""
    opts = {}
    assume_default = False
    has_opt = False
    print_build = False

    i = 0
    while i < len(argv):
        a = argv[i]
        if a in ("-h", "--help"):
            print(USAGE)
            sys.exit(0)
        elif a in ("--board", "--arch", "--lang", "--stdio", "--libs", "--starter"):
            if i + 1 >= len(argv):
                die("%s 缺少参数值" % a)
            opts[a[2:]] = argv[i + 1]
            has_opt = True
            i += 2
        elif a in ("--print-build-py", "--print-build-sh"):
            print_build = True
            i += 1
        elif a == "--default":
            assume_default = True
            i += 1
        elif a.startswith("-") and a != "-":
            die("未知选项：%s（用 --help 查看用法）" % a)
        else:
            if not name:
                name = a
            else:
                die("多余的参数：%s" % a)
            i += 1

    if assume_default and has_opt:
        die(
            "--default 与 --board/--arch/--lang/--stdio/--libs/--starter 不能同时使用\n"
            "--default 要求六项全部使用默认方案；若要指定其中若干项，直接给出这些参数即可，\n"
            "未给出的项会逐一询问。"
        )
    return name, opts, assume_default, print_build


def main(argv):
    global _ANSI
    _ANSI = _ansi_on()

    # Windows 下输出被重定向时默认按本地代码页编码，中文会直接崩；统一成 UTF-8
    try:
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    except Exception:
        pass

    # 工具清单单独一个开关，不挂在 --install-tools 后面
    if "--list-tools" in argv:
        rest = [a for a in argv if a != "--list-tools"]
        root = TOOLS_DIR
        i = 0
        while i < len(rest):
            if rest[i] == "--dir" and i + 1 < len(rest):
                root = Path(rest[i + 1]).expanduser()
                i += 2
                continue
            if rest[i] in ("-h", "--help"):
                print(USAGE)
                return 0
            die("--list-tools 只接受 --dir PATH，多余的参数：%s" % rest[i])
        return cmd_tools_status(root)

    # 工具链安装：还没 SDK 也要能跑，所以在解析工程参数之前分流。
    # 主形式是 --install-tools，旧写法 install-tools 仍然认。
    if "--install-tools" in argv or "--setup-tools" in argv:
        rest = [a for a in argv if a not in ("--install-tools", "--setup-tools")]
        return cmd_install_tools(rest)
    if argv and argv[0].lower() in ("install-tools", "install_tools", "setup-tools"):
        return cmd_install_tools(argv[1:])

    name, opts, assume_default, print_build = parse_args(argv)

    # 只要打印 build.py，用于给已有工程升级（不创建任何东西）
    if print_build:
        sys.stdout.write(BUILD_PY)
        return 0

    # SDK / 工具链一进程序就查，缺了先问要不要装，不要等编到一半才报
    ensure_ready(opts.get("arch") or DEF_ARCH, ask_install=not assume_default)

    # given 记录「选项出现过」，值为空串（如 --libs ""）也算给过了，
    # 这样显式声明「不要功能库」就不会再被追问一遍
    given = set(opts)
    board = opts.get("board", "")
    arch = opts.get("arch", "")
    lang = opts.get("lang", "")
    stdio = opts.get("stdio", "")
    libs = opts.get("libs", "")
    starter = opts.get("starter", "")

    # 名字一旦确定就立刻查，不要等问完选项才报错
    if name:
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", name):
            die("工程名只能包含字母、数字、下划线和连字符")
        check_dir_free(name)

    # 板子和架构都从命令行给了就先对一遍
    if board and arch:
        if board in ("pico", "pico_w") and arch != "arm":
            die("%s 是 RP2040，只有 ARM 内核，不支持 --arch riscv" % board)
        if arch not in ("arm", "riscv"):
            die("--arch 只能是 arm 或 riscv")

    # ---------------- 交互式补全 ----------------
    if not assume_default:
        if not name:
            # 空名、非法名当场拦下，不要等六项都问完才报错
            while True:
                name = ask("工程名（例如 blinky）: ").strip()
                if not name:
                    fail("工程名不能为空，请重新输入")
                    continue
                if not re.fullmatch(r"[a-zA-Z0-9_-]+", name):
                    fail("工程名只能包含字母、数字、下划线和连字符，请重新输入")
                    continue
                check_dir_free(name)
                break

        scheme_chosen = False
        if not given:
            last = read_last()
            items = []
            if last:
                items.append(("last", "上次的方案（%s）" % scheme_desc(*last)))
            items.append(
                (
                    "default",
                    "默认方案（%s）"
                    % scheme_desc(
                        DEF_BOARD, DEF_ARCH, DEF_LANG, DEF_STDIO, DEF_LIBS, DEF_STARTER
                    ),
                )
            )
            items.append(("manual", "逐项选择"))

            choice = choose_one("① 创建方案", items)
            if choice == "last" and last:
                board, arch, lang, stdio, libs, starter = last
                scheme_chosen = True
            elif choice == "default":
                board = DEF_BOARD
                arch = DEF_ARCH
                lang = DEF_LANG
                stdio = DEF_STDIO
                libs = DEF_LIBS
                starter = DEF_STARTER
                scheme_chosen = True

        # 选了上次/默认方案就不再逐项问；只有「逐项选择」或命令行给了部分参数才问
        if not scheme_chosen:
            if "board" not in given:
                board = choose_one(
                    "② 选择开发板",
                    [
                        ("pico2", "Pico 2 (RP2350)"),
                        ("pico2_w", "Pico 2 W (RP2350 + WiFi)"),
                        ("pico", "Pico (RP2040)"),
                        ("pico_w", "Pico W (RP2040 + WiFi)"),
                    ],
                )

            # 架构只对 RP2350 有意义，RP2040 固定 ARM
            if "arch" not in given:
                if board in ("pico2", "pico2_w"):
                    arch = choose_one(
                        "③ 内核架构",
                        [
                            ("arm", "ARM（Cortex-M33，官方默认）"),
                            ("riscv", "RISC-V（Hazard3，需 riscv32 工具链）"),
                        ],
                    )
                else:
                    arch = "arm"

            if "lang" not in given:
                lang = choose_one("④ 源文件语言", [("c", "C"), ("cpp", "C++")])

            if "stdio" not in given:
                stdio = choose_one(
                    "⑤ 串口输出方式",
                    [
                        ("usb", "USB（插数据线即可 printf）"),
                        ("uart", "UART0（GP0/GP1，需要 USB-TTL）"),
                        ("both", "两者都开"),
                        ("none", "不开（最省空间）"),
                    ],
                )

            if "libs" not in given:
                picked = choose_many(
                    "⑥ 需要哪些功能库（可不选）",
                    [
                        ("i2c", "I2C 总线"),
                        ("spi", "SPI 总线"),
                        ("pwm", "PWM 输出"),
                        ("adc", "模拟输入 ADC"),
                        ("uart", "额外 UART"),
                        ("multicore", "多核（两个核心分工）"),
                        ("float", "硬件浮点加速"),
                        ("pio", "PIO 可编程 IO"),
                    ],
                )
                libs = ",".join(picked)

            if "starter" not in given:
                starter = choose_one(
                    "⑦ 起始代码",
                    [
                        ("blink", "闪灯（最经典的起步）"),
                        ("serial", "串口回显（收发测试）"),
                        ("pio", "PIO 方波发生器（含 .pio 示例）"),
                        ("empty", "空模板（只剩骨架）"),
                    ],
                )
    else:
        board, arch, lang, stdio, libs, starter = (
            DEF_BOARD,
            DEF_ARCH,
            DEF_LANG,
            DEF_STDIO,
            DEF_LIBS,
            DEF_STARTER,
        )

    # ---------------- 校验 ----------------
    if not name:
        die("工程名不能为空")
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", name):
        die("工程名只能包含字母、数字、下划线和连字符")

    board = board or DEF_BOARD
    arch = arch or DEF_ARCH
    lang = lang or DEF_LANG
    stdio = stdio or DEF_STDIO
    starter = starter or DEF_STARTER

    if board not in SUPPORTED_BOARDS:
        die("不支持的开发板：%s" % board)
    if arch not in ("arm", "riscv"):
        die("--arch 只能是 arm 或 riscv")
    if lang not in ("c", "cpp"):
        die("--lang 只能是 c 或 cpp")
    if stdio not in ("usb", "uart", "both", "none"):
        die("--stdio 只能是 usb/uart/both/none")
    if starter not in ("blink", "serial", "pio", "empty"):
        die("--starter 只能是 blink/serial/pio/empty")

    # RP2040 只有 Cortex-M0+，没有第二个架构可选
    if board in ("pico", "pico_w") and arch != "arm":
        die("%s 是 RP2040，只有 ARM 内核，不支持 --arch riscv" % board)

    # 板子 + 架构 → SDK 的平台名
    if board in ("pico2", "pico2_w"):
        platform = "rp2350-riscv" if arch == "riscv" else "rp2350-arm-s"
    else:
        platform = "rp2040"

    # RISC-V 要另装交叉工具链，缺了只是编不过，工程照样生成
    if arch == "riscv":
        gcc = local_compiler("riscv")
        if gcc:
            info("RISC-V 工具链：%s" % gcc)
        else:
            warn("安装目录里没有 RISC-V 交叉工具链，工程会生成但 build.py 会编译失败。")
            warn("补上：python piconew.py --install-tools --only riscv-toolchain")
            warn("装好后不用重新生成工程，工程里什么都不用改。")

    # ---------------- 库映射 ----------------
    link_libs = ["pico_stdlib"]
    link_pio = False
    pio_template = False

    if libs:
        for item in libs.split(","):
            key = item.replace(" ", "")
            if not key:
                continue
            if key not in LIB_MAP:
                die("未知功能库：%s" % key)
            if key == "pio":
                link_pio = True
                continue  # pio 的链接单独处理，不参与示例模板判断
            link_libs.append(LIB_MAP[key])

    # 只有起始代码选 pio 时才生成 .pio 示例文件与对应的 CMake 指令
    if starter == "pio":
        pio_template = True
        link_pio = True  # 使用该模板必然需要 PIO 库

    if link_pio and LIB_MAP["pio"] not in link_libs:
        link_libs.append(LIB_MAP["pio"])

    # ---------------- 建目录 ----------------
    # 后面可能改成了 RISC-V，按最终架构再对一次工具链；已经问过就只提示
    ensure_ready(arch, ask_install=not assume_default)

    proj_dir = PICO_ROOT / name
    if proj_dir.exists():
        die("目录已存在：%s" % proj_dir)

    src_dir = proj_dir / "src"
    src_dir.mkdir(parents=True)
    info("创建 %s" % proj_dir)

    # ---------------- 写文件 ----------------
    write_text(
        proj_dir / "CMakeLists.txt",
        build_cmakelists(name, board, platform, link_libs, pio_template, stdio),
    )

    if pio_template:
        write_text(src_dir / "square_wave.pio", PIO_FILE)

    src_ext = "cpp" if lang == "cpp" else "c"
    src_file = src_dir / ("main." + src_ext)
    write_text(src_file, starter_source(starter, lang))

    write_text(proj_dir / "build.py", BUILD_PY, executable=True)
    write_text(proj_dir / ".gitignore", GITIGNORE)
    write_text(
        proj_dir / "README.md",
        readme_text(name, board, arch, platform, lang, stdio, libs, starter),
    )

    # ---------------- 完成 ----------------
    save_last(board, arch, lang, stdio, libs, starter)

    print()
    ok("工程已创建：%s" % proj_dir)
    print()
    print("  %s" % (proj_dir / "CMakeLists.txt"))
    print("  %s" % src_file)
    if pio_template:
        print("  %s" % (src_dir / "square_wave.pio"))
    print("  %s" % (proj_dir / "build.py"))
    print("  %s" % (proj_dir / "README.md"))
    print()
    info("下一步：")
    print("  cd %s" % proj_dir)
    print("  python build.py")
    if starter == "pio":
        print()
        print("  PIO 头文件由 CMake 自动生成，不需要手工运行 pioasm")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        sys.exit(130)
