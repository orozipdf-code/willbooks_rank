import csv, json, os, time, argparse, re
from datetime import datetime, timezone, timedelta
from pathlib import Path

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    print("playwright가 없어요: pip3 install playwright")
    exit(1)

try:
    from bs4 import BeautifulSoup
except ImportError:
    print("beautifulsoup4가 없어요: pip3 install beautifulsoup4")
    exit(1)

KST = timezone(timedelta(hours=9))
HISTORY_FILE = "history.json"
STORES = ["kyobo", "aladin", "yes24"]
FIELDNAMES = ["수집시각", "순위", "제목", "저자", "출판사", "링크", "이미지URL", "이전순위", "순위변동"]


# 브라우저는 수집 한 번에 한 번만 켜서 모든 페이지에 다시 쓴다.
# (예전엔 페이지마다 켰다 껐다 해서, 수집 한 번에 20번 가까이 브라우저를 새로 띄웠다)
_pw = _browser = _context = None


def _get_context():
    global _pw, _browser, _context
    if _context is None:
        _pw = sync_playwright().start()
        launch_kwargs = {"headless": True}
        # GitHub 실행 서버에 이미 깔린 크롬이 있으면 그걸 쓴다(워크플로가 PW_CHANNEL=chrome 지정).
        channel = os.environ.get("PW_CHANNEL")
        if channel:
            launch_kwargs["channel"] = channel
        _browser = _pw.chromium.launch(**launch_kwargs)
        _context = _browser.new_context(user_agent=(
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
        ))
    return _context


def close_browser():
    global _pw, _browser, _context
    try:
        if _browser:
            _browser.close()
        if _pw:
            _pw.stop()
    finally:
        _pw = _browser = _context = None


def fetch_html(url):
    page = _get_context().new_page()
    try:
        page.goto(url, timeout=30000)
        page.wait_for_timeout(4000)
        return page.content()
    finally:
        page.close()


def parse_kyobo(html, now):
    soup = BeautifulSoup(html, "html.parser")
    ols = [ol for ol in soup.find_all("ol") if "grid" in (ol.get("class") or [])]
    books = []
    for ol in ols:
        for item in ol.find_all("li", recursive=False):
            title_a = item.find("a", class_=lambda c: c and "prod_link" in c and "line-clamp-2" in c)
            if not title_a:
                continue
            link = title_a.get("href", "")
            for span in title_a.find_all("span"):
                span.decompose()
            title = title_a.get_text(strip=True)
            rank_div = item.find("div", class_=lambda c: c and "block" in c and any("min-w" in x for x in c))
            rank_raw = rank_div.get_text(strip=True) if rank_div else str(len(books)+1)
            rank = str(len(books)+1)
            info_div = item.find("div", class_=lambda c: c and "line-clamp-2" in c and "break-all" in c)
            author = publisher = ""
            if info_div:
                date_span = info_div.find("span", class_="date")
                date_str = date_span.get_text(strip=True) if date_span else ""
                text = info_div.get_text(strip=True).replace(date_str, "").strip().rstrip("·")
                parts = [p.strip() for p in text.split("·") if p.strip()]
                author = parts[0] if parts else ""
                publisher = parts[1] if len(parts) > 1 else ""
            # 첫 번째 <img>는 체크박스 아이콘 — 표지 이미지를 별도 탐색
            img_tag = None
            for cand in item.find_all("img"):
                if cand.get("alt", "") == "check" or "ico_checkbox" in cand.get("src", ""):
                    continue
                img_tag = cand
                break
            img_url = ""
            if img_tag:
                src = img_tag.get("src", "")
                # 300x0 → 458x0 으로 고해상도 업그레이드, 버전 파라미터 제거
                img_url = src.replace("fit-in/300x0", "fit-in/458x0").split("?")[0]
                img_url = img_url.replace("http://", "https://")
            books.append({"수집시각": now, "순위": rank, "제목": title,
                           "저자": author, "출판사": publisher, "링크": link,
                           "이미지URL": img_url, "이전순위": "", "순위변동": ""})
    return books


