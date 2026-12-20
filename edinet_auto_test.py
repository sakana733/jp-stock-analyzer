"""EDINET APIから指定期間の年次報告書を探し、ROE等を計算する試験版。
同じフォルダに edinet_ratios_unified.py が必要。
APIキーは非表示入力し、ファイルに保存しない。
"""
from datetime import date, timedelta
from getpass import getpass, GetPassWarning
from pathlib import Path
from tempfile import TemporaryDirectory
import re
import time
import warnings
import zipfile
import json
from urllib.parse import urlencode
from urllib.request import build_opener, HTTPRedirectHandler
from urllib.error import HTTPError, URLError
from edinet_ratios_unified import analyze, read_zip, print_result, DataError
from xml.etree.ElementTree import ParseError

BASE = "https://api.edinet-fsa.go.jp/api/v2"


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def normalize_code(code):
    code = code.strip().upper()
    if not re.fullmatch(r"[0-9A-Z]{4}", code):
        raise ValueError("証券コードは半角4文字で入力してください。")
    return code + "0"


def request(session, endpoint, params, key):
    # 例外メッセージにはAPIキー付きURLが含まれる場合があるため表示しない。
    url = BASE + endpoint + "?" + urlencode({**params, "Subscription-Key": key})
    try:
        with session.open(url, timeout=60) as r:
            if r.status != 200:
                raise DataError(f"EDINET HTTPエラー: {r.status}")
            return r.read()
    except HTTPError as exc:
        raise DataError(f"EDINET HTTPエラー: {exc.code}") from None
    except (URLError, OSError, TimeoutError):
        raise DataError("EDINETとの通信に失敗しました。ネット接続を確認してください。") from None


def list_documents(session, day, key):
    r = request(session, "/documents.json",
                {"date": day.isoformat(), "type": 2}, key)
    try:
        data = json.loads(r)
    except ValueError:
        raise DataError("EDINETの応答がJSONではありません。") from None
    if not isinstance(data, dict):
        raise DataError("EDINETの応答形式が想定外です。")
    metadata = data.get("metadata") or {}
    if not isinstance(metadata, dict) or str(metadata.get("status")) != "200":
        raise DataError("EDINET一覧APIが成功を返しませんでした。APIキーと日付を確認してください。")
    rows = data.get("results")
    if not isinstance(rows, list) or any(not isinstance(x, dict) for x in rows):
        raise DataError("提出書類一覧の形式が想定外です。")
    return rows


def select_annual(rows, code5):
    return [r for r in rows
            if r.get("secCode") == code5
            and str(r.get("docTypeCode")) == "120"
            and str(r.get("xbrlFlag")) == "1"
            and str(r.get("withdrawalStatus")) == "0"
            and str(r.get("disclosureStatus")) == "0"
            and str(r.get("legalStatus")) in ("1", "2")]


def find_reports(session, code5, begin, end, key):
    found = {}
    day = begin
    while day <= end:
        print(f"検索中: {day}", flush=True)
        for row in select_annual(list_documents(session, day, key), code5):
            doc_id = row.get("docID")
            if not isinstance(doc_id, str) or not re.fullmatch(r"[A-Z0-9]{8}", doc_id):
                raise DataError("書類管理番号が想定外です。")
            found[doc_id] = row
        day += timedelta(days=1)
        if day <= end:
            time.sleep(0.7)
    return sorted(found.values(), key=lambda x: (x.get("periodEnd") or "",
                  x.get("submitDateTime") or ""), reverse=True)


def run():
    print("EDINET 年次報告書 自動検索・計算テスト")
    print("指定期間のみ検索します。訂正報告書は今回の対象外です。")
    code = input("証券コード [7974]: ").strip() or "7974"
    code5 = normalize_code(code)
    begin = date.fromisoformat(input("検索開始日 [2026-06-22]: ").strip() or "2026-06-22")
    end = date.fromisoformat(input("検索終了日 [2026-06-28]: ").strip() or "2026-06-28")
    if end < begin or (end - begin).days > 30 or end > date.today():
        raise ValueError("検索期間を31日以内かつ今日以前にしてください。")
    with warnings.catch_warnings():
        warnings.simplefilter("error", GetPassWarning)
        try:
            key = getpass("EDINET APIキー（表示されません）: ").strip()
        except GetPassWarning:
            raise DataError("非表示入力を利用できません。通常のコマンドプロンプトで実行してください。") from None
    if not key:
        raise ValueError("APIキーが入力されていません。")
    session = build_opener(NoRedirect())
    reports = find_reports(session, code5, begin, end, key)
    if not reports:
        print("指定期間に対象の有価証券報告書がありませんでした。")
        print("別の期間を指定してください。未取得は0として扱いません。")
        return 1
    if len(reports) > 1:
        print(f"{len(reports)}件の候補が見つかりました。指定期間内の決算期末が最新の候補を使用します。")
    row = reports[0]
    # 同じ期間・提出日時の異なる候補は勝手に選択しない。
    if len(reports) > 1 and all(row.get(k) == reports[1].get(k)
                               for k in ("periodEnd", "submitDateTime")):
        raise DataError("同順位の候補が複数あります。手動確認が必要です。")
    print("会社名:", row.get("filerName"))
    print("提出日時:", row.get("submitDateTime"))
    print("対象期末:", row.get("periodEnd"))
    doc_id = row["docID"]
    print("書類管理番号:", doc_id)
    r = request(session, "/documents/" + doc_id, {"type": 1}, key)
    # 元のZIPファイルを上書きしないよう、一時フォルダを使う。
    with TemporaryDirectory() as tmp:
        path = Path(tmp) / (doc_id + ".zip")
        path.write_bytes(r)
        if not zipfile.is_zipfile(path):
            raise DataError("書類取得APIが有効なZIPを返しませんでした。")
        result = analyze(read_zip(path))
        if result["end_date"] != row.get("periodEnd"):
            raise DataError("一覧の決算期末とXBRLの決算期末が一致しません。")
        print_result(path, result)
        print("注意: 指定期間内の原報告書の計算です。後日の訂正は未反映。")
        return 0 if result["roe"] is not None and result["equity_ratio"] is not None else 1


if __name__ == "__main__":
    try:
        raise SystemExit(run())
    except (DataError, ValueError, OSError, zipfile.BadZipFile, ParseError) as exc:
        print("処理を中止しました:", exc)
        raise SystemExit(1) from None
    except KeyboardInterrupt:
        print("\n処理を中止しました。")
        raise SystemExit(1) from None
