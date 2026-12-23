"""국토교통부 아파트 실거래가를 받아 site/data.json 으로 저장합니다.
인증키는 환경변수 SERVICE_KEY (공공데이터포털의 '일반 인증키(Decoding)').

v4 추가: 어제 대비 변동(오늘 새 거래·최고가 갱신)을 화면에 표시할 수 있도록
    prev_date, prev_high, new_today_count 를 data.json 에 함께 저장합니다.
    rows 각 행의 스키마(r, dong, apt, m2, floor, date, t, price, rent, seen)는 v3와 같습니다.
"""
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
KST = dt.timezone(dt.timedelta(hours=9))

# index.html 의 타입별 최고가 구간·명칭과 반드시 일치시킵니다.
AREAS = ("동탄1", "동탄2", "병점", "산본")
TYPES = ("매매", "전세", "월세")
BANDS = (
    ("59㎡ 이하", 0, 66),
    ("74㎡", 66, 80),
    ("84㎡", 80, 90),
    ("99㎡↑", 90, float("inf")),
)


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


def shift_months(date_str, delta):
    """index.html 의 shiftMonths(Date.UTC(y, m-1+delta, d)) 와 같은 '최근 3개월' 기준일."""
    y, m, d = (int(x) for x in str(date_str).split("-")[:3])
    total = (m - 1) + delta
    y2, m2 = y + total // 12, total % 12 + 1
    return (dt.date(y2, m2, 1) + dt.timedelta(days=d - 1)).isoformat()


def compute_high(rows, ref_date):
    """ref_date 의 '최근 3개월' 창 안에서 (지역, 거래유형, 면적타입)별 최고가.

    반환 예: {"동탄2|매매|84㎡": {"price": 114000, "apt": "동탄센트럴자이"}}
    """
    from_date = shift_months(ref_date, -3)[:10]
    out = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        area, kind = r.get("r"), r.get("t")
        if area not in AREAS or kind not in TYPES:
            continue
        try:
            m2 = float(r.get("m2") or 0)
            price = int(r.get("price") or 0)
        except (TypeError, ValueError):
            continue
        if m2 <= 0 or price <= 0 or (r.get("date") or "") < from_date:
            continue
        for label, lo, hi in BANDS:
            if lo <= m2 < hi:
                key = f"{area}|{kind}|{label}"
                cur = out.get(key)
                if cur is None or price > cur["price"]:
                    out[key] = {"price": price, "apt": str(r.get("apt") or "")}
                break
    return out


def compute_prev(old, today):
    """직전 기준 요약(prev_date, prev_high)을 계산합니다.

    - 같은 날 재실행(old.updated 가 오늘 날짜이거나 old.prev_date == today)이면
      그날 첫 실행 때 저장한 prev(어제 기준)를 그대로 보존합니다.
      (같은 날 다시 fetch 해도 '어제 vs 오늘' 비교 기준이 날아가지 않게)
    - 날짜가 바뀐 첫 실행이면 old.updated 의 날짜를 prev_date 로, old.rows(직전 데이터)를
      '오늘 기준 3개월 창'으로 집계한 최고가를 prev_high 로 저장합니다.
      (창 기준일을 today 로 맞춰야 3개월 창이 하루 밀리면서 생기는 가짜 최고가 변동이 없음)
    """
    old = old if isinstance(old, dict) else {}
    today = str(today)[:10]
    old_date = str(old.get("updated") or "")[:10] or today
    stored = old.get("prev_date")
    has_prev = isinstance(old.get("prev_high"), dict)
    if has_prev and (old_date == today or stored == today):
        return (stored or old_date), old["prev_high"]
    return old_date, compute_high(old.get("rows") or [], today)


def update_payload(old, fetched_rows, now):
    """직전 data.json(old dict 또는 None)과 이번에 받은 rows 로 새 data.json payload 를 만듭니다."""
    today = now.strftime("%Y-%m-%d")
    rows = [dict(r) for r in fetched_rows]
    rows.sort(key=lambda x: x["date"], reverse=True)
    prev_date, prev_high = None, {}
    if isinstance(old, dict) and isinstance(old.get("rows"), list) and old["rows"]:
        mark_new(rows, old["rows"], today)
        prev_date, prev_high = compute_prev(old, today)
    new_today_count = sum(1 for r in rows if r.get("seen") == today)
    return {
        "updated": now.strftime("%Y-%m-%d %H:%M"),
        "prev_date": prev_date,
        "prev_high": prev_high,
        "new_today_count": new_today_count,
        "rows": rows,
    }


def main():
    key = os.environ["SERVICE_KEY"].strip()
    now = dt.datetime.now(KST)
    rows = []
    for ym in months(now, MONTHS):
        for code in (DONGTAN_GU, BYEONGJEOM_GU, GUNPO):
            for kind in API:
                rows += fetch(kind, code, ym, key)
    if not rows:
        raise RuntimeError("받은 거래가 0건입니다. 지역코드와 활용신청 상태를 확인하세요.")
    out = pathlib.Path("site/data.json")
    old = None
    if out.exists():  # 직전 data.json 이 있으면 어제 대비 비교 기준을 함께 저장
        try:
            old = json.loads(out.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            old = None  # 깨진 기존 파일은 비교 대상 없이 새로 씀
    payload = update_payload(old, rows, now)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                   encoding="utf-8")
    prev = f" · 직전 기준일 {payload['prev_date']}" if payload["prev_date"] else ""
    print(f"{len(payload['rows'])}건 저장 · 오늘 신규 {payload['new_today_count']}건{prev}")


if __name__ == "__main__":
    main()
