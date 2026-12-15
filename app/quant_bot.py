#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
量化自动交易程序（单文件框架：回测 / 模拟盘 / 实盘）

模式
  backtest  历史数据回测（含手续费、滑点），输出收益 / 回撤 / 夏普等
  paper     模拟盘：实时行情 + 虚拟资金，不下真单
  live      实盘：通过 ccxt 在交易所真实下单（仅现货、只做多）

示例策略（可整体替换）
  EMA 快慢线金叉开仓、死叉平仓；ATR 移动止损；仓位按「止损距离」反推

风控
  - 单笔最大亏损 = 权益 × risk_per_trade（默认 1%）
  - 单日亏损超过 max_daily_loss（默认 3%）当天不再开新仓
  - 当前目录存在名为 STOP 的文件 → 不再开新仓（手动急停）
  - 只用「已收盘」K 线出信号；回测中信号在下一根开盘成交，避免未来函数

安装
  pip install ccxt pandas numpy

用法
  python quant_bot.py --mode backtest --symbol BTC/USDT --timeframe 1h --days 365
  python quant_bot.py --mode backtest --csv data.csv   # 本地数据：列 ts(毫秒),open,high,low,close,volume
  python quant_bot.py --mode paper --symbol BTC/USDT --timeframe 1h
  API_KEY=xxx API_SECRET=yyy python quant_bot.py --mode live --symbol BTC/USDT

注意
  - 访问交易所 API 需要代理时：export PROXY_URL=http://127.0.0.1:7890
  - OKX 等需要 passphrase 的交易所：export API_PASSWORD=...
  - API Key 只开「现货交易」，关闭提现，并绑定 IP 白名单
  - 示例策略仅用于演示框架，不保证盈利。建议顺序：回测 → 模拟盘 → 小资金实盘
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

import numpy as np
import pandas as pd

log = logging.getLogger("quant")
COLS = ["ts", "open", "high", "low", "close", "volume"]


# ═══════════════════════════ 配置 ═══════════════════════════
@dataclass
class Config:
    exchange: str = "binance"
    symbol: str = "BTC/USDT"
    timeframe: str = "1h"
    # 策略参数
    fast: int = 20
    slow: int = 60
    atr_len: int = 14
    atr_mult: float = 3.0            # 止损距离 = atr_mult × ATR
    # 风控参数
    risk_per_trade: float = 0.01     # 单笔最大亏损 / 权益
    max_position_pct: float = 0.95   # 单仓最大占权益比例（现货无杠杆）
    max_daily_loss: float = 0.03     # 单日亏损熔断阈值
    # 成本与资金（回测 / 模拟盘）
    fee: float = 0.001               # 单边手续费
    slippage: float = 0.0005         # 单边滑点
    init_cash: float = 10000.0
    state_file: str = "state.json"


def tf_seconds(tf: str) -> int:
    return int(tf[:-1]) * {"m": 60, "h": 3600, "d": 86400, "w": 604800}[tf[-1]]


# ═════════════ 策略：想换策略，主要改下面两个函数 ═════════════
def add_indicators(df: pd.DataFrame, cfg: Config) -> pd.DataFrame:
    """计算指标并产出信号列：cross_up（开仓）/ cross_dn（平仓）"""
    df = df.copy()
    df["ema_fast"] = df["close"].ewm(span=cfg.fast, adjust=False).mean()
    df["ema_slow"] = df["close"].ewm(span=cfg.slow, adjust=False).mean()
    prev_close = df["close"].shift(1)
    tr = pd.concat([df["high"] - df["low"],
                    (df["high"] - prev_close).abs(),
                    (df["low"] - prev_close).abs()], axis=1).max(axis=1)
    df["atr"] = tr.ewm(alpha=1 / cfg.atr_len, adjust=False).mean()
    up = df["ema_fast"] > df["ema_slow"]
    prev_up = up.shift(1, fill_value=False)
    df["cross_up"] = up & ~prev_up
    df["cross_dn"] = ~up & prev_up
    return df


