# -*- coding: utf-8 -*-
"""
可视化面板（本地网页）
  · 监控总览：自动交易程序的账户权益曲线、仓位、止损价、成交记录
  · 回测：权益曲线 / 买卖点 / 回撤图表
  · A 股：持仓与资金、明日订单清单、记录成交
  · 日志
只在本机 127.0.0.1 运行，不对外开放。用 START.bat 的菜单 D 或双击 DASHBOARD.bat 打开。
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import traceback
import webbrowser
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

VERSION = "v1.1.1"
ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "app"
WORK = ROOT / "work"
SAMPLE = ROOT / "sample_data"
CONFIG = ROOT / "config.txt"
WORK.mkdir(exist_ok=True)
sys.path.insert(0, str(APP))

TOKEN = secrets.token_urlsafe(16)          # 页面和接口之间的口令，别的网站拿不到
TAG_RE = re.compile(r"^[A-Za-z0-9_.\-]+$")
CODE_LIST_RE = re.compile(r"^[0-9A-Za-z.,\s]{1,80}$")
CODE_RE = re.compile(r"^[0-9A-Za-z.]{1,12}$")


# ═══════════════════════ 小工具 ═══════════════════════
def jsonable(o):
    if isinstance(o, dict):
        return {str(k): jsonable(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [jsonable(v) for v in o]
    if o is None or isinstance(o, (bool, str, int)):
        return o
    if isinstance(o, float):
        return o if math.isfinite(o) else None
    if hasattr(o, "item"):                 # numpy 数字
        try:
            return jsonable(o.item())
        except Exception:
            pass
    if hasattr(o, "isoformat"):
        return o.isoformat()
    return str(o)


def read_config() -> dict:
    cfg = {}
    if CONFIG.exists():
        for line in CONFIG.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                cfg[k.strip()] = v.strip().strip('"').strip("'")
    return cfg


def apply_proxy_env():
    p = read_config().get("PROXY_URL")
    if p:
        os.environ["PROXY_URL"] = p


def num(req: dict, key: str, default, lo, hi, name: str = ""):
    try:
        v = float(req.get(key, default))
    except (TypeError, ValueError):
        raise ValueError(f"「{name or key}」不是数字")
    if not math.isfinite(v) or v < lo or v > hi:
        raise ValueError(f"「{name or key}」要在 {lo:g} ~ {hi:g} 之间")
    return v


def ts_ms(x) -> int:
    import pandas as pd
    return int(pd.Timestamp(x).value // 1_000_000)   # 带时区的按 UTC，不带时区的当作 UTC 日期


def decimate(ts, vs, buckets: int = 600):
    """点太多时按桶保留最高点和最低点，曲线形状和极值都不丢"""
    import numpy as np
    n = len(ts)
    if n <= buckets * 2:
        return [[int(t), float(v)] for t, v in zip(ts, vs)]
    a = np.asarray(vs, dtype=float)
    out = []
    edges = np.linspace(0, n, buckets + 1).astype(int)
    for lo, hi in zip(edges[:-1], edges[1:]):
        if hi <= lo:
            continue
        seg = a[lo:hi]
        for i in sorted({lo + int(seg.argmin()), lo + int(seg.argmax())}):
            out.append([int(ts[i]), float(a[i])])
    if out[0][0] != ts[0]:
        out.insert(0, [int(ts[0]), float(a[0])])
    if out[-1][0] != ts[-1]:
        out.append([int(ts[-1]), float(a[-1])])
    return out


# ═══════════════════════ 回测 ═══════════════════════
def make_stats(eq, trades, close, init: float, bpy: float, shorts: bool) -> dict:
    import numpy as np
    v = eq.to_numpy(dtype=float)
    rets = np.diff(v) / v[:-1]
    total = float(v[-1] / init - 1)
    years = len(v) / bpy
    cagr = float((1 + total) ** (1 / years) - 1) if years > 0 and total > -1 else (-1.0 if total <= -1 else None)
    mdd = float((v / np.maximum.accumulate(v) - 1).min())
    sd = float(rets.std(ddof=1)) if len(rets) > 1 else 0.0
    sharpe = float(rets.mean() / sd * math.sqrt(bpy)) if sd > 0 else None
    pnls = [t["pnl"] for t in trades]
    gain, loss = sum(p for p in pnls if p > 0), -sum(p for p in pnls if p < 0)
    longs = sum(1 for t in trades if t.get("side", "long") == "long")
    return {"total": total, "cagr": cagr, "mdd": mdd, "sharpe": sharpe, "n_trades": len(trades),
            "win": (sum(p > 0 for p in pnls) / len(pnls)) if pnls else 0.0,
            "pf": (gain / loss) if loss > 0 else None, "pf_inf": bool(loss == 0 and gain > 0),
            "hold": float(close[-1] / close[0] - 1), "final": float(v[-1]),
            "long_n": longs if shorts else None, "short_n": (len(trades) - longs) if shorts else None}


def pack(label, eq, trades, d, tcol, init, bpy, daily, shorts) -> dict:
    import numpy as np
    times = [ts_ms(t) for t in d[tcol]]
    close = d["close"].to_numpy(dtype=float)
    eq_t, v = times[1:], eq.to_numpy(dtype=float)
    dd = v / np.maximum.accumulate(v) - 1
    tr = []
    for t in trades:
        tr.append({"t0": ts_ms(t.get("entry_time", t.get("entry_date"))), "p0": t["entry"],
                   "t1": ts_ms(t.get("exit_time", t.get("exit_date"))), "p1": t["exit"],
                   "side": -1 if t.get("side") == "short" else 1, "qty": t.get("qty", t.get("shares")),
                   "pnl": t["pnl"], "reason": t["reason"]})
    return {"label": label, "daily": daily, "stats": make_stats(eq, trades, close, init, bpy, shorts),
            "equity": decimate(eq_t, v), "bench": decimate(eq_t, init * close[1:] / close[0]),
            "drawdown": decimate(eq_t, dd), "price": decimate(eq_t, close[1:]), "trades": tr}


def run_backtest(req: dict) -> dict:
    import pandas as pd
    t_start = time.time()
    a = req.get("kind") == "ashare"
    online = req.get("source") == "online"
    init = num(req, "cash", 100000 if a else 10000, 100, 1e9, "初始资金")
    fast = int(num(req, "fast", 10 if a else 20, 2, 500, "快线周期"))
    slow = int(num(req, "slow", 30 if a else 60, 3, 1000, "慢线周期"))
    if fast >= slow:
        raise ValueError("快线周期必须小于慢线周期")
    atr_mult = num(req, "atr_mult", 2.5 if a else 3.0, 0.5, 10, "ATR 止损倍数")
    risk = num(req, "risk", 1.0, 0.1, 5, "单笔风险") / 100
    results = []
    if not a:
        import binance_bot as bb
        market = req.get("market", "spot")
        if market not in ("spot", "futures"):
            raise ValueError("市场只能是现货或合约")
        symbol = str(req.get("symbol", "BTC/USDT")).strip().upper().replace("-", "/")
        if not re.match(r"^[A-Z0-9]{2,15}/[A-Z0-9]{2,10}$", symbol):
            raise ValueError("交易对格式应为 BTC/USDT")
        tf = str(req.get("timeframe", "1h"))
        if tf not in ("1m", "5m", "15m", "30m", "1h", "2h", "4h", "1d"):
            raise ValueError("不支持这个 K 线周期")
        cfg = bb.Config(market=market, symbol=symbol, timeframe=tf, fast=fast, slow=slow, atr_mult=atr_mult,
                        risk=risk, leverage=int(num(req, "leverage", 2, 1, 10, "杠杆")), init_cash=init)
        if online:
            days = int(num(req, "days", 365, 7, 3000, "回测天数"))
            if days * 86400 / bb.tf_seconds(tf) > 120000:
                raise ValueError("数据量太大（超过 12 万根 K 线），请缩短天数或换大一点的周期")
            apply_proxy_env()
            df = bb.fetch_history(bb.make_exchange(cfg), cfg, days)
        else:
            cfg.timeframe = "1h"
            df = bb.to_df(pd.read_csv(SAMPLE / "crypto_sample_1h.csv"))
        eq, trades, d = bb.backtest(df, cfg)
        label = f"币安{'合约' if cfg.is_fut else '现货'} {symbol} {cfg.timeframe}"
        results.append(pack(label, eq, trades, d, "time", init, 365 * 86400 / bb.tf_seconds(cfg.timeframe),
                            cfg.timeframe == "1d", cfg.is_fut))
    else:
        import ashare_quant as aq
        codes = aq.split_codes(str(req.get("codes", "")))[:6]
        if not codes:
            raise ValueError("请输入股票代码")
        cfg = aq.Config(fast=fast, slow=slow, atr_mult=atr_mult, risk=risk,
                        max_pos=num(req, "max_pos", 30, 5, 100, "单只仓位上限") / 100, init_cash=init,
                        data_dir="" if online else str(SAMPLE / "ashare"))
        now = datetime.now()
        years = num(req, "years", 3, 0.5, 10, "回测年数")
        start = (now - timedelta(days=int(years * 365) + 150)).strftime("%Y%m%d")
        end = now.strftime("%Y%m%d")
        for code in codes:
            eq, trades, d = aq.backtest(code, aq.load_daily(code, cfg, start, end), cfg)
            results.append(pack(code, eq, trades, d, "date", init, 244, True, False))
    return {"results": results, "seconds": time.time() - t_start}


# ═══════════════════════ 监控数据（读 work 文件夹） ═══════════════════════
def read_rows(path: Path) -> list:
    if not path.exists():
        return []
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def list_status() -> list:
    bots = []
    for p in WORK.glob("status_*.json"):
        try:
            s = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if TAG_RE.match(str(s.get("id", ""))):
            bots.append(s)
    bots.sort(key=lambda s: -s.get("updated", 0))
    return bots


def overview() -> dict:
    a = None
    pf = WORK / "portfolio.json"
    if pf.exists():
        try:
            p = json.loads(pf.read_text(encoding="utf-8"))
            files = sorted(WORK.glob("orders_*.csv"))
            a = {"cash": p.get("cash"), "positions": len(p.get("positions", {})),
                 "orders_file": files[-1].name if files else None}
        except Exception:
            a = None
    return {"bots": list_status(), "paused": (WORK / "STOP").exists(), "ashare": a}


def series_for(tag: str) -> dict:
    if not TAG_RE.match(tag):
        raise ValueError("参数不对")
    eq = []
    for r in read_rows(WORK / f"equity_{tag}.csv")[-5000:]:
        try:
            eq.append([int(float(r["ts"])), float(r["equity"]), float(r["price"]), int(float(r["side"]))])
        except Exception:
            continue
    return {"equity": eq, "trades": read_rows(WORK / f"trades_{tag}.csv")[-300:]}


def read_logs(name: str, n: int) -> dict:
    paths = list(WORK.glob("*.log"))
    files = sorted(p.name for p in paths)
    if name not in files:
        name = max(paths, key=lambda p: p.stat().st_mtime).name if paths else ""
    lines = []
    if name:
        p = WORK / name
        size = p.stat().st_size
        with open(p, "rb") as f:
            if size > 400_000:
                f.seek(size - 400_000)
            lines = f.read().decode("utf-8", errors="replace").splitlines()[-n:]
    return {"files": files, "file": name, "lines": lines}


def set_pause(on: bool) -> bool:
    p = WORK / "STOP"
    if on:
        p.write_text("pause\n", encoding="utf-8")
    elif p.exists():
        p.unlink()
    return p.exists()


# ═══════════════════════ A 股 ═══════════════════════
def ashare_state() -> dict:
    pf, orders, fname = None, [], None
    p = WORK / "portfolio.json"
    if p.exists():
        try:
            pf = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pf = None
    files = sorted(WORK.glob("orders_*.csv"))
    if files:
        fname = files[-1].name
        orders = read_rows(files[-1])
    return {"portfolio": pf, "orders": orders, "orders_file": fname}


def run_cli(args: list, timeout: int = 300):
    cmd = [sys.executable, str(APP / "ashare_quant.py")] + [str(a) for a in args]
    env = dict(os.environ, PYTHONUTF8="1")
    r = subprocess.run(cmd, cwd=str(WORK), env=env, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout)
    return r.returncode, (r.stdout + r.stderr).strip()


def ashare_signal(req: dict) -> dict:
    codes = str(req.get("codes", "")).strip()
    if not CODE_LIST_RE.match(codes):
        raise ValueError("股票代码格式不对（用逗号分隔，例如 600519,000001）")
    args = ["signal", "--codes", codes]
    if req.get("source") == "sample":
        args += ["--data-dir", str(SAMPLE / "ashare")]
    if not (WORK / "portfolio.json").exists():
        args += ["--cash", num(req, "cash", 100000, 1000, 1e10, "可用资金")]
    code, out = run_cli(args)
    if code != 0:
        raise ValueError(out or "生成失败")
    return {"output": out}


def ashare_fill(req: dict) -> dict:
    code = str(req.get("code", "")).strip()
    if not CODE_RE.match(code):
        raise ValueError("股票代码格式不对")
    side = req.get("side")
    if side not in ("buy", "sell"):
        raise ValueError("方向只能是买入或卖出")
    args = ["fill", "--code", code, "--side", side, "--shares", int(num(req, "shares", 0, 1, 1e9, "成交股数")),
            "--price", num(req, "price", 0, 0.01, 1e7, "成交价")]
    stop = num(req, "stop", 0, 0, 1e7, "止损价")
    if side == "buy" and stop > 0:
        args += ["--stop", stop]
    if not (WORK / "portfolio.json").exists():
        args += ["--cash", num(req, "cash", 100000, 1000, 1e10, "可用资金")]
    rc, out = run_cli(args)
    if rc != 0:
        raise ValueError(out or "记录失败")
    return {"output": out}


# ═══════════════════════ 网页服务 ═══════════════════════
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    allowed_hosts: set = set()
    html: str = ""

    def log_message(self, fmt, *args):      # 不在黑窗口里刷屏
        pass

    def _send(self, code: int, data, ctype: str = "application/json; charset=utf-8"):
        body = data if isinstance(data, bytes) else data.encode("utf-8")
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj, code: int = 200):
        self._send(code, json.dumps(jsonable(obj), ensure_ascii=False))

    def _allowed(self, api: bool) -> bool:
        if (self.headers.get("Host") or "").lower() not in self.allowed_hosts:   # 防 DNS 重绑定
            self._json({"error": "forbidden"}, 403)
            return False
        if api:
            if self.headers.get("X-Token") != TOKEN:
                self._json({"error": "forbidden"}, 403)
                return False
            origin = self.headers.get("Origin")
            if origin and urlparse(origin).netloc.lower() not in self.allowed_hosts:
                self._json({"error": "forbidden"}, 403)
                return False
        return True

    def _run(self, fn):
        try:
            self._json(fn())
        except SystemExit as e:             # 程序里用 sys.exit("提示") 报的错
            self._json({"error": str(e.code)}, 400)
        except ValueError as e:
            self._json({"error": str(e)}, 400)
        except Exception as e:
            traceback.print_exc()
            try:
                from binance_bot import explain_error      # 把英文报错翻译成人话
                msg = explain_error(e)
            except Exception:
                msg = f"{type(e).__name__}: {e}"
            self._json({"error": msg}, 500)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path in ("/", "/index.html"):
            if self._allowed(False):
                self._send(200, self.html, "text/html; charset=utf-8")
            return
        if u.path == "/favicon.ico":
            self._send(204, b"", "image/x-icon")
            return
        if not self._allowed(True):
            return
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        if u.path == "/api/overview":
            self._run(overview)
        elif u.path == "/api/series":
            self._run(lambda: series_for(q.get("id", "")))
        elif u.path == "/api/logs":
            self._run(lambda: read_logs(q.get("file", ""), max(20, min(int(q.get("n", 300) or 300), 1000))))
        elif u.path == "/api/ashare":
            self._run(ashare_state)
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        u = urlparse(self.path)
        if not self._allowed(True):
            return
        try:
            n = int(self.headers.get("Content-Length") or 0)
            req = json.loads(self.rfile.read(min(n, 1_000_000)) or b"{}")
            if not isinstance(req, dict):
                raise ValueError("bad body")
        except Exception:
            self._json({"error": "请求格式不对"}, 400)
            return
        if u.path == "/api/pause":
            self._run(lambda: {"paused": set_pause(bool(req.get("on")))})
        elif u.path == "/api/backtest":
            self._run(lambda: run_backtest(req))
        elif u.path == "/api/ashare/signal":
            self._run(lambda: ashare_signal(req))
        elif u.path == "/api/ashare/fill":
            self._run(lambda: ashare_fill(req))
        else:
            self._json({"error": "not found"}, 404)


def main() -> int:
    ap = argparse.ArgumentParser(description="量化交易面板（本机网页）")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    a = ap.parse_args()
    if os.name == "nt":                      # 新弹出的黑窗口默认不是 UTF-8，先切换，中文才不会乱码
        try:
            import ctypes
            ctypes.windll.kernel32.SetConsoleOutputCP(65001)
        except Exception:
            pass
    Handler.html = (APP / "dashboard.html").read_text(encoding="utf-8").replace("__TOKEN__", TOKEN).replace("__VERSION__", VERSION)
    srv, port = None, a.port
    for port in range(a.port, a.port + 20):
        Handler.allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
            break
        except OSError:
            continue
    if srv is None:
        print("找不到可用的端口（8765~8784 都被占用了），请关掉其他面板窗口再试。")
        return 1
    srv.daemon_threads = True
    url = f"http://127.0.0.1:{port}/"
    print("=" * 56)
    print(f" 量化交易面板 {VERSION} 已启动：{url}")
    print(" 浏览器会自动打开；没打开的话，把上面的地址复制到浏览器里。")
    print(" 关闭这个窗口（或按 Ctrl+C）即可停止面板。")
    print("=" * 56, flush=True)
    if not a.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n面板已停止。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
