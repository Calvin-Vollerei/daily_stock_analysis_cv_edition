# -*- coding: utf-8 -*-
"""Curated display names for portfolio instruments that have no quote name.

The holdings table used to show bare symbols, which is unreadable for bank
wealth-management products, gold deposits and mutual funds. This module keeps
the small, human-verified name map that ships with the application; the
service in :mod:`src.services.portfolio_names` layers the runtime cache and the
online lookup on top of it.

Provenance of every entry (do not invent names here):

* ``GOLD_ICBC``: ICBC "如意金积存" deposit, see the ICBC gold sync script that
  writes ``stock_daily`` rows for this symbol.
* ``WMP_*``: names come from the bank sync registries that imported the
  positions (Hangzhou Bank / ICBC / Huaxia wealth product catalogs were read by
  those sync scripts; the full names below are the registry product titles).
* Six-digit fund/ETF codes: verified against the Eastmoney fund pages
  (``fund.eastmoney.com/pingzhongdata/<code>.js`` -> ``fS_name``) on
  2026-12-08. They match the names the look-through report already carries.
* US tickers: the bootstrap names currently needed by the look-through card,
  read from the Tencent quote feed (``qt.gtimg.cn``) on 2026-12-08. The
  runtime cache and the explicit refresh path take over when baskets change.

Anything that is not listed here is resolved at refresh time and cached; when
no source can answer, callers stay with the raw symbol instead of a guess.
"""

from __future__ import annotations

#: ``symbol -> {"name": str, "source": str}``
#: ``source`` is the provenance label surfaced in diagnostics/verification.
CURATED_INSTRUMENT_NAMES: dict[str, dict[str, str]] = {
    # --- Gold deposit -----------------------------------------------------
    "GOLD_ICBC": {"name": "如意金积存", "source": "icbc-gold-sync"},
    # --- Bank wealth-management products ---------------------------------
    "WMP_23713A": {
        "name": "高盛工银理财·盛景每日开放固定收益类美元理财产品1期",
        "source": "icbc-wmp-sync",
    },
    "WMP_23GS8689": {
        "name": "工银理财·天天鑫全球添益固收QDII美元",
        "source": "icbc-wmp-sync",
    },
    "WMP_HZ2301": {
        "name": "杭银理财幸福99美满固收(QDII)7天持有期美元理财",
        "source": "hzbank-wmp-sync",
    },
    "WMP_HZ2401": {
        "name": "幸福99美满固收（稳盈）日开美元理财",
        "source": "hzbank-wmp-sync",
    },
    "WMP_HZ2002": {
        "name": "杭银理财幸福99半年添益2002期理财",
        "source": "hzbank-wmp-sync",
    },
    "WMP_HZ2014": {
        "name": "杭银理财幸福99半年添益2014期理财",
        "source": "hzbank-wmp-sync",
    },
    "WMP_HY2409": {
        "name": "幸福99鸿益(全球多资产)180天持有期理财",
        "source": "hzbank-wmp-sync",
    },
    "WMP_HX87001": {
        "name": "华夏理财固收增强周期180天A款（指增+科技）A",
        "source": "huaxia-wmp-sync",
    },
    # --- Funds / ETFs -----------------------------------------------------
    "510300": {"name": "沪深300ETF华泰柏瑞", "source": "eastmoney-fund-page"},
    "513300": {"name": "纳斯达克ETF华夏", "source": "eastmoney-fund-page"},
    "513400": {"name": "道琼斯ETF鹏华", "source": "eastmoney-fund-page"},
    "513500": {"name": "标普500ETF博时", "source": "eastmoney-fund-page"},
    "004043": {"name": "华夏鼎茂债券C", "source": "eastmoney-fund-page"},
    "011062": {"name": "广发中债7-10年国开债指数E", "source": "eastmoney-fund-page"},
    "012349": {"name": "天弘恒生科技ETF联接C", "source": "eastmoney-fund-page"},
    "019305": {"name": "摩根标普500指数(QDII)人民币C", "source": "eastmoney-fund-page"},
    "519945": {"name": "长信富安纯债180天持有债券A", "source": "eastmoney-fund-page"},
    # --- US tickers used by the current look-through basket ---------------
    "AAPL": {"name": "苹果", "source": "tencent-quote"},
    "NVDA": {"name": "英伟达", "source": "tencent-quote"},
    "MSFT": {"name": "微软", "source": "tencent-quote"},
    "AMZN": {"name": "亚马逊", "source": "tencent-quote"},
    "GOOGL": {"name": "谷歌-A", "source": "tencent-quote"},
    "GOOG": {"name": "谷歌-C", "source": "tencent-quote"},
    "GS": {"name": "高盛", "source": "tencent-quote"},
    "META": {"name": "Meta Platforms", "source": "tencent-quote"},
    "AVGO": {"name": "博通", "source": "tencent-quote"},
    "MU": {"name": "美光科技", "source": "tencent-quote"},
    "AMGN": {"name": "安进", "source": "tencent-quote"},
    "TSLA": {"name": "特斯拉", "source": "tencent-quote"},
    "CAT": {"name": "卡特彼勒", "source": "tencent-quote"},
    "AMD": {"name": "超威半导体", "source": "tencent-quote"},
    "V": {"name": "Visa", "source": "tencent-quote"},
    "TRV": {"name": "旅行者财产险集团", "source": "tencent-quote"},
    "WMT": {"name": "沃尔玛", "source": "tencent-quote"},
    "SHW": {"name": "宣伟公司", "source": "tencent-quote"},
    "UNH": {"name": "联合健康", "source": "tencent-quote"},
    "HD": {"name": "家得宝", "source": "tencent-quote"},
    "JPM": {"name": "摩根大通", "source": "tencent-quote"},
    "AXP": {"name": "美国运通", "source": "tencent-quote"},
    "CSCO": {"name": "思科", "source": "tencent-quote"},
    "MCD": {"name": "麦当劳", "source": "tencent-quote"},
    "IBM": {"name": "IBM", "source": "tencent-quote"},
    "JNJ": {"name": "强生", "source": "tencent-quote"},
    "HON": {"name": "霍尼韦尔", "source": "tencent-quote"},
    "CVX": {"name": "雪佛龙", "source": "tencent-quote"},
    "COST": {"name": "好市多", "source": "tencent-quote"},
    "MMM": {"name": "3M Company", "source": "tencent-quote"},
    "CRM": {"name": "赛富时", "source": "tencent-quote"},
    "PG": {"name": "宝洁", "source": "tencent-quote"},
    "PLTR": {"name": "Palantir", "source": "tencent-quote"},
    "BA": {"name": "波音", "source": "tencent-quote"},
    "PANW": {"name": "派拓网络", "source": "tencent-quote"},
    "MRK": {"name": "默沙东", "source": "tencent-quote"},
    "DIS": {"name": "迪士尼", "source": "tencent-quote"},
    "INTC": {"name": "英特尔", "source": "tencent-quote"},
    "TXN": {"name": "德州仪器", "source": "tencent-quote"},
}
