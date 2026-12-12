import os
import re
import json
import time
import hashlib
import smtplib
import urllib.parse
from datetime import datetime, timezone, timedelta
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

import requests
from bs4 import BeautifulSoup
from google import genai
from google.genai import types

TW_TZ = timezone(timedelta(hours=8))
NOW_TW = datetime.now(TW_TZ)
TODAY_STR = NOW_TW.strftime("%Y-%m-%d")

CONFIG_FILE = "config.json"
EVENTS_FILE = "events.json"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36",
    "Accept-Language": "ja,zh-TW;q=0.9,en;q=0.8"
}

EXHIBITION_KEYWORDS = [
    "展", "博覧会", "ポップアップ", "POP UP", "開催", "コラボ",
    "ミュージアム", "特設", "イベント", "USJ", "ユニバーサル", "開幕", "登場"
]
ARTIST_KEYWORDS = [
    "ツアー", "ライブ", "LIVE", "フェス", "出演", "COUNTDOWN",
    "コラボ", "チケット", "先行抽選", "公演", "共演", "ゲスト"
]


def load_json(path, default):
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    return default


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def make_id(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def normalize_title(title):
    """去除括號內副標、場次後綴、空白與標點符號，用於跨主題比對是否為同一場活動"""
    t = re.sub(r"[（\(].*?[）\)]", "", str(title))
    t = re.sub(r"(體驗型展覽|特別展|企画展|東京場|大阪場|福岡場|名古屋場|愛知場)", "", t)
    t = re.sub(r"[\s\-・×:：!！?？「」『』【】\[\]〜~～/／]", "", t)
    return t.lower()


def make_date_city_key(dates, venue):
    """跨主題建立「純數字展期 + 都道府縣」指紋（忽略星期幾括號與主題名稱差異）"""
    clean_d = re.sub(r"[（\(][^）\)]*[）\)]", "", str(dates or ""))
    digits = "".join(re.findall(r"\d+", clean_d))
    if len(digits) < 6:
        return ""
    pref_match = re.search(r"(北海道|東京都|大阪府|京都府|.{2,3}[県縣])", str(venue or ""))
    pref = pref_match.group(1).replace("縣", "県") if pref_match else ""
    if not pref:
        return ""
    return f"{digits}|{pref}"


def fetch_prtimes(keyword, topic_name, category):
    """抓取日本 PR TIMES 新聞稿站內搜尋結果"""
    results = []
    encoded = urllib.parse.quote(keyword)
    url = f"https://prtimes.jp/main/action.php?run=html&page=searchkey&search_word={encoded}"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=15)
        if resp.status_code != 200:
            return results, f"PR TIMES HTTP {resp.status_code}"
        soup = BeautifulSoup(resp.text, "html.parser")
        for article in soup.select("article")[:3]:
            link_tag = article.find("a", href=True)
            title_tag = article.find(["h2", "h3"])
            if not link_tag or not title_tag:
                continue
            href = link_tag["href"]
            if href.startswith("/"):
                href = "https://prtimes.jp" + href
            title = title_tag.get_text(strip=True)
            time_tag = article.find("time")
            pub_date = time_tag.get_text(strip=True) if time_tag else ""
            results.append({
                "topic": topic_name,
                "topic_category": category,
                "priority": 2,
                "source": "PR TIMES 新聞稿",
                "title": title,
                "url": href,
                "snippet": f"發布時間：{pub_date} | 標題：{title}"
            })
    except Exception as e:
        return results, f"PR TIMES 異常: {e}"
    return results, None


