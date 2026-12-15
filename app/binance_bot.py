#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
币安（Binance）量化交易程序：现货 / U 本位永续合约，回测 + 实盘

市场
  --market spot      现货，只做多
  --market futures   U 本位永续合约，多空双向（逐仓 + 低杠杆），账户须为「单向持仓」模式

示例策略（可替换）
  EMA 快慢线：金叉做多、死叉平多（合约则反手做空）；ATR 移动止损；仓位按「止损距离」反推

币安专用加强（相比通用版 quant_bot.py）
  - 开仓后立即在交易所挂止损单，程序挂掉 / 断网时仍有保护
      现货：STOP_LOSS_LIMIT
      合约：Algo Order 接口的 STOP_MARKET + closePosition（币安 2025-12 起合约条件单只能走
            /fapi/v1/algoOrder，旧的 /fapi/v1/order 会报 -4120）
  - 每轮以交易所真实状态对账：止损触发 / 手动平仓 / 强平后自动复位；止损单丢了会补挂
  - 合约：逐仓、杠杆上限、强平距离检查、检测双向持仓模式
  - 支持 testnet；连通性检查模式 --mode check（不下单）
  - 本地止损兜底：交易所止损单没挂上 / 没成交时，价格越过止损位仍会平仓

安装
  pip install -U ccxt pandas numpy

用法
  # 1) 回测（公开行情，无需 API Key）
  python binance_bot.py --mode backtest --market spot    --symbol BTC/USDT --timeframe 1h --days 365
  python binance_bot.py --mode backtest --market futures --symbol BTC/USDT --timeframe 1h --days 365
  # 2) 连通性检查（需要 Key，不下单）
  export BINANCE_API_KEY=xxx BINANCE_API_SECRET=yyy
  python binance_bot.py --mode check --market futures --testnet
  # 3) 先 testnet 跑通，再小资金实盘
  python binance_bot.py --mode live --market futures --testnet
  python binance_bot.py --mode live --market spot --symbol BTC/USDT

注意
  - 需要代理时：export PROXY_URL=http://127.0.0.1:7890
  - API Key：只开读取 + 交易权限，关闭提现，绑定 IP 白名单；testnet 要单独申请 Key
  - 合约请在币安设置里选「单向持仓」，本程序会检测；杠杆默认 2x，逐仓
  - 建议用子账户 / 专用资金：本程序按该账户的 USDT 余额计算仓位，只管理自己开的仓位
  - 回测不含资金费率、强平；止损按触发价成交（跳空取开盘价），真实成交会有滑点
  - 本脚本在沙箱里用模拟交易所验证了下单 / 对账 / 止损逻辑，但没有连接过真实币安。
    请务必先跑 --mode check 和 testnet，再用小资金实盘。示例策略不保证盈利，不构成投资建议
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import re
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import numpy as np
import pandas as pd

log = logging.getLogger("binance_bot")
COLS = ["ts", "open", "high", "low", "close", "volume"]


# ═══════════════════════════ 配置 ═══════════════════════════
@dataclass
class Config:
    market: str = "spot"             # spot | futures
    symbol: str = "BTC/USDT"
    timeframe: str = "1h"
    testnet: bool = False
    # 策略
    fast: int = 20
    slow: int = 60
    atr_len: int = 14
    atr_mult: float = 3.0            # 止损距离 = atr_mult × ATR
    # 风控
    risk: float = 0.01               # 单笔最大亏损 / 权益
    leverage: int = 2                # 仅合约
    max_use: float = 0.5             # 合约：名义仓位 ≤ 权益 × 杠杆 × max_use
    max_daily_loss: float = 0.03     # 单日亏损熔断
    stop_slip: float = 0.005         # 现货止损限价单：限价 = 触发价 × (1 - stop_slip)
    # 成本（回测）
    fee: float = 0.0                 # 0 = 自动：现货 0.1%、合约 taker 0.05%
    slippage: float = 0.0005
    init_cash: float = 10000.0
    state_file: str = "state.json"

    @property
    def is_fut(self) -> bool:
        return self.market == "futures"

    @property
    def sym(self) -> str:            # ccxt 交易对：合约为 BTC/USDT:USDT
        s = self.symbol.upper()
        return s + ":" + s.split("/")[1] if self.is_fut and ":" not in s else s

    @property
    def fee_rate(self) -> float:
        return self.fee or (0.0005 if self.is_fut else 0.001)


def tf_seconds(tf: str) -> int:
    return int(tf[:-1]) * {"m": 60, "h": 3600, "d": 86400, "w": 604800}[tf[-1]]


# ═════════════ 策略：想换策略，主要改下面两个函数 ═════════════
def add_indicators(df: pd.DataFrame, cfg: Config) -> pd.DataFrame:
    """计算指标并产出信号列：cross_up（做多）/ cross_dn（平多；合约则做空）"""
    df = df.copy()
    df["ema_fast"] = df["close"].ewm(span=cfg.fast, adjust=False).mean()
    df["ema_slow"] = df["close"].ewm(span=cfg.slow, adjust=False).mean()
    pc = df["close"].shift(1)
    tr = pd.concat([df["high"] - df["low"], (df["high"] - pc).abs(), (df["low"] - pc).abs()], axis=1).max(axis=1)
    df["atr"] = tr.ewm(alpha=1 / cfg.atr_len, adjust=False).mean()
    up = df["ema_fast"] > df["ema_slow"]
    prev_up = up.shift(1, fill_value=False)
    df["cross_up"] = up & ~prev_up
    df["cross_dn"] = ~up & prev_up
    return df


