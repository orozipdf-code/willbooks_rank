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
        # 글꼴·영상과 광고·통계 스크립트는 받지 않는다(예스24가 이것들 때문에 자주 30초를 넘겼다).
        # 이미지는 막지 않는다: 교보는 표지가 안 뜨면 기본 그림으로 바꿔 끼워서 표지 주소가 사라진다.
        _context.route("**/*", _block_heavy)
    return _context


BLOCK_TYPES = {"media", "font"}
BLOCK_HOSTS = (
    "google-analytics.com", "googletagmanager.com", "doubleclick.net", "googlesyndication.com",
    "googleadservices.com", "facebook.net", "connect.facebook", "criteo.", "wcs.naver.net",
    "mobon.net", "adnxs.com", "taboola.com", "dable.io", "hotjar.com", "clarity.ms",
)


def _block_heavy(route):
    req = route.request
    if req.resource_type in BLOCK_TYPES or any(h in req.url for h in BLOCK_HOSTS):
        return route.abort()
    return route.continue_()


def warn(msg):
    """실패를 로그에 남기고, GitHub 실행 화면에도 노란 경고로 띄운다."""
    print(f"  {msg}")
    if os.environ.get("GITHUB_ACTIONS"):
        print(f"::warning::{msg}")


def close_browser():
    global _pw, _browser, _context
    try:
        if _browser:
            _browser.close()
        if _pw:
            _pw.stop()
    finally:
        _pw = _browser = _context = None


def fetch_html(url, tries=2):
    # 본문(HTML)이 오면 진행하고, 나머지 파일은 최대 12초까지만 기다린 뒤 4초 더 두고 읽는다.
    # (예전엔 광고까지 '다 뜰' 때까지 30초를 기다리다 예스24가 자주 실패했다)
    # 그래도 본문이 안 오면 한 번 더 시도.
    for attempt in range(1, tries + 1):
        page = _get_context().new_page()
        try:
            page.goto(url, timeout=30000, wait_until="domcontentloaded")
            try:
                page.wait_for_load_state("load", timeout=12000)
            except Exception:
                pass
            page.wait_for_timeout(4000)
            return page.content()
        except Exception as e:
            if attempt == tries:
                raise
            print(f"  다시 시도({attempt}/{tries - 1}): {url[:70]} — {str(e)[:60]}")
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
    """알라딘 '지금 베스트' 페이지 상단의 '오후 5시 현재'를 읽어 시각으로 돌려준다.

    주의: 알라딘은 이 문구는 정시에 바로 바꾸지만 실제 순위 목록은 11~30분 뒤에 바꾼다.
    그래서 이 값은 '목록이 실제로 바뀌었을 때'만 믿을 수 있다. 목록이 직전 수집과 같으면
    keep_label_if_unchanged()가 예전 기준 시각으로 되돌린다.
    알라딘은 정오를 '오전 12시'로 적기도 해서 오전/오후는 무시하고, 수집 시각 이전의
    가장 가까운 그 시(時)로 맞춘다. 문구를 못 찾으면 수집 시각을 그대로 쓴다."""
    text = BeautifulSoup(html, "html.parser").get_text(" ")
    m = re.search(r"(?:오전|오후|낮|밤)?\s*(\d{1,2})\s*시\s*현재", text)
    if not m:
        print("  알라딘 기준 시각 문구를 못 찾음 → 수집 시각 사용")
        return now
    h12 = int(m.group(1)) % 12
    cur = datetime.strptime(now, "%Y-%m-%d %H:%M").replace(tzinfo=KST)
    limit = cur + timedelta(minutes=5)
    cands = []
    for day in (0, 1):
        for hour in (h12, h12 + 12):
            c = cur.replace(hour=hour, minute=0) - timedelta(days=day)
            if c <= limit:
                cands.append(c)
    return max(cands).strftime("%Y-%m-%d %H:%M")


