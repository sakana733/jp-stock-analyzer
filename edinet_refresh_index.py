"""EDINET rolling document index. No third-party dependencies.
--check: offline validation. --refresh: update history and, if safe, public index.
EDINET_API_KEY from environment, or hidden prompt on a local terminal.
"""
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from getpass import getpass, GetPassWarning
from urllib.request import build_opener, HTTPRedirectHandler
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
import argparse
import json
import os
import math
import re
import sys
import time
import warnings

ROOT = Path(__file__).resolve().parent
HISTORY = ROOT / "edinet_index_history.json"
INDEX = ROOT / "edinet_public_index.json"
JST = timezone(timedelta(hours=9))
MAX_AGE = 7 * 86400
MAX_DAYS = 400
MAX_CALLS = 90
INTERVAL = 3.0
BASE = "https://api.edinet-fsa.go.jp/api/v2/documents.json"
CODE = re.compile(r"[0-9A-Z]{4}0")
DOC = re.compile(r"[A-Z0-9]{8}")
DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
STAMP = re.compile(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}(?::\d{2})?")
PATTERNS = {
    "docID": DOC, "secCode": CODE, "docTypeCode": re.compile(r"120|130"),
    "periodEnd": DATE, "submitDateTime": STAMP, "parentDocID": DOC,
    "xbrlFlag": re.compile(r"[01]"), "withdrawalStatus": re.compile(r"[012]"),
    "disclosureStatus": re.compile(r"[0-3]"), "legalStatus": re.compile(r"[0-2]"),
}
HOLD_REASON = "既公開書類の変更・取下げ等を要確認"