def position_size(equity: float, price: float, atr_val: float, cfg: Config) -> float:
    """按止损距离反推仓位：触发止损时亏损 ≈ 权益 × risk；并限制名义仓位上限"""
    stop_dist = cfg.atr_mult * atr_val
    if min(equity, price, stop_dist) <= 0:
        return 0.0
    cap = equity * (cfg.leverage * cfg.max_use if cfg.is_fut else 0.95)
    return max(0.0, min(equity * cfg.risk / stop_dist, cap / price))


def liq_ok(price: float, atr_val: float, cfg: Config) -> bool:
    """合约：止损距离必须明显小于强平距离（约 1/杠杆），否则止损来不及保护"""
    return (not cfg.is_fut) or cfg.atr_mult * atr_val / price < 0.7 / cfg.leverage


# ═══════════════════════════ 数据 ═══════════════════════════
def to_df(rows) -> pd.DataFrame:
    df = pd.DataFrame(rows, columns=COLS)
    df = df.drop_duplicates("ts").sort_values("ts").reset_index(drop=True)
    df["time"] = pd.to_datetime(df["ts"], unit="ms", utc=True)
    return df


def proxy_params(url: str) -> dict:
    """把 config.txt 里的 PROXY_URL 变成 ccxt 能用的代理设置；格式不对时用中文说明怎么改"""
    u = (url or "").strip().strip('"').strip("'")
    if not u:
        return {}
    m = re.match(r"^([A-Za-z][A-Za-z0-9+.\-]*)://", u)
    scheme = m.group(1).lower() if m else "http"
    if not m:
        u = "http://" + u                                   # 只写了 127.0.0.1:7890 的话，按 http 代理处理
    if scheme in ("http", "https"):
        return {"httpsProxy": u}
    if scheme in ("socks5", "socks5h", "socks4", "socks4a"):
        return {"socksProxy": u}
    raise ValueError(
        f"PROXY_URL 填的是「{scheme}://」开头的代理节点链接，程序不能直接用。\n"
        "正确做法：先把节点链接导入 Clash Verge / v2rayN 这类代理软件并启动，\n"
        "再把软件里显示的「本地代理地址」填到 config.txt 的 PROXY_URL，常见的是：\n"
        "    PROXY_URL=http://127.0.0.1:7890       （Clash 默认）\n"
        "    PROXY_URL=http://127.0.0.1:10809      （v2rayN 默认的 HTTP 端口）\n"
        "    PROXY_URL=socks5://127.0.0.1:10808    （v2rayN 默认的 SOCKS 端口）\n"
        "具体端口号以你的代理软件里显示的为准。")


def explain_error(e: BaseException) -> str:
    """把 ccxt / requests 的英文报错翻译成人话，并指出最可能的原因"""
    if isinstance(e, ValueError):                           # 我们自己抛出的，本来就是中文说明
        return str(e)
    chain, x = [], e
    while x is not None and len(chain) < 6:                 # ccxt 会把真正的原因藏在「上一层异常」里，这里一层层翻出来
        chain.append(f"{type(x).__name__}: {str(x)[:300]}")
        x = x.__cause__ or x.__context__
    low = " ".join(chain).lower()
    rules = [
        (("unsupported scheme", "not supported proxy scheme", "invalidproxyurl", "missing the host"),
         "PROXY_URL 的格式程序不认识。请填代理软件（Clash / v2rayN 等）提供的本地地址，例如 http://127.0.0.1:7890；"
         "不要直接填 ss:// 、vmess:// 这类节点链接。"),
        (("missing dependencies for socks", "pysocks"),
         "你填的是 socks5 代理，需要 PySocks 组件：请重新双击 INSTALL.bat 安装，或改用代理软件的 HTTP 端口。"),
        (("sslerror", "ssl:", "wrong_version_number", "eof occurred in violation", "certificate verify failed"),
         "加密连接（TLS）失败：多半是代理地址或端口填错了（例如把 SOCKS 端口当成了 HTTP 端口），或者代理软件开了流量拦截。"),
        (("unable to connect to proxy", "cannot connect to proxy", "proxyerror", "tunnel connection failed"),
         "连不上代理：请确认代理软件已经启动，并且 PROXY_URL 里的端口号和软件里显示的一致。"),
        (("restricted location", "eligibility", " 451 "),
         "币安拒绝了当前网络所在的地区。请把代理节点换成币安支持的地区（如日本、新加坡）再试。"),
        (("-2015", "-2014", "invalid api-key", "invalid api key", "api-key format", "-1022", "signature for this request"),
         "API Key 不被接受：检查 Key / Secret 有没有复制完整、有没有多余空格；测试网 Key 只能连测试网、主网 Key 只能连主网；"
         "现货和合约的测试网 Key 是分开申请的；设置了 IP 白名单的话，要包含你现在的出口 IP。"),
        (("-1021", "timestamp for this request"),
         "电脑的时间不准：请在 Windows 设置里打开「自动设置时间」并同步一次。"),
        (("timed out", "timeout"),
         "连接超时：网络太慢或不通。需要代理的话，请确认代理软件已启动、节点可用。"),
        (("getaddrinfo failed", "name or service not known", "nodename nor servname", "temporary failure in name resolution"),
         "域名解析失败：电脑没联网，或者需要代理但还没填 PROXY_URL。"),
        (("connection refused", "connection reset", "connection aborted", "remote end closed"),
         "连接被拒绝或中断：网络不稳，或者需要通过代理访问。"),
    ]
    for keys, hint in rules:
        if any(k in low for k in keys):
            return f"{hint}\n（技术细节：{chain[-1]}）"
    return "没能识别的错误，请把下面这段发给我：\n" + "\n".join("  " + c for c in chain)


