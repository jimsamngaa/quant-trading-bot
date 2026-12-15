# -*- coding: utf-8 -*-
"""量化交易工具箱：中文菜单。由 START.bat 启动（使用 .venv 里的 Python）。"""
import importlib.util
import os
import re
import subprocess
import sys
from pathlib import Path

VERSION = "v1.1.1"
ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "app"
WORK = ROOT / "work"
SAMPLE = ROOT / "sample_data"
CONFIG = ROOT / "config.txt"
WORK.mkdir(exist_ok=True)


# ═══════════════════════ 基础工具 ═══════════════════════
def ask(prompt, default=""):
    tip = f"（直接回车 = {default}）" if default != "" else ""
    try:
        s = input(f"{prompt}{tip}：").strip()
    except EOFError:
        raise SystemExit(0)
    return s or default


def ask_num(prompt, default=None, kind=float, lo=None, hi=None):
    while True:
        s = ask(prompt, "" if default is None else default)
        try:
            v = kind(s)
        except (TypeError, ValueError):
            print("  请输入数字。")
            continue
        if (lo is not None and v < lo) or (hi is not None and v > hi):
            print(f"  请输入 {lo} ~ {hi} 之间的数字。")
            continue
        return v


def pick(title, options, default="1"):
    print(f"\n{title}")
    for key, label, _ in options:
        print(f"  {key}. {label}")
    while True:
        s = ask("请选择", default)
        for key, _, value in options:
            if s == key:
                return value
        print("  没有这个选项，请重新输入。")


def pause():
    try:
        input("\n按回车返回主菜单……")
    except EOFError:
        raise SystemExit(0)


def load_config():
    cfg = {}
    if CONFIG.exists():
        for line in CONFIG.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                cfg[k.strip()] = v.strip().strip('"').strip("'")
    return cfg


class ConfigError(Exception):
    pass


def check_proxy(url):
    """检查 config.txt 里的 PROXY_URL：能用就原样（或补上 http://）返回，不能用就用中文说明怎么改"""
    u = url.strip().strip('"').strip("'")
    m = re.match(r"^([A-Za-z][A-Za-z0-9+.\-]*)://", u)
    scheme = m.group(1).lower() if m else "http"
    if scheme in ("http", "https", "socks5", "socks5h", "socks4", "socks4a"):
        return u if m else "http://" + u
    raise ConfigError(
        f"\nconfig.txt 里的 PROXY_URL 填的是「{scheme}://」开头的代理节点链接，程序不能直接用。\n"
        "正确做法：\n"
        "  1. 把节点链接导入 Clash Verge / v2rayN 这类代理软件，并保持它运行；\n"
        "  2. 把软件里显示的「本地代理地址」填到 PROXY_URL，常见的是：\n"
        "       PROXY_URL=http://127.0.0.1:7890       （Clash 默认）\n"
        "       PROXY_URL=http://127.0.0.1:10809      （v2rayN 默认的 HTTP 端口）\n"
        "       PROXY_URL=socks5://127.0.0.1:10808    （v2rayN 默认的 SOCKS 端口）\n"
        "  具体端口号以你的代理软件里显示的为准。填好保存后，回主菜单重新选一次。")


def crypto_env(testnet=False):
    c, env = load_config(), {}
    if c.get("PROXY_URL"):
        env["PROXY_URL"] = check_proxy(c["PROXY_URL"])
    pre = "BINANCE_TESTNET_" if testnet else "BINANCE_"
    for k in ("API_KEY", "API_SECRET"):
        if c.get(pre + k):
            env["BINANCE_" + k] = c[pre + k]
    return env


def need_keys(testnet):
    env = crypto_env(testnet)
    if "BINANCE_API_KEY" in env and "BINANCE_API_SECRET" in env:
        return True
    name = "测试网" if testnet else "主网"
    print(f"\n还没有填写币安{name}的 API Key。")
    print("请先打开 config.txt（主菜单按 C），把 Key 填在对应位置并保存，然后再回来。")
    return False


