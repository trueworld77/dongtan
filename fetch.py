"""국토교통부 아파트 실거래가를 받아 site/data.json 으로 저장합니다.
인증키는 환경변수 SERVICE_KEY (공공데이터포털의 '일반 인증키(Decoding)')."""
import datetime as dt
import json
import os
import pathlib
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

MONTHS = 13
BASE = "https://apis.data.go.kr/1613000"
API = {
    "trade": "/RTMSDataSvcAptTradeDev/getRTMSDataSvcAptTradeDev",
    "rent": "/RTMSDataSvcAptRent/getRTMSDataSvcAptRent",
}
DONGTAN_GU, BYEONGJEOM_GU, GUNPO = "41597", "41595", "41410"
SANBON_DONGS = {"산본동", "금정동"}  # 군포시에서는 이 법정동만 가져옴
DONGTAN1_DONGS = {"반송동", "석우동", "능동"}  # 나머지 동탄구 법정동은 동탄2로 분류


def area_name(code, dong):
    if code == GUNPO:
        return "산본" if dong in SANBON_DONGS else None
    if code == BYEONGJEOM_GU:
        return "병점"
    return "동탄1" if dong in DONGTAN1_DONGS else "동탄2"


def months(today, n):
    y, m = today.year, today.month
    for _ in range(n):
        yield f"{y}{m:02d}"
        y, m = (y, m - 1) if m > 1 else (y - 1, 12)


def number(text):
    return float((text or "0").replace(",", "").strip() or 0)


def parse(xml_bytes, kind, code):
    root = ET.fromstring(xml_bytes)
    result = root.findtext(".//resultCode")
    if result not in ("00", "000"):
        msg = root.findtext(".//resultMsg") or root.findtext(".//returnAuthMsg")
        raise RuntimeError(f"API 오류: {result} {msg}")
    rows = []
    for item in root.iter("item"):
        v = {c.tag: (c.text or "").strip() for c in item}
        if v.get("cdealType") == "O":  # 계약 해제 건 제외
            continue
        dong = v.get("umdNm", "")
        area = area_name(code, dong)
        if area is None:
            continue
        row = {
            "r": area,
            "dong": dong,
            "apt": v.get("aptNm", ""),
            "m2": number(v.get("excluUseAr")),
            "floor": v.get("floor", ""),
            "date": f"{v['dealYear']}-{int(v['dealMonth']):02d}-{int(v['dealDay']):02d}",
        }
        if kind == "trade":
            row.update(t="매매", price=int(number(v.get("dealAmount"))), rent=0)
        else:
            monthly = int(number(v.get("monthlyRent")))
            row.update(t="월세" if monthly else "전세",
                       price=int(number(v.get("deposit"))), rent=monthly)
        rows.append(row)
    total = int(root.findtext(".//totalCount") or 0)
    return rows, total


def fetch(kind, code, ym, key):
    rows, page = [], 1
    while True:
        query = urllib.parse.urlencode({"serviceKey": key, "LAWD_CD": code,
                                        "DEAL_YMD": ym, "pageNo": page, "numOfRows": 1000})
        req = urllib.request.Request(f"{BASE}{API[kind]}?{query}",
                                     headers={"User-Agent": "Mozilla/5.0"})
        for attempt in range(3):
            try:
                with urllib.request.urlopen(req, timeout=30) as res:
                    body = res.read()
                break
            except OSError:
                if attempt == 2:
                    raise
                time.sleep(5)
        got, total = parse(body, kind, code)
        rows += got
        if page * 1000 >= total:
            return rows
        page += 1


def row_key(r):
    return tuple(r[k] for k in ("t", "r", "dong", "apt", "m2", "floor", "date", "price", "rent"))


def mark_new(rows, old_rows, today):
    """직전 목록에 없던 거래에 처음 확인한 날짜(seen)를 붙입니다."""
    old = {}
    for r in old_rows:
        old.setdefault(row_key(r), []).append(r.get("seen"))
    scope = lambda r: (r["r"], r["dong"] if r["r"] == "산본" else "")
    known = {scope(r) for r in old_rows}  # 새로 추가한 지역은 첫 수집분을 새 거래로 치지 않음
    for r in rows:
        seen = old.get(row_key(r))
        value = seen.pop() if seen else (today if scope(r) in known else None)
        if value:
            r["seen"] = value


def main():
    key = os.environ["SERVICE_KEY"].strip()
    now = dt.datetime.now(dt.timezone(dt.timedelta(hours=9)))
    rows = []
    for ym in months(now, MONTHS):
        for code in (DONGTAN_GU, BYEONGJEOM_GU, GUNPO):
            for kind in API:
                rows += fetch(kind, code, ym, key)
    if not rows:
        raise RuntimeError("받은 거래가 0건입니다. 지역코드와 활용신청 상태를 확인하세요.")
    rows.sort(key=lambda x: x["date"], reverse=True)
    out = pathlib.Path("site/data.json")
    if out.exists():  # 첫 실행은 비교 대상이 없어 새 거래 표시를 하지 않음
        old_rows = json.loads(out.read_text(encoding="utf-8"))["rows"]
        mark_new(rows, old_rows, now.strftime("%Y-%m-%d"))
    out.write_text(json.dumps({"updated": now.strftime("%Y-%m-%d %H:%M"), "rows": rows},
                              ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"{len(rows)}건 저장")


if __name__ == "__main__":
    main()
