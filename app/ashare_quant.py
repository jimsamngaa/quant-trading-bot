#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
A 股量化研究 & 每日信号工具（不连接券商、不自动下单）

子命令
  backtest  日线回测：T+1、100 股一手、涨跌停、佣金 / 印花税 / 过户费
  signal    收盘后扫描自选股，生成「下一交易日」订单清单（买 / 卖 / 止损价）
            → 你自己在东方财富 App 里下单，或设置条件单
  fill      记录你实际成交的买卖（维护 portfolio.json，供 signal 使用）
  show      查看当前持仓与资金

示例策略（可替换）
  EMA 快慢线金叉买入、死叉卖出；ATR 移动止损；仓位按「止损距离」反推，单笔风险默认 1%

数据
  默认用 akshare 取日线（数据源为东方财富行情页）：pip install akshare pandas numpy
  也可用本地 CSV：--data-dir 目录，文件名 600519.csv，列 date,open,high,low,close,volume

用法
  python ashare_quant.py backtest --codes 600519,000001 --years 5
  python ashare_quant.py signal   --codes 600519,000001,300750
  python ashare_quant.py fill     --code 600519 --side buy --shares 100 --price 1500
  python ashare_quant.py show

注意
  - 本工具不下单。人工照单下单是否算「程序化交易」、要不要向券商报告，以东方财富证券的要求为准
  - 费率、涨跌幅、最小交易单位都是默认值，请按你的券商 / 板块实际情况修改（见 --help）
  - 示例策略仅用于演示，不保证盈利，不构成投资建议
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from datetime import datetime, time as dtime, timedelta, timezone
from pathlib import Path

import numpy as np
import pandas as pd

COLS = ["date", "open", "high", "low", "close", "volume"]
TZ = timezone(timedelta(hours=8))  # 北京时间（无夏令时），避免 Windows 缺 tzdata


# ═══════════════════════════ 配置 ═══════════════════════════
@dataclass
class Config:
    # 策略
    fast: int = 10
    slow: int = 30
    atr_len: int = 14
    atr_mult: float = 2.5          # 止损距离 = atr_mult × ATR
    # 风控
    risk: float = 0.01             # 单笔最大亏损 / 总资产
    max_pos: float = 0.3           # 单只股票最大仓位 / 总资产
    # A 股规则与成本（默认值，请按实际修改）
    limit_pct: float = 0.0         # 涨跌幅限制；0 = 按代码自动判断（ST 主板请设 0.05）
    commission: float = 0.00025    # 佣金费率（万 2.5）
    min_fee: float = 5.0           # 最低佣金（免五账户设 0）
    stamp: float = 0.0005          # 印花税 0.05%，仅卖出收取
    transfer: float = 0.00001      # 过户费 0.001%
    slippage: float = 0.0005       # 回测滑点（单边）
    init_cash: float = 100000.0
    data_dir: str = ""
    state_file: str = "portfolio.json"


def norm_code(c: str) -> str:
    c = c.strip().upper().replace("SH", "").replace("SZ", "").replace("BJ", "").split(".")[0]
    return c.zfill(6)


def split_codes(s: str) -> list:
    return list(dict.fromkeys(norm_code(c) for c in s.split(",") if c.strip()))


def limit_pct_for(code: str, cfg: Config) -> float:
    if cfg.limit_pct:
        return cfg.limit_pct
    if code.startswith(("688", "689", "300", "301")):  # 科创板 / 创业板
        return 0.20
    if code.startswith(("43", "83", "87", "88", "92")):  # 北交所
        return 0.30
    return 0.10


def min_shares(code: str) -> int:
    return 200 if code.startswith(("688", "689")) else 100  # 科创板 200 股起


def fees(amount: float, side: str, cfg: Config) -> float:
    f = max(amount * cfg.commission, cfg.min_fee) + amount * cfg.transfer
    if side == "sell":
        f += amount * cfg.stamp
    return f


