#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""scripts/build_board.py — data/prices.json -> board.json (tj-daily-board v1).

纯 Python 标准库、幂等：
  * 读取 data/prices.json（源数据）
  * 校验字段 / 上限 / 数据口径（200 款、价位段下限、品牌上限、id 唯一等）
  * 生成紧凑 UTF-8 的 board.json（date = prices.asOf），仅在字节有变化时写盘
  * 与现有 board.json 逐字节比较，相同则 changed=0 且不写文件

用法（脚本自身位置定位 data/prices.json 与上层 board.json，不依赖当前目录）：
  python3 scripts/build_board.py          # 校验；有变化才写 board.json
  python3 scripts/build_board.py --check  # 只校验并打印 changed=0|1，不写文件

最后一行固定输出：
  changed=0|1 items=N date=YYYY-MM-DD bytes=...
校验失败：错误信息打印到 stderr，退出码非 0。
"""
import datetime
import json
import re
import sys
from pathlib import Path

SCHEMA = "tj-daily-board"
SCHEMA_VERSION = 1
PRICES_SCHEMA = "tj-prices"

# 与 frontend/bundle.js 的 LIMITS 对齐（v1.2.0：itemsMax=300，MAX_BYTES=524288）
MAX_BYTES = 524288
ITEMS_MIN = 1
ITEMS_MAX = 300
PRICE_MAX = 10000000  # 10 万元（整数分）
LEN_SOURCE = 40
LEN_NOTE = 120
LEN_ITEM_NOTE = 60
LEN_BRAND = 20
LEN_SERIES = 40
LEN_CAPACITY = 20
LEN_ID = 12
HEAT_MIN = 1
HEAT_MAX = 5
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,12}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

ITEM_KEYS = [
    "id", "brand", "series", "capacity", "category", "priceLowCents",
    "priceHighCents", "midOverrideCents", "source", "asOf", "note", "heat",
]

# 数据口径（变更单 §3.4）：恰好 200 款，按参考中值分价位段的条数下限
TOTAL_ITEMS = 200
BANDS = [
    ("<500", 0, 50000, 15),
    ("500-999", 50000, 100000, 25),
    ("1000-1499", 100000, 150000, 25),
    ("1500-1999", 150000, 200000, 25),
    ("2000-2999", 200000, 300000, 30),
    ("3000-3999", 300000, 400000, 25),
    ("4000-4999", 400000, 500000, 20),
    ("5000-5999", 500000, 600000, 15),
    ("6000-7999", 600000, 800000, 10),
    (">=8000", 800000, None, 5),
]
APPLE_MAX = 50
ANDROID_MIN = 150
BRAND_MAX = 60


class ValidationError(Exception):
    pass


def fail(msg):
    raise ValidationError(msg)


def is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


def is_calendar_date(s):
    if not isinstance(s, str) or not DATE_RE.match(s):
        return False
    try:
        datetime.date(int(s[0:4]), int(s[5:7]), int(s[8:10]))
    except ValueError:
        return False
    return True


def bad_chars(s):
    """与 bundle.js badChars 一致：拒绝 < > 与控制字符（含 DEL）。"""
    for ch in s:
        o = ord(ch)
        if ch in "<>" or o < 0x20 or o == 0x7F:
            return True
    return False


def check_text(value, field, max_len, idx=None, required=True):
    where = f"items[{idx}].{field}" if idx is not None else field
    if not isinstance(value, str):
        fail(f"{where} 必须是字符串")
    if required and value == "":
        fail(f"{where} 不能为空")
    if len(value) > max_len:
        fail(f"{where} 超过 {max_len} 字符（实际 {len(value)}）")
    if bad_chars(value):
        fail(f"{where} 含非法字符（< > 或控制字符）")


def item_mid_cents(it):
    mid = it.get("midOverrideCents")
    if mid is None:
        return (it["priceLowCents"] + it["priceHighCents"]) // 2
    return mid


def band_name(mid_cents):
    for name, lo, hi, _ in BANDS:
        if mid_cents >= lo and (hi is None or mid_cents < hi):
            return name
    return None


def validate_items(items, as_of):
    if not isinstance(items, list):
        fail("prices.items 必须是数组")
    if len(items) < ITEMS_MIN or len(items) > ITEMS_MAX:
        fail(f"items 条数 {len(items)} 超出允许范围 {ITEMS_MIN}–{ITEMS_MAX}")
    seen = set()
    clean = []
    for i, it in enumerate(items):
        n = i + 1
        if not isinstance(it, dict):
            fail(f"第 {n} 条不是对象")
        unknown = [k for k in it.keys() if k not in ITEM_KEYS]
        if unknown:
            fail(f"第 {n} 条含不支持的字段: {unknown[0]}")
        missing = [k for k in ITEM_KEYS if k not in it]
        if missing:
            fail(f"第 {n} 条缺少字段: {missing[0]}")
        iid = it.get("id")
        if not isinstance(iid, str) or not ID_RE.match(iid) or len(iid) > LEN_ID:
            fail(f"第 {n} 条 id 格式不合法: {iid!r}")
        if iid in seen:
            fail(f"第 {n} 条 id 重复: {iid}")
        seen.add(iid)
        check_text(it.get("brand"), "brand", LEN_BRAND, n)
        check_text(it.get("series"), "series", LEN_SERIES, n)
        check_text(it.get("capacity"), "capacity", LEN_CAPACITY, n)
        if it.get("category") not in ("apple", "android"):
            fail(f"第 {n} 条 category 必须是 apple 或 android")
        low = it.get("priceLowCents")
        high = it.get("priceHighCents")
        if not is_int(low) or low <= 0:
            fail(f"第 {n} 条 priceLowCents 必须是正整数（分）")
        if not is_int(high) or high < low:
            fail(f"第 {n} 条 priceHighCents 必须是不小于 priceLowCents 的整数（分）")
        if low > PRICE_MAX or high > PRICE_MAX:
            fail(f"第 {n} 条价格超过上限 {PRICE_MAX} 分（10 万元）")
        mid = it.get("midOverrideCents")
        if mid is not None:
            if not is_int(mid) or mid < low or mid > high:
                fail(f"第 {n} 条 midOverrideCents 必须是 null 或落在 low..high 之间的整数")
        if it.get("source") not in ("A", "B", "C", "D"):
            fail(f"第 {n} 条 source 必须是 A/B/C/D")
        ios = it.get("asOf")
        if not is_calendar_date(ios):
            fail(f"第 {n} 条 asOf 不是合法 YYYY-MM-DD: {ios!r}")
        if ios > as_of:
            fail(f"第 {n} 条 asOf 晚于榜单日期 {as_of}")
        if ios != as_of:
            fail(f"第 {n} 条 asOf 应与 prices.asOf 一致（{as_of}）")
        note = it.get("note")
        check_text(note, "note", LEN_ITEM_NOTE, n, required=False)
        if "非拍机堂" not in note:
            fail(f"第 {n} 条 note 缺少“非拍机堂”口径说明")
        heat = it.get("heat")
        if not is_int(heat) or heat < HEAT_MIN or heat > HEAT_MAX:
            fail(f"第 {n} 条 heat 必须是 {HEAT_MIN}–{HEAT_MAX} 的整数")
        clean.append({
            "id": iid,
            "brand": it["brand"],
            "series": it["series"],
            "capacity": it["capacity"],
            "category": it["category"],
            "priceLowCents": low,
            "priceHighCents": high,
            "midOverrideCents": mid,
            "source": it["source"],
            "asOf": ios,
            "note": note,
            "heat": heat,
        })
    return clean


def validate_data_rules(items):
    """变更单 §3.4 的数据口径（必须全部满足，否则失败）。"""
    if len(items) != TOTAL_ITEMS:
        fail(f"数据口径要求恰好 {TOTAL_ITEMS} 条，实际 {len(items)} 条")

    counts = {b[0]: 0 for b in BANDS}
    for it in items:
        name = band_name(item_mid_cents(it))
        if name is None:
            fail(f"{it['id']} 参考中值无法落入任何价位段")
        counts[name] += 1
    short = []
    for name, _, _, minimum in BANDS:
        if counts[name] < minimum:
            short.append(f"{name} 段 {counts[name]} 条 < 下限 {minimum}")
    if short:
        fail("价位段未达标：" + "；".join(short))

    apple = sum(1 for it in items if it["category"] == "apple")
    android = sum(1 for it in items if it["category"] == "android")
    if apple > APPLE_MAX:
        fail(f"苹果条数 {apple} 超过上限 {APPLE_MAX}")
    if android < ANDROID_MIN:
        fail(f"安卓条数 {android} 低于下限 {ANDROID_MIN}")
    brand_counts = {}
    for it in items:
        brand_counts[it["brand"]] = brand_counts.get(it["brand"], 0) + 1
    over = [(b, c) for b, c in brand_counts.items() if c > BRAND_MAX]
    if over:
        b, c = sorted(over, key=lambda x: -x[1])[0]
        fail(f"单一品牌“{b}” {c} 条，超过上限 {BRAND_MAX}")
    return counts, brand_counts, apple, android


def build_board(prices, items):
    as_of = prices["asOf"]
    board = {
        "schema": SCHEMA,
        "schemaVersion": SCHEMA_VERSION,
        "date": as_of,
        "source": prices["source"],
        "note": prices["note"],
        "items": items,
    }
    text = json.dumps(board, ensure_ascii=False, separators=(",", ":")) + "\n"
    data = text.encode("utf-8")
    if len(data) > MAX_BYTES:
        fail(f"生成的 board.json 为 {len(data)} 字节，超过上限 {MAX_BYTES} 字节")
    return data


def load_prices(path):
    if not path.is_file():
        fail(f"找不到源数据文件: {path}")
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as e:
        fail(f"读取 {path} 失败: {e}")
    try:
        obj = json.loads(raw)
    except ValueError as e:
        fail(f"prices.json 不是合法 JSON: {e}")
    if not isinstance(obj, dict):
        fail("prices.json 顶层必须是对象")
    allowed_top = {"schema", "asOf", "source", "note", "items"}
    unknown = [k for k in obj.keys() if k not in allowed_top]
    if unknown:
        fail(f"prices.json 含不支持的顶层字段: {unknown[0]}")
    if obj.get("schema") != PRICES_SCHEMA:
        fail(f"prices.json schema 必须是 {PRICES_SCHEMA}")
    as_of = obj.get("asOf")
    if not is_calendar_date(as_of):
        fail(f"prices.json asOf 不是合法 YYYY-MM-DD: {as_of!r}")
    check_text(obj.get("source"), "prices.source", LEN_SOURCE)
    check_text(obj.get("note"), "prices.note", LEN_NOTE, required=False)
    if "items" not in obj:
        fail("prices.json 缺少 items")
    return obj


def main(argv):
    check_only = False
    for arg in argv[1:]:
        if arg == "--check":
            check_only = True
        elif arg in ("-h", "--help"):
            print(__doc__)
            return 0
        else:
            print(f"未知参数: {arg}", file=sys.stderr)
            return 2

    here = Path(__file__).resolve().parent
    root = here.parent
    prices_path = root / "data" / "prices.json"
    board_path = root / "board.json"

    try:
        prices = load_prices(prices_path)
        as_of = prices["asOf"]
        items = validate_items(prices.get("items"), as_of)
        band_counts, brand_counts, apple, android = validate_data_rules(items)
        data = build_board(prices, items)
    except ValidationError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1

    old = None
    if board_path.is_file():
        try:
            old = board_path.read_bytes()
        except OSError as e:
            fail_msg = f"读取现有 board.json 失败: {e}"
            print(f"ERROR: {fail_msg}", file=sys.stderr)
            return 1
    changed = 0 if old == data else 1

    if changed and not check_only:
        try:
            tmp = board_path.with_name(board_path.name + ".tmp")
            tmp.write_bytes(data)
            tmp.replace(board_path)
        except OSError as e:
            print(f"ERROR: 写入 board.json 失败: {e}", file=sys.stderr)
            return 1

    # 统计（自查输出）
    print(f"prices={prices_path}")
    print(f"board={board_path} mode={'check' if check_only else 'write'}")
    print("price bands (reference mid = midOverrideCents or (low+high)/2):")
    for name, _, _, minimum in BANDS:
        cnt = band_counts[name]
        print(f"  {name:<10} {cnt:3d}  (min {minimum:2d}) {'OK' if cnt >= minimum else 'FAIL'}")
    top10 = sorted(brand_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
    print("brands top10: " + ", ".join(f"{b}={c}" for b, c in top10))
    print(f"brands total={len(brand_counts)}  apple={apple}  android={android}")
    print(f"changed={changed} items={len(items)} date={as_of} bytes={len(data)}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
