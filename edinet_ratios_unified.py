"""EDINET年次連結XBRL（ダウンロード済みZIP）からROEと自己資本比率を計算。
Python 3.12対応・標準ライブラリのみ。ネット接続/APIキー不要。
使い方: python edinet_ratios_unified.py [ZIPファイル ...]
自己テスト: python edinet_ratios_unified.py --self-test
"""
from pathlib import Path
from decimal import Decimal, InvalidOperation
import argparse
import zipfile
import xml.etree.ElementTree as ET
import tempfile

XBRLI = "{http://www.xbrl.org/2003/instance}"
XSI = "{http://www.w3.org/2001/XMLSchema-instance}"
DURATION = "CurrentYearDuration"
CURRENT = "CurrentYearInstant"
PRIOR = "Prior1YearInstant"
IFRS_PROFIT = "ProfitLossAttributableToOwnersOfParentIFRSSummaryOfBusinessResults"
JP_PROFIT = "ProfitLossAttributableToOwnersOfParentSummaryOfBusinessResults"
IFRS_EQUITY = "EquityAttributableToOwnersOfParentIFRSSummaryOfBusinessResults"
IFRS_ASSETS = "TotalAssetsIFRSSummaryOfBusinessResults"
JP_ASSETS = "TotalAssetsSummaryOfBusinessResults"


class DataError(Exception):
    pass


def local_name(tag):
    return tag.rsplit("}", 1)[-1]


def read_zip(path):
    with zipfile.ZipFile(path) as archive:
        names = [n for n in archive.namelist()
                 if n.startswith("XBRL/PublicDoc/") and n.lower().endswith(".xbrl")]
        if len(names) != 1:
            raise DataError(f"提出書類のXBRLファイル数が想定外: {len(names)}")
        return ET.fromstring(archive.read(names[0]))


class Facts:
    def __init__(self, root):
        self.root = root
        self.index = {}
        for el in root:
            context = el.get("contextRef")
            if context:
                self.index.setdefault((local_name(el.tag), context), []).append(el)

    def has(self, tag, context):
        return bool(self.index.get((tag, context)))

    def context_ok(self, context):
        elements = [e for e in self.root.findall(XBRLI + "context")
                    if e.get("id") == context]
        if len(elements) != 1:
            raise DataError(f"会計期間の定義が不足または重複: {context}")
        el = elements[0]
        if any(local_name(child.tag) in ("segment", "scenario")
               and len(child) for child in el.iter()):
            raise DataError(f"連結全体と確認できない会計期間: {context}")
        period = el.find(XBRLI + "period")
        needed = ("startDate", "endDate") if context == DURATION else ("instant",)
        if period is None or any(not period.findtext(XBRLI + key) for key in needed):
            raise DataError(f"会計期間の形式が想定外: {context}")

    def get(self, tag, context):
        elements = self.index.get((tag, context), [])
        if not elements:
            return None
        self.context_ok(context)
        values = set()
        for el in elements:
            if (el.get(XSI + "nil") or el.get("nil") or "").lower() in ("true", "1"):
                continue
            if el.get("unitRef") != "JPY":
                raise DataError(f"円単位と確認できません: {tag} / {context}")
            units = [u for u in self.root.findall(XBRLI + "unit")
                     if u.get("id") == "JPY"]
            if len(units) != 1:
                raise DataError("JPYの単位定義が不足または重複")
            measures = units[0].findall(XBRLI + "measure")
            if len(measures) != 1 or (measures[0].text or "").strip().split(":")[-1] != "JPY":
                raise DataError("JPYの単位定義が想定外")
            try:
                value = Decimal((el.text or "").strip())
            except InvalidOperation as exc:
                raise DataError(f"数値形式が不正: {tag} / {context}") from exc
            if not value.is_finite():
                raise DataError(f"有限の数値ではありません: {tag} / {context}")
            values.add(value)
        if len(values) > 1:
            raise DataError(f"同じ項目に異なる値: {tag} / {context}")
        return next(iter(values), None)

    def end_date(self):
        for el in self.root.findall(XBRLI + "context"):
            if el.get("id") == CURRENT:
                return el.findtext(XBRLI + "period/" + XBRLI + "instant")
        return None