# ═════════════ 策略：想换策略，主要改下面两个函数 ═════════════
def add_indicators(df: pd.DataFrame, cfg: Config) -> pd.DataFrame:
    """计算指标并产出信号列：cross_up（买入）/ cross_dn（卖出）"""
    df = df.copy()
    c = df["close"]
    df["ema_fast"] = c.ewm(span=cfg.fast, adjust=False).mean()
    df["ema_slow"] = c.ewm(span=cfg.slow, adjust=False).mean()
    pc = c.shift(1)
    tr = pd.concat([df["high"] - df["low"], (df["high"] - pc).abs(), (df["low"] - pc).abs()], axis=1).max(axis=1)
    df["atr"] = tr.ewm(alpha=1 / cfg.atr_len, adjust=False).mean()
    up = df["ema_fast"] > df["ema_slow"]
    prev_up = up.shift(1, fill_value=False)
    df["cross_up"] = up & ~prev_up
    df["cross_dn"] = ~up & prev_up
    return df


def shares_for(code: str, equity: float, cash: float, px: float, atr_val: float, cfg: Config) -> int:
    """按止损距离反推股数（取整到 100 股），并保证现金够付；不足一手返回 0"""
    stop_dist = cfg.atr_mult * atr_val
    if stop_dist <= 0 or px <= 0 or equity <= 0:
        return 0
    q = int(min(equity * cfg.risk / stop_dist, equity * cfg.max_pos / px) // 100) * 100
    while q > 0 and q * px + fees(q * px, "buy", cfg) > cash:
        q -= 100
    return q if q >= min_shares(code) else 0


# ═══════════════════════════ 数据 ═══════════════════════════
def load_daily(code: str, cfg: Config, start: str, end: str) -> pd.DataFrame:
    if cfg.data_dir:
        p = Path(cfg.data_dir) / f"{code}.csv"
        if not p.exists():
            sys.exit(f"找不到 {p}")
        df = pd.read_csv(p)
    else:
        try:
            import akshare as ak
        except ImportError:
            sys.exit("没有安装 akshare：工具箱用户请重新双击 INSTALL.bat；或用 --data-dir 指定本地 CSV")
        try:
            raw = ak.stock_zh_a_hist(symbol=code, period="daily", start_date=start, end_date=end, adjust="qfq")
        except Exception as e:
            sys.exit(f"{code} 取数失败：{e}\n请检查网络 / 代理，或改用 --data-dir 本地数据")
        df = raw.rename(columns={"日期": "date", "开盘": "open", "收盘": "close",
                                 "最高": "high", "最低": "low", "成交量": "volume"})
    missing = set(COLS) - set(df.columns)
    if missing:
        sys.exit(f"{code} 缺少列：{sorted(missing)}")
    df = df[COLS].dropna().copy()
    df["date"] = pd.to_datetime(df["date"])
    df = df.sort_values("date").drop_duplicates("date").reset_index(drop=True)
    if df.empty:
        sys.exit(f"{code} 没有数据")
    return df


# ═══════════════════════════ 回测 ═══════════════════════════
def backtest(code: str, df: pd.DataFrame, cfg: Config):
    """日线回测。信号来自上一交易日收盘，下一交易日开盘成交（避免未来函数）。
    A 股规则的简化假设：
      · T+1：买入当天不能卖，也不触发止损
      · 开盘涨停买不到（信号作废）；开盘跌停 / 一字跌停卖不出（顺延到下一交易日开盘）
      · 止损盘中触发，成交价取 min(止损价, 开盘价)，不低于跌停价"""
    pct = limit_pct_for(code, cfg)
    df = add_indicators(df, cfg).iloc[cfg.slow * 3:].reset_index(drop=True)  # 跳过指标预热期
    if len(df) < 60:
        sys.exit(f"{code} 数据太短，无法回测")
    bars = list(df.itertuples(index=False))
    cash, shares, stop, entry_i = cfg.init_cash, 0, 0.0, -1
    entry_px, entry_cost, entry_date = 0.0, 0.0, None
    pending_sell, pending_reason = False, ""
    equity, trades = [], []

    def sell(raw_px, floor, bar, reason):
        nonlocal cash, shares, pending_sell
        px = max(raw_px * (1 - cfg.slippage), floor)
        amt = shares * px
        proceeds = amt - fees(amt, "sell", cfg)
        cash += proceeds
        trades.append({"entry_date": entry_date.date(), "exit_date": bar.date.date(), "shares": shares,
                       "entry": round(entry_px, 3), "exit": round(px, 3),
                       "pnl": round(proceeds - entry_cost, 2), "reason": reason})
        shares, pending_sell = 0, False

    for i, (sig, bar) in enumerate(zip(bars, bars[1:]), start=1):
        up = round(sig.close * (1 + pct), 2)   # 今日涨停价（按昨收）
        dn = round(sig.close * (1 - pct), 2)   # 今日跌停价
        done = False
        if shares == 0 and sig.cross_up:                           # 金叉：今日开盘买
            if bar.open < up:                                      # 开盘涨停则买不到
                px = min(bar.open * (1 + cfg.slippage), up)
                q = shares_for(code, cash, cash, px, sig.atr, cfg)
                if q:
                    entry_cost = q * px + fees(q * px, "buy", cfg)
                    cash -= entry_cost
                    shares, entry_px, entry_date, entry_i = q, px, bar.date, i
                    stop = px - cfg.atr_mult * sig.atr
        elif shares > 0 and (sig.cross_dn or pending_sell):
            reason = pending_reason if pending_sell else "death_cross"        # 死叉 / 上次没卖掉：今日开盘卖
            if bar.open > dn:
                sell(bar.open, dn, bar, reason)
            else:
                pending_sell = True                                # 开盘跌停卖不出，顺延
            pending_reason = reason
            done = True
        if shares > 0 and not done and entry_i < i and bar.low <= stop:   # 盘中止损（T+1 之后）
            if bar.high > dn:
                sell(min(stop, bar.open), dn, bar, "stop_loss")
            else:
                pending_sell = True                                # 一字跌停，次日继续卖
                pending_reason = "stop_loss"
        if shares > 0:                                             # 收盘后上移移动止损
            stop = max(stop, bar.close - cfg.atr_mult * bar.atr)
        equity.append(cash + shares * bar.close)

    eq = pd.Series(equity, index=[b.date for b in bars[1:]])
    return eq, trades, df


def summarize(code: str, eq: pd.Series, trades: list, df: pd.DataFrame, cfg: Config):
    n = 244  # A 股一年约 244 个交易日
    rets = eq.pct_change().dropna()
    total = eq.iloc[-1] / cfg.init_cash - 1
    years = len(eq) / n
    cagr = (1 + total) ** (1 / years) - 1 if years > 0 else float("nan")
    mdd = (eq / eq.cummax() - 1).min()
    sharpe = rets.mean() / rets.std() * np.sqrt(n) if rets.std() > 0 else float("nan")
    pnls = [t["pnl"] for t in trades]
    gain, loss = sum(p for p in pnls if p > 0), -sum(p for p in pnls if p < 0)
    win = sum(p > 0 for p in pnls) / len(pnls) if pnls else 0.0
    pf = gain / loss if loss > 0 else float("inf")
    hold = df["close"].iloc[-1] / df["close"].iloc[0] - 1
    print(f"{code}  {eq.index[0]:%Y-%m-%d} ~ {eq.index[-1]:%Y-%m-%d}  "
          f"策略 {total:+.1%}（年化 {cagr:+.1%}）  最大回撤 {mdd:.1%}  夏普 {sharpe:.2f}")
    print(f"        交易 {len(trades)} 笔  胜率 {win:.0%}  利润因子 {pf:.2f}  | 买入持有 {hold:+.1%}"
          f"（策略单仓上限 {cfg.max_pos:.0%}，与满仓买入持有不能直接比较）")


# ═══════════════════ 持仓状态（人工记录成交）═══════════════════
def load_state(cfg: Config) -> dict:
    p = Path(cfg.state_file)
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    return {"cash": cfg.init_cash, "positions": {}}


def save_state(cfg: Config, st: dict):
    p = Path(cfg.state_file)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(p)


def show(st: dict):
    print(f"现金 {st['cash']:.2f}")
    for c, p in st["positions"].items():
        print(f"  {c}  {p['shares']} 股  成本 {p['entry']}  止损 {p.get('stop', 0)}  最近买入日 {p.get('entry_date', '-')}")
    if not st["positions"]:
        print("  （无持仓）")


# ═══════════════════════════ 子命令 ═══════════════════════════
def cmd_backtest(a, cfg: Config):
    now = datetime.now(TZ)
    start = (now - timedelta(days=int(a.years * 365) + 150)).strftime("%Y%m%d")  # 多取一段做指标预热
    end = now.strftime("%Y%m%d")
    for code in split_codes(a.codes):
        eq, trades, df = backtest(code, load_daily(code, cfg, start, end), cfg)
        summarize(code, eq, trades, df, cfg)
        if trades:
            pd.DataFrame(trades).to_csv(f"backtest_trades_{code}.csv", index=False, encoding="utf-8-sig")


def cmd_signal(a, cfg: Config):
    st = load_state(cfg)
    codes = list(dict.fromkeys(split_codes(a.codes) + list(st["positions"])))  # 持仓一定要看
    if not codes:
        sys.exit("请用 --codes 指定自选股，或先用 fill 记录持仓")
    now = datetime.now(TZ)
    start = (now - timedelta(days=500)).strftime("%Y%m%d")
    end = now.strftime("%Y%m%d")
    last = {}
    for code in codes:
        df = load_daily(code, cfg, start, end)
        if df["date"].iloc[-1].date() == now.date() and now.time() < dtime(15, 5):
            df = df.iloc[:-1]  # 还没收盘，丢掉今天这根不完整的 K 线
        if len(df) < cfg.slow * 3:
            print(f"{code}: 数据不足（{len(df)} 根），跳过")
            continue
        last[code] = add_indicators(df, cfg).iloc[-1]
    if not last:
        sys.exit("没有可用数据")
    asof = max(r["date"] for r in last.values()).strftime("%Y-%m-%d")
    equity = st["cash"] + sum(p["shares"] * float(last[c]["close"] if c in last else p["entry"])
                              for c, p in st["positions"].items())
    print(f"\n数据截至 {asof}（请在收盘后运行）。以下是【下一交易日】的计划，总资产约 {equity:.0f}：\n")

    orders, cash_left = [], st["cash"]
    for code in codes:
        if code not in last:
            continue
        L = last[code]
        close, low, atr_v = float(L["close"]), float(L["low"]), float(L["atr"])
        trend = "多头" if L["ema_fast"] > L["ema_slow"] else "空头"
        pos, act = st["positions"].get(code), None
        if pos:
            old_stop = float(pos.get("stop", 0.0))
            entered_today = pos.get("entry_date") == L["date"].strftime("%Y-%m-%d")  # T+1：买入当天不触发止损
            new_stop = round(max(old_stop, close - cfg.atr_mult * atr_v), 2)
            pos["stop"] = new_stop
            if bool(L["cross_dn"]):
                act = ("卖出", pos["shares"], new_stop, "死叉：下一交易日开盘全部卖出")
            elif old_stop > 0 and low <= old_stop and not entered_today:
                act = ("卖出", pos["shares"], new_stop,
                       f"止损触发（最低 {low:.2f} ≤ 止损 {old_stop:.2f}）：若还没卖出，下一交易日开盘卖出")
            else:
                act = ("持有", pos["shares"], new_stop, f"把止损条件单设在 {new_stop:.2f}")
        elif bool(L["cross_up"]):
            stop_ref = round(close - cfg.atr_mult * atr_v, 2)
            q = shares_for(code, equity, cash_left, close, atr_v, cfg)
            if q:
                up = round(close * (1 + limit_pct_for(code, cfg)), 2)
                act = ("买入", q, stop_ref, f"金叉：下一交易日开盘买入；开盘若涨停（≥{up:.2f}）则放弃")
                cash_left -= q * close + fees(q * close, "buy", cfg)
            else:
                act = ("跳过", 0, stop_ref, f"金叉，但按风险 / 资金算不足一手（最少 {min_shares(code)} 股）")
        line = f"{code}  收盘 {close:.2f}  {trend}  "
        print(line + (f"→ {act[0]} {act[1]} 股  {act[3]}" if act else "无信号"))
        if act:
            orders.append({"asof": asof, "code": code, "action": act[0], "shares": act[1],
                           "ref_price": round(close, 2), "stop": act[2], "note": act[3]})
    save_state(cfg, st)  # 移动止损已更新
    if orders:
        out = f"orders_{asof}.csv"
        pd.DataFrame(orders).to_csv(out, index=False, encoding="utf-8-sig")
        print(f"\n订单清单已保存：{out}。下单后用 fill 记录成交，下次 signal 才会按你的真实持仓计算。")
    else:
        print("\n今天没有需要操作的标的。")


def cmd_fill(a, cfg: Config):
    st = load_state(cfg)
    code = norm_code(a.code)
    date = a.date or datetime.now(TZ).strftime("%Y-%m-%d")
    amt = a.shares * a.price
    pos = st["positions"].get(code)
    if a.side == "buy":
        st["cash"] = round(st["cash"] - amt - fees(amt, "buy", cfg), 2)
        if pos:
            tot = pos["shares"] + a.shares
            pos["entry"] = round((pos["entry"] * pos["shares"] + amt) / tot, 4)
            pos["shares"], pos["entry_date"] = tot, date
        else:
            pos = st["positions"][code] = {"shares": a.shares, "entry": a.price, "stop": 0.0, "entry_date": date}
        if a.stop:
            pos["stop"] = a.stop
    else:
        if not pos or pos["shares"] < a.shares:
            sys.exit(f"{code} 持仓不足，无法记录卖出")
        st["cash"] = round(st["cash"] + amt - fees(amt, "sell", cfg), 2)
        pos["shares"] -= a.shares
        if pos["shares"] == 0:
            del st["positions"][code]
    save_state(cfg, st)
    show(st)
    if st["cash"] < 0:
        print("\n[提醒] 记录后现金为负数：请检查成交股数、成交价，或初始资金是否填对。")


# ═══════════════════════════ 入口 ═══════════════════════════
def main():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--fast", type=int, default=10, help="快线 EMA 周期")
    common.add_argument("--slow", type=int, default=30, help="慢线 EMA 周期")
    common.add_argument("--atr-mult", type=float, default=2.5, help="ATR 止损倍数")
    common.add_argument("--risk", type=float, default=0.01, help="单笔最大亏损占总资产比例，0.01 = 1%%")
    common.add_argument("--max-pos", type=float, default=0.3, help="单只股票最大仓位占比")
    common.add_argument("--limit-pct", type=float, default=0.0, help="涨跌幅限制；0 = 按代码自动，ST 主板填 0.05")
    common.add_argument("--commission", type=float, default=0.00025, help="佣金费率")
    common.add_argument("--min-fee", type=float, default=5.0, help="最低佣金（免五账户填 0）")
    common.add_argument("--cash", type=float, default=100000.0, help="初始资金（仅在新建 portfolio.json 时使用）")
    common.add_argument("--data-dir", default="", help="本地 CSV 目录（文件名：代码.csv）；不填则用 akshare 联网取数")
    common.add_argument("--state", default="portfolio.json", help="持仓状态文件")

    ap = argparse.ArgumentParser(description="A 股量化研究 & 每日信号工具（不下单）")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("backtest", parents=[common], help="日线回测")
    p.add_argument("--codes", required=True, help="股票代码，逗号分隔，如 600519,000001")
    p.add_argument("--years", type=float, default=5, help="回测年数")
    p = sub.add_parser("signal", parents=[common], help="收盘后生成下一交易日订单清单")
    p.add_argument("--codes", default="", help="自选股，逗号分隔（已记录的持仓会自动加入）")
    p = sub.add_parser("fill", parents=[common], help="记录你的实际成交")
    p.add_argument("--code", required=True)
    p.add_argument("--side", choices=["buy", "sell"], required=True)
    p.add_argument("--shares", type=int, required=True)
    p.add_argument("--price", type=float, required=True)
    p.add_argument("--stop", type=float, default=0.0, help="（买入时可选）初始止损价；不填则由 signal 按 ATR 计算")
    p.add_argument("--date", default="", help="成交日期 YYYY-MM-DD，默认今天")
    sub.add_parser("show", parents=[common], help="查看持仓与资金")
    a = ap.parse_args()

    cfg = Config(fast=a.fast, slow=a.slow, atr_mult=a.atr_mult, risk=a.risk, max_pos=a.max_pos,
                 limit_pct=a.limit_pct, commission=a.commission, min_fee=a.min_fee,
                 init_cash=a.cash, data_dir=a.data_dir, state_file=a.state)
    if cfg.fast >= cfg.slow:
        sys.exit("--fast 必须小于 --slow")
    if not 0 < cfg.risk <= 0.05:
        sys.exit("--risk 请设在 (0, 0.05] 之间")
    if a.cmd == "fill" and (a.shares <= 0 or a.price <= 0):
        sys.exit("--shares 和 --price 必须大于 0")
    {"backtest": cmd_backtest, "signal": cmd_signal, "fill": cmd_fill,
     "show": lambda a, c: show(load_state(c))}[a.cmd](a, cfg)


if __name__ == "__main__":
    main()
