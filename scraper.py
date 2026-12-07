import os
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

EXHIBITION_KEYWORDS = ["展", "博覧会", "ポップアップ", "POP UP", "開催", "コラボ", "ミュージアム", "特設", "入場", "整理券", "先行"]
ARTIST_KEYWORDS = ["ツアー", "ライブ", "LIVE", "フェス", "チケット", "先行抽選", "プレオーダー", "一般発売", "公演", "会場"]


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


def fetch_prtimes(keyword, topic_name):
    """抓取日本 PR TIMES 新聞稿站內搜尋結果"""
    results = []
    encoded = urllib.parse.quote(keyword)
    url = f"https://prtimes.jp/main/action.php?run=html&page=searchkey&search_word={encoded}"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=15)
        if resp.status_code != 200:
            return results, f"PR TIMES HTTP {resp.status_code}"
        soup = BeautifulSoup(resp.text, "html.parser")
        for article in soup.select("article")[:8]:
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
                "source": "PR TIMES 新聞稿",
                "title": title,
                "url": href,
                "snippet": f"發布時間：{pub_date} | 標題：{title}"
            })
    except Exception as e:
        return results, f"PR TIMES 異常: {e}"
    return results, None


def fetch_natalie(keyword, topic_name):
    """抓取日本 Natalie 站內最新情報"""
    results = []
    encoded = urllib.parse.quote(keyword)
    url = f"https://natalie.mu/search?query={encoded}"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=15)
        if resp.status_code != 200:
            return results, f"Natalie HTTP {resp.status_code}"
        soup = BeautifulSoup(resp.text, "html.parser")
        for item in soup.select(".NA_card, .NA_article_list li")[:8]:
            a_tag = item.find("a", href=True)
            if not a_tag:
                continue
            href = a_tag["href"]
            if href.startswith("/"):
                href = "https://natalie.mu" + href
            title = a_tag.get_text(" ", strip=True)
            if len(title) < 6:
                continue
            results.append({
                "topic": topic_name,
                "source": "Natalie 情報網",
                "title": title[:120],
                "url": href,
                "snippet": title
            })
    except Exception as e:
        return results, f"Natalie 異常: {e}"
    return results, None


def fetch_internet_museum(keyword, topic_name):
    """抓取日本全國美術館資料庫 museum.or.jp 特展資訊"""
    results = []
    encoded = urllib.parse.quote(keyword)
    url = f"https://www.museum.or.jp/exhibition?keyword={encoded}"
    try:
        resp = requests.get(url, headers=HEADERS, timeout=15)
        if resp.status_code != 200:
            return results, f"Museum.or.jp HTTP {resp.status_code}"
        soup = BeautifulSoup(resp.text, "html.parser")
        for card in soup.select("a[href*='/exhibition/']")[:8]:
            href = card["href"]
            if href.startswith("/"):
                href = "https://www.museum.or.jp" + href
            text = card.get_text(" ", strip=True)
            if len(text) < 6:
                continue
            results.append({
                "topic": topic_name,
                "source": "日本美術館情報網",
                "title": text[:100],
                "url": href,
                "snippet": text
            })
    except Exception as e:
        return results, f"Museum.or.jp 異常: {e}"
    return results, None