def japanese_equity(facts, context):
    """控除項目が不明な場合にゼロを仮定しない。"""
    net = facts.get("NetAssets", context)
    minority = facts.get("NonControllingInterests", context)
    rights = facts.get("SubscriptionRightsToShares", context)
    shareholder = facts.get("ShareholdersEquity", context)
    oci = facts.get("AccumulatedOtherComprehensiveIncome", context)
    source = "株主資本＋その他の包括利益累計額"
    if oci is None:
        oci = facts.get("ValuationAndTranslationAdjustments", context)
        source = "株主資本＋評価・換算差額等"
    by_components = shareholder + oci if shareholder is not None and oci is not None else None
    by_deductions = (net - minority - rights
                     if all(v is not None for v in (net, minority, rights)) else None)
    if by_components is not None and by_deductions is not None and by_components != by_deductions:
        raise DataError(f"自己資本の2つの計算方法が不一致: {context}")
    if by_deductions is not None:
        return by_deductions, "純資産－非支配株主持分－新株予約権"
    if by_components is not None:
        return by_components, source
    return None, "自己資本の構成項目不足（未掲載項目を0としない）"


def analyze(root):
    facts = Facts(root)
    has_ifrs = facts.has(IFRS_PROFIT, DURATION)
    has_jp = facts.has(JP_PROFIT, DURATION)
    if has_ifrs == has_jp:
        raise DataError("会計基準を一意に判定できません（対象の利益タグを確認）")
    warnings = []

    def safe(tag, context):
        try:
            value = facts.get(tag, context)
            if value is None:
                warnings.append(f"未取得: {tag} / {context}")
            return value
        except DataError as exc:
            warnings.append(str(exc))
            return None

    sources = {}
    if has_ifrs:
        standard = "IFRS"
        profit = safe(IFRS_PROFIT, DURATION)
        assets = safe(IFRS_ASSETS, CURRENT)
        current = safe(IFRS_EQUITY, CURRENT)
        prior = safe(IFRS_EQUITY, PRIOR)
        sources = {CURRENT: "親会社所有者帰属持分", PRIOR: "親会社所有者帰属持分"}
    else:
        standard = "日本基準"
        profit = safe(JP_PROFIT, DURATION)
        assets = safe(JP_ASSETS, CURRENT)
        equities = []
        for period in (CURRENT, PRIOR):
            try:
                value, source = japanese_equity(facts, period)
            except DataError as exc:
                value, source = None, str(exc)
            sources[period] = source
            if value is None:
                warnings.append(f"{period}: {source}")
            equities.append(value)
        current, prior = equities

    roe = ratio = None
    if all(v is not None for v in (profit, current, prior)):
        average = (current + prior) / 2
        if average > 0:
            roe = profit / average * 100
        else:
            warnings.append("平均自己資本が0以下のためROE算出対象外")
    if current is not None and assets is not None:
        if assets > 0:
            ratio = current / assets * 100
        else:
            warnings.append("総資産が0以下のため自己資本比率算出対象外")

    return dict(standard=standard, end_date=facts.end_date(), profit=profit,
                equity_current=current, equity_previous=prior, assets=assets,
                roe=roe, equity_ratio=ratio, sources=sources, warnings=warnings)


def print_result(path, result):
    print(f"対象ファイル: {path.name}")
    print("会計基準:", result["standard"])
    print("決算期末日:", result["end_date"] or "取得できません")
    for key, name in (
        ("profit", "親会社帰属利益"),
        ("equity_previous", "前期末自己資本"),
        ("equity_current", "当期末自己資本"),
        ("assets", "当期末総資産"),
    ):
        v = result[key]
        print(name + ":", f"{v:,.0f} 円" if v is not None else "取得できません")
    print("当期末の算出根拠:", result["sources"][CURRENT])
    print("前期末の算出根拠:", result["sources"][PRIOR])
    print("-" * 44)
    for key, name in (("roe", "ROE"), ("equity_ratio", "自己資本比率")):
        v = result[key]
        print(name + ":", f"{v:.2f}%" if v is not None else "算出できません")
    for warning in result["warnings"]:
        print("注意:", warning)


