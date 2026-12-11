# -*- coding: utf-8 -*-
"""首次安装：创建独立运行环境 .venv → 安装组件 → 用示例数据自检。由 INSTALL.bat 调用。"""
import os
import subprocess
import sys
import venv
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VENV = ROOT / ".venv"
VPY = VENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
MIRRORS = [
    None,                                          # 官方源
    "https://pypi.tuna.tsinghua.edu.cn/simple",    # 清华镜像
    "https://mirrors.aliyun.com/pypi/simple/",     # 阿里云镜像
]
ENV = dict(os.environ, PYTHONUTF8="1")


def say(msg=""):
    print(msg, flush=True)


def pip_install(req: Path) -> bool:
    """依次尝试官方源和国内镜像，任何一个成功就算成功"""
    for mirror in MIRRORS:
        cmd = [str(VPY), "-m", "pip", "install", "--disable-pip-version-check",
               "--default-timeout", "30", "--retries", "2", "-r", str(req)]
        name = "官方源"
        if mirror:
            cmd += ["-i", mirror]
            name = mirror.split("/")[2]
        say(f"  使用下载源：{name}")
        if subprocess.run(cmd, env=ENV).returncode == 0:
            return True
        say("  这个下载源没成功，换下一个试试……")
    return False


def selftest() -> bool:
    (ROOT / "work").mkdir(exist_ok=True)
    r = subprocess.run([str(VPY), "-c", "import ccxt, pandas, numpy"],
                       env=ENV, capture_output=True, text=True)
    if r.returncode != 0:
        tail = (r.stderr.strip().splitlines() or ["未知错误"])[-1]
        say("  组件导入失败：" + tail)
        return False
    r = subprocess.run([str(VPY), str(ROOT / "app" / "binance_bot.py"), "--mode", "backtest",
                        "--market", "spot", "--csv", str(ROOT / "sample_data" / "crypto_sample_1h.csv")],
                       cwd=str(ROOT / "work"), env=ENV, capture_output=True,
                       text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0 or "回测结果" not in r.stdout:
        say("  示例回测没有跑通：\n" + (r.stdout + r.stderr)[-800:])
        return False
    say("  示例回测运行正常。")
    return True


def main() -> int:
    say("=" * 50)
    say(" 量化交易工具箱 - 首次安装")
    say("=" * 50)
    say(f"使用的 Python：{sys.version.split()[0]}  ({sys.executable})")
    if sys.version_info < (3, 9):
        say("Python 版本太低，需要 3.9 或更高。请看 PYTHON_INSTALL_zh.txt 安装新版。")
        return 1

    say("\n[1/4] 创建独立运行环境（只在本文件夹内，不影响电脑里的其他软件）……")
    if VPY.exists():
        say("  已存在，跳过。")
    else:
        try:
            venv.create(VENV, with_pip=True)
        except Exception as e:
            say(f"  创建失败：{e}")
            say("  如果文件夹里有 .venv，请删掉它再重试。")
            return 1

    say("\n[2/4] 安装核心组件（ccxt / pandas / numpy），第一次可能要几分钟……")
    if not pip_install(ROOT / "requirements.txt"):
        say("\n核心组件没有装上。请确认电脑能上网，然后重新双击 INSTALL.bat。")
        say("反复失败的话，把文件夹里的 .venv 删掉再试，或换个网络。")
        return 1

    say("\n[3/4] 安装 A 股行情组件（akshare，可选）……")
    if not pip_install(ROOT / "requirements-ashare.txt"):
        say("  A 股行情组件没装上：币安功能不受影响，A 股功能可以先用本地 CSV 数据。")
        say("  以后想重试，重新双击 INSTALL.bat 即可。")

    say("\n[4/4] 用示例数据自检……")
    if not selftest():
        say("\n自检没通过，请把上面的报错信息截图发给我。")
        return 1

    say("\n安装完成！以后只需要双击 START.bat。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
