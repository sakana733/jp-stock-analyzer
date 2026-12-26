"""Extract annual consolidated revenue, parent profit and operating margin.
Offline test with existing report ZIPs; uses edinet_ratios_unified.py unchanged.
"""
import argparse
from datetime import date
from pathlib import Path
from decimal import Decimal
import re
import xml.etree.ElementTree as ET
import zipfile

from edinet_ratios_unified import (
    Facts, DataError, read_zip, analyze, XBRLI, CURRENT, DURATION,
    IFRS_PROFIT, JP_PROFIT, local_name,
)

ANCHOR = r"https?://disclosure\.edinet-fsa\.go\.jp/taxonomy/"
STANDARD = {
    "IFRS": {
        "revenue": [("jpcrp", "RevenueIFRSSummaryOfBusinessResults"),
                    ("jpigp", "RevenueIFRS")],
        "operating_profit": [("jpigp", "OperatingProfitLossIFRS")],
        "profit": [("jpcrp", IFRS_PROFIT)],
    },
    "日本基準": {
        "revenue": [("jpcrp", "NetSalesSummaryOfBusinessResults"),
                    ("jppfs", "NetSales")],
        "operating_profit": [("jppfs", "OperatingIncome")],
        "profit": [("jpcrp", JP_PROFIT)],
    },
}


def standard_tag(el, family, tag):
    if not isinstance(el.tag, str) or not el.tag.startswith("{"):
        return False
    ns, name = el.tag[1:].split("}", 1)
    return name == tag and re.fullmatch(
        ANCHOR + family + r"/\d{4}-\d{2}-\d{2}/" + family + "_cor", ns
    ) is not None


def period_details(facts):
    facts.context_ok(DURATION)
    facts.context_ok(CURRENT)
    context = next(e for e in facts.root.findall(XBRLI+"context")
                   if e.get("id") == DURATION)
    period = context.find(XBRLI+"period")
    start = date.fromisoformat(period.findtext(XBRLI+"startDate"))
    end = date.fromisoformat(period.findtext(XBRLI+"endDate"))
    if end < start or end.isoformat() != facts.end_date():
        raise DataError("損益計算期間と決算期末が一致しません。")
    return start.isoformat(), end.isoformat()


def choose(facts, candidates, label, warnings):
    found = []
    for family, name in candidates:
        els = facts.index.get((name, DURATION), [])
        if not els:
            continue
        if not all(standard_tag(e, family, name) for e in els):
            warnings.append(label + ": 標準タグと確認できません: " + name)
            return None, []
        try:
            value = facts.get(name, DURATION)
        except DataError as exc:
            warnings.append(label + ": " + str(exc))
            return None, []
        if value is not None:
            found.append((value, family+"_cor:"+name))
    if not found:
        warnings.append(label + ": 対応する標準タグが未取得")
        return None, []
    if len({x[0] for x in found}) > 1:
        warnings.append(label + ": 標準タグの数値が不一致")
        return None, []
    return found[0][0], [x[1] for x in found]


def toyota_revenue(facts, end, warnings):
    """Verified issuer-specific annual consolidated total-revenue extension.
    Never apply these element names to another issuer.
    """
    tags = ("OperatingRevenuesIFRSKeyFinancialData", "TotalNetRevenuesIFRS")
    pattern = (r"https?://disclosure\.edinet-fsa\.go\.jp/jpcrp030000/asr/001/"
               r"E02144-000/" + re.escape(end) + r"/\d{2}/\d{4}-\d{2}-\d{2}")
    candidates = [facts.index.get((tag, DURATION), []) for tag in tags]
    if not any(any(re.fullmatch(pattern, e.tag[1:].split("}",1)[0])
                   for e in els if e.tag.startswith("{")) for els in candidates):
        return None, []
    namespaces = set()
    values = []
    for tag, els in zip(tags, candidates):
        if not els or any(not e.tag.startswith("{") or not
                         re.fullmatch(pattern,e.tag[1:].split("}",1)[0]) for e in els):
            warnings.append("トヨタ営業収益: 確認済みの2つの固有タグが揃いません。")
            return None, []
        namespaces.update(e.tag[1:].split("}",1)[0] for e in els)
        try:
            values.append(facts.get(tag,DURATION))
        except DataError as exc:
            warnings.append("トヨタ営業収益: "+str(exc))
            return None, []
    if len(namespaces)!=1 or any(v is None for v in values) or len(set(values))!=1:
        warnings.append("トヨタ営業収益: 2つの固有タグの値・名前空間が不一致または未取得")
        return None, []
    return values[0], ["E02144-000:"+tag for tag in tags]


