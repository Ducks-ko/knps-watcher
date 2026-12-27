# -*- coding: utf-8 -*-
"""
국립공원 생태탐방원 잔여 알림 스크립트 (진단 출력 포함)
"""

import json
import os
import re
from datetime import date, timedelta

import requests
import holidays

PARKS = {
    "북한산": "B971002",
    "설악산": "B301002",
    "변산반도": "B183001",
    "내장산": "B331001",
    "소백산": "B123002",
    "계룡산": "B163001",
}

URL = "https://reservation.knps.or.kr/eco/searchEcoMonthReservation.do"
STATE_FILE = "state.json"

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")

KR_HOLIDAYS = holidays.KR()

DAY_RE = re.compile(r"(\d{1,2})\s*(일|월|화|수|목|금|토)(?!\S)")
COUNT_RE = re.compile(r"생활관\s*:\s*잔여\s*\*?\s*(\d+)\s*\*?\s*개")
MONTH_HEADER_RE = re.compile(r"(\d{4})년\s*(\d{1,2})월")


def next_year_month(year: int, month: int) -> tuple:
    if month == 12:
        return year + 1, 1
    return year, month + 1


_session = requests.Session()
_warmed = False


def fetch_month_text(dept_id: str, year: int, month: int) -> str:
    global _warmed
    base = "https://reservation.knps.or.kr"
    page = base + "/eco/searchEcoReservation.do"
    ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
    headers = {
        "User-Agent": ua,
        "Accept-Language": "ko-KR,ko;q=0.9",
        "Origin": base,
        "Referer": page,
        "X-Requested-With": "XMLHttpRequest",
    }

    if not _warmed:
        r1 = _session.get(page, headers={"User-Agent": ua}, timeout=15)
        print(f"[진단] 사전접속 status={r1.status_code}, 쿠키이름={list(_session.cookies.keys())}")
        r2 = _session.post(
            base + "/common/getKnpsKey.do",
            json={"prdDvcd": "E"},
            headers={**headers, "Content-Type": "application/json; charset=UTF-8"},
            timeout=15,
        )
        print(f"[진단] getKnpsKey status={r2.status_code}, 길이={len(r2.text)}")
        try:
            data = r2.json()
            if isinstance(data, dict):
                print("[진단] getKnpsKey JSON 키:", {k: (type(v).__name__, len(str(v))) for k, v in data.items()})
            else:
                print("[진단] getKnpsKey JSON 타입:", type(data).__name__, "길이", len(str(data)))
        except Exception:
            print("[진단] getKnpsKey 응답이 JSON이 아님, 앞 20자:", r2.text[:20].replace("\n", " "))
        print(f"[진단] 키 호출 후 쿠키이름={list(_session.cookies.keys())}")
        _warmed = True

    payload = {"deptId": dept_id, "year": str(year), "month": f"{month:02d}", "ctgType": "01"}
    res = _session.post(
        base + "/eco/searchEcoMonthReservation.do",
        data=payload,
        headers={**headers, "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8"},
        timeout=15,
    )
    print(f"[진단] {dept_id} {year}-{month:02d}: status={res.status_code}, 응답크기={len(res.text)}")
    res.raise_for_status()

    from bs4 import BeautifulSoup
    soup = BeautifulSoup(res.text, "html.parser")
    text = soup.get_text("\n", strip=True)
    print(f"[진단] 빈화면 여부={'선택된 생태탐방원이 없습니다' in text}")
    return text


def parse_availability(text: str) -> dict:
    matches = list(DAY_RE.finditer(text))
    result = {}
    for i, m in enumerate(matches):
        day = int(m.group(1))
        if not (1 <= day <= 31):
            continue
        start = m.end()
        end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        segment = text[start:end]
        counts = COUNT_RE.findall(segment)
        if counts:
            result[day] = sum(int(c) for c in counts)
    return result


def detect_rendered_month(text: str):
    m = MONTH_HEADER_RE.search(text)
    if m:
        return int(m.group(1)), int(m.group(2))
    return None


def is_off_day(d: date) -> bool:
    return d.weekday() >= 5 or d in KR_HOLIDAYS


def is_alert_day(d: date) -> bool:
    if not is_off_day(d):
        return False
    return is_off_day(d + timedelta(days=1))


def load_state() -> dict:
    if os.path.exists(STATE_FILE):
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    return {}


def save_state(state: dict) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def send_telegram(message: str) -> None:
    if not TELEGRAM_TOKEN or not TELEGRAM_CHAT_ID:
        print("[경고] 텔레그램 토큰/챗ID가 설정되지 않아 메시지를 보내지 않습니다.")
        print(message)
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    resp = requests.post(url, data={"chat_id": TELEGRAM_CHAT_ID, "text": message}, timeout=15)
    if resp.status_code != 200:
        print(f"[경고] 텔레그램 전송 실패: {resp.status_code} {resp.text}")


def main():
    today = date.today()
    this_ym = (today.year, today.month)
    next_ym = next_year_month(*this_ym)
    target_months = [this_ym, next_ym]

    old_state = load_state()
    new_state = {}
    newly_available = []

    for park_name, dept_id in PARKS.items():
        park_state = {}

        for year, month in target_months:
            ym_key = f"{year:04d}-{month:02d}"
            try:
                text = fetch_month_text(dept_id, year, month)
                print(
                    f"[진단] {park_name} {ym_key}: 텍스트길이={len(text)}, "
                    f"'생활관' 포함={'생활관' in text}, '잔여' 포함={'잔여' in text}"
                )
                if park_name == "내장산":
                    print("[진단] 내장산 응답 앞부분:", text[:500].replace("\n", " | "))
                rendered = detect_rendered_month(text)
                if rendered and rendered != (year, month):
                    print(
                        f"[알림] {park_name}: {year}-{month:02d} 요청했지만 "
                        f"실제로는 {rendered[0]}-{rendered[1]:02d} 데이터를 받았습니다."
                    )
                availability = parse_availability(text)
                print(f"[확인] {park_name} {ym_key}: {len(availability)}일 데이터 조회")
            except Exception as e:
                print(f"[오류] {park_name} {ym_key} 조회 실패: {e}")
                continue

            park_state[ym_key] = availability
            old_availability = old_state.get(dept_id, {}).get(ym_key, {})

            for day, count in availability.items():
                try:
                    d = date(year, month, day)
                except ValueError:
                    continue

                if not is_alert_day(d):
                    continue
                if count <= 0:
                    continue

                old_count = old_availability.get(str(day), old_availability.get(day, 0))
                if old_count in (0, None):
                    newly_available.append((park_name, d, count))

        new_state[dept_id] = park_state

    save_state(new_state)

    if newly_available:
        lines = ["🏕 생태탐방원 빈자리 알림! (토요일 / 연휴 시작~종료 전날)\n"]
        for park_name, d, count in sorted(newly_available, key=lambda x: x[1]):
            weekday_kr = ["월", "화", "수", "목", "금", "토", "일"][d.weekday()]
            lines.append(f"- {park_name} {d.month}월 {d.day}일({weekday_kr}) : 잔여 {count}개")
        lines.append("\n예약 페이지에서 직접 예약해 주세요:")
        lines.append("https://res.knps.or.kr/eco/searchEcoReservation.do")
        send_telegram("\n".join(lines))
        print("알림 전송 완료:")
        print("\n".join(lines))
    else:
        print("새로 생긴 빈자리(토요일/연휴 대상일)가 없습니다.")


if __name__ == "__main__":
    main()
