#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把 append-only 歷史檔 build 成前端吃的 data/site.json（與 file:// 用的 site.js）。

前端只讀這一支檔案。裡面放的是「全部歷史」而不是只有視窗內的資料，因為：
  * 區間切換（20 / 60 / 120 / 全部）要能立刻切，不該再回頭載檔案；
  * MA20 需要視窗開始日之前的收盤價，放全部歷史就自然有暖身資料，
    不必再額外維護一份 warmup。
一年約 240 個交易日、三檔股票，檔案量級是幾百 KB，載入成本可以接受。

結算日（台指期）預設取每月第三個星期三；那天不是交易日就順延到下一個交易日。
要手動指定某個月就寫進 config.json 的 settlementOverrides，例如 {"2026-08": "2026/08/19"}。
"""

import argparse
import datetime as dt
import errno
import json
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import store  # noqa: E402

CONFIG = os.path.join(HERE, "config.json")
SITE_JSON = os.path.join(store.DATA, "site.json")
SITE_JS = os.path.join(store.DATA, "site.js")


def load_config():
    with open(CONFIG, encoding="utf-8") as f:
        return json.load(f)


def third_wednesday(year, month):
    d = dt.date(year, month, 1)
    # weekday(): 週一=0 … 週三=2
    first_wed = d + dt.timedelta(days=(2 - d.weekday()) % 7)
    return first_wed + dt.timedelta(days=14)


def settlements(dates, overrides):
    """dates 是升序的交易日字串（YYYY/MM/DD）。"""
    if not dates:
        return []
    have = set(dates)
    months = sorted({(int(d[:4]), int(d[5:7])) for d in dates})
    out = []
    for y, m in months:
        key = "%04d-%02d" % (y, m)
        if key in overrides:
            out.append(overrides[key])
            continue
        target = third_wednesday(y, m)
        s = target.strftime("%Y/%m/%d")
        if s not in have:
            # 第三個星期三放假 → 順延到之後第一個交易日
            later = [d for d in dates if d > s]
            if not later:
                continue
            s = later[0]
        if s in have:
            out.append(s)
    return sorted(set(out))


def _write_atomic(path, write_fn):
    """先寫暫存檔再 os.replace，和 store.py 的歷史檔同一套作法。

    原本這裡是直接 open(path, "w")，而那會先把舊檔清成 0 再開始寫。
    中途失敗的話（磁碟滿了、Ctrl-C、程式爆掉）就會留下一個寫到一半的 site.json，
    網頁打開是空白或 JSON 解析錯誤，而原本好好的那份已經沒了。
    2026/12 真的踩到一次：磁碟滿了，剛好是 open() 本身就失敗才逃過一劫。

    暫存檔寫在同一個目錄，os.replace 才會是同一個檔案系統上的原子操作。
    失敗時暫存檔會被清掉，舊的 site.json 一個位元組都不會動。
    """
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            write_fn(f)
            f.flush()
            os.fsync(f.fileno())        # 確定真的落地，不然 replace 之後才失敗更糟
        # mkstemp 開出來是 0600，直接 replace 會把原本 0644 的檔案權限改掉
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException as e:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        if isinstance(e, OSError) and e.errno == errno.ENOSPC:
            raise SystemExit(
                "磁碟空間不足，寫不出 %s。\n"
                "       原本那份沒有被動到（先寫暫存檔再置換），網頁還是好的。\n"
                "       清出空間之後再跑一次 python3 build_site.py 就好。"
                % os.path.basename(path))
        raise


def build(quiet=False):
    cfg = load_config()
    chips = store.read_chips()
    prices = store.read_prices()

    if not chips:
        raise SystemExit("data/history/chips.csv 是空的，沒有東西可以 build")
    if not prices:
        raise SystemExit("data/history/prices.csv 是空的，沒有東西可以 build")

    names = {s["code"]: s["name"] for s in cfg["stocks"]}
    codes = [s["code"] for s in cfg["stocks"]]

    by_code = {c: [] for c in codes}
    for r in prices:
        if r["code"] not in by_code:
            continue          # 歷史檔裡有但 config 已經拿掉的股票，略過
        valid = None not in (r["open"], r["high"], r["low"], r["close"])
        by_code[r["code"]].append({
            "date": r["date"],
            "open": r["open"], "high": r["high"], "low": r["low"], "close": r["close"],
            "change": r["change"], "volume": r["volume"],
            "valid": valid,
        })

    chip_dates = [c["date"] for c in chips]

    # 五票各自的基準點（投 +1 / -1 的分界）。來源是 config.json 的 baselineDate，
    # 這裡把它解析成那一天的實際剩餘口數再送給前端。
    #
    # 為什麼存成「日期 + 解析後的數字」兩份：
    #   * 數字是前端真正要用的，不該讓它自己再去翻歷史；
    #   * 日期要留著，因為畫面上要寫「基準來自哪一天」，而且「重設為預設」
    #     這個動作需要一個明確的目標。
    #
    # 日期不在歷史裡就直接失敗，不要退回別的日期。基準點會改變每一天的投票結果，
    # 悄悄用錯一天的話畫面上完全看不出來——那是這裡最糟的失敗方式。
    base_date = cfg.get("baselineDate")
    if not base_date:
        raise SystemExit("config.json 少了 baselineDate——五票的基準點沒有來源")
    base_row = None
    for c in chips:
        if c["date"] == base_date:
            base_row = c
            break
    if base_row is None:
        raise SystemExit(
            "config.json 的 baselineDate 是 %s，但 chips.csv 裡沒有這一天"
            "（歷史是 %s ~ %s，而且只有交易日）——"
            "請改成一個有資料的交易日，沒有退回其他日期這種事"
            % (base_date, chip_dates[0], chip_dates[-1]))
    baselines = {}
    for col in store.CHIP_COLS[1:]:
        v = base_row[col]
        if v is None:
            raise SystemExit(
                "baselineDate %s 的 %s 是空的（近月欄位要先跑 backfill_large.py 補）"
                "——基準點不可以用 0 代替" % (base_date, col))
        baselines[col] = v

    # 「滿分口數」：剩餘口數·類比模式把偏離映成 −1~+1 時的尺度。
    # 預設取全部歷史 |偏離基準| 的第 N 百分位（預設 90），也就是
    # 「平常最大的那種偏離就給 0.90 分」。前端可以再改。
    #
    # 為什麼不在前端算：它要掃全部歷史，而且會隨著使用者調基準而跳動——
    # 基準和尺度同時在動的話，分數為什麼變了會很難講清楚。
    # 這裡算一次、釘在 site.json，之後只有使用者自己改。
    q = cfg.get("fullScaleQuantile", 90)
    if not (0 < q < 100):
        raise SystemExit("config.json 的 fullScaleQuantile 要在 0~100 之間，實得 %r" % q)
    full_scales = {}
    for col in store.CHIP_COLS[1:]:
        devs = sorted(abs(c[col] - baselines[col]) for c in chips
                      if c[col] is not None)
        if not devs:
            raise SystemExit("%s 整欄都是空的，算不出滿分口數" % col)
        i = (len(devs) - 1) * q / 100.0
        lo, hi = int(i), min(int(i) + 1, len(devs) - 1)
        v = devs[lo] + (devs[hi] - devs[lo]) * (i - lo)
        # 整欄都等於基準時 p90 會是 0，那樣分母是 0 整票就廢掉了。
        # 真的發生代表資料有問題，直接吵出來，不要默默給一個 1。
        if v <= 0:
            raise SystemExit(
                "%s 的 |偏離基準| 第 %s 百分位是 0（整段歷史幾乎都等於基準 %s）"
                "——滿分口數不能是 0，請檢查 baselineDate 或改 fullScaleQuantile"
                % (col, q, format(baselines[col], ",")))
        full_scales[col] = int(round(v))

    # 五票的權重。兩組：
    #   level  給「剩餘口數」「剩餘口數·類比」，以及「加權」的水位半邊
    #   flow   給「今日操作」，以及「加權」的操作半邊
    # 權重不分十大的兩種口徑——它講的是「這一票有多重要」，和單位無關。
    #
    # 總分會正規化回 −5~+5（加權和 ÷ 權重和 × 5），所以權重和不必剛好是 5，
    # 但不能全是 0：那樣分母會是 0，整個模式會變成 NaN 而且畫面上只會看到空白。
    vote_keys = ["foreign_fut", "top10_trader", "top10_specific",
                 "foreign_opt", "dealer_opt"]
    raw_w = cfg.get("weights") or {}
    weights = {}
    for grp in ("level", "flow"):
        g = raw_w.get(grp)
        if not isinstance(g, dict):
            raise SystemExit("config.json 的 weights 少了「%s」那一組" % grp)
        missing = [k for k in vote_keys if k not in g]
        if missing:
            raise SystemExit("config.json 的 weights.%s 少了 %s" % (grp, missing))
        extra = [k for k in g if k not in vote_keys]
        if extra:
            raise SystemExit("config.json 的 weights.%s 有不認得的欄位 %s" % (grp, extra))
        vals = {}
        for k in vote_keys:
            w = g[k]
            if not isinstance(w, (int, float)) or isinstance(w, bool) or w < 0:
                raise SystemExit("weights.%s.%s = %r，權重要是 0 或正數" % (grp, k, w))
            vals[k] = w
        if sum(vals.values()) <= 0:
            raise SystemExit("weights.%s 全部是 0——權重和是分母，不能為 0" % grp)
        weights[grp] = vals

    # 大盤融資維持率。和籌碼是兩套獨立的來源，日期不保證一樣多
    # （剛加這個功能時只有最近 90 天，籌碼卻有一整年），所以前端是照日期對齊，
    # 不是照索引。這裡只送合併口徑那一個數字，上市／上櫃分開的值留在
    # data/history/margin.csv 裡供查帳用。
    margin_rows = [{"date": r["date"], "ratio": r["ratio"]}
                   for r in store.read_margin() if r["ratio"] is not None]

    site = {
        "generated": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "maPeriod": cfg["maPeriod"],
        "biasAlert": cfg["biasAlert"],
        "baselineDate": base_date,
        "baselines": baselines,
        "baselinePresets": cfg.get("baselinePresets", {}),
        "fullScales": full_scales,
        "fullScaleQuantile": q,
        "weights": weights,
        "defaultWindow": cfg["defaultWindow"],
        "defaultLargeScope": cfg.get("defaultLargeScope", "all"),
        "defaultScoreMode": cfg.get("defaultScoreMode", "level"),
        "scoreWindow": cfg.get("scoreWindow", 20),
        "scoreCurve": cfg.get("scoreCurve", "tanh"),
        "scoreCurveK": cfg.get("scoreCurveK", 2.5),
        "windowOptions": cfg["windowOptions"],
        "settlements": settlements(chip_dates, cfg.get("settlementOverrides", {})),
        "chips": [{k: c[k] for k in store.CHIP_COLS} for c in chips],
        "margin": margin_rows,
        "stocks": [{"code": c, "name": names[c], "rows": by_code[c]} for c in codes],
    }

    _write_atomic(SITE_JSON, lambda f: json.dump(
        site, f, ensure_ascii=False, separators=(",", ":")))
    # file:// 直開時 fetch 會被 CORS 擋掉，附一份 <script> 版備援
    def _js(f):
        f.write("window.__SITE__ = ")
        json.dump(site, f, ensure_ascii=False, separators=(",", ":"))
        f.write(";\n")
    _write_atomic(SITE_JS, _js)

    # 剛加進 config 但還沒補抓股價的股票，rows 會是空的。
    # 這裡不能當成錯誤中止——workflow 是「先跑測試（會呼叫 build_site）再補抓股價」，
    # 中止的話就永遠補不到那些股價了。所以只警告，讓補抓那一步有機會執行。
    warn = []
    for s in site["stocks"]:
        if not s["rows"]:
            warn.append("%s %s 還沒有任何股價——config 剛加入的話，"
                        "跑 python3 fetch_prices.py --months-back 6 補抓"
                        % (s["code"], s["name"]))
            continue
        have = {r["date"] for r in s["rows"]}
        missing = [d for d in chip_dates if d not in have]
        if missing:
            warn.append("%s 缺 %d 天的股價：%s%s" % (
                s["code"], len(missing), missing[:5],
                "…" if len(missing) > 5 else ""))

    if not quiet:
        span = "%s ~ %s" % (chip_dates[0], chip_dates[-1])
        print("  籌碼 %d 天（%s）" % (len(chips), span))
        for s in site["stocks"]:
            if s["rows"]:
                print("  %s %s：股價 %d 筆（%s ~ %s）" % (
                    s["code"], s["name"], len(s["rows"]),
                    s["rows"][0]["date"], s["rows"][-1]["date"]))
            else:
                print("  %s %s：股價 0 筆（尚未補抓）" % (s["code"], s["name"]))
        if margin_rows:
            print("  融資維持率 %d 天（%s ~ %s），最新 %.2f%%"
                  % (len(margin_rows), margin_rows[0]["date"],
                     margin_rows[-1]["date"], margin_rows[-1]["ratio"]))
        else:
            print("  融資維持率 0 天（跑 python3 update_daily.py --only-margin "
                  "--days 130 補齊）")
        print("  五票基準點（%s）：%s" % (
            base_date, "、".join("%s=%s" % (k, format(baselines[k], ","))
                                 for k in store.CHIP_COLS[1:])))
        print("  滿分口數（|偏離| p%s）：%s" % (
            q, "、".join("%s=%s" % (k, format(full_scales[k], ","))
                         for k in store.CHIP_COLS[1:])))
        for grp, nm in (("level", "水位"), ("flow", "操作")):
            print("  %s權重（和 %g）：%s" % (
                nm, sum(weights[grp].values()),
                "、".join("%s=%g" % (k, weights[grp][k]) for k in vote_keys)))
        print("  結算日 %d 個：%s" % (len(site["settlements"]),
                                    ", ".join(site["settlements"])))
        print("  已寫出 data/site.json（%.0f KB）與 data/site.js"
              % (os.path.getsize(SITE_JSON) / 1024))
    for w in warn:
        print("  [注意] " + w, file=sys.stderr)
    return site


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--quiet", action="store_true")
    build(quiet=ap.parse_args().quiet)