def make_exchange(cfg: Config, authed: bool = False):
    try:
        import ccxt  # 延迟导入：只回测本地 CSV 时不需要 ccxt
    except ImportError:
        sys.exit("没有安装 ccxt：工具箱用户请重新双击 INSTALL.bat；自己安装的话：pip install -U ccxt")

    params = {"enableRateLimit": True, "options": {"adjustForTimeDifference": True}}
    params.update(proxy_params(os.getenv("PROXY_URL", "")))
    if authed:
        key, secret = os.getenv("BINANCE_API_KEY"), os.getenv("BINANCE_API_SECRET")
        if not key or not secret:
            sys.exit("请先设置环境变量 BINANCE_API_KEY / BINANCE_API_SECRET")
        params.update(apiKey=key, secret=secret)
    ex = (ccxt.binanceusdm if cfg.is_fut else ccxt.binance)(params)
    if cfg.testnet:
        try:
            ex.set_sandbox_mode(True)
        except Exception as e:
            sys.exit(f"当前 ccxt 版本无法启用 testnet：{e}（可尝试 pip install -U ccxt）")
    return ex


def fetch_history(ex, cfg: Config, days: int) -> pd.DataFrame:
    step = tf_seconds(cfg.timeframe) * 1000
    now = ex.milliseconds()
    since, rows = now - days * 86_400_000, []
    while since < now:
        batch = ex.fetch_ohlcv(cfg.sym, cfg.timeframe, since=since, limit=1000)
        if not batch:
            break
        rows += batch
        nxt = batch[-1][0] + step
        if nxt <= since:
            break
        since = nxt
    rows = [r for r in rows if r[0] + step <= now]  # 丢弃尚未收盘的 K 线
    if not rows:
        sys.exit("没有取到 K 线数据，请检查交易对 / 网络（代理）")
    return to_df(rows)


# ═══════════════════════════ 回测 ═══════════════════════════
def backtest(df: pd.DataFrame, cfg: Config):
    """信号来自上一根已收盘 K 线，下一根开盘成交；止损盘中触发（跳空取开盘价）。
    现货只做多；合约多空双向，反向信号 = 平仓 + 反手。"""
    df = add_indicators(df, cfg).iloc[cfg.slow * 3:].reset_index(drop=True)  # 跳过指标预热期
    if len(df) < 50:
        sys.exit("数据太短，无法回测")
    bars = list(df.itertuples(index=False))
    fee, slip, mult = cfg.fee_rate, cfg.slippage, cfg.atr_mult
    cash, side, qty, entry, stop, efee, et = cfg.init_cash, 0, 0.0, 0.0, 0.0, 0.0, None
    equity, trades = [], []

    def close_pos(raw_px, t, reason):
        nonlocal cash, side, qty
        px = raw_px * (1 - slip * side)
        pnl = side * (px - entry) * qty - qty * px * fee
        cash += pnl
        trades.append({"entry_time": et, "exit_time": t, "side": "long" if side == 1 else "short",
                       "entry": round(entry, 4), "exit": round(px, 4), "qty": round(qty, 6),
                       "pnl": round(pnl - efee, 2), "reason": reason})
        side, qty = 0, 0.0

    for sig, bar in zip(bars, bars[1:]):
        up, dn = bool(sig.cross_up), bool(sig.cross_dn)
        if up or dn:
            want = 1 if up else (-1 if cfg.is_fut else 0)
            if side != 0 and want != side:
                close_pos(bar.open, bar.time, "signal")
            if side == 0 and want != 0:
                px = bar.open * (1 + slip * want)
                q = position_size(cash, px, sig.atr, cfg)
                if q > 0 and liq_ok(px, sig.atr, cfg):
                    efee = q * px * fee
                    cash -= efee
                    side, qty, entry, et = want, q, px, bar.time
                    stop = px - side * mult * sig.atr
        if side != 0 and ((bar.low <= stop) if side == 1 else (bar.high >= stop)):
            close_pos(min(stop, bar.open) if side == 1 else max(stop, bar.open), bar.time, "stop")
        if side != 0:                                         # 收盘后收紧移动止损
            stop = max(stop, bar.close - mult * bar.atr) if side == 1 else min(stop, bar.close + mult * bar.atr)
        equity.append(cash + (side * (bar.close - entry) * qty if side else 0.0))

    return pd.Series(equity, index=[b.time for b in bars[1:]]), trades, df


