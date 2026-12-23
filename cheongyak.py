"""경기도 아파트 분양 일정(청약홈 + LH 분양주택)을 받아 site/cheongyak.json 으로 저장합니다.
인증키는 환경변수 SERVICE_KEY. 한쪽 접속이 실패하면 그쪽은 직전 자료를 유지합니다."""
import datetime as dt
import json
import os
import pathlib
import time
import urllib.parse
import urllib.request

HOME_URL = "https://api.odcloud.kr/api/ApplyhomeInfoDetailSvc/v1/getAPTLttotPblancDetail"
LH_URL = "https://apis.data.go.kr/B552555/lhLeaseNoticeInfo1/lhLeaseNoticeInfo1"
OUT = pathlib.Path("site/cheongyak.json")
KST = dt.timezone(dt.timedelta(hours=9))


def get_json(url, params):
    full = url + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(full, headers={"User-Agent": "Mozilla/5.0"})
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=30) as res:
                return json.loads(res.read().decode("utf-8"))
        except OSError:
            if attempt == 2:
                raise
            time.sleep(5)


def day(value):
    """'20261224', '2026.12.24', '2026-12-24' -> '2026-12-24'. 없으면 None"""
    digits = "".join(c for c in str(value or "") if c.isdigit())[:8]
    return f"{digits[:4]}-{digits[4:6]}-{digits[6:]}" if len(digits) == 8 else None


def home_item(r):
    steps = [
        ("모집공고", r.get("RCRIT_PBLANC_DE"), None),
        ("특별공급", r.get("SPSPLY_RCEPT_BGNDE"), r.get("SPSPLY_RCEPT_ENDDE")),
        ("1순위", r.get("GNRL_RNK1_CRSPAREA_RCPTDE"), r.get("GNRL_RNK1_ETC_AREA_RCPTDE")),
        ("2순위", r.get("GNRL_RNK2_CRSPAREA_RCPTDE"), r.get("GNRL_RNK2_ETC_AREA_RCPTDE")),
        ("당첨발표", r.get("PRZWNER_PRESNATN_DE"), None),
        ("계약", r.get("CNTRCT_CNCLS_BGNDE"), r.get("CNTRCT_CNCLS_ENDDE")),
    ]
    return {
        "id": f"home-{r.get('HOUSE_MANAGE_NO')}-{r.get('PBLANC_NO')}",
        "src": "청약홈",
        "name": r.get("HOUSE_NM") or "",
        "addr": r.get("HSSPLY_ADRES") or "",
        "units": r.get("TOT_SUPLY_HSHLDCO"),
        "start": day(r.get("SPSPLY_RCEPT_BGNDE")) or day(r.get("RCEPT_BGNDE")),
        "end": day(r.get("RCEPT_ENDDE")),
        "url": r.get("PBLANC_URL") or "",
        "steps": [{"n": n, "s": day(s), "e": day(e)} for n, s, e in steps if day(s)],
    }


def fetch_home(key, since):
    items, page = [], 1
    while True:
        body = get_json(HOME_URL, {"serviceKey": key, "page": page, "perPage": 100,
                                   "cond[SUBSCRPT_AREA_CODE_NM::EQ]": "경기",
                                   "cond[RCRIT_PBLANC_DE::GTE]": since.isoformat()})
        data = body["data"]
        items += [home_item(r) for r in data]
        if not data or page * 100 >= int(body.get("matchCount") or 0):
            return items
        page += 1


def lh_item(r):
    steps = [("공고", day(r.get("PAN_NT_ST_DT") or r.get("PAN_DT"))), ("접수마감", day(r.get("CLSG_DT")))]
    return {
        "id": f"lh-{r.get('PAN_ID') or r.get('PAN_NM')}",
        "src": "LH",
        "name": r.get("PAN_NM") or "",
        "addr": r.get("CNP_CD_NM") or "",
        "units": None,
        "start": None,  # 목록 자료에는 접수 시작일이 없음
        "end": day(r.get("CLSG_DT")),
        "status": r.get("PAN_SS") or "",
        "url": r.get("DTL_URL") or "",
        "steps": [{"n": n, "s": s, "e": None} for n, s in steps if s],
    }


def fetch_lh(key, since, today):
    items, page = [], 1
    while True:
        body = get_json(LH_URL, {"serviceKey": key, "PG_SZ": 100, "PAGE": page,
                                 "UPP_AIS_TP_CD": "05", "CNP_CD": "41",
                                 "PAN_NT_ST_DT": since.strftime("%Y.%m.%d"),
                                 "CLSG_DT": (today + dt.timedelta(days=365)).strftime("%Y.%m.%d")})
        blocks = body if isinstance(body, list) else []
        header = next((b["resHeader"] for b in blocks if "resHeader" in b), None)
        if not header or header[0].get("SS_CODE") != "Y":
            raise RuntimeError("LH 응답 오류. 활용신청 상태를 확인하세요.")
        data = next((b["dsList"] for b in blocks if "dsList" in b), [])
        items += [lh_item(r) for r in data]
        if not data or page * 100 >= int(data[0].get("ALL_CNT") or 0):
            return items
        page += 1


def main():
    key = os.environ["SERVICE_KEY"].strip()
    now = dt.datetime.now(KST)
    today = now.date()
    since = today - dt.timedelta(days=120)
    old = json.loads(OUT.read_text(encoding="utf-8")) if OUT.exists() else {}
    items, updated, failed = [], dict(old.get("updated") or {}), []
    for src, job in (("청약홈", lambda: fetch_home(key, since)),
                     ("LH", lambda: fetch_lh(key, since, today))):
        try:
            got = job()
            updated[src] = now.strftime("%Y-%m-%d %H:%M")
            print(f"{src}: {len(got)}건")
        except Exception as err:  # 한쪽이 실패해도 다른 쪽은 저장
            got = [i for i in old.get("items", []) if i["src"] == src]
            failed.append(src)
            print(f"::warning::{src} 실패: {type(err).__name__} {err}".replace(key, "***"))
        items += got
    if len(failed) == 2:
        raise SystemExit("청약홈과 LH 모두 실패했습니다.")
    OUT.parent.mkdir(exist_ok=True)
    OUT.write_text(json.dumps({"updated": updated, "failed": failed, "items": items},
                              ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


if __name__ == "__main__":
    main()
