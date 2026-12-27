"""국토교통부 아파트 실거래가를 받아 site/data.json 으로 저장합니다.
인증키는 환경변수 SERVICE_KEY (공공데이터포털의 '일반 인증키(Decoding)').

v4: 어제 대비 변동(오늘 새 거래·최고가 갱신)을 화면에 표시할 수 있도록
    prev_date, prev_high, new_today_count 를 data.json 에 함께 저장합니다.
    rows 각 행의 스키마(r, dong, apt, m2, floor, date, t, price, rent, seen)는 v3와 같습니다.

v5 (2026-12-27) 자동 업데이트 안정화:
  - 증분 수집(기본): 최근 3개월(이번 달·지난 달·지지난 달)만 새로 받아 지연신고·해제 거래를
    반영하고, 그보다 오래된 달(13개월 창 안)은 기존 site/data.json 의 행을 그대로 유지·병합합니다.
    (수집 단위: 13개월 전체 78개·94회 호출 → 증분 18개·21회 호출)
  - 전체 동기화(--full): 13개월 전체를 새로 받습니다. 일요일 실행과
    site/data.json 이 없거나 비었을 때 자동으로 사용됩니다.
  - --months N: 새로 받을 최근 개월 수 (기본 3, 1~13). --full 과 함께 쓰면 전체 수집 개월 수.
  - 요청 사이 0.3초 간격. 네트워크 오류·HTTP 429/5xx·XML 파싱 실패(HTML 오류 페이지 등)·
    일시적 API resultCode 오류는 3·8·20·40초 대기 후 최대 4회 재시도합니다.
  - 증분 모드에서 재시도까지 실패하면 기존 캐시가 있는 (월·지역·유형)은 경고만 남기고
    기존 데이터를 유지합니다. 인증키 오류 같은 영구 오류와 전체 0건 실패는 즉시 실패합니다.
  - 로그에는 SERVICE_KEY 를 절대 출력하지 않습니다.
  - 임시 파일에 쓴 뒤 os.replace 로 원자적으로 저장합니다.
"""
import argparse
import datetime as dt
import http.client
import json
import os
import pathlib
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

MONTHS = 13           # data.json 에 유지하는 전체 개월 수 (trade.html 의 13개월 창과 동일)
RECENT_MONTHS = 3     # 증분 수집 시 새로 받는 최근 개월 수
REQUEST_GAP = 0.3     # 요청 사이 최소 간격(초)
RETRY_WAITS = (3, 8, 20, 40)  # 실패 후 대기(초) — 최대 4회 재시도(총 5회 시도)
TIMEOUT = 30          # 요청 타임아웃(초)

BASE = "https://apis.data.go.kr/1613000"
API = {
    "trade": "/RTMSDataSvcAptTradeDev/getRTMSDataSvcAptTradeDev",
    "rent": "/RTMSDataSvcAptRent/getRTMSDataSvcAptRent",
}
KINDS = ("trade", "rent")
DONGTAN_GU, BYEONGJEOM_GU, GUNPO = "41597", "41595", "41410"
CODES = (DONGTAN_GU, BYEONGJEOM_GU, GUNPO)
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

# 공공데이터포털 공통 resultCode 분류
#   00/000 정상 · 03 NODATA(totalCount 0 이면 데이터 없음) · 01/02/04/05 일시적 서버·통신 오류
#   10·11·12·13·20·21·22·30·31·32·33 은 요청·인증키 문제 → 재시도 없이 즉시 실패
PERMANENT_CODES = {"10", "11", "12", "13", "20", "21", "22", "30", "31", "32", "33"}
PERMANENT_HINTS = (
    "SERVICE_KEY", "NOT_REGISTERED", "ACCESS_DENIED", "DEADLINE", "UNREGISTERED_IP",
    "UNSIGNED", "INVALID_REQUEST", "MANDATORY_REQUEST", "NO_OPENAPI_SERVICE", "인증키",
)


class ApiError(Exception):
    """API 응답 오류."""


class TransientError(ApiError):
    """잠시 뒤 재시도하면 나아질 수 있는 오류."""


class PermanentError(ApiError):
    """재시도해도 소용없는 영구 오류(인증키·요청 오류 등)."""


_KEY_PARAM_RE = re.compile(r"(serviceKey=)[^&\s\"']+", re.IGNORECASE)