def fetch_serper_search(topic, regions):
    """使用 Serper API 搜尋日本售票網與新設特設網站"""
    api_key = os.environ.get("SERPER_API_KEY", "").strip()
    if not api_key:
        return [], "未設定 SERPER_API_KEY（已跳過搜尋引擎模組）"

    aliases_expr = " OR ".join([f'"{a}"' for a in topic.get("aliases", [])[:6]])
    if not aliases_expr:
        return [], None

    cat = topic.get("category", "exhibition")
    act_words = EXHIBITION_KEYWORDS[:5] if cat in ("exhibition", "art") else ARTIST_KEYWORDS[:5]
    act_expr = " OR ".join(act_words)
    excludes = " ".join([f'-"{ex}"' for ex in topic.get("exclude", [])])

    queries = [
        f"({aliases_expr}) ({act_expr}) (特設サイト OR 開催決定 OR チケット) {excludes}",
        f"({aliases_expr}) (site:eplus.jp/sf/detail OR site:l-tike.com OR site:t.pia.jp/pia/event OR site:t.livepocket.jp) {excludes}"
    ]

    results = []
    for q in queries:
        try:
            resp = requests.post(
                "https://google.serper.dev/search",
                headers={"X-API-KEY": api_key, "Content-Type": "application/json"},
                json={"q": q, "gl": "jp", "hl": "ja", "num": 8, "tbs": "qdr:w"},
                timeout=15
            )
            if resp.status_code != 200:
                return results, f"Serper API HTTP {resp.status_code}"
            data = resp.json()
            for item in data.get("organic", []):
                results.append({
                    "topic": topic["name"],
                    "source": "全網特設站 / 售票網",
                    "title": item.get("title", ""),
                    "url": item.get("link", ""),
                    "snippet": item.get("snippet", "")
                })
        except Exception as e:
            return results, f"Serper API 異常: {e}"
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
                        "source": f"官方 X (@{handle_clean})",
                        "title": text[:80].replace("\n", " "),
                        "url": tw_url,
                        "snippet": text[:400]
                    })
        except Exception as e:
            return results, f"Apify X (@{handle_clean}) 異常: {e}"
    return results, None