def norm_symbol(s):
    s = s.strip().upper().replace("-", "/")
    if "/" not in s:
        for q in ("USDT", "USDC", "FDUSD", "BTC"):
            if s.endswith(q) and len(s) > len(q):
                return s[: -len(q)] + "/" + q
    return s


def run_script(script, args, env=None):
    cmd = [sys.executable, str(APP / script)] + [str(a) for a in args]
    e = dict(os.environ, PYTHONUTF8="1")
    e.update(env or {})
    print("\n" + "-" * 56)
    print("运行：" + script + " " + " ".join(str(a) for a in args))
    print("-" * 56)
    p = subprocess.Popen(cmd, cwd=str(WORK), env=e)
    try:
        code = p.wait()
    except KeyboardInterrupt:
        print("\n正在停止……")
        try:
            code = p.wait(timeout=10)  # Ctrl+C 同时发给了子程序，让它自己体面地退出
        except subprocess.TimeoutExpired:
            p.kill()
            code = 130
    print("-" * 56)
    print(f"（已结束，返回码 {code}）")
    return code


def pick_market():
    return pick("选择市场：", [("1", "现货（只做多）", "spot"),
                               ("2", "U 本位永续合约（多空双向，带杠杆）", "futures")])


# ═══════════════════════ 币安 ═══════════════════════
def binance_backtest():
    market = pick_market()
    symbol = norm_symbol(ask("交易对", "BTC/USDT"))
    tf = ask("K 线周期（15m / 1h / 4h / 1d）", "1h")
    days = ask_num("回测多少天", 365, int, 30, 3000)
    code = run_script("binance_bot.py", ["--mode", "backtest", "--market", market, "--symbol", symbol,
                                         "--timeframe", tf, "--days", days], crypto_env())
    if code == 0:
        print("\n逐笔交易明细已保存：work 文件夹里的 backtest_trades.csv（可用 Excel 打开）")
    else:
        print("\n如果是网络问题：访问币安需要代理，请把代理软件的本地地址填到 config.txt 的 PROXY_URL（主菜单按 C）。")


def binance_paper():
    print("\n模拟盘：用币安的真实行情 + 虚拟资金，不需要 API Key，也不会下真单（现货、只做多）。")
    print("运行期间请不要关闭窗口；按 Ctrl+C 停止。")
    symbol = norm_symbol(ask("交易对", "BTC/USDT"))
    tf = ask("K 线周期（15m / 1h / 4h / 1d）", "1h")
    cash = ask_num("虚拟资金（USDT）", 10000, float, 100)
    run_script("quant_bot.py", ["--mode", "paper", "--exchange", "binance", "--symbol", symbol,
                                "--timeframe", tf, "--cash", cash], crypto_env())


def binance_check():
    testnet = pick("连接哪个环境？（只读检查，不会下单）",
                   [("1", "测试网（testnet）", True), ("2", "主网（真实账户）", False)])
    if not need_keys(testnet):
        return
    market = pick_market()
    symbol = norm_symbol(ask("交易对", "BTC/USDT"))
    args = ["--mode", "check", "--market", market, "--symbol", symbol] + (["--testnet"] if testnet else [])
    run_script("binance_bot.py", args, crypto_env(testnet))


def binance_live(testnet):
    if not need_keys(testnet):
        return
    where = "测试网（假钱）" if testnet else "主网（真实资金！）"
    print(f"\n=== 自动交易：币安{where} ===")
    market = pick_market()
    symbol = norm_symbol(ask("交易对", "BTC/USDT"))
    tf = ask("K 线周期（15m / 1h / 4h / 1d）", "1h")
    args = ["--mode", "live", "--market", market, "--symbol", symbol, "--timeframe", tf]
    if market == "futures":
        args += ["--leverage", ask_num("合约杠杆（建议 1~3 倍）", 2, int, 1, 10)]
    risk = ask_num("单笔最大亏损占账户资金的百分比（%）", 1.0, float, 0.1, 5.0)
    args += ["--risk", round(risk / 100, 4)]
    print("\n提示：运行期间请不要关闭这个窗口；按 Ctrl+C 可以停止程序。")
    print("      停止后，交易所上已经挂好的止损单仍然有效。")
    print("      想暂停开新仓：新开一个 START.bat 窗口，主菜单按 S。")
    if testnet:
        args.append("--testnet")
    else:
        print("\n★ 这是真实资金。示例策略不保证盈利，可能亏损；合约带杠杆，亏损会被放大。")
        print("  请确认你已经走完：回测 → 模拟盘 → 测试网，并且这次只用很小的资金。")
        if ask("确认开始请输入大写 YES，输入其他内容则取消", "") != "YES":
            print("已取消。")
            return
        args.append("--yes")
    run_script("binance_bot.py", args, crypto_env(testnet))


