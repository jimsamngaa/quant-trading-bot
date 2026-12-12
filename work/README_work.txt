这个文件夹用来存放所有运行结果：
  · backtest_trades*.csv   回测的逐笔交易明细（可用 Excel 打开）
  · orders_日期.csv         A 股「明日订单清单」
  · portfolio.json         A 股持仓与资金记录（由主菜单 8 维护）
  · state_*.json           自动交易程序的状态记录（持仓、止损价等），请不要手动修改
  · *.log                  运行日志
  · status_*.json / equity_*.csv / trades_*.csv
                           自动交易程序写给「可视化面板」看的状态、权益和成交记录
  · STOP                   这个文件存在时，程序不会再开新仓（主菜单 S 会创建 / 删除它）