def position_size(equity: float, price: float, atr_val: float, cfg: Config) -> float:
    """按止损距离反推仓位：触发止损时亏损 ≈ 权益 × risk_per_trade，并限制最大仓位占比"""
    stop_dist = cfg.atr_mult * atr_val
    if stop_dist <= 0 or price <= 0 or equity <= 0:
        return 0.0
    by_risk = equity * cfg.risk_per_trade / stop_dist
    by_cap = equity * cfg.max_position_pct / price
    return max(0.0, min(by_risk, by_cap))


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

    if cfg.exchange not in ccxt.exchanges:
        sys.exit(f"不支持的交易所 id：{cfg.exchange}（可选如 binance / okx / bybit）")
    params = {"enableRateLimit": True}
    params.update(proxy_params(os.getenv("PROXY_URL", "")))
    if authed:
        key, secret = os.getenv("API_KEY"), os.getenv("API_SECRET")
        if not key or not secret:
            sys.exit("实盘需要设置环境变量 API_KEY 和 API_SECRET")
        params.update(apiKey=key, secret=secret)
        if os.getenv("API_PASSWORD"):
            params["password"] = os.environ["API_PASSWORD"]
    return getattr(ccxt, cfg.exchange)(params)


def fetch_history(ex, cfg: Config, days: int) -> pd.DataFrame:
    step = tf_seconds(cfg.timeframe) * 1000
    now = ex.milliseconds()
    since, rows = now - days * 86_400_000, []
    while since < now:
        batch = ex.fetch_ohlcv(cfg.symbol, cfg.timeframe, since=since, limit=1000)
        if not batch:
            break
        rows += batch
        nxt = batch[-1][0] + step
        if nxt <= since:
            break
        since = nxt
    rows = [r for r in rows if r[0] + step <= now]  # 丢弃尚未收盘的 K 线
    if not rows:
        sys.exit("没有取到 K 线数据，请检查交易所 / 交易对 / 网络（代理）")
    return to_df(rows)


# ═══════════════════════════ 回测 ═══════════════════════════
def backtest(df: pd.DataFrame, cfg: Config):
    df = add_indicators(df, cfg).iloc[cfg.slow * 3:].reset_index(drop=True)  # 跳过指标预热期
    if len(df) < 50:
        sys.exit("数据太短，无法回测")
    bars = list(df.itertuples(index=False))
    cash, qty, entry, stop, entry_time = cfg.init_cash, 0.0, 0.0, 0.0, None
    equity, trades = [], []

    def close_pos(raw_px, t, reason):
        nonlocal cash, qty
        px = raw_px * (1 - cfg.slippage)
        cash += qty * px * (1 - cfg.fee)
        trades.append({"entry_time": entry_time, "exit_time": t, "entry": entry, "exit": px,
                       "qty": qty, "reason": reason,
                       "pnl": qty * (px * (1 - cfg.fee) - entry * (1 + cfg.fee))})
        qty = 0.0

    # sig：上一根已收盘 K 线（产生信号）；bar：当前 K 线（成交）
    for sig, bar in zip(bars, bars[1:]):
        if qty == 0 and sig.cross_up:                                   # 金叉：本根开盘买入
            px = bar.open * (1 + cfg.slippage)
            q = min(position_size(cash, px, sig.atr, cfg), cash / (px * (1 + cfg.fee)))
            if q > 0:
                cash -= q * px * (1 + cfg.fee)
                qty, entry, entry_time = q, px, bar.time
                stop = px - cfg.atr_mult * sig.atr
        elif qty > 0 and sig.cross_dn:                                  # 死叉：本根开盘卖出
            close_pos(bar.open, bar.time, "death_cross")
        if qty > 0 and bar.low <= stop:                                 # 盘中止损（跳空则按开盘价）
            close_pos(min(stop, bar.open), bar.time, "stop_loss")
        if qty > 0:                                                     # 收盘后上移移动止损
            stop = max(stop, bar.close - cfg.atr_mult * bar.atr)
        equity.append(cash + qty * bar.close)

    eq = pd.Series(equity, index=[b.time for b in bars[1:]])
    return eq, trades, df


def summarize(eq: pd.Series, trades: list, df: pd.DataFrame, cfg: Config):
    bars_per_year = 365 * 86400 / tf_seconds(cfg.timeframe)
    rets = eq.pct_change().dropna()
    total = eq.iloc[-1] / cfg.init_cash - 1
    years = len(eq) / bars_per_year
    cagr = (1 + total) ** (1 / years) - 1 if years > 0 else float("nan")
    mdd = (eq / eq.cummax() - 1).min()
    sharpe = rets.mean() / rets.std() * np.sqrt(bars_per_year) if rets.std() > 0 else float("nan")
    pnls = [t["pnl"] for t in trades]
    gain = sum(p for p in pnls if p > 0)
    loss = -sum(p for p in pnls if p < 0)
    win = sum(p > 0 for p in pnls) / len(pnls) if pnls else 0.0
    pf = gain / loss if loss > 0 else float("inf")
    hold = df["close"].iloc[-1] / df["close"].iloc[0] - 1
    print(f"""
════════ 回测结果  {cfg.exchange} {cfg.symbol} {cfg.timeframe} ════════
区间        {eq.index[0]:%Y-%m-%d} ~ {eq.index[-1]:%Y-%m-%d}
策略收益    {total:+.2%}   （年化 {cagr:+.2%}）
买入持有    {hold:+.2%}
最大回撤    {mdd:.2%}
夏普比率    {sharpe:.2f}
交易次数    {len(trades)}   胜率 {win:.1%}   利润因子 {pf:.2f}
参数        EMA {cfg.fast}/{cfg.slow}  ATR止损 {cfg.atr_mult}x  单笔风险 {cfg.risk_per_trade:.1%}
手续费 {cfg.fee:.3%}/边  滑点 {cfg.slippage:.3%}/边
════════════════════════════════════════════════════""")