def generic_exchange():
    print("\n通用版：支持 ccxt 能连的其他交易所（现货、只做多），只提供回测和模拟盘，不下真单。")
    ex = ask("交易所 id（okx / bybit / gate / kucoin ……）", "okx").lower()
    mode = pick("做什么？", [("1", "回测", "backtest"), ("2", "模拟盘（Ctrl+C 停止）", "paper")])
    symbol = norm_symbol(ask("交易对", "BTC/USDT"))
    tf = ask("K 线周期（15m / 1h / 4h / 1d）", "1h")
    args = ["--mode", mode, "--exchange", ex, "--symbol", symbol, "--timeframe", tf]
    if mode == "backtest":
        args += ["--days", ask_num("回测多少天", 365, int, 30, 3000)]
    else:
        args += ["--cash", ask_num("虚拟资金", 10000, float, 100)]
    run_script("quant_bot.py", args, crypto_env())


# ═══════════════════════ A 股（东方财富）═══════════════════════
def ashare_backtest():
    codes = ask("股票代码（多个用逗号分隔）", "600519,000001,300750")
    years = ask_num("回测几年", 3, float, 0.5, 10)
    code = run_script("ashare_quant.py", ["backtest", "--codes", codes, "--years", years])
    if code == 0:
        print("\n逐笔交易明细：work 文件夹里的 backtest_trades_股票代码.csv")


def ashare_signal():
    print("\n请在收盘后（15:05 以后）运行，否则当天的 K 线不完整。")
    codes = ask("自选股代码（多个用逗号分隔；已记录的持仓会自动加入）", "600519,000001,300750")
    args = ["signal", "--codes", codes]
    if not (WORK / "portfolio.json").exists():
        args += ["--cash", ask_num("你的 A 股可用资金（元）", 100000, float, 1000)]
    code = run_script("ashare_quant.py", args)
    if code == 0:
        print("\n订单清单已保存为 work 文件夹里的 orders_日期.csv（可用 Excel 打开）。")
        print("按清单在东方财富 App 里下单后，回主菜单选 8 记录成交。")


def ashare_fill():
    what = pick("你要做什么？", [("1", "记录一笔买入", "buy"), ("2", "记录一笔卖出", "sell"),
                                 ("3", "查看持仓与资金", "show")], "3")
    if what == "show":
        run_script("ashare_quant.py", ["show"])
        return
    code = ask("股票代码，例如 600519", "")
    if not code:
        print("没有输入代码，已取消。")
        return
    shares = ask_num("成交股数", None, int, 1)
    price = ask_num("成交价（元）", None, float, 0.01)
    args = ["fill", "--code", code, "--side", what, "--shares", shares, "--price", price]
    if what == "buy":
        stop = ask_num("初始止损价（不确定就填 0，之后由「生成订单清单」自动计算）", 0, float, 0)
        if stop > 0:
            args += ["--stop", stop]
    if not (WORK / "portfolio.json").exists():
        args += ["--cash", ask_num("这笔成交之前，你账户里的可用资金（元）", 100000, float, 1000)]
    run_script("ashare_quant.py", args)