def scrape_kyobo(now):
    books = []
    seen = set()
    for page in [1, 2, 3, 4, 5]:
        url = f"https://store.kyobobook.co.kr/bestseller/realtime?page={page}"
        html = fetch_html(url)
        page_books = parse_kyobo(html, now)
        for b in page_books:
            if b["제목"] not in seen:
                seen.add(b["제목"])
                books.append(b)
        print(f"  교보 {page}페이지: {len(page_books)}권 (누적 {len(books)}권)")
        if len(books) >= 100:
            break
    for i, b in enumerate(books):
        b["순위"] = str(i+1)
    return books[:100]


def aladin_ref_time(html, now):
    """알라딘 '지금 베스트' 페이지에 적힌 '오전 11시 현재'를 읽어 순위의 실제 기준 시각을 돌려준다.

    알라딘은 정시가 아니라 매시 11~30분 사이에 순위를 바꾼다. 수집 시각을 그대로 쓰면
    11:05 수집분(실제로는 10시 순위)이 홈페이지에 '11:00 기준'으로 표시된다.
    문구를 못 찾으면 수집 시각을 그대로 쓴다."""
    text = BeautifulSoup(html, "html.parser").get_text(" ")
    m = re.search(r"(오전|오후)\s*(\d{1,2})\s*시\s*현재", text)
    if not m:
        print("  알라딘 기준 시각 문구를 못 찾음 → 수집 시각 사용")
        return now
    hour = int(m.group(2)) % 12 + (12 if m.group(1) == "오후" else 0)
    cur = datetime.strptime(now, "%Y-%m-%d %H:%M").replace(tzinfo=KST)
    ref = cur.replace(hour=hour, minute=0)
    if ref > cur + timedelta(minutes=5):   # 자정 직후 '오후 11시 현재' → 전날
        ref -= timedelta(days=1)
    return ref.strftime("%Y-%m-%d %H:%M")


def parse_aladin_html(html, now, offset=0):
    soup = BeautifulSoup(html, "html.parser")
    books = []
    for div in soup.find_all("div", class_="ss_book_list"):
        title_a = div.find("a", class_="bo3")
        if not title_a:
            continue
        title = title_a.get_text(strip=True)
        link = title_a.get("href", "")
        li_items = div.find_all("li")
        author = publisher = ""
        for li in li_items:
            text = li.get_text(strip=True)
            if "지은이" in text or "옮긴이" in text or "저" in text:
                a_tags = li.find_all("a")
                names = [a.get_text(strip=True) for a in a_tags if a.get_text(strip=True)]
                if names:
                    publisher = names[-1]
                    author = ", ".join(names[:-1])
                break
        rank = str(offset + len(books) + 1)
        # ss_book_list 내부에 img가 없음 — 앞쪽 DOM에서 가장 가까운 cover 이미지 탐색
        img_tag = div.find_previous("img", src=lambda s: s and "cover" in s and "aladin" in s)
        img_url = ""
        if img_tag:
            src = img_tag.get("src", "")
            # cover150 → cover500 으로 고해상도 업그레이드
            img_url = src.replace("cover150", "cover500")
            img_url = img_url.replace("http://", "https://")
        books.append({"수집시각": now, "순위": rank, "제목": title,
                       "저자": author, "출판사": publisher, "링크": link,
                       "이미지URL": img_url, "이전순위": "", "순위변동": ""})
    return books


def scrape_aladin(now):
    books = []
    ref = now
    for page in [1, 2]:
        url = f"https://www.aladin.co.kr/shop/common/wbest.aspx?BestType=NowBest&BranchType=1&CID=0&page={page}&cnt=100&SortOrder=1"
        html = fetch_html(url)
        if page == 1:
            ref = aladin_ref_time(html, now)
            print(f"  알라딘 순위 기준 시각: {ref[11:]} (수집 {now[11:]})")
        page_books = parse_aladin_html(html, ref, offset=len(books))
        books.extend(page_books)
        if len(books) >= 100:
            break
    for i, b in enumerate(books):
        b["순위"] = str(i+1)
    return books[:100]


