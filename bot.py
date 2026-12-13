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
import json
import os
import re
import sys
import time
import urllib.error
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


def fetch_channel_html(channel):
    raw = http_get(PREVIEW_URL % channel)
    return raw.decode("utf-8", "replace")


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
        post["text"] = FOOTER_TAIL_RE.sub("", post["text"]).strip()
        self.posts.append(post)


def parse_posts(html):
    p = PreviewParser()
    p.feed(html)
    p.close()
    p.posts.sort(key=lambda x: x["id"])
    return p.posts


# ---------------------------------------------------------------- التنضيف

def clean_text(text, rules):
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
    if tail:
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


# ---------------------------------------------------------------- الملفات

def load_config():
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def load_state():
    if not os.path.exists(STATE_PATH):
        return {"version": 1, "first_run_done": False, "last_ids": {}}
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception as e:
        log("state.json مقروء غلط (%s) - هبدأ من جديد" % e)
        return {"version": 1, "first_run_done": False, "last_ids": {}}
    data.setdefault("version", 1)
    data.setdefault("first_run_done", False)
    data.setdefault("last_ids", {})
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
    sources = cfg.get("sources") or []
    if not sources:
        log("مفيش قنوات في config.json")
        return 1

    state = load_state()
    last_ids = state["last_ids"]
    first_run = (cfg.get("first_run") or "newest").lower()
    cap = int(cfg.get("max_posts_per_run") or 3)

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
    for channel in sources:
        try:
            html = fetch_channel_html(channel)
            posts = parse_posts(html)
        except Exception as e:
            log("%s: مقدرتش أقرأ الصفحة (%s)" % (channel, e))
            continue

        if not posts:
            log("%s: مفيش بوستات في الصفحة" % channel)
            continue

        known = last_ids.get(channel)
        if known is None:
            if first_run == "newest" and not state.get("first_run_done"):
                new = posts[-1:]          # أول تشغيل: أحدث بوست بس
                log("%s: أول تشغيل - هينشر أحدث بوست (%s)" % (channel, posts[-1]["id"]))
            else:
                new = []
                log("%s: أول تشغيل - بيسجل آخر بوست (%s) من غير نشر"
                    % (channel, posts[-1]["id"]))
        else:
            new = [p for p in posts if p["id"] > known]

        if not new:
            log("%s: مفيش جديد" % channel)
            last_ids[channel] = posts[-1]["id"]
            continue

        if len(new) > cap:
            log("%s: فيه %d بوست جديد، هنشر أحدث %d بس"
                % (channel, len(new), cap))
            new = new[-cap:]

        newest = posts[-1]["id"]
        sent_here = 0
        for post in new:
            if args.dry_run:
                show_post(post, rules)
                continue
            attempted += 1
            ok, note = send_post(post, cfg, token, chat_id)
            if ok:
                posted += 1
                sent_here += 1
                log("%s/%s: %s" % (channel, post["id"], note))
            else:
                log("%s/%s: فشل (%s)" % (channel, post["id"], note))
            time.sleep(2)

        if not args.dry_run:
            if sent_here or not new:
                last_ids[channel] = newest
            else:
                # مفيش حاجة اتنشرت: مانسجلش الحالة عشان نحاول تاني بعدين
                log("%s: محاولات فاشلة - هستنى المرة الجاية وأجرب تاني" % channel)

    if not args.dry_run:
        state["last_ids"] = last_ids
        if posted or not attempted:
            state["first_run_done"] = True
        save_state(state)
        log("خلصنا. اتنشر %d بوست." % posted)
        if attempted and not posted:
            log("كل المحاولات فشلت - اتأكد من التوكن والقناة")
            return 1
    return 0


def show_post(post, rules):
    print("=" * 60)
    print("المصدر: %s" % post.get("link"))
    print("فيه صورة: %s" % ("أيوه" if post.get("photo") else "لأ"))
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