def analyze_financials(root, ratios=None):
    facts = Facts(root)
    ratios = analyze(root) if ratios is None else ratios
    standard = ratios["standard"]
    start, end = period_details(facts)
    if end != ratios["end_date"] or standard not in STANDARD:
        raise DataError("会計基準または決算期末が一致しません。")
    warnings = []
    values = {}
    sources = {}
    for key, label in (
        ("revenue", "売上高・売上収益"),
        ("profit", "親会社帰属利益"),
        ("operating_profit", "営業利益"),
    ):
        candidates = STANDARD[standard][key]
        if (key == "revenue" and standard == "IFRS"
                and not any(facts.has(name,DURATION) for _,name in candidates)):
            values[key], sources[key] = toyota_revenue(facts,end,warnings)
            if values[key] is None:
                warnings.append(label + ": 確認済みの標準・固有タグが未取得")
        else:
            values[key], sources[key] = choose(facts,candidates,label,warnings)
    if values["profit"] != ratios["profit"]:
        values["profit"] = None
        sources["profit"] = []
        warnings.append("既存ROEの利益数値と不一致のため表示しません。")
    margin = None
    revenue, op = values["revenue"], values["operating_profit"]
    if revenue is not None and revenue > 0 and op is not None:
        margin = op / revenue * 100
    else:
        warnings.append("売上高または営業利益が不足・不適切のため営業利益率は未算出")
    return dict(standard=standard, start_date=start, end_date=end, **values,
                operating_margin=margin, sources=sources, warnings=warnings)


def print_financials(path, result):
    print("="*55)
    print("対象ファイル:", path.name)
    print("会計基準:", result["standard"])
    print("対象期間:", result["start_date"], "〜", result["end_date"])
    for key, label in (("revenue","売上高・売上収益"),
                       ("profit","親会社帰属利益"), ("operating_profit","営業利益")):
        v = result[key]
        print(label+":", f"{v:,.0f} 円" if v is not None else "取得できません")
        if result["sources"][key]:
            print("  根拠:", ", ".join(result["sources"][key]))
    margin = result["operating_margin"]
    print("営業利益率:", f"{margin:.2f}%" if margin is not None else "算出できません")
    for warning in result["warnings"]:
        print("注意:", warning)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("zip_files", nargs="*")
    args = parser.parse_args()
    base = Path(__file__).resolve().parent
    paths = [Path(p) for p in args.zip_files] if args.zip_files else [
        base/"toyota_2026_edinet.zip", base/"nintendo_2026_edinet.zip"]
    failed = False
    for path in paths:
        try:
            root = read_zip(path)
            result = analyze_financials(root)
            print_financials(path, result)
            if any(result[k] is None for k in ("revenue","profit","operating_profit")):
                failed = True
                # Diagnostic only. No custom-tag values are used in calculation.
                facts = Facts(root)
                names = sorted({name for (name,ctx) in facts.index
                                if ctx==DURATION and re.search(
                                   r"Revenue|Sales|OperatingProfit|OperatingIncome",
                                   name, re.I)})
                print("確認候補タグ（計算には未使用）:", ", ".join(names[:40]))
        except (OSError, ValueError, DataError, ET.ParseError, zipfile.BadZipFile) as e:
            print(path.name, "分析できません:", e)
            failed = True
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())