def clean_yes24_author(raw):
    """예스24 저자 문자열 정제.

    예스24 표기 규칙:
      '/' = 역할 구분자 (저자/역자, 글작가/그림작가 등)
      ',' = 같은 역할의 공동저자 구분자
    따라서 '/' 첫 번째 세그먼트만 저자 영역으로 처리하고
    이후 세그먼트(역자·편역자·그림작가 등)는 전부 무시한다.
    """
    # '저'/'역' 등 순수 역할 단어 단독 토큰은 이름으로 취급하지 않음
    ROLE_ONLY = {'저', '역', '글', '편', '감', '그림', '사진', '기획', '감수'}
    if not raw:
        return ""
    # UI 아티팩트 제거: "정보 더 보기" 이후 텍스트 전체 삭제
    raw = re.sub(r'정보\s*더\s*보기.*', '', raw)
    raw = re.sub(r'\s+', ' ', raw).strip()
    if not raw:
        return ""
    # '/' 이후는 지원 역할(역자·편역자·그림작가 등) → 첫 세그먼트만 처리
    first_segment = raw.split('/')[0].strip()
    # 쉼표·가운뎃점으로 공동저자 분리
    subparts = [sp.strip() for sp in re.split(r'[,·]', first_segment) if sp.strip()]
    authors = []
    for sp in subparts:
        # 괄호 안 역할 표기 제거: (글), (그림), (역) 등
        name = re.sub(r'\s*\([^)]*\)', '', sp).strip()
        # 복합 역할 접미사 제거 (공백 없이 붙어있어도 제거)
        name = re.sub(r'(편저|편역|번역|저자|역자|감수자|지은이|옮긴이|엮은이|저술|기획|편집|글그림)$', '', name).strip()
        # 단일 역할 접미사 제거 — 앞에 공백 있을 때만 (이름 내 글자 보호)
        name = re.sub(r'\s+(저|역|글|편|감|그림)$', '', name).strip()
        # "외 N명" 패턴: 이미 복수가 명시된 경우 → 첫 저자 + "외" 로 즉시 반환
        m = re.search(r'\s*외\s*\d*\s*명?', name)
        if m:
            name = name[:m.start()].strip()
            if name and name not in ROLE_ONLY:
                authors.append(name)
                return (authors[0] + " 외") if authors else (name + " 외" if name else "")
        # 순수 역할 단어 단독 토큰은 저자 목록에서 제외
        if name and name not in ROLE_ONLY:
            authors.append(name)
    if not authors:
        return raw
    return authors[0] if len(authors) == 1 else authors[0] + " 외"


def parse_yes24(html, now):
    soup = BeautifulSoup(html, "html.parser")
    books = []
    seen = set()
    for li in soup.find_all("li"):
        item_div = li.find("div", class_="itemUnit")
        if not item_div:
            continue
        rank_tag = item_div.find("em", class_="ico rank")
        rank = rank_tag.get_text(strip=True) if rank_tag else str(len(books)+1)
        title_a = item_div.find("a", class_="gd_name")
        if not title_a:
            continue
        title = title_a.get_text(strip=True)
        if title in seen:
            continue
        seen.add(title)
        link = title_a.get("href", "")
        if link and not link.startswith("http"):
            link = "https://www.yes24.com" + link
        auth_span = item_div.find("span", class_="info_auth")
        # separator=' ': 자식 태그 간 공백 보존 (이름 내 띄어쓰기 유지)
        raw_author = auth_span.get_text(separator=' ', strip=True) if auth_span else ""
        author = clean_yes24_author(raw_author)
        pub_span = item_div.find("span", class_="info_pub")
        publisher = pub_span.get_text(strip=True) if pub_span else ""
        # 이미지 URL: goods ID 로 직접 구성 (목록 페이지 XL 이미지)
        goods_id = link.split("/")[-1] if link else ""
        img_url = f"https://image.yes24.com/goods/{goods_id}/XL" if goods_id else ""
        books.append({"수집시각": now, "순위": rank, "제목": title,
                       "저자": author, "출판사": publisher, "링크": link,
                       "이미지URL": img_url, "이전순위": "", "순위변동": ""})
        if len(books) >= 100:
            break
    return books


def scrape_all(now):
    results = {}
    print("교보문고 수집 중...")
    try:
        results["kyobo"] = scrape_kyobo(now)
        print(f"  교보문고 최종 {len(results['kyobo'])}권")
    except Exception as e:
        print(f"  교보문고 실패: {e}")
        results["kyobo"] = []

    print("알라딘 수집 중...")
    try:
        results["aladin"] = scrape_aladin(now)
        print(f"  알라딘 {len(results['aladin'])}권")
    except Exception as e:
        print(f"  알라딘 실패: {e}")
        results["aladin"] = []

    print("예스24 수집 중...")
    try:
        html = fetch_html("https://www.yes24.com/product/category/realtimebestseller?categoryNumber=001")
        results["yes24"] = parse_yes24(html, now)
        print(f"  예스24 {len(results['yes24'])}권")
    except Exception as e:
        print(f"  예스24 실패: {e}")
        results["yes24"] = []

    return results