def fetch_serper_search(topic, settings):
    """使用 Serper API 搜尋特設網站、主題樂園聯動、多平台售票網、音樂祭與日本美術館資料庫"""
    api_key = os.environ.get("SERPER_API_KEY", "").strip()
    if not api_key:
        return [], "未設定 SERPER_API_KEY（已跳過搜尋引擎模組）"

    raw_aliases = topic.get("aliases", [])
    if not raw_aliases:
        return [], None

    expanded_aliases = []
    for a in raw_aliases:
        if a and a not in expanded_aliases:
            expanded_aliases.append(a)
        stripped = a.rstrip(".")
        if stripped and stripped not in expanded_aliases:
            expanded_aliases.append(stripped)

    aliases_expr = " OR ".join([f'"{a}"' for a in expanded_aliases[:8]])
    cat = topic.get("category", "exhibition")
    is_exhibition_type = cat in ("exhibition", "art")
    act_words = EXHIBITION_KEYWORDS[:10] if is_exhibition_type else ARTIST_KEYWORDS[:10]
    act_expr = " OR ".join(act_words)
    excludes = " ".join([f'-"{ex}"' for ex in topic.get("exclude", [])])

    search_window = "qdr:m3"
    query_tasks = []

    if cat == "art":
        for single_kw in expanded_aliases[:8]:
            query_tasks.append((
                f"美術館・特展展訊 ({single_kw})",
                f'"{single_kw}" (美術館 OR 博物館 OR 特別展 OR 企画展 OR 開催) (2026 OR 2027 OR 令和8 OR 令和9) {excludes}',
                "qdr:m6",
                1
            ))
            query_tasks.append((
                f"藝文資料庫 ({single_kw})",
                f'"{single_kw}" (site:museum.or.jp OR site:artscape.jp OR site:bijutsutecho.com OR site:walkerplus.com) {excludes}',
                "qdr:m6",
                1
            ))
    else:
        if settings.get("enable_museum", True) and cat == "exhibition":
            query_tasks.append((
                "官方與樂園特設網站",
                f"({aliases_expr}) (site:museum.or.jp OR site:artscape.jp OR site:usj.co.jp) {excludes}",
                "qdr:m6",
                1
            ))

        if cat == "music":
            query_tasks.append((
                "官方網站 / 音樂祭出演情報",
                f'({aliases_expr}) ("COUNTDOWN JAPAN" OR フェス OR タイムテーブル OR 出演決定 OR ステージ) {excludes}',
                search_window,
                1
            ))

        if settings.get("enable_ticket_search", True):
            query_tasks.append((
                "全網活動 / 官網 / 演出情報",
                f"({aliases_expr}) ({act_expr} OR 特別企画 OR 発表) {excludes}",
                search_window,
                1
            ))
            query_tasks.append((
                "日本售票網索引",
                f"({aliases_expr}) (site:eplus.jp/sf/detail OR site:l-tike.com OR site:t.pia.jp OR site:t.livepocket.jp) {excludes}",
                search_window,
                1
            ))

        if settings.get("enable_press", True):
            query_tasks.append((
                "Natalie 情報網",
                f"({aliases_expr}) ({act_expr} OR タイムテーブル OR 発表) site:natalie.mu {excludes}",
                search_window,
                2
            ))

    results = []
    num_per_query = 6 if cat == "art" else 10
    for source_label, q, time_range, prio in query_tasks:
        try:
            resp = requests.post(
                "https://google.serper.dev/search",
                headers={"X-API-KEY": api_key, "Content-Type": "application/json"},
                json={"q": q, "gl": "jp", "hl": "ja", "num": num_per_query, "tbs": time_range},
                timeout=15
            )
            if resp.status_code != 200:
                return results, f"Serper API ({source_label}) HTTP {resp.status_code}"
            data = resp.json()
            for item in data.get("organic", []):
                results.append({
                    "topic": topic["name"],
                    "topic_category": cat,
                    "priority": prio,
                    "source": source_label,
                    "title": item.get("title", ""),
                    "url": item.get("link", ""),
                    "snippet": item.get("snippet", "")
                })
        except Exception as e:
            return results, f"Serper API ({source_label}) 異常: {e}"
    return results, None


