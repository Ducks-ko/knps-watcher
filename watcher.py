# -*- coding: utf-8 -*-
"""
국립공원 생태탐방원 잔여 알림 스크립트 (Playwright 버전)
 - 실제 브라우저로 사이트의 월 조회 동작(getKnpsKey -> 폼 제출)을 그대로 수행
 - 날짜는 data-usedt 속성에서 읽음
 - 조회 이상이 전체로 번지면 텔레그램으로 1회 경고
"""

import json
import os
import re
from datetime import date, timedelta

import requests
import holidays
from bs4 import BeautifulSoup
from playwright.sync_api import sync_playwright

PARKS = {
    "북한산": "B971002",
    "설악산": "B301002",
    "변산반도": "B183001",
    "내장산": "B331001",
    "소백산": "B123002",
    "계룡산": "B163001",
}

PAGE_URL = "https://reservation.knps.or.kr/eco/searchEcoReservation.do"
STATE_FILE = "state.json"

TELEGRAM_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID")

today = date.today()
KR_HOLIDAYS = holidays.KR(years=range(today.year, today.year + 3))

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

KEY_JS = """
async () => {
  const r = await fetch('/common/getKnpsKey.do', {
    method: 'POST',
    headers: {'Content-Type': 'application/json; charset=utf-8'},
    body: JSON.stringify({prdDvcd: 'E'})
  });
  return r.status;
}
"""

SUBMIT_JS = """
([deptId, year, month]) => {
  const f = document.createElement('form');
  f.method = 'post';
  f.action = '/eco/searchEcoMonthReservation.do';
  const vals = {deptId: deptId, year: year, month: month, ctgType: '01'};
  for (const k in vals) {
    const i = document.createElement('input');
    i.type = 'hidden'; i.name = k; i.value = vals[k];
    f.appendChild(i);
  }
  document.body.appendChild(f);
  f.submit();
}
"""


def next_year_month(year: int, month: int) -> tuple:
    if month == 12:
        return year + 1, 1
    return year, month + 1


def fetch_month_html(page, dept_id: str, year: int, month: int) -> str:
    """월별 조회 화면에서 사이트의 getData 함수를 호출해 달력을 받는다."""
    args = [dept_id, str(year), f"{month:02d}"]

    # getData가 없는 화면이면, 한 번 제출해서 월별 화면으로 먼저 이동
    if not page.evaluate("() => typeof getData === 'function'"):
        with page.expect_navigation(wait_until="domcontentloaded", timeout=30000):
            page.evaluate(SUBMIT_JS, args)
        has_fn = page.evaluate("() => typeof getData === 'function'")
        print(f"[진단] 월별 화면 이동, getData 있음={has_fn}")

    with page.expect_navigation(wait_until="domcontentloaded", timeout=30000):
        page.evaluate("([d, y, m]) => { getData(d, y, m, '01'); }", args)
    return page.content()


def parse_availability(html: str) -> dict:
    """{date: 생활관 잔여수}. 판매상태 N + 달력사용 Y가 아니면 0 처리."""
    soup = BeautifulSoup(html, "html.parser")
    result = {}
    for cell in soup.select("div.calendar-cell[data-usedt]"):
        try:
            d = date.fromisoformat(cell.get("data-usedt", ""))
        except ValueError:
            continue
        em = cell.select_one("li em")
        digits = re.sub(r"\D", "", em.get_text()) if em else ""
        count = int(digits) if digits else 0
        if cell.get("data-prdsalstcd") != "N" or cell.get("data-calyn") != "Y":
            count = 0
        result[d] = count
    return result


def is_off_day(d: date) -> bool:
    return d.weekday() >= 5 or d in KR_HOLIDAYS


def is_alert_day(d: date) -> bool:
    """쉬는 날이면서 다음날도 쉬는 날(토요일, 연휴 중간 등)만 알림."""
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
    this_ym = (today.year, today.month)
    target_months = [this_ym, next_year_month(*this_ym)]

    old_state = load_state()
    new_state = {}
    newly_available = []
    total_requests = 0
    blank_count = 0

    with sync_playwright() as p:
        browser = p.chromium.launch(channel="chrome", headless=False)
        ctx = browser.new_context(locale="ko-KR")
        page = ctx.new_page()
        page.goto(PAGE_URL, wait_until="domcontentloaded", timeout=30000)
        print(f"[진단] 시작 페이지 로드: {page.title()}")

        for park_name, dept_id in PARKS.items():
            park_state = {}
            old_park = old_state.get(dept_id, {})

            for year, month in target_months:
                ym_key = f"{year:04d}-{month:02d}"
                total_requests += 1
                try:
                    html = fetch_month_html(page, dept_id, year, month)
                    parsed = parse_availability(html)
                except Exception as e:
                    print(f"[오류] {park_name} {ym_key} 조회 실패: {e}")
                    blank_count += 1
                    if ym_key in old_park:
                        park_state[ym_key] = old_park[ym_key]
                    try:
                        page.goto(PAGE_URL, wait_until="domcontentloaded", timeout=30000)
                    except Exception:
                        pass
                    continue

                availability = {d.day: c for d, c in parsed.items()
                                if (d.year, d.month) == (year, month)}

                if not availability:
                    blank_count += 1
                    print(f"[경고] {park_name} {ym_key}: 달력 데이터 없음 "
                          f"(빈화면={'선택된 생태탐방원이 없습니다' in html}, 길이={len(html)})")
                    if ym_key in old_park:
                        park_state[ym_key] = old_park[ym_key]
                    continue

                open_days = sum(1 for c in availability.values() if c > 0)
                print(f"[확인] {park_name} {ym_key}: {len(availability)}일 조회, 잔여 있는 날 {open_days}일")

                park_state[ym_key] = {str(day): c for day, c in availability.items()}
                old_availability = old_park.get(ym_key, {})

                for day, count in availability.items():
                    d = date(year, month, day)
                    if not is_alert_day(d) or count <= 0:
                        continue
                    old_count = old_availability.get(str(day), old_availability.get(day, 0))
                    if old_count in (0, None):
                        newly_available.append((park_name, d, count))

            new_state[dept_id] = park_state

        browser.close()

    broken = total_requests > 0 and blank_count == total_requests
    was_broken = old_state.get("_meta", {}).get("broken", False)
    new_state["_meta"] = {"broken": broken}
    if broken and not was_broken:
        send_telegram("⚠️ 생태탐방원 조회 이상: 모든 공원의 달력 데이터를 받지 못했습니다. "
                      "사이트 변경 여부를 확인해 주세요.")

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