def keep_label_if_unchanged(new_books, old_books, name):
    """새로 받은 목록이 직전 수집과 순서까지 똑같으면 서점이 아직 갱신 전이라는 뜻이다.
    이때는 기준 시각을 예전 값으로 유지해서, 지난 시간 순위에 새 시간이 붙지 않게 한다."""
    if not new_books or not old_books:
        return False
    if [b["제목"] for b in new_books] != [b["제목"] for b in old_books]:
        return False
    old_label = old_books[0].get("수집시각", "")
    if not old_label:
        return False
    for b in new_books:
        b["수집시각"] = old_label
    print(f"  {name}: 목록이 직전 수집과 같음(서점 갱신 전) → 기준 시각 {old_label[11:]} 유지")
    return True


def read_csv_rows(path):
    try:
        with open(path, encoding="utf-8-sig") as f:
            return list(csv.DictReader(f))
    except FileNotFoundError:
        return []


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
            img_url = re.sub(r"/cover(?:sum|\d+)/", "/cover500/", src)   # 페이지마다 cover150·cover200 등 → cover500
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
        warn(f"교보문고 실패: {e}")
        results["kyobo"] = []

    print("알라딘 수집 중...")
    try:
        results["aladin"] = scrape_aladin(now)
        print(f"  알라딘 {len(results['aladin'])}권")
    except Exception as e:
        warn(f"알라딘 실패: {e}")
        results["aladin"] = []

    print("예스24 수집 중...")
    try:
        html = fetch_html("https://www.yes24.com/product/category/realtimebestseller?categoryNumber=001")
        results["yes24"] = parse_yes24(html, now)
        print(f"  예스24 {len(results['yes24'])}권")
    except Exception as e:
        warn(f"예스24 실패: {e}")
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
            warn(f"예스24 {CATEGORY_NAMES[key]} 실패: {e}")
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
            warn(f"알라딘 {CATEGORY_NAMES[key]} 실패: {e}")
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
    history = compact_history(history)

    with open(path, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False, separators=(",", ":"))
    print(f"  history.json 저장 (총 {len(history)}회, {path.stat().st_size // 1024}KB)")


def compact_history(entries, date_key="수집시각", rows_of=lambda e: e.get("데이터", {})):
    """홈페이지가 매번 받는 기록 파일을 가볍게 만든다.

    - 줄마다 반복되던 수집시각(엔트리에 이미 있음)과 화면에서 안 쓰는 이전순위를 뺀다.
    - 같은 책의 표지 주소·상품 링크는 가장 최근에 나온 곳에만 남긴다.
      (홈페이지가 불러올 때 같은 책의 다른 시간대에 다시 채워 넣는다)
    """
    kept = {}
    for entry in reversed(entries):              # 최신부터
        for store, rows in rows_of(entry).items():
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                row.pop("수집시각", None)
                row.pop("이전순위", None)
                _drop_repeated_urls(kept, store, row)
    return entries


def _book_key(store, row):
    return (store, row.get("제목", ""), row.get("저자", ""), row.get("출판사", ""))


def _drop_repeated_urls(kept, store, row):
    """같은 책(서점·제목·저자·출판사)의 링크·표지가 더 최근 것과 똑같을 때만 지운다.
    홈페이지(hydrateEntries)는 같은 순서(최신 엔트리부터)로 처음 만난 값을 채운다."""
    if "링크" not in row and "이미지URL" not in row:
        return
    key = _book_key(store, row)
    urls = (row.get("링크", ""), row.get("이미지URL", ""))
    if key not in kept:
        kept[key] = urls
    elif kept[key] == urls:
        row.pop("링크", None)
        row.pop("이미지URL", None)