def fetch_apify_x_accounts(x_accounts, topic_name, category):
    """透過 Apify 抓取官方 X 最新貼文並過濾活動公告"""
    token = os.environ.get("APIFY_TOKEN", "").strip()
    if not token or not x_accounts:
        return [], None if not x_accounts else "未設定 APIFY_TOKEN（已跳過 X 社群模組）"

    results = []
    keywords = EXHIBITION_KEYWORDS if category in ("exhibition", "art") else ARTIST_KEYWORDS

    for handle in x_accounts:
        handle_clean = handle.lstrip("@")
        try:
            api_url = f"https://api.apify.com/v2/acts/apidojo~tweet-scraper/run-sync-get-dataset-items?token={token}"
            payload = {
                "startUrls": [f"https://x.com/{handle_clean}"],
                "maxItems": 12,
                "sort": "Latest"
            }
            resp = requests.post(api_url, json=payload, timeout=45)
            if resp.status_code not in (200, 201):
                return results, f"Apify X (@{handle_clean}) HTTP {resp.status_code}"
            tweets = resp.json()
            if not isinstance(tweets, list) or len(tweets) == 0:
                return results, f"警告：@{handle_clean} 回傳 0 筆貼文，請檢查 Apify 額度或 X 爬蟲狀態"

            for tw in tweets:
                text = tw.get("full_text") or tw.get("text") or ""
                tw_url = tw.get("url") or f"https://x.com/{handle_clean}"
                if text.startswith("RT @"):
                    continue
                has_link = "http" in text
                has_kw = any(k in text for k in keywords)
                if has_link or has_kw:
                    results.append({
                        "topic": topic_name,
                        "topic_category": category,
                        "priority": 1,
                        "source": f"官方 X (@{handle_clean})",
                        "title": text[:80].replace("\n", " "),
                        "url": tw_url,
                        "snippet": text[:400]
                    })
        except Exception as e:
            return results, f"Apify X (@{handle_clean}) 異常: {e}"
    return results, None


def summarize_topic_with_gemini(topic_name, topic_cat, raw_items, regions, existing_events):
    """針對單一追蹤主題獨立呼叫 Gemini 3.5，並跨所有主題比對歷史清單防止重複"""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key or not raw_items:
        return [], None

    client = genai.Client(api_key=api_key)
    region_str = "、".join(regions) if regions else "全日本"

    # 改為傳入「全資料庫」既有活動供跨主題防重複比對
    existing_summary = [
        {"title": e.get("title"), "dates": e.get("dates"), "venue": e.get("venue")}
        for e in existing_events[:60]
    ]

    art_extra_rule = ""
    if topic_cat == "art":
        art_extra_rule = f"""
   - **【美術館・博物館與藝文特展專屬規則】**：只要網頁是日本美術館、博物館或商業展廳的特別展、企画展與主題特展（包含《地獄に堕ちる展》東京場、佛像、妖怪、國寶、浮世繪、刀劍等），且展期尚未結束（晚於 {TODAY_STR}），請務必收錄並在 `ticket_tip` 填寫「✅ 美術館現場購票 / 依官網預約資訊」。不同城市的巡迴場次（例如大阪場與東京場）請視為兩筆獨立活動分別輸出。
   - **【嚴禁同城多媒體重複輸出】**：同一場展覽在同一個城市（例如大阪難波場），即使同時出現美術手帖、PR TIMES、地方情報網等 3 篇報導，**也只能合併輸出為 1 筆**！
        """

    prompt = f"""
你是一位專業的日本活動與展覽情報分析師。請專門針對追蹤主題「{topic_name}」（預設分類：`{topic_cat}`），分析以下抓回來的原始情報清單（今天日期為 {TODAY_STR}）。

任務要求：
1. **嚴格過濾已結束的舊活動（極重要）**：
   - 今天是 **{TODAY_STR}**。凡是展期結束日或演出日期早於 {TODAY_STR} 的活動，**一律直接丟棄**！
   - **嚴禁臆測「近期開催」**：如果搜尋摘要中**完全沒有提到任何具體年份、月份或季節**（例如「2026年12月」、「2027年春」），極可能是已結束的過期售票殘留頁面，**請直接忽略不要輸出**！
2. **嚴格比對全資料庫既有歷史清單（跨主題防重複）**：
   以下是資料庫中「已經收錄過」的所有活動清單：
   {json.dumps(existing_summary, ensure_ascii=False)}
   若本次抓到的資料與上述既有清單是**同一場活動且同一城市/展期**（即使屬於不同追蹤主題或不同來源網址），**請直接忽略不要輸出**！若為不同城市場次（如已收錄大阪場，本次出現東京場）則必須保留輸出。
3. **本批資料內部合併並分離「官網/情報頁」與「多平台購票網址」**：
   - 若同一場活動同時出現官方特設網站、Natalie 新聞、X 貼文，以及多個售票網（如 `eplus.jp`、`l-tike.com`、`t.pia.jp`、`livepocket.jp`、`asoview.com`），請合併為單一筆紀錄。
   - **`official_url`**：優先填入官方特設網站、新聞報導或官方 SNS 消息頁面網址。
   - **`ticket_links`**：把該活動所有抓到的售票網站網址整理成陣列（例如 `[{{"label": "e+ (イープラス)", "url": "https://eplus.jp/..."}}, {{"label": "Lawson Ticket", "url": "https://l-tike.com/..."}}]`）。若原始資料中沒有獨立售票網址，請回傳空陣列 `[]`。
4. **保留所有未結束的真實活動與展覽**：{art_extra_rule}
   - 包含演唱會、音樂祭出演（如 COUNTDOWN JAPAN 26/27 等）、主題樂園聯動設施（如 USJ 環球影城 2027 年春活動等）、動漫特展、快閃店與美術館特展。
5. **偏好廣域地區加權**：使用者特別關注日本「{region_str}」區域的場次，請在地點欄位清楚標註都道府縣與場館名稱。
6. **全程使用台灣繁體中文**輸出 JSON 陣列（若無符合條件的新活動，請回傳空陣列 `[]`）：
[
  {{
    "topic": "{topic_name}",
    "category": "{topic_cat}",
    "title": "活動完整繁體中文名稱（可保留日文副標）",
    "status": "展覽進行中 / 抽票中 / 即將開賣 / 出演決定 / 聯名企劃",
    "dates": "明確的活動展期或演出日期（例如 2026/12/29 或 2027/01/29～2027/03/28）",
    "venue": "都道府縣與具體場館名稱",
    "ticket_tip": "購票方式與海外購票難度提示",
    "summary": "60字以內精簡重點（包含展品亮點、特別場次或抽選截止日）",
    "official_url": "官方特設網站、新聞或 SNS 消息頁面網址",
    "ticket_links": [
      {{"label": "售票平台名稱（如 e+ / Lawson / Pia）", "url": "對應購票網址"}}
    ],
    "url": "主要代表網址（與 official_url 相同，若無則填第一個購票網址）",
    "source": "情報來源（如：官方網站 + Lawson Ticket）"
  }}
]

原始情報清單：
{json.dumps(raw_items, ensure_ascii=False)}
"""

    models_to_try = ["gemini-3.5-flash-lite", "gemini-3.5-flash"]
    for model_name in models_to_try:
        for attempt in range(3):
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        temperature=0.1
                    )
                )
                parsed = json.loads(response.text)
                print(f"[{topic_name}] Gemini ({model_name}) 解析成功，萃取出 {len(parsed)} 筆新活動。")
                return (parsed if isinstance(parsed, list) else []), None
            except Exception as e:
                wait_sec = 8 * (attempt + 1)
                print(f"[{topic_name}] Gemini ({model_name}) 第 {attempt + 1} 次嘗試失敗: {e}，等待 {wait_sec} 秒後重試...")
                time.sleep(wait_sec)

    return [], f"[{topic_name}] Gemini 3.5 伺服器高負載，本次暫未產生 AI 摘要。"