# ═══════════════════════ 实时交易（模拟盘 / 实盘）═══════════════════════
def _append_csv(path, header, row):
    """给可视化面板用的记录文件：追加一行，文件不存在时先写表头"""
    new = not Path(path).exists()
    with open(path, "a", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(header)
        w.writerow(row)


class Trader:
    """实时交易引擎：模拟盘与实盘共用同一套逻辑，区别只在「成交」这一步。
    只管理自己开的仓位（qty 记录在状态文件里），不会动账户里的其他持仓。"""

    def __init__(self, cfg: Config, mode: str):
        self.cfg, self.mode = cfg, mode
        self.ex = make_exchange(cfg, authed=(mode == "live"))
        self.ex.load_markets()
        self.base, self.quote = cfg.symbol.split("/")
        self.path = Path(cfg.state_file)
        self.tag = self.path.stem.replace("state_", "", 1)   # 面板读取的文件名后缀
        self.poll, self._eq = 20, 0.0
        if self.path.exists():
            self.st = json.loads(self.path.read_text(encoding="utf-8"))
        else:
            self.st = {"cash": cfg.init_cash, "qty": 0.0, "entry": 0.0, "stop": 0.0,
                       "last_bar": 0, "day": "", "day_eq0": 0.0, "halted": False}

    # ---------- 工具 ----------
    def _save(self):
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.st, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    def _free(self, cur: str) -> float:
        return float((self.ex.fetch_balance().get(cur) or {}).get("free") or 0.0)

    def equity(self, price: float) -> float:
        cash = self.st["cash"] if self.mode == "paper" else self._free(self.quote)
        return cash + self.st["qty"] * price

    def _tradable(self, qty: float, price: float) -> bool:
        lim = self.ex.market(self.cfg.symbol).get("limits") or {}
        min_amt = (lim.get("amount") or {}).get("min") or 0
        min_cost = (lim.get("cost") or {}).get("min") or 0
        ok = qty > 0 and qty >= min_amt and qty * price >= min_cost
        if not ok:
            log.warning("下单量 %.8f 不满足交易所最小下单限制，跳过", qty)
        return ok

    def _fill(self, order: dict, price: float, qty: float):
        """取成交均价 / 数量；部分交易所创建订单时不返回，回查一次"""
        if not order.get("average") or not order.get("filled"):
            try:
                order = self.ex.fetch_order(order["id"], self.cfg.symbol)
            except Exception as e:
                log.warning("回查订单失败：%s", e)
        return (order.get("average") or price), (order.get("filled") or qty)

    def _roll_day(self, price: float):
        st, today = self.st, time.strftime("%Y-%m-%d", time.gmtime())
        eq = self._eq = self.equity(price)
        if st["day"] != today or st["day_eq0"] <= 0:
            st.update(day=today, day_eq0=eq, halted=False)
        elif not st["halted"] and eq / st["day_eq0"] - 1 <= -self.cfg.max_daily_loss:
            st["halted"] = True
            log.warning("触发当日亏损熔断（%.2f%%），今日不再开新仓", (eq / st["day_eq0"] - 1) * 100)

    # ---------- 成交 ----------
    def buy(self, price: float, atr_val: float):
        cfg, st = self.cfg, self.st
        qty = position_size(self.equity(price), price, atr_val, cfg)
        if self.mode == "paper":
            px = price * (1 + cfg.slippage)
            qty = min(qty, st["cash"] / (px * (1 + cfg.fee)))
            if qty <= 0:
                return
            st["cash"] -= qty * px * (1 + cfg.fee)
        else:
            qty = min(qty, self._free(self.quote) / (price * (1 + 2 * cfg.fee + cfg.slippage)))
            qty = float(self.ex.amount_to_precision(cfg.symbol, qty))
            if not self._tradable(qty, price):
                return
            order = self.ex.create_market_buy_order(cfg.symbol, qty)
            px, qty = self._fill(order, price, qty)
        st.update(qty=qty, entry=px, stop=px - cfg.atr_mult * atr_val)
        log.info("开仓 买入 %.6f %s @ %.4f  止损 %.4f", qty, self.base, px, st["stop"])
        self._trade("open", 1, qty, px, None, "signal")

    def sell(self, price: float, reason: str):
        cfg, st = self.cfg, self.st
        qty = st["qty"]
        if self.mode == "paper":
            px = price * (1 - cfg.slippage)
            st["cash"] += qty * px * (1 - cfg.fee)
        else:
            amt = float(self.ex.amount_to_precision(cfg.symbol, min(qty, self._free(self.base))))
            if amt <= 0:  # 交易所已无该持仓（例如被手动卖出）
                log.warning("交易所没有可卖的 %s，清空本地持仓记录", self.base)
                st.update(qty=0.0, entry=0.0, stop=0.0)
                return
            order = self.ex.create_market_sell_order(cfg.symbol, amt)
            px, qty = self._fill(order, price, amt)
        log.info("平仓[%s] 卖出 %.6f %s @ %.4f  盈亏(未含手续费) %+.2f",
                 reason, qty, self.base, px, (px - st["entry"]) * qty)
        self._trade("close", 1, qty, px, (px - st["entry"]) * qty, reason)
        st.update(qty=0.0, entry=0.0, stop=0.0)

    # ---------- 给可视化面板用的数据（写文件失败不影响交易）----------
    def _trade(self, event: str, side: int, qty: float, price: float, pnl, reason: str):
        try:
            _append_csv(f"trades_{self.tag}.csv", ["time", "event", "side", "qty", "price", "pnl", "reason"],
                        [time.strftime("%Y-%m-%d %H:%M:%S"), event, side, round(float(qty), 8),
                         round(float(price), 8), "" if pnl is None else round(float(pnl), 4), reason])
        except Exception as e:
            log.debug("写成交记录失败：%s", e)

    def _publish(self, price: float, new_bar: bool, bar_close_ms: int):
        try:
            st, c = self.st, self.cfg
            status = {"id": self.tag, "program": "quant_bot", "exchange": c.exchange, "mode": self.mode,
                      "market": "spot", "symbol": c.symbol, "timeframe": c.timeframe,
                      "updated": int(time.time() * 1000), "poll": self.poll, "price": price,
                      "equity": self._eq, "side": 1 if st["qty"] > 0 else 0, "qty": st["qty"],
                      "entry": st["entry"], "stop": st["stop"], "stop_on_exchange": False,
                      "halted": st["halted"], "foreign": False, "paused_file": Path("STOP").exists(),
                      "last_bar": st["last_bar"], "fast": c.fast, "slow": c.slow, "atr_mult": c.atr_mult,
                      "risk": c.risk_per_trade, "leverage": 1}
            tmp = Path(f"status_{self.tag}.tmp")
            tmp.write_text(json.dumps(status), encoding="utf-8")
            tmp.replace(Path(f"status_{self.tag}.json"))
            if new_bar:
                _append_csv(f"equity_{self.tag}.csv", ["ts", "equity", "price", "side"],
                            [bar_close_ms, round(self._eq, 4), price, 1 if st["qty"] > 0 else 0])
        except Exception as e:
            log.debug("写面板状态失败：%s", e)

    # ---------- 主循环 ----------
    def tick(self):
        cfg, st = self.cfg, self.st
        step = tf_seconds(cfg.timeframe) * 1000
        n = min(300, max(cfg.slow, cfg.atr_len) * 4 + 10)
        rows = self.ex.fetch_ohlcv(cfg.symbol, cfg.timeframe, limit=n)
        now = self.ex.milliseconds()
        rows = [r for r in rows if r[0] + step <= now]            # 只用已收盘 K 线
        if len(rows) < cfg.slow * 2:
            log.warning("K 线数量不足（%d），等待", len(rows))
            return
        last = add_indicators(to_df(rows), cfg).iloc[-1]
        price = float(self.ex.fetch_ticker(cfg.symbol)["last"])
        self._roll_day(price)

        if st["qty"] > 0 and price <= st["stop"]:                  # 盘中止损：每次轮询都检查
            self.sell(price, "stop_loss")

        new_bar = False
        if int(last.ts) > st["last_bar"]:                          # 出现新收盘 K 线 → 评估信号
            st["last_bar"] = int(last.ts)
            new_bar = True
            log.info("新K线 %s | 收盘 %.2f | EMA%d %.2f / EMA%d %.2f | ATR %.2f | 持仓 %.6f",
                     last.time, last.close, cfg.fast, last.ema_fast, cfg.slow, last.ema_slow,
                     last.atr, st["qty"])
            if st["qty"] > 0:
                if last.cross_dn:
                    self.sell(price, "death_cross")
                else:
                    st["stop"] = max(st["stop"], float(last.close - cfg.atr_mult * last.atr))
            elif last.cross_up:
                if st["halted"] or Path("STOP").exists():
                    log.info("熔断 / 急停中，忽略开仓信号")
                else:
                    self.buy(price, float(last.atr))
        self._publish(price, new_bar, int(last.ts) + step)
        self._save()

    def run(self, poll: int = 20):
        log.info("启动 %s %s %s | 模式=%s | 状态文件=%s",
                 self.cfg.exchange, self.cfg.symbol, self.cfg.timeframe, self.mode, self.path)
        self.poll = poll
        wait = poll
        while True:
            try:
                self.tick()
                wait = poll
            except Exception as e:
                log.error("轮询出错，稍后重试：\n%s", explain_error(e))
                log.debug("详细堆栈", exc_info=True)
                wait = min(wait * 2, 300)                          # 出错指数退避，最长 5 分钟
            time.sleep(wait)


# ═══════════════════════════ 入口 ═══════════════════════════
def main():
    ap = argparse.ArgumentParser(description="量化自动交易程序（回测 / 模拟盘 / 实盘）")
    ap.add_argument("--mode", choices=["backtest", "paper", "live"], default="backtest")
    ap.add_argument("--exchange", default="binance", help="ccxt 交易所 id：binance / okx / bybit ...")
    ap.add_argument("--symbol", default="BTC/USDT", help="现货交易对")
    ap.add_argument("--timeframe", default="1h", help="K 线周期：15m / 1h / 4h / 1d ...")
    ap.add_argument("--days", type=int, default=365, help="回测天数")
    ap.add_argument("--csv", help="回测用本地 CSV（列 ts,open,high,low,close,volume；ts 为毫秒）")
    ap.add_argument("--fast", type=int, default=20, help="快线 EMA 周期")
    ap.add_argument("--slow", type=int, default=60, help="慢线 EMA 周期")
    ap.add_argument("--atr-mult", type=float, default=3.0, help="ATR 止损倍数")
    ap.add_argument("--risk", type=float, default=0.01, help="单笔风险占权益比例，0.01 = 1%%")
    ap.add_argument("--max-daily-loss", type=float, default=0.03, help="单日亏损熔断比例")
    ap.add_argument("--cash", type=float, default=10000.0, help="回测 / 模拟盘初始资金")
    ap.add_argument("--poll", type=int, default=20, help="实时轮询间隔（秒）")
    ap.add_argument("--yes", action="store_true", help="跳过实盘二次确认")
    a = ap.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                        handlers=[logging.StreamHandler(), logging.FileHandler("quant.log", encoding="utf-8")])
    cfg = Config(exchange=a.exchange, symbol=a.symbol, timeframe=a.timeframe,
                 fast=a.fast, slow=a.slow, atr_mult=a.atr_mult,
                 risk_per_trade=a.risk, max_daily_loss=a.max_daily_loss, init_cash=a.cash,
                 state_file=f"state_{a.exchange}_{a.symbol.replace('/', '-')}_{a.mode}.json")
    if cfg.fast >= cfg.slow:
        sys.exit("--fast 必须小于 --slow")
    if not 0 < cfg.risk_per_trade <= 0.05:
        sys.exit("--risk 请设在 (0, 0.05] 之间")

    if a.mode == "backtest":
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
        pd.DataFrame(trades).to_csv("backtest_trades.csv", index=False)
        print("逐笔交易已保存：backtest_trades.csv")
        return

    if cfg.symbol.count("/") != 1 or ":" in cfg.symbol:
        sys.exit("本框架仅支持现货交易对，例如 BTC/USDT")
    if a.mode == "live" and not a.yes:
        if input("即将使用真实资金下单，输入 YES 确认：").strip() != "YES":
            sys.exit("已取消")
    try:
        trader = Trader(cfg, a.mode)
    except Exception as e:
        sys.exit("启动失败：\n" + explain_error(e))
    try:
        trader.run(a.poll)
    except KeyboardInterrupt:
        log.info("已手动停止；持仓状态保存在 %s，下次启动会继续接管", cfg.state_file)


if __name__ == "__main__":
    main()