def redact(text, key=""):
    """로그에 인증키가 새어 나가지 않도록 가립니다."""
    text = _KEY_PARAM_RE.sub(r"\1***", str(text))
    if key and len(key) >= 4:
        forms = {key, urllib.parse.quote(key, safe=""), urllib.parse.quote_plus(key)}
        for form in sorted(forms, key=len, reverse=True):
            if len(form) >= 4:
                text = text.replace(form, "***")
    return text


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


def _first_text(root, names):
    for name in names:
        value = root.findtext(f".//{name}")
        if value is not None and value.strip() != "":
            return value.strip()
    return ""


def _total_count(root):
    try:
        return int(str(root.findtext(".//totalCount") or "0").strip() or 0)
    except ValueError:
        return 0


def check_result(root):
    """XML 헤더의 resultCode 를 확인합니다. 정상이면 ('00' 또는 '03', 메시지)를 돌려줍니다."""
    code = _first_text(root, ("resultCode", "returnReasonCode", "returnCode"))
    msg = _first_text(root, ("resultMsg", "returnAuthMsg"))
    if code in ("00", "000"):
        return "00", msg
    if code == "03" and _total_count(root) == 0:
        return "03", msg  # 데이터 없음 → 0건으로 처리
    upper = msg.upper()
    if code in PERMANENT_CODES or any(hint in upper for hint in PERMANENT_HINTS):
        raise PermanentError(f"API 오류: {code} {msg}".strip())
    if not code and not msg:
        raise TransientError("API 응답에 resultCode 가 없습니다 (예상 밖 응답)")
    raise TransientError(f"API 오류(일시적): {code} {msg}".strip())