def send_email_report(recipient, events, warnings):
    """優先透過 Resend HTTPS API 寄信，若未設定則退回 Gmail SMTP"""
    resend_key = os.environ.get("RESEND_API_KEY", "").strip()
    gmail_user = os.environ.get("GMAIL_USER", "").strip()
    gmail_pass = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
    to_addr = recipient.strip() or gmail_user

    subject = f"🇯🇵 日本活動與展覽情報雷達 ({TODAY_STR}) - 發現 {len(events)} 筆新情報"
    if warnings and not events:
        subject = f"⚠️ [系統狀態通知] 日本活動情報雷達 ({TODAY_STR})"

    warn_html = ""
    if warnings:
        warn_items = "".join([f"<li>{w}</li>" for w in warnings])
        warn_html = f"""
        <div style="background:#3b1219;border:1px solid #f43f5e;color:#fecdd3;padding:12px 16px;border-radius:8px;margin-bottom:20px;">
            <strong>⚠️ 系統與模組狀態提示：</strong>
            <ul style="margin:6px 0 0 18px;padding:0;">{warn_items}</ul>
        </div>
        """

    cards_html = ""
    for ev in events:
        off_url = ev.get("official_url") or ev.get("url") or "#"
        t_links = ev.get("ticket_links") or []
        ticket_btns = "".join([
            f'<a href="{tl.get("url", "#")}" style="display:inline-block;background:#059669;color:#ffffff;text-decoration:none;padding:6px 12px;border-radius:6px;font-size:12px;font-weight:bold;margin-right:6px;margin-top:6px;">🎫 {tl.get("label", "前往購票")} ➔</a>'
            for tl in t_links if tl.get("url")
        ])

        cards_html += f"""
        <div style="background:#1e293b;border:1px solid #334155;border-radius:10px;padding:16px;margin-bottom:14px;">
            <div style="font-size:12px;color:#38bdf8;font-weight:bold;margin-bottom:4px;">
                [{ev.get('topic', '')}] ・ {ev.get('status', '')} ・ 來源：{ev.get('source', '')}
            </div>
            <div style="font-size:17px;font-weight:bold;color:#f8fafc;margin-bottom:8px;">
                {ev.get('title', '')}
            </div>
            <div style="font-size:13px;color:#cbd5e1;line-height:1.6;">
                📅 <strong>時間：</strong>{ev.get('dates', '未定')}<br>
                📍 <strong>地點：</strong>{ev.get('venue', '未定')}<br>
                🎫 <strong>購票：</strong>{ev.get('ticket_tip', '')}<br>
                📝 <strong>重點：</strong>{ev.get('summary', '')}
            </div>
            <div style="margin-top:12px;">
                <a href="{off_url}" style="display:inline-block;background:#0284c7;color:#ffffff;text-decoration:none;padding:7px 14px;border-radius:6px;font-size:13px;font-weight:bold;margin-right:6px;margin-top:6px;">
                    🌐 活動官網 / 消息來源 ➔
                </a>
                {ticket_btns}
            </div>
        </div>
        """

    if not cards_html:
        cards_html = "<p style='color:#94a3b8;'>本次掃描未發現符合條件的新活動情報。</p>"

    html_body = f"""
    <html>
    <body style="background:#0f172a;color:#f8fafc;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,sans-serif;padding:20px;margin:0;">
        <div style="max-width:640px;margin:0 auto;">
            <h2 style="color:#38bdf8;border-bottom:1px solid #1e293b;padding-bottom:10px;">
                🇯🇵 日本活動與特展自動追蹤週報
            </h2>
            <p style="font-size:13px;color:#94a3b8;">掃描時間：{NOW_TW.strftime('%Y-%m-%d %H:%M')} (台灣時間)</p>
            {warn_html}
            {cards_html}
            <hr style="border:none;border-top:1px solid #1e293b;margin:24px 0;">
            <p style="font-size:12px;color:#64748b;text-align:center;">
                由 GitHub Actions 自動化情報雷達發送
            </p>
        </div>
    </body>
    </html>
    """

    if resend_key and to_addr:
        try:
            resp = requests.post(
                "https://api.resend.com/emails",
                headers={
                    "Authorization": f"Bearer {resend_key}",
                    "Content-Type": "application/json"
                },
                json={
                    "from": "日本情報雷達 <onboarding@resend.dev>",
                    "to": [to_addr],
                    "subject": subject,
                    "html": html_body
                },
                timeout=20
            )
            if resp.status_code in (200, 201):
                print(f"已透過 Resend API 成功寄出電子報至 {to_addr}")
                return
            else:
                print(f"Resend API 寄信失敗 (HTTP {resp.status_code}): {resp.text}")
        except Exception as e:
            print(f"Resend API 連線異常: {e}")

    if gmail_user and gmail_pass and to_addr:
        try:
            msg = MIMEMultipart("alternative")
            msg["Subject"] = subject
            msg["From"] = gmail_user
            msg["To"] = to_addr
            msg.attach(MIMEText(html_body, "html", "utf-8"))
            with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
                server.login(gmail_user, gmail_pass)
                server.sendmail(gmail_user, [to_addr], msg.as_string())
            print(f"已透過 Gmail SMTP 成功寄出電子報至 {to_addr}")
        except Exception as e:
            print(f"Gmail SMTP 寄信失敗（不中斷主程式存檔）: {e}")
    else:
        print("未設定任何可用的寄信金鑰，跳過寄信步驟。")