def summarize(eq: pd.Series, trades: list, df: pd.DataFrame, cfg: Config):
    bpy = 365 * 86400 / tf_seconds(cfg.timeframe)
    rets = eq.pct_change().dropna()
    total = eq.iloc[-1] / cfg.init_cash - 1
    years = len(eq) / bpy
    cagr = (1 + total) ** (1 / years) - 1 if years > 0 else float("nan")
    mdd = (eq / eq.cummax() - 1).min()
    sharpe = rets.mean() / rets.std() * np.sqrt(bpy) if rets.std() > 0 else float("nan")
    pnls = [t["pnl"] for t in trades]
    gain, loss = sum(p for p in pnls if p > 0), -sum(p for p in pnls if p < 0)
    win = sum(p > 0 for p in pnls) / len(pnls) if pnls else 0.0
    pf = gain / loss if loss > 0 else float("inf")
    longs = sum(t["side"] == "long" for t in trades)
    hold = df["close"].iloc[-1] / df["close"].iloc[0] - 1
    print(f"""
════════ 回测结果  Binance {cfg.market} {cfg.sym} {cfg.timeframe} ════════
区间        {eq.index[0]:%Y-%m-%d} ~ {eq.index[-1]:%Y-%m-%d}
策略收益    {total:+.2%}   （年化 {cagr:+.2%}）
买入持有    {hold:+.2%}
最大回撤    {mdd:.2%}
夏普比率    {sharpe:.2f}
交易次数    {len(trades)}（多 {longs} / 空 {len(trades) - longs}）  胜率 {win:.1%}  利润因子 {pf:.2f}
参数        EMA {cfg.fast}/{cfg.slow}  ATR止损 {cfg.atr_mult}x  单笔风险 {cfg.risk:.1%}""" +
          (f"  杠杆 {cfg.leverage}x" if cfg.is_fut else "") +
          f"\n费率 {cfg.fee_rate:.3%}/边  滑点 {cfg.slippage:.3%}/边（未含资金费率与强平）\n" + "═" * 52)