# ═══════════════════════ 其他 ═══════════════════════
def demo():
    print("\n用示例数据体验（不联网）。示例数据是随机生成的模拟行情，")
    print("只用来测试程序能不能跑，不代表真实走势。")
    run_script("binance_bot.py", ["--mode", "backtest", "--market", "futures",
                                  "--csv", SAMPLE / "crypto_sample_1h.csv"])
    run_script("ashare_quant.py", ["backtest", "--codes", "600519,000001,300750", "--years", "6",
                                   "--data-dir", SAMPLE / "ashare"])


def open_dashboard():
    cmd = [sys.executable, str(APP / "dashboard.py")]
    kw = {"cwd": str(ROOT), "env": dict(os.environ, PYTHONUTF8="1")}
    if hasattr(subprocess, "CREATE_NEW_CONSOLE"):
        kw["creationflags"] = subprocess.CREATE_NEW_CONSOLE  # 在新的黑色窗口里运行，菜单窗口不被占用
    subprocess.Popen(cmd, **kw)
    print("\n已启动可视化面板：浏览器会自动打开（没有的话，请看新弹出的黑色窗口里的地址）。")
    print("想关闭面板：关掉那个新的黑色窗口就行。")


def toggle_stop():
    p = WORK / "STOP"
    if p.exists():
        p.unlink()
        print("\n已恢复：程序可以正常开新仓。")
    else:
        p.write_text("pause\n", encoding="utf-8")
        print("\n已暂停：正在运行的程序不会再开新仓（已有仓位和止损单不受影响）。")


def open_path(p):
    if hasattr(os, "startfile"):
        os.startfile(str(p))
    else:
        print(f"\n请手动打开：{p}")


def check_env():
    missing = [m for m in ("ccxt", "pandas", "numpy") if importlib.util.find_spec(m) is None]
    if missing:
        print(f"[注意] 缺少组件：{', '.join(missing)}。请先双击 INSTALL.bat 完成安装。")
    if importlib.util.find_spec("akshare") is None:
        print("[提示] 没有安装 akshare：A 股联网取数不可用（币安功能不受影响）。")


MENU = """
==================== 量化交易工具箱 {ver} ====================
【可视化】
  D. 打开可视化面板（浏览器里看图表、监控自动交易、A 股清单）
【币安 Binance】
  1. 回测（用历史行情测试策略，不需要 API Key）
  2. 模拟盘（实时行情 + 虚拟资金，不需要 API Key）
  3. 检查 API 连接（只读，不下单）
  4. 测试网自动交易（假钱，需要测试网 Key）
  5. 实盘自动交易（真实资金！）
【A 股（东方财富）—— 只出信号，不自动下单】
  6. 回测
  7. 收盘后生成「明日订单清单」
  8. 记录我的成交 / 查看持仓
【其他】
  9. 用示例数据快速体验（不联网）
  G. 其他交易所（通用版：回测 / 模拟盘）
  S. 暂停 / 恢复开新仓（紧急开关）  当前：{stop}
  C. 打开配置文件 config.txt        F. 打开结果文件夹 work
  Q. 退出
==========================================================="""


def main():
    actions = {
        "1": binance_backtest, "2": binance_paper, "3": binance_check,
        "4": lambda: binance_live(True), "5": lambda: binance_live(False),
        "6": ashare_backtest, "7": ashare_signal, "8": ashare_fill,
        "9": demo, "G": generic_exchange, "S": toggle_stop, "D": open_dashboard,
        "C": lambda: open_path(CONFIG), "F": lambda: open_path(WORK),
    }
    check_env()
    while True:
        print(MENU.format(ver=VERSION, stop="已暂停开新仓" if (WORK / "STOP").exists() else "正常"))
        s = ask("请输入编号", "").upper()
        if s in ("Q", "0"):
            print("再见。")
            return
        fn = actions.get(s)
        if fn is None:
            if s:
                print("没有这个选项。")
            continue
        try:
            if s in ("1", "2", "3", "4", "5", "G"):
                crypto_env()                      # 先检查代理设置：填错了直接提示，不用白填一堆参数
            fn()
        except KeyboardInterrupt:
            print("\n已取消。")
        except ConfigError as e:
            print(e)
        pause()


if __name__ == "__main__":
    main()