def load_last_snapshot(store, current_hour=None):
    path = Path(HISTORY_FILE)
    if not path.exists():
        return {}
    with open(path, encoding="utf-8") as f:
        history = json.load(f)
    if not history:
        return {}
    # 같은 시간대(정각 기준) 엔트리는 건너뛰고 이전 시간대 마지막 데이터를 기준으로 삼음.
    # (:23 수집 후 :51 수집 시, :23 엔트리를 비교 기준으로 쓰면 변동이 거의 없어
    #  순위변동이 모두 '-'로 표시되는 문제 방지)
    last_entry = None
    for entry in reversed(history):
        if current_hour and entry.get("수집시각", "")[:13] == current_hour:
            continue
        last_entry = entry
        break
    if last_entry is None:
        return {}
    data = last_entry.get("데이터", {})
    if not isinstance(data, dict):
        return {}
    store_data = data.get(store, [])
    return {row["제목"]: row["순위"] for row in store_data if isinstance(row, dict)}


def calc_change(current, previous):
    if not previous:
        return "NEW"
    try:
        diff = int(previous) - int(current)
        if diff > 0:
            return f"↑{diff}"
        elif diff < 0:
            return f"↓{abs(diff)}"
        else:
            return "-"
    except ValueError:
        return "-"


def save_csv(store, books):
    path = Path(f"{store}_bestseller.csv")
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDNAMES)
        writer.writeheader()
        writer.writerows(books)
    print(f"  {path} 저장 ({len(books)}권)")


# ==========================================================================
# 📚 분야별 베스트셀러 수집 (각 서점 분야당 탑20)
#   결과는 categories.json 하나로 저장:
#   { "생성시각": ..., "yes24": {분야키: [...20]}, "aladin": {분야키: [...20]} }
# ==========================================================================

# 분야 키 → 화면 표시명 (프론트 탭 순서와 동일)
CATEGORY_NAMES = {
    "novel": "소설",
    "humanities": "인문",
    "essay": "에세이",
    "economy": "경제경영",
    "selfhelp": "자기계발",
    "teen": "청소년",
}

# 예스24: categoryNumber (orozi 확인 완료)
#   소설은 국내도서 '소설/시/희곡' 대분류 001001046.
YES24_CATS = {
    "novel":      "001001046",
    "humanities": "001001019",
    "economy":    "001001025",
    "selfhelp":   "001001026",
    "teen":       "001001005",
    "essay":      "001001047",
}

# 알라딘: CID
#   인문/경제경영/자기계발은 확인됨.
#   소설은 '소설/시/희곡' 대분류 CID=1 (인문 656·경제 170과 같은 대분류 레벨).
ALADIN_CATS = {
    "novel":      "1",
    "humanities": "656",
    "economy":    "170",
    "selfhelp":   "336",
    "essay":      "55889",
    "teen":       "1137",
}

CATEGORY_TOP_N = 20  # 분야당 상위 몇 권


def scrape_yes24_category(cat_no, now):
    url = (f"https://www.yes24.com/product/category/realtimebestseller"
           f"?pageNumber=1&pageSize=24&categoryNumber={cat_no}")
    html = fetch_html(url)
    books = parse_yes24(html, now)
    return books[:CATEGORY_TOP_N]


def scrape_aladin_category(cid, now):
    # 알라딘 분야 실시간 베스트셀러 (종합과 동일하게 NowBest 사용)
    url = (f"https://www.aladin.co.kr/shop/common/wbest.aspx"
           f"?BestType=NowBest&BranchType=1&CID={cid}&page=1&cnt=50&SortOrder=1")
    html = fetch_html(url)
    books = parse_aladin_html(html, aladin_ref_time(html, now), offset=0)
    for i, b in enumerate(books):
        b["순위"] = str(i + 1)
    return books[:CATEGORY_TOP_N]