def self_test():
    """架空の数値を使用するオフライン単体テスト。実在銘柄の数値ではない。"""
    def fixture(items):
        xml = ['<xbrl xmlns="http://www.xbrl.org/2003/instance" '
               'xmlns:t="urn:test" xmlns:iso4217="http://www.xbrl.org/2003/iso4217" '
               'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">']
        for c in (CURRENT, PRIOR, DURATION):
            period = ("<startDate>2025-04-01</startDate><endDate>2026-03-31</endDate>"
                      if c == DURATION else
                      f"<instant>{'2026' if c == CURRENT else '2025'}-03-31</instant>")
            xml.append(f'<context id="{c}"><entity><identifier scheme="urn:test">1</identifier>'
                       f'</entity><period>{period}</period></context>')
        xml.append('<unit id="JPY"><measure>iso4217:JPY</measure></unit>')
        for tag, ctx, value in items:
            if value is None:
                xml.append(f'<t:{tag} contextRef="{ctx}" unitRef="JPY" xsi:nil="true"/>')
            else:
                xml.append(f'<t:{tag} contextRef="{ctx}" unitRef="JPY">{value}</t:{tag}>')
        xml.append("</xbrl>")
        return ET.fromstring("".join(xml))

    ifrs = [(IFRS_PROFIT,DURATION,10), (IFRS_EQUITY,CURRENT,110),
            (IFRS_EQUITY,PRIOR,90), (IFRS_ASSETS,CURRENT,220)]
    jp = [(JP_PROFIT,DURATION,10), (JP_ASSETS,CURRENT,220),
          ("NetAssets",CURRENT,120), ("NetAssets",PRIOR,100),
          ("NonControllingInterests",CURRENT,7), ("NonControllingInterests",PRIOR,7),
          ("SubscriptionRightsToShares",CURRENT,3), ("SubscriptionRightsToShares",PRIOR,3)]
    components = [(JP_PROFIT,DURATION,10), (JP_ASSETS,CURRENT,220),
                  ("ShareholdersEquity",CURRENT,100), ("ShareholdersEquity",PRIOR,80),
                  ("AccumulatedOtherComprehensiveIncome",CURRENT,10),
                  ("AccumulatedOtherComprehensiveIncome",PRIOR,10)]
    for items in (ifrs, jp, components):
        r = analyze(fixture(items))
        assert r["roe"] == 10 and r["equity_ratio"] == 50, r
    r = analyze(fixture(ifrs[:2] + ifrs[3:]))
    assert r["roe"] is None and r["equity_ratio"] == 50
    r = analyze(fixture(jp[:-2]))
    assert r["roe"] is None and r["equity_ratio"] is None
    r = analyze(fixture(ifrs + [(IFRS_EQUITY,CURRENT,120)]))
    assert r["roe"] is None and r["equity_ratio"] is None
    r = analyze(fixture(ifrs[:2] + [(IFRS_EQUITY,PRIOR,None)] + ifrs[3:]))
    assert r["roe"] is None and r["equity_ratio"] == 50
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "test.zip"
        with zipfile.ZipFile(path, "w") as z:
            z.writestr("XBRL/PublicDoc/test.xbrl", ET.tostring(fixture(ifrs)))
        # ElementTree serializes QName text as written; the parser validates unit name.
        assert analyze(read_zip(path))["roe"] == 10
    print("自己テスト成功：8ケース（架空データ）")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("zip_files", nargs="*")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        self_test()
        return 0
    base = Path(__file__).resolve().parent
    paths = [Path(p) for p in args.zip_files] if args.zip_files else [
        base / "toyota_2026_edinet.zip", base / "nintendo_2026_edinet.zip"]
    failed = False
    for path in paths:
        print("=" * 50)
        try:
            result = analyze(read_zip(path))
            print_result(path, result)
            failed |= result["roe"] is None or result["equity_ratio"] is None
        except (OSError, zipfile.BadZipFile, ET.ParseError, DataError) as exc:
            print(f"{path.name}: 分析できません: {exc}")
            failed = True
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