# ─────────────────────────────────────────────────────────────
# 📆 일간 베스트 (하루 한 번, 최근 31일 보관 → daily.json)
#   - 교보: 온라인 일간 베스트 (페이지에 적힌 날짜 = 어제)
#   - 알라딘: '어제 베스트' (날짜 지정 불가, 어제 목록만)
#   - 예스24: 일별 베스트 (saleDts=YYYY-MM-DD 로 지난 날짜도 조회 가능)
# 서점들이 밤사이 일간 목록을 갱신하므로 오전 9시 이후 첫 수집 때 어제 날짜를 받는다.
# ─────────────────────────────────────────────────────────────
DAILY_FILE = "daily.json"
DAILY_KEEP_DAYS = 31
DAILY_START_HOUR = 9
DAILY_TOP_N = 100
YES24_BACKFILL_PER_RUN = 6   # 예스24 지난 날짜를 한 번에 몇 일씩 채울지(실행 시간 제한 때문)


# ───────── 윌북 계열 일간 순위 1년 보관 (연말 정리용) ─────────
ARCHIVE_FILE = "willbook_archive.csv"
ARCHIVE_KEEP_DAYS = 400          # 1년 + 여유(연말 정리를 1월에 해도 전년 1월분이 남도록)
ARCHIVE_COLS = ["날짜", "서점", "순위", "제목", "저자", "출판사", "링크", "이미지URL"]
OUR_PUBLISHERS = ("윌북주니어", "윌북아트", "윌북")
STORE_LABEL = {"kyobo": "교보문고", "aladin": "알라딘", "yes24": "예스24"}
STORE_KEY = {v: k for k, v in STORE_LABEL.items()}


def is_our_publisher(p):
    return any(name in (p or "") for name in OUR_PUBLISHERS)


def update_willbook_archive(daily, today):
    """일간 순위에 든 윌북 계열 책을 willbook_archive.csv 에 날짜·서점별로 쌓는다.
    daily.json 은 31일만 남기지만, 이 파일은 400일을 남긴다. 엑셀에서 바로 열린다."""
    rows = {}
    if os.path.exists(ARCHIVE_FILE):
        with open(ARCHIVE_FILE, encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                rows[(r["날짜"], r["서점"], r["제목"])] = r
    # 일간 파일은 같은 책의 링크·표지를 한 번만 적어 두므로, 같은 책의 값으로 채운다
    meta = {}
    for r in rows.values():
        if r.get("링크"):
            meta.setdefault((STORE_KEY.get(r["서점"], ""), r["제목"]), (r["링크"], r.get("이미지URL", "")))
    for s in STORES:
        for d in sorted(daily.get(s, {}), reverse=True):
            for b in daily[s][d]:
                if "링크" in b and b.get("링크"):
                    meta[(s, b["제목"])] = (b["링크"], b.get("이미지URL", ""))
    added = 0
    for s in STORES:
        for d, books in daily.get(s, {}).items():
            for b in books:
                if not is_our_publisher(b.get("출판사")):
                    continue
                key = (d, STORE_LABEL[s], b["제목"])
                link, img = (b.get("링크"), b.get("이미지URL")) if b.get("링크") else meta.get((s, b["제목"]), ("", ""))
                if key not in rows:
                    added += 1
                rows[key] = {"날짜": d, "서점": STORE_LABEL[s], "순위": b.get("순위", ""), "제목": b["제목"],
                             "저자": b.get("저자", ""), "출판사": b.get("출판사", ""), "링크": link or "", "이미지URL": img or ""}
    cutoff = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=ARCHIVE_KEEP_DAYS)).strftime("%Y-%m-%d")
    out = [r for r in rows.values() if r["날짜"] >= cutoff]
    out.sort(key=lambda r: (r["날짜"], r["서점"], int(r["순위"] or 999)), reverse=False)
    out.sort(key=lambda r: r["날짜"], reverse=True)   # 최신 날짜가 위로
    with open(ARCHIVE_FILE, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=ARCHIVE_COLS)
        w.writeheader()
        w.writerows(out)
    print(f"  {ARCHIVE_FILE} 저장 (새로 {added}줄, 전체 {len(out)}줄)")