def summarize_with_gemini(raw_items, regions):
    """呼叫 Gemini 3.5 系列模型進行跨語言合併與繁體中文摘要（含長間隔重試）"""
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not api_key or not raw_items:
        return [], None

    client = genai.Client(api_key=api_key)
    region_str = "、".join(regions) if regions else "全日本"

    prompt = f"""
你是一位專業的日本活動與展覽情報分析師。請分析以下從日本社群、新聞稿、美術館資料庫與售票網抓回來的原始情報清單（今天日期為 {TODAY_STR}）。

任務要求：
1. **過濾無關雜訊**：剔除純模型公仔開賣廣告、二手轉賣、已過期舊活動，以及與展覽/演唱會/快閃店/聯名活動無關的內容。
2. **跨語言同活動合併（去重）**：若同一場展覽或演出同時出現日文官網、X 貼文與新聞稿，請合併為單一筆活動紀錄，保留最完整的官方或售票連結。
3. **偏好地區加權**：使用者特別關注「{region_str}」的場次，請在地點欄位清楚標註城市與場館名稱。
4. **購票難度與門檻提示**：
   - 若涉及 e+ (eplus.jp) 或 Ticket Pia (t.pia.jp)，提示「⚠️ 需日本手機簡訊驗證 / 留意海外刷卡限制」。
   - 若為 Lawson Ticket (l-tike.com)、LivePocket 或百貨免費入場/現場購票，提示「✅ 可超商取票或海外購票 / 免費入場」。
   - 若僅公布特設網站尚未開賣，提示「⏳ 敬請留意後續售票解禁」。
5. **全程使用台灣繁體中文**輸出 JSON 陣列，格式如下（若無符合條件的新活動，請回傳空陣列 `[]`）：
[
  {{
    "topic": "所屬追蹤主題名稱",
    "title": "活動完整繁體中文名稱（可保留日文副標）",
    "status": "抽票中 / 即將開賣 / 展覽進行中 / 情報解禁",
    "dates": "活動展期或演出日期（例如 2026/12/16～2027/01/05）",
    "venue": "城市與具體場館名稱",
    "ticket_tip": "購票方式與海外購票難度提示",
    "summary": "60字以內精簡重點（包含特別場次、聯名亮點或抽選截止日）",
    "url": "最主要的官方特設網站或售票網址",
    "source": "情報來源（如：官方 X + PR TIMES）"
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
                        temperature=0.2
                    )
                )
                parsed = json.loads(response.text)
                print(f"Gemini ({model_name}) 解析成功，共萃取出 {len(parsed)} 筆新活動。")
                return (parsed if isinstance(parsed, list) else []), None
            except Exception as e:
                wait_sec = 10 * (attempt + 1)
                print(f"Gemini ({model_name}) 第 {attempt + 1} 次嘗試失敗: {e}，等待 {wait_sec} 秒後重試...")
                time.sleep(wait_sec)

    return [], "Gemini 3.5 伺服器目前全線高負載 (503)，本次暫未產生 AI 摘要，下次排程將自動重新分析這批資料。"


def send_email_report(recipient, events, warnings):
    """優先透過 Resend HTTPS API 寄信（完全不被雲端 IP 擋），若未設定則退回 Gmail SMTP"""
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
                <a href="{ev.get('url', '#')}" style="display:inline-block;background:#0284c7;color:#ffffff;text-decoration:none;padding:7px 14px;border-radius:6px;font-size:13px;font-weight:bold;">
                    前往官方網站 / 售票頁面 ➔
                </a>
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

    # 1. 優先使用 Resend HTTPS API 寄信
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

    # 2. 備援：Gmail SMTP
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
    existing_ids = {ev.get("id") for ev in history_data.get("events", []) if ev.get("id")}
    existing_urls = {ev.get("url") for ev in history_data.get("events", []) if ev.get("url")}

    settings = config.get("settings", {})
    regions = settings.get("regions", [])
    raw_pool = []
    warnings = []

    for topic in config.get("topics", []):
        if not topic.get("enabled", True):
            continue

        t_name = topic.get("name", "未命名主題")
        cat = topic.get("category", "exhibition")
        aliases = topic.get("aliases", [])
        jp_keywords = [a for a in aliases if any("\u3040" <= ch <= "\u30ff" or "\u4e00" <= ch <= "\u9fff" for ch in a)]
        search_kws = (jp_keywords[:2] if jp_keywords else aliases[:2])

        if settings.get("enable_press", True):
            for kw in search_kws:
                items, err = fetch_prtimes(kw, t_name)
                if err:
                    warnings.append(err)
                raw_pool.extend(items)
                items_n, err_n = fetch_natalie(kw, t_name)
                if err_n:
                    warnings.append(err_n)
                raw_pool.extend(items_n)
                time.sleep(1)

        if settings.get("enable_museum", True) and cat in ("exhibition", "art"):
            for kw in search_kws:
                items_m, err_m = fetch_internet_museum(kw, t_name)
                if err_m:
                    warnings.append(err_m)
                raw_pool.extend(items_m)
                time.sleep(1)

        if settings.get("enable_ticket_search", True):
            items_s, err_s = fetch_serper_search(topic, regions)
            if err_s:
                warnings.append(err_s)
            raw_pool.extend(items_s)

        if settings.get("enable_sns", True) and topic.get("x_accounts"):
            items_x, err_x = fetch_apify_x_accounts(topic["x_accounts"], t_name, cat)
            if err_x:
                warnings.append(err_x)
            raw_pool.extend(items_x)

    fresh_raw = []
    seen_urls = set()
    for item in raw_pool:
        u = item.get("url", "").strip()
        if not u or u in existing_urls or u in seen_urls:
            continue
        seen_urls.add(u)
        fresh_raw.append(item)

    print(f"共抓取 {len(raw_pool)} 筆原始資料，過濾已知網址後剩餘 {len(fresh_raw)} 筆待 AI 分析。")

    curated_events, ai_warn = summarize_with_gemini(fresh_raw[:45], regions)
    if ai_warn:
        warnings.append(ai_warn)

    new_events = []
    for ev in curated_events:
        ev_id = make_id(ev.get("title", "") + ev.get("url", ""))
        if ev_id in existing_ids or ev.get("url") in existing_urls:
            continue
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