class UpdateError(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def valid(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def day_string(value):
    if not valid(DATE, value):
        raise UpdateError("日付形式が不正です。")
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise UpdateError("日付が不正です。") from None


def submitted(value):
    if not valid(STAMP, value):
        return False
    try:
        datetime.fromisoformat(value)
        return True
    except ValueError:
        return False


def clean(row):
    """Whitelist public-list metadata; never retain arbitrary source fields."""
    if not isinstance(row, dict):
        raise UpdateError("一覧の書類形式が不正です。")
    out = {}
    for name, pattern in PATTERNS.items():
        val = row.get(name)
        val = str(val) if val is not None else None
        out[name] = val if valid(pattern, val) else None
    if out["docID"] is None:
        raise UpdateError("書類管理番号が不正です。")
    return out


def minimal_rows(rows):
    result = []
    for raw in rows:
        if not isinstance(raw, dict):
            raise UpdateError("一覧の書類形式が不正です。")
        kind = str(raw.get("docTypeCode"))
        # Take withdrawal/non-disclosure events as well, even without a type/code.
        withdrawn = str(raw.get("withdrawalStatus")) in ("1", "2")
        hidden = str(raw.get("disclosureStatus")) in ("1", "2")
        if kind in ("120", "130"):
            row = clean(raw)
            if withdrawn or hidden:
                # No underlying company/period details for inactive records.
                row = {k: row[k] if k in ("docID", "parentDocID",
                         "withdrawalStatus", "disclosureStatus") else None
                       for k in PATTERNS}
            result.append(row)
        elif withdrawn or hidden:
            row = clean(raw)
            result.append({k: row[k] if k in ("docID", "parentDocID",
                           "withdrawalStatus", "disclosureStatus") else None
                           for k in PATTERNS})
    return result


def read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise UpdateError(f"{path.name} を読み込めません。") from None


def history_load(path, now):
    data = read_json(path)
    if not isinstance(data, dict) or data.get("schema") != 1 or not isinstance(data.get("days"), dict):
        raise UpdateError("履歴形式が不正です。")
    days = {}
    for name, entry in data["days"].items():
        day_string(name)
        if not isinstance(entry, dict) or not isinstance(entry.get("records"), list):
            raise UpdateError("日次履歴形式が不正です。")
        stamp = entry.get("fetched")
        if not isinstance(stamp, (int, float)) or not math.isfinite(stamp) or not 0 < stamp <= now:
            raise UpdateError("履歴取得日時が不正です。")
        days[name] = {"fetched": stamp, "records": [clean(r) for r in entry["records"]]}
    hold = data.get("hold", {})
    if not isinstance(hold, dict) or any(not valid(CODE,c) or not submitted(t) for c,t in hold.items()):
        raise UpdateError("保留履歴形式が不正です。")
    return days, hold


def old_load(path):
    old = read_json(path)
    if not isinstance(old, dict) or old.get("schema") != 1 or not isinstance(old.get("reports"), dict) or not isinstance(old.get("blocked"), dict):
        raise UpdateError("既存公開索引形式が不正です。")
    a, b = day_string(old.get("coverage_start")), day_string(old.get("coverage_end"))
    if a > b:
        raise UpdateError("既存公開索引の期間が不正です。")
    for code, r in old["reports"].items():
        if not valid(CODE,code) or not isinstance(r,dict) or not valid(DOC,r.get("docID")) or not submitted(r.get("submitDateTime")):
            raise UpdateError("既存公開索引の書類形式が不正です。")
        day_string(r.get("periodEnd"))
    return old


def get_day(session, day, key):
    query = urlencode({"date":day, "type":2, "Subscription-Key":key})
    try:
        with session.open(BASE+"?"+query, timeout=45) as response:
            if response.status != 200:
                raise UpdateError(f"EDINET HTTP {response.status}")
            body = response.read(32 * 1024 * 1024 + 1)
    except HTTPError as e:
        raise UpdateError(f"EDINET HTTP {e.code}") from None
    except (URLError, OSError, TimeoutError):
        raise UpdateError("EDINETとの通信に失敗しました。") from None
    if len(body) > 32 * 1024 * 1024:
        raise UpdateError("API応答が上限を超えました。")
    try:
        obj = json.loads(body)
    except ValueError:
        raise UpdateError("API応答がJSONではありません。") from None
    if not isinstance(obj, dict) or not isinstance(obj.get("metadata"),dict):
        raise UpdateError("API応答形式が不正です。")
    m = obj["metadata"]
    if str(m.get("status")) != "200":
        raise UpdateError("EDINET一覧APIが成功を返しませんでした。")
    if m.get("parameter",{}).get("date") != day:
        raise UpdateError("API応答の日付が一致しません。")
    rows = obj.get("results")
    count = m.get("resultset",{}).get("count")
    if type(count) is not int or count < 0:
        raise UpdateError("API応答の件数が不正です。")
    if rows is None and count == 0:
        rows = []
    if not isinstance(rows,list) or len(rows) != count:
        raise UpdateError("API応答の件数が一致しません。")
    return {"fetched": time.time(), "records": minimal_rows(rows)}


def plan(days, today, now, limit):
    allowed = [(today-timedelta(days=i)).isoformat() for i in range(MAX_DAYS)]
    latest = allowed[:3]
    known = [d for d in allowed if d in days]
    oldest = min(known, default=allowed[0])
    gaps = [d for d in allowed if d >= oldest and d not in days]
    stale = sorted((d for d in known if now-days[d]["fetched"] >= 3*86400),
                   key=lambda d:(days[d]["fetched"],d), reverse=False)
    older = [d for d in allowed if d not in days]
    # New dates, gaps, oldest validations, then extending coverage.
    return list(dict.fromkeys(latest + gaps + stale + older))[:limit]


def contiguous(days,today,now):
    out=[]
    for i in range(MAX_DAYS):
        d=(today-timedelta(days=i)).isoformat()
        entry=days.get(d)
        if entry is None or not 0 <= now-entry["fetched"] <= MAX_AGE:
            break
        out.append((d,entry))
    return out


def build_index(entries, old, hold, now):
    if not entries:
        return None
    corrections={}
    selected={}
    blocked={}
    invalid=set()
    # Refreshing past dates matters: withdrawal notices and changed entries
    # can occur independently of the original filing date.
    for day, entry in entries:
        for r in entry["records"]:
            w, h = r.get("withdrawalStatus"),r.get("disclosureStatus")
            if w == "2" or h in ("1","2"):
                invalid.add(r["docID"])
            if w == "1" and r.get("parentDocID"):
                invalid.add(r["parentDocID"])
    for day, entry in entries:
        rows=entry["records"]
        for r in rows:
            code=r.get("secCode")
            if (valid(CODE,code) and r.get("docTypeCode")=="130"
                and r.get("withdrawalStatus")=="0" and r.get("disclosureStatus") in ("0","3")
                and r.get("legalStatus") in ("1","2")):
                corrections.setdefault(code,[]).append(r)
        originals={}
        for r in rows:
            code=r.get("secCode")
            if not valid(CODE,code) or code in selected or code in blocked or r.get("docTypeCode")!="120":
                continue
            if not submitted(r.get("submitDateTime")) or not r["submitDateTime"].startswith(day):
                continue
            originals.setdefault(code,[]).append(r)
        for code, candidates in originals.items():
            candidates.sort(key=lambda r:(r.get("periodEnd") or "",r["submitDateTime"]),reverse=True)
            r=candidates[0]
            doc,period=r["docID"],r.get("periodEnd")
            if (doc in invalid or r.get("xbrlFlag")!="1" or r.get("withdrawalStatus")!="0"
                or r.get("disclosureStatus")!="0" or r.get("legalStatus") not in ("1","2")
                or not valid(DATE,period)):
                blocked[code]="原報告書の状態・情報を要確認"
                continue
            if len(candidates)>1 and candidates[1]["docID"]!=doc and all(r.get(k)==candidates[1].get(k) for k in ("periodEnd","submitDateTime")):
                blocked[code]="同順位の書類が複数"
                continue
            if any(c.get("parentDocID")==doc or c.get("periodEnd")==period or not c.get("periodEnd")
                   for c in corrections.get(code,[])):
                blocked[code]="訂正報告書の候補あり"
                continue
            selected[code]={"docID":doc,"periodEnd":period,"submitDateTime":r["submitDateTime"]}
    # Never silently roll back a previously published report to an older one.
    for code, previous in old["reports"].items():
        r=selected.get(code)
        if not r or r["submitDateTime"]<previous["submitDateTime"] or (
              r["submitDateTime"]==previous["submitDateTime"] and r["docID"]!=previous["docID"]):
            hold[code]=max(hold.get(code,""),previous["submitDateTime"])
    for code, previous_stamp in list(hold.items()):
        r=selected.get(code)
        if r and r["submitDateTime"]>previous_stamp:
            del hold[code]
        else:
            selected.pop(code,None)
            blocked.setdefault(code,HOLD_REASON)
    return {"schema":1,"coverage_start":entries[-1][0],"coverage_end":entries[0][0],
            "oldest_checked_at":datetime.fromtimestamp(min(e["fetched"] for _,e in entries),JST).isoformat(),
            "generated_at":datetime.fromtimestamp(now,JST).isoformat(),
            "reports":selected,"blocked":blocked}


def atomic_json(path, value):
    temp=path.with_name(path.name+".tmp")
    try:
        with temp.open("w",encoding="utf-8") as f:
            json.dump(value,f,ensure_ascii=False,separators=(",",":"),allow_nan=False)
        os.replace(temp,path)
    finally:
        temp.unlink(missing_ok=True)


def main():
    p=argparse.ArgumentParser()
    mode=p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check",action="store_true")
    mode.add_argument("--refresh",action="store_true")
    p.add_argument("--limit",type=int,default=MAX_CALLS)
    args=p.parse_args()
    if not 1 <= args.limit <= MAX_CALLS:
        raise UpdateError("通信上限は1〜90件です。")
    start=time.time()
    today=datetime.now(JST).date()
    cutoff=today-timedelta(days=MAX_DAYS-1)
    days,hold=history_load(HISTORY,start)
    old=old_load(INDEX)
    if day_string(old["coverage_end"])>today:
        raise UpdateError("既存索引が未来日付です。")
    days={d:e for d,e in days.items() if cutoff<=day_string(d)<=today}
    if not days:
        raise UpdateError("利用可能な日次履歴がありません。")
    todo=plan(days,today,start,args.limit)
    print("保存済み日数:",len(days),flush=True)
    print("既存索引:",old["coverage_start"],"〜",old["coverage_end"],flush=True)
    print("予定通信件数:",len(todo),flush=True)
    if args.check:
        print("検査正常終了。通信・ファイル変更は行っていません。")
        return
    key=os.environ.get("EDINET_API_KEY","").strip()
    if not key:
        if not sys.stdin.isatty():
            raise UpdateError("EDINET_API_KEY が設定されていません。")
        with warnings.catch_warnings():
            warnings.simplefilter("error",GetPassWarning)
            try:
                key=getpass("EDINET APIキー（表示されません）: ").strip()
            except GetPassWarning:
                raise UpdateError("非表示入力できません。") from None
    if not key:
        raise UpdateError("APIキーが入力されていません。")
    session=build_opener(NoRedirect())
    for i,d in enumerate(todo,1):
        print(f"取得中 {i}/{len(todo)}: {d}",flush=True)
        days[d]=get_day(session,d,key)
        if i<len(todo):
            time.sleep(INTERVAL)
    if datetime.now(JST).date()!=today:
        raise UpdateError("処理中に日付をまたぎました。再実行してください。")
    now=time.time()
    entries=contiguous(days,today,now)
    required=max(cutoff,day_string(old["coverage_start"]))
    # Preserve the public index until every date in the existing range is fresh.
    index=None
    if entries and day_string(entries[-1][0])<=required:
        index=build_index(entries,old,hold,now)
        if not index["reports"]:
            raise UpdateError("新しい索引に公開可能な書類がありません。")
    atomic_json(HISTORY,{"schema":1,"days":days,"hold":hold})
    if index is None:
        print("履歴を更新しました。既存の検索期間を維持できるまで公開索引は変更しません。")
    else:
        atomic_json(INDEX,index)
        print("公開索引を更新しました:",index["coverage_start"],"〜",index["coverage_end"])
        print("登録銘柄数:",len(index["reports"]),"保留銘柄数:",len(index["blocked"]))
    print("正常終了。APIキーは出力・保存していません。")


if __name__=="__main__":
    try:
        main()
    except UpdateError as e:
        print("更新を中止:",e)
        raise SystemExit(1) from None
    except (OSError,ValueError,TypeError,AttributeError,KeyError,KeyboardInterrupt):
        # No raw exception or traceback: network URLs might contain secrets.
        print("更新を中止: ファイル、応答形式、または実行状況を確認してください。")
        raise SystemExit(1) from None
