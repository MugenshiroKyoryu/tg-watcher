#!/usr/bin/env python3
"""
watcher.py — เฝ้าดูหน้าเว็บ แล้วแจ้งเตือนทาง Telegram เมื่อมีเรื่องใหม่

รองรับ 2 แบบ:
  - type "html" : ดึงหน้าเว็บ แล้วหารายการด้วย CSS selector
  - type "rss"  : อ่าน RSS/Atom feed (ถ้าเว็บมี จะเสถียรกว่า html)

วิธีใช้:
  python watcher.py                 # วนเช็คตลอดเวลา (ใช้งานจริง)
  python watcher.py --once          # เช็ครอบเดียวแล้วจบ (ใช้กับ cron ได้)
  python watcher.py --dry-run       # แสดงผลบนจอ ไม่ส่ง Telegram (ไว้ทดสอบ selector)
  python watcher.py --test-telegram # ส่งข้อความทดสอบไป Telegram
"""

import argparse
import hashlib
import hmac
import html
import json
import logging
import os
import random
import sqlite3
import sys
import time
import xml.etree.ElementTree as ET
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_CONFIG = os.path.join(BASE_DIR, "config.json")
DEFAULT_DB = os.path.join(BASE_DIR, "seen.db")

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
    ),
    "Accept-Language": "th,en;q=0.8",
}

log = logging.getLogger("watcher")

# โหมดส่วนตัว (--private) สำหรับรันใน repo แบบ public:
#   - seen.db เก็บแค่ค่า hash ที่ต้องใช้กุญแจลับ SEEN_KEY ถึงจะสร้างได้ ไม่มีชื่อเรื่อง/ลิงก์
#   - log ไม่แสดงชื่อเว็บ, URL หรือชื่อเรื่อง
PRIVATE = False
SEEN_KEY = b""


# ---------------------------------------------------------------- config
def load_config(path):
    # ถ้ามี WATCHER_CONFIG (เช่นจาก GitHub Secrets) ใช้ค่านั้นแทนไฟล์
    env_cfg = os.environ.get("WATCHER_CONFIG", "").strip()
    if env_cfg:
        cfg = json.loads(env_cfg)
    else:
        with open(path, encoding="utf-8") as f:
            cfg = json.load(f)
    # ให้ตั้ง token/chat_id ผ่าน environment variable ได้ (ปลอดภัยกว่าเขียนในไฟล์)
    tg = cfg.setdefault("telegram", {})
    tg["bot_token"] = os.environ.get("TELEGRAM_BOT_TOKEN", tg.get("bot_token", ""))
    tg["chat_id"] = os.environ.get("TELEGRAM_CHAT_ID", tg.get("chat_id", ""))
    cfg.setdefault("interval_seconds", 300)
    cfg.setdefault("sites", [])
    return cfg