def parse(xml_bytes, kind, code):
    """XML 응답을 rows, totalCount 로 바꿉니다. HTML 오류 페이지 등은 TransientError."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as e:
        raise TransientError(f"XML 파싱 실패(HTML 오류 페이지일 수 있음): {e}") from None
    result, _ = check_result(root)
    if result == "03":
        return [], 0
    rows = []
    for item in root.iter("item"):
        v = {c.tag: (c.text or "").strip() for c in item}
        if v.get("cdealType") == "O":  # 계약 해제 건 제외
            continue
        dong = v.get("umdNm", "")
        area = area_name(code, dong)
        if area is None:
            continue
        try:
            date = f"{int(v['dealYear'])}-{int(v['dealMonth']):02d}-{int(v['dealDay']):02d}"
            m2 = number(v.get("excluUseAr"))
        except (KeyError, ValueError):
            continue
        row = {
            "r": area,
            "dong": dong,
            "apt": v.get("aptNm", ""),
            "m2": m2,
            "floor": v.get("floor", ""),
            "date": date,
        }
        if kind == "trade":
            row.update(t="매매", price=int(number(v.get("dealAmount"))), rent=0)
        else:
            monthly = int(number(v.get("monthlyRent")))
            row.update(t="월세" if monthly else "전세",
                       price=int(number(v.get("deposit"))), rent=monthly)
        rows.append(row)
    return rows, _total_count(root)


_last_request_at = 0.0


def _throttle():
    """요청 사이 REQUEST_GAP 초 이상 간격을 보장합니다."""
    global _last_request_at
    wait = REQUEST_GAP - (time.monotonic() - _last_request_at)
    if wait > 0:
        time.sleep(wait)
    _last_request_at = time.monotonic()


def fetch_page(kind, code, ym, key, page):
    """한 페이지를 받아 (rows, totalCount) 를 돌려줍니다. 일시적 실패는 백오프 재시도."""
    query = urllib.parse.urlencode({
        "serviceKey": key, "LAWD_CD": code, "DEAL_YMD": ym,
        "pageNo": page, "numOfRows": 1000,
    })
    url = f"{BASE}{API[kind]}?{query}"
    attempts = len(RETRY_WAITS) + 1
    last = None
    for attempt in range(attempts):
        try:
            _throttle()
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            try:
                with urllib.request.urlopen(req, timeout=TIMEOUT) as res:
                    body = res.read()
            except urllib.error.HTTPError as e:
                if e.code == 429 or 500 <= e.code < 600:
                    raise TransientError(f"HTTP {e.code}") from None
                raise PermanentError(f"HTTP {e.code}") from None
            except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
                reason = getattr(e, "reason", None) or e
                raise TransientError(f"네트워크 오류: {type(e).__name__} {reason}") from None
            return parse(body, kind, code)
        except PermanentError:
            raise
        except TransientError as e:
            last = e
            if attempt + 1 < attempts:
                wait = RETRY_WAITS[attempt]
                print(f"  경고: {kind}/{code}/{ym} p{page} 시도 {attempt + 1}/{attempts} 실패 "
                      f"({redact(e, key)}) → {wait}초 후 재시도", file=sys.stderr, flush=True)
                time.sleep(wait)
    raise TransientError(
        f"{kind}/{code}/{ym} p{page}: {redact(last, key)} ({attempts}회 시도 모두 실패)") from None


def fetch(kind, code, ym, key):
    """(유형, 지역코드, 년월) 한 달치 전체 행을 받습니다."""
    rows, page = [], 1
    while True:
        got, total = fetch_page(kind, code, ym, key, page)
        rows += got
        if not got or page * 1000 >= total:
            return rows
        page += 1


def row_key(r):
    return tuple(r[k] for k in ("t", "r", "dong", "apt", "m2", "floor", "date", "price", "rent"))


def ym_of(date_str):
    """'2026-12-24' → '202612'"""
    return str(date_str or "")[:7].replace("-", "")[:6]


def coverage_of(row):
    """행이 어느 (kind, code, ym) 수집 결과에 속하는지. 증분 병합·캐시 판정용."""
    area = row.get("r")
    if area == "산본":
        code = GUNPO
    elif area == "병점":
        code = BYEONGJEOM_GU
    elif area in ("동탄1", "동탄2"):
        code = DONGTAN_GU
    else:
        return None
    t = row.get("t")
    if t == "매매":
        kind = "trade"
    elif t in ("전세", "월세"):
        kind = "rent"
    else:
        return None
    ym = ym_of(row.get("date"))
    if len(ym) != 6 or not ym.isdigit():
        return None
    return (kind, code, ym)


def unit_label(unit):
    kind, code, ym = unit
    return f"{ym} {kind}/{code}"


def build_units(yms):
    """수집 단위 목록: 기존 fetch 순서(년월 → 지역코드 → 유형)를 그대로 유지합니다."""
    return [(kind, code, ym) for ym in yms for code in CODES for kind in KINDS]


def merge_rows(old_rows, fresh_results, window_yms):
    """증분 병합.

    - fresh_results: {(kind, code, ym): [rows]} — 이번에 성공한 수집 결과.
      해당 (kind, code, ym) 의 기존 행은 새 결과로 교체합니다(해제 거래 제외 반영).
    - 수집에 실패해 캐시를 유지하는 (kind, code, ym) 의 기존 행과, 이번에 받지 않은
      오래된 달의 기존 행은 그대로 유지합니다.
    - window_yms(13개월 창) 밖으로 밀려난 행은 제거합니다.
    """
    covered = set(fresh_results)
    merged = []
    for r in old_rows:
        if not isinstance(r, dict):
            continue
        if ym_of(r.get("date")) not in window_yms:
            continue  # 13개월 창 밖 → 제거
        if coverage_of(r) in covered:
            continue  # 이번에 새로 받은 데이터로 교체됨
        merged.append(r)
    for unit in fresh_results:
        merged.extend(dict(r) for r in fresh_results[unit])
    return merged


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


def load_old(out):
    """기존 site/data.json 을 읽습니다. 없거나 깨졌으면 None."""
    out = pathlib.Path(out)
    if not out.exists():
        return None
    try:
        data = json.loads(out.read_text(encoding="utf-8"))
    except (ValueError, OSError) as e:
        print(f"경고: 기존 {out} 를 읽지 못했습니다 ({type(e).__name__}). 새로 수집합니다.",
              file=sys.stderr, flush=True)
        return None
    if not isinstance(data, dict) or not isinstance(data.get("rows"), list):
        return None
    return data


def save_payload(out, payload):
    """임시 파일에 쓴 뒤 os.replace 로 원자적으로 교체합니다."""
    out = pathlib.Path(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    fd, tmp_name = tempfile.mkstemp(prefix=".data.json.", suffix=".tmp", dir=str(out.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, out)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def now_kst():
    return dt.datetime.now(KST)


def parse_args(argv=None):
    p = argparse.ArgumentParser(
        description="국토교통부 아파트 실거래가를 받아 site/data.json 으로 저장합니다. "
                    "기본은 최근 3개월 증분 수집 + 기존 data.json 병합입니다.")
    p.add_argument("--full", action="store_true",
                   help="13개월 전체 동기화 (일요일 실행과 기존 data.json 이 없을 때 자동 적용)")
    p.add_argument("--months", type=int, default=None, metavar="N",
                   help="새로 받을 최근 개월 수 (기본 3, 1~13). --full 과 함께 쓰면 전체 수집 개월 수")
    args = p.parse_args(argv)
    if args.months is not None and not 1 <= args.months <= MONTHS:
        p.error(f"--months 는 1~{MONTHS} 사이여야 합니다.")
    return args


def main(argv=None):
    args = parse_args(argv)
    key = os.environ.get("SERVICE_KEY", "").strip()
    if not key:
        print("오류: 환경변수 SERVICE_KEY 가 비어 있습니다.", file=sys.stderr)
        return 2

    now = now_kst()
    out = pathlib.Path("site/data.json")
    old = load_old(out)
    old_rows = old["rows"] if old else []

    full = bool(args.full)
    if not full and not old_rows:
        full = True
        print("기존 site/data.json 이 없거나 비어 있어 이번 실행은 13개월 전체 수집으로 진행합니다.",
              flush=True)

    if full:
        total_n = args.months or MONTHS
        fetch_yms = list(months(now, total_n))
        window_yms = set(fetch_yms)
    else:
        fetch_n = args.months or RECENT_MONTHS
        fetch_yms = list(months(now, fetch_n))
        window_yms = set(months(now, max(MONTHS, fetch_n)))  # 유지할 13개월 창

    units = build_units(fetch_yms)
    cache_units = {coverage_of(r) for r in old_rows if isinstance(r, dict)}
    cache_units.discard(None)

    mode = "전체" if full else "증분"
    print(f"[{mode}] 수집 개월 {', '.join(fetch_yms)} · {len(units)}개 단위(유형·지역·월) · 기존 {len(old_rows)}건",
          flush=True)

    fresh, failed = {}, []
    for i, unit in enumerate(units, 1):
        kind, code, ym = unit
        try:
            rows = fetch(kind, code, ym, key)
        except PermanentError as e:
            print(f"오류(영구): {redact(e, key)} — 수집을 중단합니다.", file=sys.stderr, flush=True)
            print("인증키(SERVICE_KEY) 또는 요청 형식을 확인하세요. site/data.json 은 변경하지 않았습니다.",
                  file=sys.stderr)
            return 1
        except TransientError as e:
            failed.append((unit, str(e)))
            print(f"  [{i}/{len(units)}] {kind}/{code}/{ym}: 실패 — {redact(e, key)}",
                  file=sys.stderr, flush=True)
            continue
        fresh[unit] = rows
        print(f"  [{i}/{len(units)}] {kind}/{code}/{ym}: {len(rows)}건", flush=True)

    # 부분 실패 처리: 증분 모드에서 기존 캐시가 있는 단위는 경고만 남기고 기존 데이터를 유지
    fatal, cached_fail = [], []
    for unit, msg in failed:
        if not full and unit in cache_units:
            cached_fail.append((unit, msg))
            print(f"  경고: {unit_label(unit)} 수집 실패 → 기존 캐시 유지 ({redact(msg, key)})",
                  file=sys.stderr, flush=True)
        else:
            fatal.append((unit, msg))

    fresh_count = sum(len(v) for v in fresh.values())
    if not fresh or fresh_count == 0:
        print("오류: 이번 실행에서 받은 거래가 0건입니다(전체 실패). "
              "지역코드·활용신청 상태·API 상태를 확인하세요.", file=sys.stderr)
        return 1
    if fatal:
        for unit, msg in fatal:
            print(f"오류: {unit_label(unit)} 실패 (기존 캐시 없음) — {redact(msg, key)}",
                  file=sys.stderr, flush=True)
        print(f"수집 실패 {len(fatal)}건으로 중단합니다. site/data.json 은 변경하지 않았습니다.",
              file=sys.stderr)
        return 1

    if full:
        rows = [dict(r) for unit in fresh for r in fresh[unit]]
    else:
        rows = merge_rows(old_rows, fresh, window_yms)

    payload = update_payload(old, rows, now)
    save_payload(out, payload)
    prev = f" · 직전 기준일 {payload['prev_date']}" if payload["prev_date"] else ""
    extra = f" · 실패 {len(cached_fail)}회는 기존 캐시 유지" if cached_fail else ""
    print(f"{len(payload['rows'])}건 저장 · 오늘 신규 {payload['new_today_count']}건{prev}{extra}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