def _slim(books):
    """일간 파일 크기를 줄이려고 화면에 필요한 값만 남긴다."""
    keep = ("순위", "제목", "저자", "출판사", "링크", "이미지URL")
    return [{k: b.get(k, "") for k in keep} for b in books[:DAILY_TOP_N]]


def scrape_kyobo_daily():
    """교보 온라인 일간 베스트. (페이지에 적힌 날짜, 책 목록)을 돌려준다."""
    books, seen, label = [], set(), None
    for page in range(1, 6):
        html = fetch_html(f"https://store.kyobobook.co.kr/bestseller/online/daily/domestic?page={page}")
        if label is None:
            m = re.search(r'font-bold">\s*(\d{4})\.(\d{2})\.(\d{2})\s*<', html)
            label = f"{m.group(1)}-{m.group(2)}-{m.group(3)}" if m else None
        for b in parse_kyobo(html, ""):
            if b["제목"] not in seen:
                seen.add(b["제목"]); books.append(b)
        if len(books) >= DAILY_TOP_N:
            break
    for i, b in enumerate(books):
        b["순위"] = str(i + 1)
    return label, books


def scrape_aladin_daily():
    books = []
    for page in (1, 2):
        html = fetch_html("https://www.aladin.co.kr/shop/common/wbest.aspx"
                          f"?BestType=DailyBest&BranchType=1&CID=0&page={page}&cnt=100&SortOrder=1")
        books += parse_aladin_html(html, "", offset=len(books))
    for i, b in enumerate(books):
        b["순위"] = str(i + 1)
    return books


def scrape_yes24_daily(date_str):
    """예스24 일별 베스트. 페이지가 실제로 그 날짜를 보여줄 때만 목록을 돌려준다."""
    y, m, d = date_str.split("-")
    books, seen = [], set()
    for page in range(1, 3):
        html = fetch_html("https://www.yes24.com/product/category/daybestseller"
                          f"?categoryNumber=001&pageNumber={page}&pageSize=120&type=day&saleDts={date_str}")
        if page == 1:
            sel = {}
            for key in ("scope_year", "scope_month", "scope_day"):
                mm = re.search(rf'id="{key}".*?<option value="(\d+)" selected', html, re.S)
                sel[key] = int(mm.group(1)) if mm else None
            if (sel["scope_year"], sel["scope_month"], sel["scope_day"]) != (int(y), int(m), int(d)):
                print(f"  예스24 {date_str}: 페이지 날짜가 다름 {sel} → 건너뜀")
                return []
        page_books = parse_yes24(html, "")
        new = 0
        for b in page_books:
            if b["제목"] not in seen:
                seen.add(b["제목"]); books.append(b); new += 1
        if len(books) >= DAILY_TOP_N or new == 0:
            break
    for i, b in enumerate(books):
        b["순위"] = str(i + 1)
    return books


