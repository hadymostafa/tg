#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
إعادة نشر تلقائية من قنوات تيليجرام العامة إلى قناتك.

- بيقرأ القنوات من نسختهم العامة على الويب (https://t.me/s/<channel>).
- مابيستخدمش حسابك الشخصي ولا Telethon ولا أي مكتبة خارجية.
- بينشر على قناتك عن طريق توكن بوت (Telegram Bot API).
- بيشتغل على GitHub Actions كل 5 دقايق، مفيش سيرفر ومفيش فلوس.

المتغيرات المطلوبة (Secrets في GitHub):
  TELEGRAM_BOT_TOKEN    توكن البوت من BotFather
  TELEGRAM_CHANNEL_ID   قناتك، مثال: @mychannel أو -1001234567890
"""

import argparse
import difflib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from html.parser import HTMLParser

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
STATE_PATH = os.path.join(HERE, "state.json")

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
)
PREVIEW_URL = "https://t.me/s/%s"
CAPTION_LIMIT = 1024   # حد تيليجرام لتعليق الصورة
MESSAGE_LIMIT = 4096   # حد تيليجرام للرسالة النصية


def log(msg):
    print(time.strftime("[%H:%M:%S] ") + str(msg), flush=True)


# ---------------------------------------------------------------- الشبكة

def http_get(url, timeout=30):
    req = urllib.request.Request(
        url, headers={"User-Agent": USER_AGENT, "Accept-Language": "ar,en;q=0.8"}
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def fetch_channel_html(channel, before=None):
    url = PREVIEW_URL % channel
    if before is not None:
        # Telegram public preview يدعم before للرجوع إلى منشورات أقدم.
        url += "?before=" + urllib.parse.quote(str(int(before)))
    raw = http_get(url)
    return raw.decode("utf-8", "replace")


def fetch_posts_since(channel, known_id, max_pages=100):
    """يجمع المنشورات الأحدث من known_id، مع الرجوع لصفحات أقدم عند الحاجة.

    صفحة t.me/s تعرض نافذة محدودة من المنشورات؛ before يسمح بقراءة الصفحة
    السابقة حتى نصل إلى آخر ID محفوظ. الحد الأقصى 50 صفحة لتجنب تشغيل مفتوح.
    """
    html = fetch_channel_html(channel)
    posts = parse_posts(html)
    if not posts or known_id is None:
        return posts, True

    collected = {p["id"]: p for p in posts}
    pages = 1
    reached_known = min(collected) <= int(known_id)

    while not reached_known and pages < max_pages:
        oldest_id = min(collected)
        older_html = fetch_channel_html(channel, before=oldest_id)
        older_posts = parse_posts(older_html)
        pages += 1
        if not older_posts:
            # لا توجد صفحة أقدم؛ قد تكون المنشورات الأقدم محذوفة أو وصلنا للبداية.
            reached_known = True
            break

        previous_min = min(collected)
        added = 0
        for post in older_posts:
            if post["id"] not in collected:
                collected[post["id"]] = post
                added += 1

        new_min = min(collected)
        if added == 0 or new_min >= previous_min:
            # حماية من حلقة لا تتقدم إذا تغيّر سلوك صفحة تيليجرام.
            break
        reached_known = new_min <= int(known_id)

    result = [p for pid, p in collected.items() if pid > int(known_id)]
    result.sort(key=lambda x: x["id"])
    return result, reached_known


# ---------------------------------------------------------------- قراءة البوستات

# بعض البوستات في نسخة الويب بتيجي جواها عدّاد المشاهدات والوقت في آخر النص.
# القاعدة دي بتشيلهم من آخر البوست من غير ما تلمس أي حاجة تانية.
FOOTER_TAIL_RE = re.compile(
    r"(?:\n\s*\d{1,6})?"        # سطر رقم لو موجود
    r"\n\s*[\d.,]+\s*[KMМ]?"     # المشاهدات زي 11.4K
    r"[\ue000-\uf8ff]?"          # أيقونة
    r"\s*\d{1,2}:\d{2}\s*$"       # الوقت 14:59
)


def _background_image_url(style):
    """يستخرج رابط الصورة من style="background-image:url('...')"."""
    if not style:
        return None
    m = re.search(r"background-image\s*:\s*url\(\s*['\"]?([^'\")]+)", style)
    return m.group(1).strip() if m else None


class PreviewParser(HTMLParser):
    """يقرأ صفحة t.me/s/<channel> ويطلع منها البوستات.

    كل بوست: رقمه، نصه، رابط صورته (لو فيه)، ورابط البوست.
    رسائل الخدمة (انضم عضو، تغيير الصورة...) بتتجاهل.
    """

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.posts = []
        self.cur = None
        self.depth = 0
        self.in_text = False
        self.text_depth = 0
        self.buf = []
        self.link_stack = []

    # -- بداية الوسم
    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        cls = a.get("class") or ""
        parts = cls.split()

        if tag == "div":
            if self.cur is None:
                if "tgme_widget_message" in parts and "js-widget_message" in parts:
                    self.cur = {
                        "id": None,
                        "channel": None,
                        "text": "",
                        "photo": None,
                        "link": None,
                        "service": "service" in cls,
                    }
                    dp = a.get("data-post") or ""
                    if "/" in dp:
                        ch, pid = dp.rsplit("/", 1)
                        self.cur["channel"] = ch
                        if pid.isdigit():
                            self.cur["id"] = int(pid)
                        self.cur["link"] = "https://t.me/" + dp
                    self.depth = 0
                return
            self.depth += 1
            if not self.in_text and "tgme_widget_message_text" in parts:
                self.in_text = True
                self.text_depth = self.depth
            return

        if self.cur is None:
            return

        if tag == "br":
            if self.in_text:
                self.buf.append("\n")
        elif tag == "a":
            if ("tgme_widget_message_photo_wrap" in parts
                    or "tgme_widget_message_video_thumb" in parts):
                url = _background_image_url(a.get("style"))
                if url and not self.cur["photo"]:
                    self.cur["photo"] = url
            elif self.in_text:
                self.link_stack.append((a.get("href"), len(self.buf)))
        elif tag == "img" and self.in_text:
            alt = a.get("alt")
            if alt:
                self.buf.append(alt)

    # -- نهاية الوسم
    def handle_endtag(self, tag):
        if self.cur is None:
            return
        if tag == "div":
            if self.in_text and self.depth == self.text_depth:
                self.in_text = False
                self.cur["text"] = "".join(self.buf).strip()
                self.buf = []
            self.depth -= 1
            if self.depth < 0:
                self._finish()
            return
        if tag == "a" and self.in_text and self.link_stack:
            href, start = self.link_stack.pop()
            if href:
                label = "".join(self.buf[start:])
                if href not in label:
                    # لو النص المخفي مش فيه الرابط نفسه، بنحط الرابط عشان مايضيعش
                    self.buf.append(" " + href)

    def handle_data(self, data):
        if self.cur is not None and self.in_text:
            self.buf.append(data)

    def _finish(self):
        post = self.cur
        self.cur = None
        self.in_text = False
        self.buf = []
        self.link_stack = []
        if not post or post["id"] is None:
            return
        if post["service"]:
            return
        if not post["text"] and not post["photo"]:
            return  # بوست فاضي أو نوع مش مدعوم (استفتاء مثلاً)
        # بعض القنوات بتكتب اللينك بـ &amp; مرتين، فبيفضل &amp; في النص
        post["text"] = post["text"].replace("&amp;", "&")
        post["text"] = FOOTER_TAIL_RE.sub("", post["text"]).strip()
        self.posts.append(post)


def parse_posts(html):
    p = PreviewParser()
    p.feed(html)
    p.close()
    p.posts.sort(key=lambda x: x["id"])
    return p.posts


# ---------------------------------------------------------------- التنضيف

def clean_text(text, rules, with_tail=True):
    """بيطبّق قواعد التنضيف اللي في config.json بالحرف."""
    t = text or ""

    # 1) الأنماط الكاملة الأول، لأنها بتعتمد على وجود الكوبونات جوه النص
    for pat in rules.get("remove_patterns") or []:
        try:
            t = re.sub(pat, "", t, flags=re.DOTALL)
        except re.error as e:
            log("نمط غلط في config.json واتجاهل: %r (%s)" % (pat[:40], e))

    # 2) إضافات لقيتها في البوستات الحقيقية ومش مغطاة في الأنماط اللي فوق
    for pat in rules.get("extra_patterns") or []:
        try:
            t = re.sub(pat, "", t, flags=re.DOTALL)
        except re.error as e:
            log("نمط إضافي غلط واتجاهل: %r (%s)" % (pat[:40], e))

    # 3) بعد كده الكوبونات المتبقية. الأطول الأول عشان ED30 ماتبقاش 0
    #    وبنشيل كمان أي حروف/أرقام ملزوقة في الكود (ED1 جوه ED11 مثلاً)
    for tok in sorted(rules.get("remove_tokens") or [], key=len, reverse=True):
        if tok:
            t = re.sub(re.escape(tok) + r"[0-9A-Za-z]{0,2}", "", t)

    # 4) تنضيف المسافات والأسطر الفاضية
    t = re.sub(r"[ \t]+\n", "\n", t)
    t = re.sub(r"[ \t]{2,}", " ", t)
    t = re.sub(r"\n{2,}", "\n", t)

    # 5) أسطر فضلت فاضية أو فيها فواصل بس (| : - ـ) بعد شيل الكوبونات
    if rules.get("drop_separator_only_lines", True):
        keep = []
        for line in t.split("\n"):
            if re.fullmatch(r"[\s|:\-ـ,،/\\•·*_=+.()\[\]]*", line):
                continue
            keep.append(line)
        t = "\n".join(keep)

    # 6) أسطر مابقاش فيها حرف ولا رقم (إيموجي بس بعد ما اتشال سطر الكوبون)
    if rules.get("drop_lines_without_alnum", True):
        keep = [line for line in t.split("\n")
                if not line.strip() or re.search(r"[^\W_]", line)]
        t = "\n".join(keep)

    t = "\n".join(line.strip() for line in t.split("\n")).strip()

    # 7) سطر الكوبون بتاعك في الآخر
    tail = (rules.get("append_text") or "").strip()
    if tail and with_tail:
        t = (t + "\n" + tail).strip() if t else tail
    return t


# ---------------------------------------------------------------- التقسيم

def split_head(text, limit):
    """يقسم النص لأول جزء بحجم limit والباقي."""
    if len(text) <= limit:
        return text, ""
    window = text[:limit]
    cut = window.rfind("\n")
    if cut < limit // 2:
        cut = window.rfind(" ")
    if cut < limit // 2:
        cut = limit
    return text[:cut].strip(), text[cut:].strip()


def split_text(text, limit):
    """يقسم نص طويل لأجزاء من غير ما يقطع كلمة في نصها."""
    parts = []
    rest = (text or "").strip()
    while rest:
        if len(rest) <= limit:
            parts.append(rest)
            break
        window = rest[:limit]
        cut = window.rfind("\n")
        if cut < limit // 3:
            cut = window.rfind(" ")
        if cut < limit // 3:
            cut = limit
        chunk = rest[:cut].strip()
        rest = rest[cut:].strip()
        if chunk:
            parts.append(chunk)
        elif not rest:
            break
    return parts


# ---------------------------------------------------------------- تيليجرام

def _multipart(fields, files):
    boundary = "----repost" + uuid.uuid4().hex
    out = bytearray()
    for k, v in fields.items():
        if v is None or v == "":
            continue
        out += (
            '--%s\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n'
            % (boundary, k, v)
        ).encode("utf-8")
    for k, (fname, content, ctype) in files.items():
        out += (
            '--%s\r\nContent-Disposition: form-data; name="%s"; filename="%s"\r\n'
            "Content-Type: %s\r\n\r\n" % (boundary, k, fname, ctype)
        ).encode("utf-8")
        out += content + b"\r\n"
    out += ("--%s--\r\n" % boundary).encode("utf-8")
    return bytes(out), "multipart/form-data; boundary=" + boundary


def tg_call(token, method, payload, files=None, attempts=2):
    """نداء Telegram Bot API. بيرجع (نجح؟, الرسالة)."""
    url = "https://api.telegram.org/bot%s/%s" % (token, method)
    last = ""
    for attempt in range(1, attempts + 1):
        try:
            if files:
                body, ctype = _multipart(payload, files)
                req = urllib.request.Request(
                    url, data=body, headers={"Content-Type": ctype}
                )
            else:
                req = urllib.request.Request(
                    url,
                    data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                )
            with urllib.request.urlopen(req, timeout=60) as r:
                data = json.loads(r.read().decode("utf-8"))
            if data.get("ok"):
                return True, data
            last = data.get("description") or "خطأ غير معروف"
        except urllib.error.HTTPError as e:
            try:
                data = json.loads(e.read().decode("utf-8"))
            except Exception:
                data = {}
            last = data.get("description") or ("HTTP %s" % e.code)
            retry_after = (data.get("parameters") or {}).get("retry_after")
            if retry_after and attempt < attempts:
                wait = min(int(retry_after), 30) + 1
                log("تيليجرام طالب استنى %s ثانية، هستنى وأعيد" % wait)
                time.sleep(wait)
                continue
            return False, last
        except Exception as e:  # شبكة، تايم أوت...
            last = str(e)
            if attempt < attempts:
                time.sleep(3)
                continue
            return False, last
        else:
            return False, last
    return False, last


def send_post(post, cfg, token, chat_id):
    """بينشر بوست واحد. بيرجع (نجح؟, ملاحظة)."""
    rules = cfg.get("rules") or {}
    text = clean_text(post.get("text", ""), rules)
    photo = post.get("photo")
    coupon = (rules.get("append_text") or "").strip()

    # لو البوست مكنش فيه غير كوبون قديم، بعد التنضيف ميفضلش غير سطر الكوبون بتاعك
    body = "" if (coupon and text == coupon) else text
    if not body and not photo:
        return True, "فاضي بعد التنضيف - اتجاهل"
    if not body:
        text = coupon  # صورة بس: بنكتب سطر الكوبون كتعليق

    tail = text
    if photo:
        head, tail = split_head(text, CAPTION_LIMIT)
        payload = {"chat_id": chat_id, "photo": photo}
        if head:
            payload["caption"] = head
        ok, resp = tg_call(token, "sendPhoto", payload)
        if not ok:
            # لو تيليجرام رفض يسحب الصورة من اللينك، بننزلها ونرفعها
            log("إرسال الصورة باللينك فشل (%s) - بننزلها ونرفعها" % resp)
            try:
                blob = http_get(photo, timeout=60)
                payload = {"chat_id": chat_id}
                if head:
                    payload["caption"] = head
                ok, resp = tg_call(
                    token, "sendPhoto", payload,
                    files={"photo": ("photo.jpg", blob, "image/jpeg")},
                )
            except Exception as e:
                ok, resp = False, str(e)
        if not ok:
            log("الصورة فشلت خالص (%s) - هنشر النص بس" % resp)
            tail = text

    for chunk in split_text(tail, MESSAGE_LIMIT):
        ok, resp = tg_call(
            token, "sendMessage", {"chat_id": chat_id, "text": chunk,
                                   "disable_web_page_preview": False}
        )
        if not ok:
            return False, resp
        time.sleep(1)  # احترام حدود تيليجرام

    return True, "اتنشر"


# ---------------------------------------------------------------- منع التكرار

AR_DIACRITICS = re.compile(r"[\u0610-\u061a\u064b-\u065f\u0670\u06d6-\u06ed]")
EMOJI_RE = re.compile(
    "["
    "\U0001F000-\U0001FAFF"   # إيموجي
    "\u2190-\u21FF\u2300-\u27BF\u2B00-\u2BFF"
    "\uFE0F\u200D\u20E3\u00A9\u00AE\u2122"
    "]"
)
URL_RE = re.compile(r"https?://[^\s<>\"']+")
AMAZON_ASIN_RE = re.compile(r"/(?:dp|gp/product|gp/aw/d)/([A-Za-z0-9]{10})")
TRIM_CHARS = ".,;)\u0027\u0022"


def normalize_text(text):
    """نص مقارنة: من غير إيموجي، لينكات، تشكيل، علامات، ومسافات زيادة."""
    t = (text or "").lower()
    t = URL_RE.sub(" ", t)
    t = AR_DIACRITICS.sub("", t)
    t = t.replace("\u0640", "")           # التطويل ـ
    t = EMOJI_RE.sub(" ", t)
    t = re.sub(r"[^\w\s]+", " ", t, flags=re.UNICODE)
    t = re.sub(r"\s+", " ", t).strip()
    return t


def extract_keys(text, ignore_hosts=None):
    """مفاتيح المنتج من لينكات البوست: ASIN / نون / جوميا / علي إكسبرس،
    وأي لينك تاني بيتاخد بشكل host/path (اللينكات المختصرة كده)."""
    ignore_hosts = ignore_hosts or []
    keys = set()
    for raw in URL_RE.findall(text or ""):
        url = raw.replace("&amp;", "&").strip().rstrip(TRIM_CHARS)
        m = re.match(r"https?://([^/]+)(/[^?#]*)?", url)
        if not m:
            continue
        host = m.group(1).lower()
        path = m.group(2) or "/"
        if any(bad in (host + path) for bad in ignore_hosts):
            continue

        if "amazon" in host or host == "amzn.to":
            am = AMAZON_ASIN_RE.search(path)
            if am:
                keys.add("asin:" + am.group(1).upper())
                continue
        if "noon.com" in host:
            nm = (re.search(r"/([A-Za-z0-9]{6,})/p(?:/|$)", path)
                  or re.search(r"/p/([A-Za-z0-9]{6,})", path))
            if nm:
                keys.add("noon:" + nm.group(1).upper())
                continue
        if "jumia" in host:
            jm = (re.search(r"-([0-9]{6,})\.html", path)
                  or re.search(r"/p/([0-9]{6,})", path))
            if jm:
                keys.add("jumia:" + jm.group(1))
                continue
        if "aliexpress" in host:
            ax = re.search(r"/item/(\d+)", path)
            if ax:
                keys.add("ali:" + ax.group(1))
                continue

        p = path.strip("/").lower()
        if len(p) < 3:
            continue
        keys.add("url:" + host.replace("www.", "", 1) + "/" + p)
    return keys


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def resolve_product_key(url, timeout=10, max_hops=4, attempts=2):
    """بيفتح لينك مختصر ويشوف آخر لينك منتج من غير ما ينزّل صفحات كاملة."""
    for attempt in range(1, attempts + 1):
        got = _resolve_once(url, timeout, max_hops)
        if got:
            return got
        if attempt < attempts:
            time.sleep(2)
    return None


def _resolve_once(url, timeout=10, max_hops=4):
    opener = urllib.request.build_opener(_NoRedirect)
    cur = url
    for _ in range(max_hops):
        if AMAZON_ASIN_RE.search(urllib.parse.urlsplit(cur).path or ""):
            found = [k for k in extract_keys(cur) if not k.startswith("url:")]
            return found[0] if found else None
        try:
            req = urllib.request.Request(cur, headers={"User-Agent": USER_AGENT})
            with opener.open(req, timeout=timeout) as r:
                final = r.geturl()
        except urllib.error.HTTPError as e:
            if e.code in (301, 302, 303, 307, 308):
                loc = e.headers.get("Location")
                if not loc:
                    return None
                cur = urllib.parse.urljoin(cur, loc)
                continue
            return None
        except Exception:
            return None
        found = [k for k in extract_keys(final) if ":" in k and not k.startswith("url:")]
        return found[0] if found else None
    return None


def post_link_count(text, ignore_hosts=None):
    """كام لينك منتج في البوست. أكتر من واحد يعني بوست فيه كذا عرض."""
    ignore_hosts = ignore_hosts or []
    seen = set()
    for raw in URL_RE.findall(text or ""):
        m = re.match(r"https?://([^/]+)(/[^?#]*)?", raw.replace("&amp;", "&"))
        if not m:
            continue
        full = (m.group(1) + (m.group(2) or "/")).lower()
        if any(bad in full for bad in ignore_hosts):
            continue
        seen.add(full)
    return len(seen)


class Dedup:
    """بيقرر إذا كان البوست مكرر ولا لأ: مفتاح منتج، ولا تشابه نص."""

    def __init__(self, cfg, published):
        self.cfg = cfg.get("dedup") or {}
        self.published = published
        self.ignore_hosts = self.cfg.get("ignore_url_patterns") or []
        self.resolve_hosts = self.cfg.get("resolve_hosts") or []
        self.budget = int(self.cfg.get("max_link_resolves_per_run", 30))
        self.budget_warned = False
        self.resolved = 0
        self.resolve_failed = 0
        self.stopwords = set(self.cfg.get("stopwords") or [])
        self.ratio_floor = float(self.cfg.get("ratio_min_jaccard", 0.4))

    def _tokens(self, norm):
        """كلمات المقارنة من غير كلام القوالب المتكرر (جنيه، لينك، عرض...)."""
        return {t for t in norm.split() if len(t) > 1 and t not in self.stopwords}

    def keys_for(self, text):
        keys = extract_keys(text, self.ignore_hosts)
        if self.cfg.get("resolve_short_links", True) and self.budget > 0:
            for raw in URL_RE.findall(text or ""):
                host = re.sub(r"^https?://([^/]+).*$", r"\1", raw).lower()
                if not any(h in host for h in self.resolve_hosts):
                    continue
                if any(k.startswith(("asin:", "noon:", "jumia:", "ali:")) for k in keys):
                    break
                if self.budget <= 0:
                    if not self.budget_warned:
                        log("خلصت حصة فك اللينكات المختصرة للدورة دي - هكمل بمقارنة النص بس")
                        self.budget_warned = True
                    break
                self.budget -= 1
                got = resolve_product_key(raw.replace("&amp;", "&"))
                if got:
                    keys.add(got)
                    self.resolved += 1
                else:
                    self.resolve_failed += 1
        return keys

    def check(self, post, body, keys=None):
        """بيرجع None لو مش مكرر، أو تفاصيل التكرار."""
        if not self.cfg.get("enabled", True):
            return None

        if keys is None:
            keys = self.keys_for(post.get("text", ""))
        my_links = post_link_count(post.get("text", ""), self.ignore_hosts)
        for entry in self.published:
            shared = keys & set(entry.get("keys") or [])
            if not shared:
                continue
            their_links = int(entry.get("links", 1))
            # بوست فيه كذا عرض مش بيتشال عشان عرض واحد مشترك، عشان مانضيعش باقي العروض
            if len(shared) >= 2 or (my_links <= 1 and their_links <= 1):
                return {"why": "نفس المنتج (%s)" % sorted(shared)[0],
                        "who": "%s/%s" % (entry.get("ch"), entry.get("id")),
                        "keys": sorted(keys)}

        norm = normalize_text(body)
        if len(norm) < 30:
            return None  # نص قصير أوي، المقارنة مش مفيدة
        tokens = self._tokens(norm)
        ratio_min = float(self.cfg.get("ratio_threshold", 0.75))
        jac_min = float(self.cfg.get("jaccard_threshold", 0.6))

        for entry in self.published:
            other = entry.get("norm") or ""
            if not other:
                continue
            if not (0.4 <= len(norm) / float(max(len(other), 1)) <= 2.5):
                continue
            otokens = self._tokens(other)
            union = tokens | otokens
            jac = len(tokens & otokens) / float(len(union)) if union else 0.0
            ratio = difflib.SequenceMatcher(None, norm, other).ratio()
            if jac >= jac_min or (ratio >= ratio_min and jac >= self.ratio_floor):
                return {"why": "نص متشابه (تشابه %.2f، كلمات مشتركة %.2f)" % (ratio, jac),
                        "who": "%s/%s" % (entry.get("ch"), entry.get("id")),
                        "keys": sorted(keys)}
        return None

    def remember(self, post, body, keys=None):
        self.published.append({
            "ts": int(time.time()),
            "ch": post.get("channel"),
            "id": post.get("id"),
            "keys": sorted(keys if keys is not None else self.keys_for(post.get("text", ""))),
            "links": post_link_count(post.get("text", ""), self.ignore_hosts),
            "norm": normalize_text(body)[:500],
        })


def prune_published(published, hours):
    cutoff = time.time() - float(hours) * 3600
    return [e for e in published if float(e.get("ts") or 0) >= cutoff]


# ---------------------------------------------------------------- الملفات

def load_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def load_state():
    empty = {"version": 2, "first_run_done": False, "last_ids": {}, "published": []}
    if not os.path.exists(STATE_PATH):
        return empty
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        log("state.json مقروء غلط (%s) - هبدأ من جديد" % e)
        return empty
    data.setdefault("version", 2)
    data.setdefault("first_run_done", False)
    data.setdefault("last_ids", {})
    data.setdefault("published", [])
    data["version"] = 2
    return data


def save_state(state):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=1, sort_keys=True)
        f.write("\n")
    os.replace(tmp, STATE_PATH)


# ---------------------------------------------------------------- التشغيل

def run(args):
    cfg = load_config()
    rules = cfg.get("rules") or {}
    # القنوات المفعّلة فقط. احتفظ بأسماء القنوات المعطّلة في config.json
    # وانقلها إلى disabled_sources لإيقافها مؤقتًا دون حذفها.
    all_sources = cfg.get("sources") or []
    disabled_sources = set(cfg.get("disabled_sources") or [])
    sources = [channel for channel in all_sources if channel not in disabled_sources]
    if not sources:
        log("مفيش قنوات مفعّلة في config.json")
        return 1

    state = load_state()
    last_ids = state["last_ids"]
    first_run = (cfg.get("first_run") or "newest").lower()
    # null أو 0 تعني معالجة كل المنشورات التي يعرضها مصدر القناة.
    # يمكن وضع رقم موجب كحد اختياري، لكن الإعداد الافتراضي الآن بلا حد.
    cap_value = cfg.get("max_posts_per_run")
    cap = int(cap_value) if cap_value not in (None, "", 0, "0") else None

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = (os.environ.get("TELEGRAM_CHANNEL_ID", "").strip()
               or str(cfg.get("destination") or "").strip())

    if not args.dry_run:
        if not token:
            log("مفيش TELEGRAM_BOT_TOKEN. ضيفه في Secrets.")
            return 1
        if not chat_id:
            log("مفيش TELEGRAM_CHANNEL_ID. ضيفه في Secrets.")
            return 1

    posted = 0
    attempted = 0
    skipped = 0
    dedup = Dedup(cfg, prune_published(state.get("published") or [],
                                       (cfg.get("dedup") or {}).get("window_hours", 72)))

    for channel in sources:
        try:
            known_before_fetch = last_ids.get(channel)
            posts, history_complete = fetch_posts_since(channel, known_before_fetch)
            if not history_complete:
                log("%s: لم أصل لآخر ID محفوظ خلال 100 صفحة؛ هوقف هذه القناة بدل ما أتخطّى منشورات" % channel)
                continue
        except Exception as e:
            log("%s: مقدرتش أقرأ الصفحة (%s)" % (channel, e))
            continue

        if not posts:
            log("%s: مفيش بوستات في الصفحة" % channel)
            continue

        known = last_ids.get(channel)
        if known is None:
            if first_run == "newest":
                new = posts[-1:]          # قناة جديدة: أحدث بوست مرة واحدة
                log("%s: قناة جديدة - هينشر أحدث بوست (%s) مرة واحدة"
                    % (channel, posts[-1]["id"]))
            else:
                new = []
                log("%s: قناة جديدة - بيسجل آخر بوست (%s) من غير نشر"
                    % (channel, posts[-1]["id"]))
        else:
            new = [p for p in posts if p["id"] > known]

        if not new:
            log("%s: مفيش جديد" % channel)
            last_ids[channel] = max(last_ids.get(channel) or 0, posts[-1]["id"])
            continue

        if cap is not None and len(new) > cap:
            log("%s: فيه %d بوست جديد، الحد الاختياري %d - هعالج الأقدم أولاً"
                % (channel, len(new), cap))
            new = new[:cap]

        last_ok = known or 0
        failed_post_id = None
        for post in new:
            body = clean_text(post.get("text", ""), rules, with_tail=False)
            keys = dedup.keys_for(post.get("text", ""))

            if args.dry_run:
                show_post(post, rules, dedup, body, keys)
                continue

            dup = dedup.check(post, body, keys)
            if dup:
                skipped += 1
                last_ok = post["id"]
                log("%s/%s: اتخطى - %s، النسخة اللي قبلها %s"
                    % (channel, post["id"], dup["why"], dup["who"]))
                continue

            attempted += 1
            ok, note = send_post(post, cfg, token, chat_id)
            if ok:
                posted += 1
                last_ok = post["id"]
                dedup.remember(post, body, keys)
                log("%s/%s: %s" % (channel, post["id"], note))
            else:
                failed_post_id = post["id"]
                log("%s/%s: فشل (%s) - هوقف معالجة القناة هنا عشان ما أتخطّاش المنشور" %
                    (channel, post["id"], note))
                # مهم: لا نعالج منشورات أحدث بعد فشل هذا المنشور؛ حتى لا يتقدم
                # last_ids فوق منشور لم ينجح نشره، فيضيع في التشغيل القادم.
                break
            time.sleep(2)

        if not args.dry_run:
            if last_ok:
                last_ids[channel] = max(last_ids.get(channel) or 0, last_ok)
            if failed_post_id is not None:
                log("%s: المنشور %s سيُعاد فحصه في التشغيل القادم" %
                    (channel, failed_post_id))

    if not args.dry_run:
        changed = bool(posted or skipped) or last_ids != (state.get("last_ids") or {})
        if changed:
            state["last_ids"] = last_ids
            state["published"] = dedup.published
            if posted or not attempted:
                state["first_run_done"] = True
            save_state(state)
        else:
            log("مفيش حاجة جديدة - state.json هيفضل زي ما هو")
        log("خلصنا. اتنشر %d بوست، واتخطى %d مكرر." % (posted, skipped))
        if dedup.resolved or dedup.resolve_failed:
            log("فكيت %d لينك مختصر، فشل %d." % (dedup.resolved, dedup.resolve_failed))
        if attempted and not posted:
            log("كل المحاولات فشلت - اتأكد من التوكن والقناة")
            return 1
    return 0


def show_post(post, rules, dedup=None, body=None, keys=None):
    print("=" * 60)
    print("المصدر: %s" % post.get("link"))
    print("فيه صورة: %s" % ("أيوه" if post.get("photo") else "لأ"))
    if dedup is not None:
        body = body if body is not None else clean_text(post.get("text", ""), rules, with_tail=False)
        if keys is None:
            keys = dedup.keys_for(post.get("text", ""))
        print("مفاتيح المنتج: %s" % (", ".join(sorted(keys)) or "مفيش"))
        dup = dedup.check(post, body, keys)
        print("تكرار؟ %s" % ("%s (شبه %s)" % (dup["why"], dup["who"]) if dup else "لأ"))
    print("--- قبل التنضيف ---")
    print(post.get("text") or "(مفيش نص)")
    print("--- بعد التنضيف ---")
    print(clean_text(post.get("text", ""), rules) or "(فاضي)")
    print()


def main():
    ap = argparse.ArgumentParser(description="إعادة نشر من قنوات تيليجرام العامة")
    ap.add_argument("--dry-run", action="store_true",
                    help="يعرض قبل/بعد التنضيف من غير نشر ومن غير تعديل الحالة")
    args = ap.parse_args()
    try:
        return run(args)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    sys.exit(main())