def scrape_categories(now):
    """예스24·알라딘 분야별 탑20 수집. CID가 빈 분야는 건너뜀."""
    result = {"yes24": {}, "aladin": {}}

    print("예스24 분야별 수집 중...")
    for key, cat_no in YES24_CATS.items():
        if not cat_no:
            continue
        try:
            books = scrape_yes24_category(cat_no, now)
            result["yes24"][key] = books
            print(f"  예스24 {CATEGORY_NAMES[key]}: {len(books)}권")
        except Exception as e:
            print(f"  예스24 {CATEGORY_NAMES[key]} 실패: {e}")
            result["yes24"][key] = []
        time.sleep(1)

    print("알라딘 분야별 수집 중...")
    for key, cid in ALADIN_CATS.items():
        if not cid:
            print(f"  알라딘 {CATEGORY_NAMES[key]}: CID 미설정, 건너뜀")
            continue
        try:
            books = scrape_aladin_category(cid, now)
            result["aladin"][key] = books
            print(f"  알라딘 {CATEGORY_NAMES[key]}: {len(books)}권")
        except Exception as e:
            print(f"  알라딘 {CATEGORY_NAMES[key]} 실패: {e}")
            result["aladin"][key] = []
        time.sleep(1)

    return result


def save_categories(cat_data, now):
    payload = {
        "생성시각": now,
        "분야명": CATEGORY_NAMES,
        "yes24": cat_data.get("yes24", {}),
        "aladin": cat_data.get("aladin", {}),
    }
    with open("categories.json", "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    y = sum(len(v) for v in cat_data.get("yes24", {}).values())
    a = sum(len(v) for v in cat_data.get("aladin", {}).values())
    print(f"  categories.json 저장 (예스24 {y}권, 알라딘 {a}권)")


def save_history(all_books, now):
    path = Path(HISTORY_FILE)
    history = []
    if path.exists():
        with open(path, encoding="utf-8") as f:
            try:
                history = json.load(f)
                history = [h for h in history if isinstance(h.get("데이터", {}), dict)]
            except Exception:
                history = []

    # 1. 일단 방금 캐온 최신 데이터를 창고에 밀어 넣습니다.
    history.append({"수집시각": now, "데이터": all_books})

    # 2. 🧹 [슈퍼 진공청소기] 전체 창고를 시간대별로 묶어 가장 최신 데이터 1개만 남깁니다!
    cleaned_dict = {}
    for entry in history:
        # "2026-05-21 13" 처럼 '연-월-일 시간' 까지만 딱 잘라냅니다.
        hour_key = entry.get("수집시각", "")[:13]
        # 딕셔너리(dict) 특성을 이용해, 같은 시간대면 무조건 맨 마지막(최신) 데이터로 덮어씌웁니다.
        cleaned_dict[hour_key] = entry

    # 3. 깨끗하게 중복이 제거된 데이터들만 다시 모아서 저장합니다.
    history = list(cleaned_dict.values())
    history = history[-30:]  # 최근 30개(30시간) 타임라인만 유지

    with open(path, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, indent=2)
    print(f"  history.json 저장 (총 {len(history)}회)")


def collect_once(is_scheduled=True):
    now = datetime.now(KST).strftime("%Y-%m-%d %H:%M")
    print(f"\n{now} 수집 시작\n")

    all_books = scrape_all(now)
    current_hour = now[:13]  # "2026-04-09 09" 형태

    for store in STORES:
        books = all_books.get(store, [])
        if not books:
            continue
        last = load_last_snapshot(store, current_hour)
        for book in books:
            prev = last.get(book["제목"], "")
            book["이전순위"] = prev
            book["순위변동"] = calc_change(book["순위"], prev)
        save_csv(store, books)

    # ✅ 핵심 수정: CSV 저장 후 history.json 에도 반드시 누적 저장
    #    (이 호출이 없어서 '지난 차트'가 갱신되지 않던 버그를 수정)
    save_history(all_books, now)

    # 📚 분야별 베스트셀러(탑20) 수집 → categories.json
    try:
        cat_data = scrape_categories(now)
        save_categories(cat_data, now)
    except Exception as e:
        print(f"  분야별 수집 실패: {e}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--loop", type=int, default=0)
    parser.add_argument("--event", type=str, default="schedule")
    args = parser.parse_args()

    is_scheduled = (args.event == "schedule")

    if args.loop > 0:
        while True:
            try:
                collect_once(is_scheduled=True)
            finally:
                close_browser()
            time.sleep(args.loop * 60)
    else:
        try:
            collect_once(is_scheduled=is_scheduled)
        finally:
            close_browser()


if __name__ == "__main__":
    main()