def load_daily():
    try:
        with open(DAILY_FILE, encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        data = {}
    data.setdefault("daily", {})
    for s in STORES:
        data["daily"].setdefault(s, {})
    return data


def collect_daily(now, force=False):
    """어제 날짜의 일간 베스트를 서점별로 한 번씩 받아 daily.json에 쌓는다."""
    cur = datetime.strptime(now, "%Y-%m-%d %H:%M").replace(tzinfo=KST)
    if cur.hour < DAILY_START_HOUR and not force:
        return
    yesterday = (cur - timedelta(days=1)).strftime("%Y-%m-%d")
    data = load_daily()
    daily = data["daily"]
    changed = False

    if yesterday not in daily["kyobo"]:
        try:
            label, books = scrape_kyobo_daily()
            if label == yesterday and books:
                daily["kyobo"][yesterday] = _slim(books); changed = True
                print(f"  교보 일간 {yesterday}: {len(books)}권")
            else:
                print(f"  교보 일간: 페이지 날짜 {label} (어제 {yesterday} 아님) → 다음 수집 때 다시")
        except Exception as e:
            warn(f"교보 일간 실패: {e}")

    if yesterday not in daily["aladin"]:
        try:
            books = scrape_aladin_daily()
            if books:
                daily["aladin"][yesterday] = _slim(books); changed = True
                print(f"  알라딘 일간 {yesterday}: {len(books)}권")
        except Exception as e:
            warn(f"알라딘 일간 실패: {e}")

    # 예스24: 어제부터 거꾸로, 비어 있는 날짜를 한 번에 몇 일씩 채운다
    missing = [(cur - timedelta(days=k)).strftime("%Y-%m-%d") for k in range(1, DAILY_KEEP_DAYS)]
    missing = [d for d in missing if d not in daily["yes24"]][:YES24_BACKFILL_PER_RUN]
    for d in missing:
        try:
            books = scrape_yes24_daily(d)
            if books:
                daily["yes24"][d] = _slim(books); changed = True
                print(f"  예스24 일간 {d}: {len(books)}권")
        except Exception as e:
            warn(f"예스24 일간 {d} 실패: {e}")

    cutoff = (cur - timedelta(days=DAILY_KEEP_DAYS)).strftime("%Y-%m-%d")
    for s in STORES:
        for d in [d for d in daily[s] if d < cutoff]:
            del daily[s][d]; changed = True
        daily[s] = dict(sorted(daily[s].items()))

    if changed:
        data["생성시각"] = now
        try:
            update_willbook_archive(daily, now[:10])
        except Exception as e:
            warn(f"윌북 1년 보관 파일 저장 실패: {e}")
        # 같은 책의 표지·링크는 가장 최근 날짜에만 남김 (홈페이지가 불러올 때 채움)
        kept = {}
        for s in STORES:
            for d in sorted(daily[s], reverse=True):
                for row in daily[s][d]:
                    _drop_repeated_urls(kept, s, row)
        with open(DAILY_FILE, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        print("  daily.json 저장 (" + ", ".join(f"{s} {len(daily[s])}일" for s in STORES) + ")")
    else:
        print("  일간 베스트: 새로 받을 날짜 없음")


def collect_once(is_scheduled=True):
    now = datetime.now(KST).strftime("%Y-%m-%d %H:%M")
    print(f"\n{now} 수집 시작\n")

    all_books = scrape_all(now)
    current_hour = now[:13]  # "2026-04-09 09" 형태

    for store in STORES:
        books = all_books.get(store, [])
        if not books:
            continue
        if store == "aladin":
            keep_label_if_unchanged(books, read_csv_rows("aladin_bestseller.csv"), "알라딘 종합")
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
        try:
            with open("categories.json", encoding="utf-8") as f:
                old_aladin = json.load(f).get("aladin", {})
        except Exception:
            old_aladin = {}
        for key, books in cat_data.get("aladin", {}).items():
            keep_label_if_unchanged(books, old_aladin.get(key, []),
                                    f"알라딘 {CATEGORY_NAMES.get(key, key)}")
        save_categories(cat_data, now)
    except Exception as e:
        warn(f"분야별 수집 실패: {e}")

    # 📆 일간 베스트 (하루 한 번)
    print("일간 베스트 확인 중...")
    try:
        collect_daily(now)
    except Exception as e:
        warn(f"일간 베스트 실패: {e}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--loop", type=int, default=0)
    parser.add_argument("--event", type=str, default="schedule")
    parser.add_argument("--daily-only", action="store_true",
                        help="실시간 수집 없이 일간 베스트만 받는다(시험·수동 채우기용)")
    args = parser.parse_args()

    if args.daily_only:
        try:
            collect_daily(datetime.now(KST).strftime("%Y-%m-%d %H:%M"), force=True)
        finally:
            close_browser()
        return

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