# ═══════════════════════ 实盘引擎（现货 / 合约）═══════════════════════
def _append_csv(path, header, row):
    """给可视化面板用的记录文件：追加一行，文件不存在时先写表头"""
    new = not Path(path).exists()
    with open(path, "a", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(header)
        w.writerow(row)


class Bot:
    """以交易所真实状态为准的实盘引擎。只管理自己开的仓位，状态存在 state 文件里。"""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.ex = make_exchange(cfg, authed=True)
        self.ex.load_markets()
        self.mkt = self.ex.market(cfg.sym)
        self.base, self.quote = self.mkt["base"], self.mkt["quote"]
        self.path = Path(cfg.state_file)
        self._last_restop = 0.0
        self.tag = self.path.stem.replace("state_", "", 1)   # 面板读取的文件名后缀
        self.poll, self._eq = 20, 0.0
        if self.path.exists():
            self.st = json.loads(self.path.read_text(encoding="utf-8"))
        else:
            self.st = {"side": 0, "qty": 0.0, "entry": 0.0, "stop": 0.0, "stop_id": None, "foreign": False,
                       "last_bar": 0, "day": "", "day_eq0": 0.0, "halted": False}
        if cfg.is_fut:
            self._setup_futures()

    def _setup_futures(self):
        try:
            dual = self.ex.request("positionSide/dual", "fapiPrivate", "GET", {})
            if str(dual.get("dualSidePosition")).lower() == "true":
                sys.exit("账户是双向持仓（Hedge）模式，请先在币安合约设置里改成单向持仓")
        except Exception as e:
            log.warning("无法检测持仓模式（%s），请确认账户是单向持仓", e)
        try:
            self.ex.set_margin_mode("isolated", self.cfg.sym)
        except Exception as e:
            log.info("设置逐仓：%s（已经是逐仓时可忽略）", e)
        try:
            self.ex.set_leverage(self.cfg.leverage, self.cfg.sym)
        except Exception as e:
            sys.exit(f"设置杠杆失败：{e}")

    # ---------- 工具 ----------
    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.st, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def _free(self, cur: str) -> float:
        return float((self.ex.fetch_balance().get(cur) or {}).get("free") or 0.0)

    def _amt(self, q: float) -> float:
        return float(self.ex.amount_to_precision(self.cfg.sym, q))

    def equity(self, price: float) -> float:
        st = self.st
        if self.cfg.is_fut:
            wallet = float((self.ex.fetch_balance().get(self.quote) or {}).get("total") or 0.0)
            return wallet + (st["side"] * (price - st["entry"]) * st["qty"] if st["side"] else 0.0)
        return self._free(self.quote) + (st["qty"] * price if st["side"] else 0.0)

    def _tradable(self, qty: float, price: float) -> bool:
        lim = self.mkt.get("limits") or {}
        min_amt = (lim.get("amount") or {}).get("min") or 0
        min_cost = (lim.get("cost") or {}).get("min") or 0
        ok = qty > 0 and qty >= min_amt and qty * price >= min_cost
        if not ok:
            log.warning("下单量 %.8f 不满足交易所最小下单限制（数量≥%s，金额≥%s），跳过", qty, min_amt, min_cost)
        return ok

    def _fill(self, order: dict, price: float, qty: float):
        """取成交均价 / 数量；创建订单时不返回就回查一次"""
        if not order.get("average") or not order.get("filled"):
            try:
                order = self.ex.fetch_order(order["id"], self.cfg.sym)
            except Exception as e:
                log.warning("回查订单失败：%s", e)
        return float(order.get("average") or price), float(order.get("filled") or qty)

    def exch_position(self):
        """合约：交易所真实仓位 → (方向, 数量)"""
        for p in self.ex.fetch_positions([self.cfg.sym]):
            amt = float(p.get("contracts") or 0) * float(p.get("contractSize") or 1)
            if amt > 0:
                return (1 if p.get("side") == "long" else -1), amt
        return 0, 0.0

    # ---------- 交易所止损单 ----------
    def _place_stop(self, stop_px: float) -> bool:
        cfg, st = self.cfg, self.st
        try:
            px = self.ex.price_to_precision(cfg.sym, stop_px)
            if cfg.is_fut:      # 合约条件单：Algo Order 接口，closePosition=平掉全部仓位，不用管数量
                r = self.ex.request("algoOrder", "fapiPrivate", "POST", {
                    "algoType": "CONDITIONAL", "symbol": self.mkt["id"],
                    "side": "SELL" if st["side"] == 1 else "BUY", "type": "STOP_MARKET",
                    "triggerPrice": px, "closePosition": "true", "workingType": "MARK_PRICE"})
                st["stop_id"] = str(r["algoId"])
            else:               # 现货：STOP_LOSS_LIMIT，限价留出滑点
                amt = self._amt(st["qty"])
                if amt <= 0:
                    return False
                lim = self.ex.price_to_precision(cfg.sym, float(px) * (1 - cfg.stop_slip))
                o = self.ex.create_order(cfg.sym, "STOP_LOSS_LIMIT", "sell", amt, float(lim),
                                         {"stopPrice": px, "timeInForce": "GTC"})
                st["stop_id"] = str(o["id"])
            return True
        except Exception as e:
            log.error("交易所止损单下单失败（暂时只靠本地止损兜底）：%s", e)
            st["stop_id"] = None
            return False

    def _cancel_id(self, sid):
        try:
            if self.cfg.is_fut:
                self.ex.request("algoOrder", "fapiPrivate", "DELETE", {"algoId": int(sid)})
            else:
                self.ex.cancel_order(sid, self.cfg.sym)
        except Exception as e:
            log.debug("撤销止损单 %s：%s（可能已触发 / 已撤销）", sid, e)

    def _cancel_stop(self):
        if self.st.get("stop_id"):
            self._cancel_id(self.st["stop_id"])
        self.st["stop_id"] = None

    def _stop_status(self):
        """'live' 在挂 | 'done' 已触发/成交 | 'gone' 不存在 | None 查询失败"""
        sid = self.st.get("stop_id")
        if not sid:
            return "gone"
        try:
            if self.cfg.is_fut:
                s = str(self.ex.request("algoOrder", "fapiPrivate", "GET", {"algoId": int(sid)}).get("algoStatus", "")).upper()
                return ("live" if s == "NEW" else "done" if s in ("TRIGGERED", "FINISHED", "TRIGGERING")
                        else "gone" if s in ("CANCELED", "CANCELLED", "EXPIRED", "REJECTED") else None)
            s = str(self.ex.fetch_order(sid, self.cfg.sym).get("status", "")).lower()
            return "live" if s == "open" else "done" if s == "closed" else "gone"
        except Exception as e:
            log.warning("查询止损单状态失败：%s", e)
            return None

    # ---------- 对账 ----------
    def _flat(self):
        self._cancel_stop()
        self.st.update(side=0, qty=0.0, entry=0.0, stop=0.0, stop_id=None, foreign=False)

    def reconcile(self):
        """以交易所真实状态为准校正本地记录"""
        st = self.st
        if self.cfg.is_fut:
            ex_side, ex_amt = self.exch_position()
            if st["side"] == 0:
                if ex_side != 0 and not st["foreign"]:
                    log.warning("发现未被本程序记录的仓位（%s %.6f）：为安全起见暂停开仓，请人工处理",
                                "多" if ex_side == 1 else "空", ex_amt)
                st["foreign"] = ex_side != 0
                return
            if ex_side == 0:
                log.info("交易所已无仓位（止损触发 / 手动平仓 / 强平），重置本地状态")
                self._record_exchange_exit()
                self._flat()
                return
            if ex_side != st["side"]:
                log.error("本地方向与交易所不一致，暂停开仓，请人工处理")
                st["foreign"] = True
                return
            st["qty"] = ex_amt
        elif st["side"] == 1 and self._stop_status() == "done":
            log.info("止损单已成交，重置本地状态")
            self._record_exchange_exit()
            self._flat()
            return
        if st["side"] != 0 and not st["foreign"] and self._stop_status() == "gone" \
                and time.time() - self._last_restop > 60:        # 持仓还在但止损单不见了 → 补挂（限频）
            self._last_restop = time.time()
            log.warning("交易所没有生效的止损单，补挂 @ %.2f", st["stop"])
            self._place_stop(st["stop"])

    # ---------- 开平仓 ----------
    def open_pos(self, side: int, price: float, atr_val: float):
        cfg, st = self.cfg, self.st
        if not liq_ok(price, atr_val, cfg):
            log.warning("止损距离相对杠杆过大（强平风险），本次不开仓")
            return
        qty = position_size(self.equity(price), price, atr_val, cfg)
        free = self._free(self.quote)
        if cfg.is_fut:
            qty = min(qty, free * cfg.leverage / (price * 1.05))                     # 保证金够用，留 5% 余量
        else:
            qty = min(qty, free / (price * (1 + 2 * cfg.fee_rate + cfg.slippage)))   # 预留手续费
        qty = self._amt(qty)
        if not self._tradable(qty, price):
            return
        order = self.ex.create_order(cfg.sym, "market", "buy" if side == 1 else "sell", qty)
        st.update(side=side, qty=qty, entry=price, stop=price - side * cfg.atr_mult * atr_val, stop_id=None)
        self._save()                                         # 先记账，避免后续出错造成「有仓位却无记录」
        px, filled = self._fill(order, price, qty)
        if not cfg.is_fut:                                   # 现货手续费常从买到的币里扣，按实际可用数量挂止损
            filled = self._amt(min(filled, self._free(self.base)))
        st.update(qty=filled, entry=px, stop=px - side * cfg.atr_mult * atr_val)
        log.info("开仓 %s %.6f %s @ %.4f  止损 %.4f", "做多" if side == 1 else "做空", filled, self.base, px, st["stop"])
        self._trade("open", side, filled, px, None, "signal")
        self._place_stop(st["stop"])

    def close_pos(self, price: float, reason: str):
        cfg, st = self.cfg, self.st
        if st["side"] == 0:
            return
        self._cancel_stop()                                  # 现货：止损单会锁住币，必须先撤
        if cfg.is_fut:
            side, amt = self.exch_position()
            if side == 0:
                log.info("平仓[%s]：交易所已无仓位", reason)
                self._flat()
                return
            order = self.ex.create_order(cfg.sym, "market", "sell" if side == 1 else "buy",
                                         self._amt(amt), None, {"reduceOnly": True})
        else:
            amt = self._amt(min(st["qty"], self._free(self.base)))
            if amt <= 0:
                log.warning("平仓[%s]：交易所没有可卖的 %s，清空本地记录", reason, self.base)
                self._flat()
                return
            order = self.ex.create_order(cfg.sym, "market", "sell", amt)
        px, filled = self._fill(order, price, amt)
        log.info("平仓[%s] %.6f %s @ %.4f  盈亏(未含手续费) %+.2f",
                 reason, filled, self.base, px, st["side"] * (px - st["entry"]) * filled)
        self._trade("close", st["side"], filled, px, st["side"] * (px - st["entry"]) * filled, reason)
        self._flat()

    def _trail(self, last):
        """收盘后上移（空头则下移）止损，并替换交易所止损单"""
        st, cfg = self.st, self.cfg
        cand = float(last["close"]) - st["side"] * cfg.atr_mult * float(last["atr"])
        better = cand > st["stop"] if st["side"] == 1 else cand < st["stop"]
        if not better or abs(cand - st["stop"]) / st["stop"] < 0.0005:   # 改善不足 0.05% 不折腾接口
            return
        old_id, st["stop"] = st.get("stop_id"), cand
        if cfg.is_fut:                                       # 合约：先挂新的，成功后再撤旧的，不留空窗
            st["stop_id"] = None
            if self._place_stop(cand):
                if old_id:
                    self._cancel_id(old_id)
            else:
                st["stop_id"] = old_id
        else:                                                # 现货：旧单锁着币，只能先撤后挂
            self._cancel_stop()
            self._place_stop(cand)

    def _roll_day(self, price: float):
        st, today = self.st, time.strftime("%Y-%m-%d", time.gmtime())
        eq = self._eq = self.equity(price)
        if st["day"] != today or st["day_eq0"] <= 0:
            st.update(day=today, day_eq0=eq, halted=False)
        elif not st["halted"] and eq / st["day_eq0"] - 1 <= -self.cfg.max_daily_loss:
            st["halted"] = True
            log.warning("触发当日亏损熔断（%.2f%%），今日不再开新仓", (eq / st["day_eq0"] - 1) * 100)

    # ---------- 给可视化面板用的数据（写文件失败不影响交易）----------
    def _trade(self, event: str, side: int, qty: float, price: float, pnl, reason: str):
        try:
            _append_csv(f"trades_{self.tag}.csv", ["time", "event", "side", "qty", "price", "pnl", "reason"],
                        [time.strftime("%Y-%m-%d %H:%M:%S"), event, side, round(float(qty), 8),
                         round(float(price), 8), "" if pnl is None else round(float(pnl), 4), reason])
        except Exception as e:
            log.debug("写成交记录失败：%s", e)

    def _record_exchange_exit(self):
        """交易所端止损 / 强平 / 手动平仓后，按止损价估算一条平仓记录（价格是估算的）"""
        st = self.st
        if st["side"] and st["stop"] and st["qty"]:
            self._trade("close", st["side"], st["qty"], st["stop"],
                        st["side"] * (st["stop"] - st["entry"]) * st["qty"], "exchange_exit(估算价)")

    def _publish(self, price: float, new_bar: bool, bar_close_ms: int):
        try:
            st, c = self.st, self.cfg
            status = {"id": self.tag, "program": "binance_bot", "exchange": "binance",
                      "mode": "testnet" if c.testnet else "live", "market": c.market, "symbol": c.sym,
                      "timeframe": c.timeframe, "updated": int(time.time() * 1000), "poll": self.poll,
                      "price": price, "equity": self._eq, "side": st["side"], "qty": st["qty"],
                      "entry": st["entry"], "stop": st["stop"], "stop_on_exchange": bool(st.get("stop_id")),
                      "halted": st["halted"], "foreign": st.get("foreign", False),
                      "paused_file": Path("STOP").exists(), "last_bar": st["last_bar"], "fast": c.fast,
                      "slow": c.slow, "atr_mult": c.atr_mult, "risk": c.risk,
                      "leverage": c.leverage if c.is_fut else 1}
            tmp = Path(f"status_{self.tag}.tmp")
            tmp.write_text(json.dumps(status), encoding="utf-8")
            tmp.replace(Path(f"status_{self.tag}.json"))
            if new_bar:
                _append_csv(f"equity_{self.tag}.csv", ["ts", "equity", "price", "side"],
                            [bar_close_ms, round(self._eq, 4), price, st["side"]])
        except Exception as e:
            log.debug("写面板状态失败：%s", e)

    # ---------- 主循环 ----------
    def tick(self):
        cfg, st = self.cfg, self.st
        step = tf_seconds(cfg.timeframe) * 1000
        n = min(1000, max(cfg.slow, cfg.atr_len) * 5 + 50)
        rows = self.ex.fetch_ohlcv(cfg.sym, cfg.timeframe, limit=n)
        now = self.ex.milliseconds()
        rows = [r for r in rows if r[0] + step <= now]          # 只用已收盘 K 线
        if len(rows) < cfg.slow * 2:
            log.warning("K 线数量不足（%d），等待", len(rows))
            return
        last = add_indicators(to_df(rows), cfg).iloc[-1]
        price = float(self.ex.fetch_ticker(cfg.sym)["last"])
        self.reconcile()
        self._roll_day(price)

        if st["side"] != 0:                                     # 本地止损兜底：交易所止损单没生效时仍能离场
            tol = 0.003 * st["stop"] if st.get("stop_id") else 0.0
            if (price - st["stop"]) * st["side"] < -tol:
                log.warning("价格 %.4f 已越过止损位 %.4f，本地兜底平仓", price, st["stop"])
                self.close_pos(price, "local_stop")

        ts = int(last["ts"])
        new_bar = False
        if ts > st["last_bar"]:                                 # 新 K 线收盘 → 评估信号
            up, dn = bool(last["cross_up"]), bool(last["cross_dn"])
            log.info("新K线 %s | 收盘 %.2f | EMA%d %.2f / EMA%d %.2f | ATR %.2f | 持仓 %s %.6f",
                     last["time"], last["close"], cfg.fast, last["ema_fast"], cfg.slow, last["ema_slow"],
                     last["atr"], {1: "多", -1: "空", 0: "无"}[st["side"]], st["qty"])
            want = st["side"]
            if up:
                want = 1
            elif dn:
                want = -1 if cfg.is_fut else 0
            if st["side"] != 0 and want != st["side"]:
                self.close_pos(price, "signal")
            if st["side"] != 0:
                self._trail(last)
            elif (up or dn) and want != 0:
                if st["halted"] or st.get("foreign") or Path("STOP").exists():
                    log.info("熔断 / 急停 / 有外部仓位，忽略开仓信号")
                else:
                    self.open_pos(want, price, float(last["atr"]))
            st["last_bar"] = ts                                 # 处理成功才推进，出错下一轮会重试
            new_bar = True
        self._publish(price, new_bar, ts + step)
        self._save()

    def run(self, poll: int = 20):
        c = self.cfg
        log.info("启动 Binance %s %s %s | testnet=%s | 状态文件=%s", c.market, c.sym, c.timeframe, c.testnet, self.path)
        self.poll = poll
        wait = poll
        while True:
            try:
                self.tick()
                wait = poll
            except Exception as e:
                log.error("轮询出错，稍后重试：\n%s", explain_error(e))
                log.debug("详细堆栈", exc_info=True)
                wait = min(wait * 2, 300)                       # 出错指数退避，最长 5 分钟
            time.sleep(wait)


def cmd_check(cfg: Config):
    """连通性检查：不下单、不改任何设置。一步一步检查，哪一步出问题就明确告诉你"""
    print(f"检查环境：币安{'测试网' if cfg.testnet else '主网'} · {'U 本位合约' if cfg.is_fut else '现货'} · {cfg.sym}")
    proxy = os.getenv("PROXY_URL", "").strip()
    if proxy:
        u = urlparse(proxy if "://" in proxy else "http://" + proxy)
        print(f"代理：{u.scheme}://{u.hostname}:{u.port}" if u.hostname else "代理：（地址格式有问题）")
    else:
        print("代理：未设置（直接连接）")
    try:
        ex = make_exchange(cfg, authed=True)
    except ValueError as e:                                 # 代理格式等配置问题
        sys.exit(f"[0] 准备连接：失败\n{e}")
    api = ex.urls.get("api")
    print("行情地址：", (api.get("fapiPublic" if cfg.is_fut else "public") or api.get("public")) if isinstance(api, dict) else api)
    n = [0]

    def step(title, fn):
        n[0] += 1
        try:
            info = fn()
        except Exception as e:
            sys.exit(f"[{n[0]}] {title}：失败\n{explain_error(e)}")
        print(f"[{n[0]}] {title}：成功" + (f"（{info}）" if info else ""))

    def t_server():
        diff = (ex.fetch_time() - time.time() * 1000) / 1000
        return f"服务器时间与电脑相差 {diff:+.1f} 秒" + ("，偏差较大，请校准电脑时间" if abs(diff) > 5 else "")

    def t_markets():
        ex.load_markets()
        if cfg.sym not in ex.markets:
            raise ValueError(f"交易对 {cfg.sym} 不存在，请检查写法（例如 BTC/USDT）")
        return f"共 {len(ex.markets)} 个交易对"

    def t_balance():
        quote = ex.market(cfg.sym)["quote"]
        bal = ex.fetch_balance().get(quote) or {}
        lim = ex.market(cfg.sym).get("limits") or {}
        return (f"{quote} 可用 {bal.get('free')}，总计 {bal.get('total')}；最小下单：数量 "
                f"{(lim.get('amount') or {}).get('min')}，金额 {(lim.get('cost') or {}).get('min')}")

    def t_mode():
        dual = ex.request("positionSide/dual", "fapiPrivate", "GET", {})
        if str(dual.get("dualSidePosition")).lower() == "true":
            raise ValueError("账户是双向持仓（Hedge）模式，请先在币安合约设置里改成单向持仓")
        pos = [(x.get("side"), x.get("contracts")) for x in ex.fetch_positions([cfg.sym]) if float(x.get("contracts") or 0) > 0]
        return "单向持仓模式；当前仓位：" + (str(pos) if pos else "无")

    step("连接币安服务器", t_server)
    step("读取交易对", t_markets)
    step("验证 API Key（读取余额）", t_balance)
    if cfg.is_fut:
        step("检查合约持仓模式", t_mode)
    print("全部检查通过，可以启动自动交易了。")


# ═══════════════════════════ 入口 ═══════════════════════════
def main():
    ap = argparse.ArgumentParser(description="币安量化交易程序（现货 / U 本位合约；回测 / 检查 / 实盘）")
    ap.add_argument("--mode", choices=["backtest", "check", "live"], default="backtest")
    ap.add_argument("--market", choices=["spot", "futures"], default="spot")
    ap.add_argument("--symbol", default="BTC/USDT", help="例如 BTC/USDT（合约会自动转成 BTC/USDT:USDT）")
    ap.add_argument("--timeframe", default="1h")
    ap.add_argument("--testnet", action="store_true", help="使用币安 testnet（需要 testnet 专用 Key）")
    ap.add_argument("--days", type=int, default=365, help="回测天数")
    ap.add_argument("--csv", help="回测用本地 CSV（列 ts,open,high,low,close,volume；ts 为毫秒）")
    ap.add_argument("--fast", type=int, default=20)
    ap.add_argument("--slow", type=int, default=60)
    ap.add_argument("--atr-mult", type=float, default=3.0)
    ap.add_argument("--risk", type=float, default=0.01, help="单笔风险占权益比例，0.01 = 1%%")
    ap.add_argument("--leverage", type=int, default=2, help="合约杠杆（1~10）")
    ap.add_argument("--max-daily-loss", type=float, default=0.03)
    ap.add_argument("--fee", type=float, default=0.0, help="回测单边费率；0 = 自动")
    ap.add_argument("--cash", type=float, default=10000.0, help="回测初始资金")
    ap.add_argument("--poll", type=int, default=20, help="实盘轮询间隔（秒）")
    ap.add_argument("--yes", action="store_true", help="跳过主网实盘二次确认")
    a = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(), logging.FileHandler("binance_bot.log", encoding="utf-8")])
    tag = "testnet" if a.testnet else "live"
    cfg = Config(market=a.market, symbol=a.symbol, timeframe=a.timeframe, testnet=a.testnet,
                 fast=a.fast, slow=a.slow, atr_mult=a.atr_mult, risk=a.risk, leverage=a.leverage,
                 max_daily_loss=a.max_daily_loss, fee=a.fee, init_cash=a.cash,
                 state_file=f"state_binance_{a.market}_{a.symbol.replace('/', '-')}_{tag}.json")
    if cfg.fast >= cfg.slow:
        sys.exit("--fast 必须小于 --slow")
    if not 0 < cfg.risk <= 0.05:
        sys.exit("--risk 请设在 (0, 0.05] 之间")
    if cfg.is_fut and not 1 <= cfg.leverage <= 10:
        sys.exit("--leverage 请设在 1~10 之间")
    if "/" not in cfg.symbol:
        sys.exit("--symbol 格式应为 BTC/USDT")

    if a.mode == "backtest":
        cfg.testnet = False                                     # 回测一律用主网公开行情
        if a.csv:
            raw = pd.read_csv(a.csv)
            missing = set(COLS) - set(raw.columns)
            if missing:
                sys.exit(f"CSV 缺少列：{sorted(missing)}")
            df = to_df(raw)
        else:
            try:
                df = fetch_history(make_exchange(cfg), cfg, a.days)
            except Exception as e:
                sys.exit("取行情失败：\n" + explain_error(e))
        eq, trades, df = backtest(df, cfg)
        summarize(eq, trades, df, cfg)
        pd.DataFrame(trades).to_csv("backtest_trades.csv", index=False, encoding="utf-8-sig")
        print("逐笔交易已保存：backtest_trades.csv")
    elif a.mode == "check":
        cmd_check(cfg)
    else:
        if not cfg.testnet and not a.yes:
            if input("即将在币安主网用真实资金下单，输入 YES 确认：").strip() != "YES":
                sys.exit("已取消")
        try:
            bot = Bot(cfg)
        except Exception as e:
            sys.exit("启动失败：\n" + explain_error(e))
        try:
            bot.run(a.poll)
        except KeyboardInterrupt:
            log.info("已手动停止；交易所上的止损单仍然有效，状态保存在 %s", cfg.state_file)


if __name__ == "__main__":
    main()