def main():
    config = load_json(CONFIG_FILE, {"settings": {}, "topics": []})
    history_data = load_json(EVENTS_FILE, {"last_updated": "", "events": []})
    existing_events = history_data.get("events", [])
    existing_ids = {ev.get("id") for ev in existing_events if ev.get("id")}
    existing_urls = {ev.get("url") for ev in existing_events if ev.get("url")}
    existing_norm_titles = {normalize_title(ev.get("title", "")) for ev in existing_events if ev.get("title")}
    existing_date_cities = {
        make_date_city_key(ev.get("dates", ""), ev.get("venue", ""))
        for ev in existing_events
    }
    existing_date_cities.discard("")

    settings = config.get("settings", {})
    regions = settings.get("regions", [])
    seen_urls = set()
    warnings = []
    all_curated_events = []

    for topic in config.get("topics", []):
        if not topic.get("enabled", True):
            continue

        t_name = topic.get("name", "未命名主題")
        cat = topic.get("category", "exhibition")
        aliases = topic.get("aliases", [])
        search_kws = aliases[:8] if aliases else [t_name]
        topic_items = []

        items_s, err_s = fetch_serper_search(topic, settings)
        if err_s:
            warnings.append(err_s)
        topic_items.extend(items_s)

        if settings.get("enable_sns", True) and topic.get("x_accounts"):
            items_x, err_x = fetch_apify_x_accounts(topic["x_accounts"], t_name, cat)
            if err_x:
                warnings.append(err_x)
            topic_items.extend(items_x)

        pr_items = []
        if settings.get("enable_press", True):
            pr_limit = 2 if cat == "art" else 3
            for kw in search_kws[:pr_limit]:
                items, err = fetch_prtimes(kw, t_name, cat)
                if err:
                    warnings.append(err)
                pr_items.extend(items)
                time.sleep(0.5)

        topic_items.sort(key=lambda x: x.get("priority", 2))

        max_per_topic = 35 if cat == "art" else 25
        topic_fresh = []
        for item in topic_items:
            u = item.get("url", "").strip()
            if not u or u in existing_urls or u in seen_urls:
                continue
            seen_urls.add(u)
            topic_fresh.append(item)
            if len(topic_fresh) >= max_per_topic:
                break

        # 強制保底納入 PR TIMES 新聞稿（最多 4 筆），確保東京商業特展（如東京地獄展）不會被美術館資料庫擠出名單
        for p_item in pr_items[:4]:
            u = p_item.get("url", "").strip()
            if u and u not in existing_urls and u not in seen_urls:
                seen_urls.add(u)
                topic_fresh.append(p_item)

        print(f"[{t_name}] 取得 {len(topic_fresh)} 筆新網址準備分析。")
        if topic_fresh:
            curated, ai_warn = summarize_topic_with_gemini(t_name, cat, topic_fresh, regions, existing_events)
            if ai_warn:
                warnings.append(ai_warn)
            # 即時把新萃取的活動納入比對池，防止同一輪掃描中後續主題重複收錄
            existing_events = curated + existing_events
            all_curated_events.extend(curated)
            time.sleep(2)

    new_events = []
    for ev in all_curated_events:
        main_url = ev.get("official_url") or ev.get("url") or ""
        ev["url"] = main_url
        ev_id = make_id(ev.get("title", "") + main_url)
        norm_t = normalize_title(ev.get("title", ""))
        dc_key = make_date_city_key(ev.get("dates", ""), ev.get("venue", ""))

        if (
            ev_id in existing_ids
            or main_url in existing_urls
            or (norm_t and norm_t in existing_norm_titles)
            or (dc_key and dc_key in existing_date_cities)
        ):
            continue

        if norm_t:
            existing_norm_titles.add(norm_t)
        if dc_key:
            existing_date_cities.add(dc_key)
        ev["id"] = ev_id
        ev["discovered_at"] = TODAY_STR
        ev["archived"] = False
        new_events.append(ev)

    if new_events:
        history_data["events"] = new_events + history_data.get("events", [])
    history_data["last_updated"] = NOW_TW.strftime("%Y-%m-%d %H:%M:%S")
    save_json(EVENTS_FILE, history_data)

    if new_events or warnings:
        send_email_report(settings.get("recipient_email", ""), new_events, warnings)
    else:
        print("本次無新活動且系統正常，不發送打擾信件。")


if __name__ == "__main__":
    main()