# ---------------------------------------------------------------- database
class SeenStore:
    """จำว่ารายการไหนเคยแจ้งไปแล้ว (เก็บใน SQLite)"""

    def __init__(self, path):
        self.conn = sqlite3.connect(path)
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS seen (
                   site     TEXT NOT NULL,
                   item_id  TEXT NOT NULL,
                   title    TEXT,
                   link     TEXT,
                   seen_at  INTEGER NOT NULL,
                   PRIMARY KEY (site, item_id)
               )"""
        )
        self.conn.commit()

    def has_any(self, site):
        cur = self.conn.execute("SELECT 1 FROM seen WHERE site = ? LIMIT 1", (site,))
        return cur.fetchone() is not None

    def is_seen(self, site, item_id):
        cur = self.conn.execute(
            "SELECT 1 FROM seen WHERE site = ? AND item_id = ?", (site, item_id)
        )
        return cur.fetchone() is not None

    def mark(self, site, item):
        self.conn.execute(
            "INSERT OR IGNORE INTO seen (site, item_id, title, link, seen_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (
                site,
                item["id"],
                None if PRIVATE else item["title"],
                None if PRIVATE else item["link"],
                int(time.time()),
            ),
        )
        self.conn.commit()


# ---------------------------------------------------------------- fetching
def fetch(url, headers=None, timeout=30):
    h = dict(DEFAULT_HEADERS)
    if headers:
        h.update(headers)
    resp = requests.get(url, headers=h, timeout=timeout)
    resp.raise_for_status()
    # เว็บไทยบางเว็บไม่ประกาศ charset — ให้ requests เดาจากเนื้อหาแทน
    if not resp.encoding or resp.encoding.lower() == "iso-8859-1":
        resp.encoding = resp.apparent_encoding
    return resp.text


def make_id(link, title):
    """ใช้ลิงก์เป็นตัวระบุ ถ้าไม่มีลิงก์ใช้ hash ของหัวข้อ"""
    key = (link or title).encode("utf-8")
    if SEEN_KEY:
        # HMAC: ถ้าไม่มีกุญแจลับ ต่อให้เดาลิงก์ได้ก็คำนวณ hash ให้ตรงไม่ได้
        return hmac.new(SEEN_KEY, key, hashlib.sha256).hexdigest()
    return hashlib.sha1(key).hexdigest()


def safe_error(e):
    """ข้อความ error ที่ไม่มี URL (ใช้ในโหมดส่วนตัว)"""
    if not PRIVATE:
        return str(e)
    if isinstance(e, requests.HTTPError) and e.response is not None:
        return f"HTTP {e.response.status_code}"
    return type(e).__name__


def parse_html(site, text, page_url):
    soup = BeautifulSoup(text, "html.parser")
    items = []
    for node in soup.select(site["item_selector"]):
        # หัวข้อ
        title_sel = site.get("title_selector")
        t_node = node.select_one(title_sel) if title_sel else node
        title = t_node.get_text(" ", strip=True) if t_node else ""

        # ลิงก์
        link_sel = site.get("link_selector")
        if link_sel:
            a = node.select_one(link_sel)
        elif node.name == "a":
            a = node
        else:
            a = node.find("a", href=True)
        href = a.get("href") if a else None
        link = urljoin(page_url, href) if href else ""

        # โหมดรายการย่อย (เช่น ตอนใหม่ของมังงะ): แจ้งทีละตอน ไม่ใช่ทีละเรื่อง
        sub_sel = site.get("sub_item_selector")
        if sub_sel:
            sub_link_sel = site.get("sub_link_selector", "a")
            for sub in node.select(sub_sel):
                sa = sub.select_one(sub_link_sel)
                if not sa or not sa.get("href"):
                    continue
                sub_link = urljoin(page_url, sa["href"])
                sub_title = sa.get_text(" ", strip=True)
                full_title = f"{title} — {sub_title}" if title else sub_title
                items.append(
                    {"id": make_id(sub_link, full_title), "title": full_title, "link": sub_link}
                )
            continue

        if not title and not link:
            continue
        items.append({"id": make_id(link, title), "title": title or link, "link": link})
    return items


def parse_rss(site, text):
    root = ET.fromstring(text.encode("utf-8") if isinstance(text, str) else text)
    items = []
    # RSS 2.0
    for it in root.iter("item"):
        title = (it.findtext("title") or "").strip()
        link = (it.findtext("link") or "").strip()
        guid = (it.findtext("guid") or "").strip()
        items.append(
            {"id": make_id(guid or link, title), "title": title or link, "link": link}
        )
    # Atom
    ns = "{http://www.w3.org/2005/Atom}"
    for it in root.iter(f"{ns}entry"):
        title = (it.findtext(f"{ns}title") or "").strip()
        link_el = it.find(f"{ns}link")
        link = link_el.get("href", "") if link_el is not None else ""
        eid = (it.findtext(f"{ns}id") or "").strip()
        items.append(
            {"id": make_id(eid or link, title), "title": title or link, "link": link}
        )
    return items


def get_items(site):
    # "urls" = หลายหน้าในเว็บเดียวกัน (เช่น หน้า 1-2) ใช้ความจำร่วมกัน
    urls = site.get("urls") or [site["url"]]
    items = []
    for url in urls:
        text = fetch(url, site.get("headers"))
        if site.get("type", "html") == "rss":
            items += parse_rss(site, text)
        else:
            items += parse_html(site, text, url)
    # ตัดรายการซ้ำในหน้าเดียวกัน (บางเว็บมีลิงก์เดียวกันหลายจุด)
    unique, ids = [], set()
    for it in items:
        if it["id"] not in ids:
            ids.add(it["id"])
            unique.append(it)
    return unique


# ---------------------------------------------------------------- telegram
class Telegram:
    def __init__(self, token, chat_id, dry_run=False):
        self.token = token
        self.chat_id = chat_id
        self.dry_run = dry_run

    def send(self, text):
        if self.dry_run:
            print("---- [DRY RUN] ----")
            print(text)
            return True
        url = f"https://api.telegram.org/bot{self.token}/sendMessage"
        payload = {
            "chat_id": self.chat_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": False,
        }
        for attempt in range(5):
            try:
                r = requests.post(url, data=payload, timeout=30)
                if r.status_code == 429:  # ส่งถี่เกิน Telegram ให้รอ
                    wait = r.json().get("parameters", {}).get("retry_after", 5)
                    log.warning("Telegram rate limit, wait %ss", wait)
                    time.sleep(wait + 1)
                    continue
                if r.ok:
                    return True
                log.error("Telegram error %s: %s", r.status_code, r.text)
                return False
            except requests.RequestException as e:
                log.warning("Telegram send failed (%s), retry %d", e, attempt + 1)
                time.sleep(3 * (attempt + 1))
        return False


def site_name(site):
    return site.get("name") or site.get("url") or site["urls"][0]


def format_message(site, item):
    name = html.escape(site_name(site))
    title = html.escape(item["title"])
    if item["link"]:
        link = html.escape(item["link"], quote=True)
        return f"🆕 <b>{name}</b>\n<a href=\"{link}\">{title}</a>"
    return f"🆕 <b>{name}</b>\n{title}"


# ---------------------------------------------------------------- main loop
def check_site(site, store, tg, notify_on_first_run=False, label=None):
    name = site_name(site)
    if PRIVATE:
        name = make_id(name, name)  # ชื่อเว็บใน seen.db ก็เป็น hash
    label = label or name
    items = get_items(site)
    if not items:
        log.warning("[%s] ไม่พบรายการเลย — ตรวจ item_selector อีกครั้ง", label)
        return 0

    first_run = not store.has_any(name)
    if first_run and not notify_on_first_run:
        # รอบแรก: จำรายการที่มีอยู่แล้วทั้งหมดไว้ ไม่แจ้ง (กันสแปม)
        for it in items:
            store.mark(name, it)
        log.info("[%s] รอบแรก: บันทึก %d รายการเดิมไว้ (ไม่แจ้ง)", label, len(items))
        return 0

    new_items = [it for it in items if not store.is_seen(name, it["id"])]
    # เว็บส่วนใหญ่เรียงใหม่สุดไว้บน → ส่งจากเก่าไปใหม่ให้อ่านง่ายใน Telegram
    for it in reversed(new_items):
        if tg.send(format_message(site, it)):
            store.mark(name, it)
            time.sleep(1)  # กันชน rate limit ของ Telegram
    if new_items:
        log.info("[%s] พบเรื่องใหม่ %d รายการ", label, len(new_items))
    else:
        log.debug("[%s] ไม่มีเรื่องใหม่", label)
    return len(new_items)


def run_once(cfg, store, tg):
    for i, site in enumerate(cfg["sites"], 1):
        if not site.get("enabled", True):
            continue
        label = f"เว็บที่ {i}" if PRIVATE else site_name(site)
        try:
            check_site(site, store, tg, cfg.get("notify_on_first_run", False), label)
        except Exception as e:  # เว็บหนึ่งพัง ไม่ให้ลากเว็บอื่นพังด้วย
            log.error("[%s] error: %s", label, safe_error(e))


def main():
    ap = argparse.ArgumentParser(description="Web → Telegram notifier")
    ap.add_argument("-c", "--config", default=DEFAULT_CONFIG)
    ap.add_argument("--db", default=DEFAULT_DB)
    ap.add_argument("--once", action="store_true", help="เช็ครอบเดียวแล้วจบ")
    ap.add_argument("--dry-run", action="store_true", help="ไม่ส่ง Telegram แค่พิมพ์")
    ap.add_argument("--test-telegram", action="store_true", help="ส่งข้อความทดสอบ")
    ap.add_argument("--private", action="store_true",
                    help="โหมดส่วนตัว: ซ่อนชื่อเว็บ/ลิงก์ใน log และ seen.db (ต้องตั้ง SEEN_KEY)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    global PRIVATE, SEEN_KEY
    PRIVATE = args.private
    SEEN_KEY = os.environ.get("SEEN_KEY", "").encode("utf-8")
    if PRIVATE and not SEEN_KEY:
        sys.exit("โหมด --private ต้องตั้ง SEEN_KEY")
    if PRIVATE and args.verbose:
        sys.exit("ห้ามใช้ --verbose คู่กับ --private (log จะแสดง URL)")

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    cfg = load_config(args.config)
    tg_cfg = cfg["telegram"]
    if not args.dry_run and (not tg_cfg["bot_token"] or not tg_cfg["chat_id"]):
        sys.exit("ยังไม่ได้ตั้ง bot_token / chat_id ใน config.json หรือ environment")

    tg = Telegram(tg_cfg["bot_token"], tg_cfg["chat_id"], dry_run=args.dry_run)

    if args.test_telegram:
        ok = tg.send("✅ ทดสอบระบบแจ้งเตือน: เชื่อมต่อ Telegram สำเร็จ")
        sys.exit(0 if ok else 1)

    store = SeenStore(args.db)

    if args.once or args.dry_run:
        run_once(cfg, store, tg)
        return

    interval = int(cfg["interval_seconds"])
    log.info("เริ่มเฝ้าดู %d เว็บ ทุก %d วินาที", len(cfg["sites"]), interval)
    while True:
        run_once(cfg, store, tg)
        # สุ่มบวกลบนิดหน่อย ไม่ให้ยิงตรงเวลาเป๊ะ ๆ ทุกครั้ง
        time.sleep(interval + random.randint(0, max(5, interval // 10)))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nหยุดการทำงาน")