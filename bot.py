"""Noon Trading · X -> Telegram aktarıcı.

@traderyusufnoon'un yeni tweetlerini okur ve
  1) Telegram kanalına (@YusufNoon) - altında Sohbet + X'te gör linkleriyle,
  2) Gruptaki "Kripto Analiz & Twitter" konusuna - sadece tweet + X'te gör linkiyle
gönderir. Cevaplar (başkalarına) ve retweetler gitmez; kendi flood'ları birleştirilir.
"""

import html
import json
import os
import re
import sys
import subprocess
import time

import requests

X_BEARER = os.environ.get("X_BEARER_TOKEN", "")
TG_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
X_USERNAME = os.environ.get("X_USERNAME", "traderyusufnoon")
CHANNEL = os.environ.get("TG_CHANNEL", "@YusufNoon")
GROUP_CHAT = os.environ.get("TG_GROUP", "-1003611786845")
GROUP_THREAD = int(os.environ.get("TG_GROUP_THREAD", "3"))
SOHBET_URL = os.environ.get("SOHBET_URL", "https://t.me/YusufNoontr")
STATE_FILE = os.environ.get("STATE_FILE", "state.json")
DRY_RUN = os.environ.get("DRY_RUN") == "1"

X_API = "https://api.x.com/2"
CAPTION_LIMIT = 1024
TEXT_LIMIT = 4096


# ---------------------------------------------------------------- state
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return {}


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
    if os.environ.get("GIT_COMMIT_STATE") == "1":
        git_commit_state()


def git_commit_state():
    """Durum dosyasını hemen repoya yaz (iş yarıda kesilse bile tekrar gönderim olmasın)."""
    if not subprocess.run(["git", "status", "--porcelain", STATE_FILE], capture_output=True, text=True).stdout.strip():
        return
    subprocess.run(["git", "add", STATE_FILE], check=False)
    subprocess.run(["git", "commit", "-q", "-m", "durum güncellendi"], check=False)
    for _ in range(3):
        if subprocess.run(["git", "push", "-q"], check=False).returncode == 0:
            return
        subprocess.run(["git", "pull", "-q", "--rebase"], check=False)


# ---------------------------------------------------------------- X
class RateLimited(Exception):
    pass


def x_get(path, params=None):
    r = requests.get(
        f"{X_API}{path}",
        headers={"Authorization": f"Bearer {X_BEARER}"},
        params=params,
        timeout=30,
    )
    if r.status_code == 429:
        raise RateLimited()
    r.raise_for_status()
    return r.json()


def get_user_id(state):
    if state.get("user_id"):
        return state["user_id"]
    data = x_get(f"/users/by/username/{X_USERNAME}")
    state["user_id"] = data["data"]["id"]
    return state["user_id"]


def fetch_new_posts(user_id, since_id):
    params = {
        "max_results": 20,
        "exclude": "retweets",
        "tweet.fields": "created_at,conversation_id,referenced_tweets,in_reply_to_user_id,note_tweet,entities,attachments",
        "expansions": "attachments.media_keys",
        "media.fields": "type,url,preview_image_url,variants",
    }
    if since_id:
        params["since_id"] = since_id
    return x_get(f"/users/{user_id}/tweets", params)


# ---------------------------------------------------------------- metin
def tweet_text(t):
    """Uzun tweetlerde tam metni al, t.co linklerini aç, medya linklerini sil."""
    note = t.get("note_tweet") or {}
    text = note.get("text") or t.get("text", "")
    entities = note.get("entities") or t.get("entities") or {}
    for u in entities.get("urls", []):
        short = u.get("url")
        if not short:
            continue
        if u.get("media_key") or "/photo/" in u.get("expanded_url", "") or "/video/" in u.get("expanded_url", ""):
            text = text.replace(short, "")
        else:
            exp = u.get("expanded_url") or ""
            if exp.startswith("http"):
                text = text.replace(short, exp)
            else:
                # X coin etiketleri ($BCH vb.) "bitcoin-cash:native" gibi gelir: görünen hâlini koru
                text = text.replace(short, u.get("display_url") or "")
    text = re.sub(r"https://t\.co/\w+\s*$", "", text)  # sondaki kalan medya linki
    for c in entities.get("cashtags", []):
        tag = "$" + c.get("tag", "")
        text = re.sub(r"\b[a-z0-9-]+:native\b", tag, text, count=1) if tag not in text else text
    return html.unescape(text).strip()


def quoted_url(t):
    for ref in t.get("referenced_tweets", []) or []:
        if ref.get("type") == "quoted":
            return f"https://x.com/i/status/{ref['id']}"
    return None


def tweet_url(tid):
    return f"https://x.com/{X_USERNAME}/status/{tid}"


def is_own_post(t, user_id):
    """Başkasına cevap değilse (kendi flood'u ya da normal tweet) True."""
    refs = t.get("referenced_tweets") or []
    replied = [r for r in refs if r.get("type") == "replied_to"]
    if not replied:
        return True
    return t.get("in_reply_to_user_id") == user_id


def media_for(t, media_index):
    out = []
    for key in (t.get("attachments") or {}).get("media_keys", []):
        m = media_index.get(key)
        if not m:
            continue
        if m["type"] == "photo":
            out.append({"type": "photo", "url": m["url"]})
        else:  # video / animated_gif
            mp4s = [v for v in m.get("variants", []) if v.get("content_type") == "video/mp4"]
            if mp4s:
                best = max(mp4s, key=lambda v: v.get("bit_rate", 0))
                out.append({"type": "video", "url": best["url"]})
            elif m.get("preview_image_url"):
                out.append({"type": "photo", "url": m["preview_image_url"]})
    return out


# ---------------------------------------------------------------- Telegram
def tg(method, data=None, files=None):
    if DRY_RUN:
        print(f"[DRY] {method}: {json.dumps(data, ensure_ascii=False)[:600]}")
        return {"message_id": 0}
    for attempt in range(3):
        r = requests.post(
            f"https://api.telegram.org/bot{TG_TOKEN}/{method}",
            data=data, files=files, timeout=120,
        )
        body = r.json()
        if body.get("ok"):
            return body["result"]
        retry = (body.get("parameters") or {}).get("retry_after")
        if retry:
            time.sleep(retry + 1)
            continue
        raise RuntimeError(f"Telegram {method} hatası: {body.get('description')}")
    raise RuntimeError(f"Telegram {method} tekrar denemeden sonra başarısız")


def target_kwargs(target):
    d = {"chat_id": target["chat_id"], "parse_mode": "HTML"}
    if target.get("thread_id"):
        d["message_thread_id"] = target["thread_id"]
    return d


def send_text(target, text, reply_to=None):
    d = target_kwargs(target)
    d["text"] = text[:TEXT_LIMIT]
    d["link_preview_options"] = json.dumps({"is_disabled": True})
    if reply_to:
        d["reply_parameters"] = json.dumps({"message_id": reply_to, "allow_sending_without_reply": True})
    return tg("sendMessage", d)["message_id"]


def download(url):
    r = requests.get(url, timeout=120)
    r.raise_for_status()
    return r.content


def send_single_media(target, item, caption, reply_to=None):
    d = target_kwargs(target)
    if caption:
        d["caption"] = caption
    if reply_to:
        d["reply_parameters"] = json.dumps({"message_id": reply_to, "allow_sending_without_reply": True})
    method, field = ("sendPhoto", "photo") if item["type"] == "photo" else ("sendVideo", "video")
    if item["type"] == "video":
        d["supports_streaming"] = "true"
    try:
        d[field] = item["url"]
        return tg(method, d)["message_id"]
    except RuntimeError:
        # Telegram linkten çekemediyse (ör. 20 MB üstü video) dosyayı indirip yükle
        d.pop(field, None)
        blob = download(item["url"])
        if len(blob) > 49 * 1024 * 1024:
            raise
        return tg(method, d, files={field: (f"media.{'jpg' if field == 'photo' else 'mp4'}", blob)})["message_id"]


def send_media_group(target, items, caption, reply_to=None):
    d = target_kwargs(target)
    media = []
    for i, it in enumerate(items[:10]):
        m = {"type": it["type"], "media": it["url"]}
        if i == 0 and caption:
            m["caption"] = caption
            m["parse_mode"] = "HTML"
        media.append(m)
    d.pop("parse_mode")
    d["media"] = json.dumps(media)
    if reply_to:
        d["reply_parameters"] = json.dumps({"message_id": reply_to, "allow_sending_without_reply": True})
    try:
        res = tg("sendMediaGroup", d)
        return res[0]["message_id"] if isinstance(res, list) and res else 0
    except RuntimeError:
        # Albüm gitmediyse (ör. büyük video) medyaları tek tek gönder
        first = None
        for i, it in enumerate(items[:10]):
            mid = send_single_media(target, it, caption if i == 0 else None, reply_to if i == 0 else first)
            first = first or mid
        return first


def deliver(target, body, items, footer, reply_to=None):
    """Bir gönderiyi (metin + medya) hedefe yollar, ilk mesajın id'sini döner."""
    full = f"{body}{footer}" if body else footer.strip()
    if not items:
        return send_text(target, full, reply_to)
    if len(full) <= CAPTION_LIMIT:
        if len(items) == 1:
            return send_single_media(target, items[0], full, reply_to)
        return send_media_group(target, items, full, reply_to)
    # Metin uzun: önce metin, ardından medya
    first = send_text(target, full, reply_to)
    if len(items) == 1:
        send_single_media(target, items[0], None, first)
    else:
        send_media_group(target, items, None, first)
    return first


# ---------------------------------------------------------------- ana akış
def build_body(tweets, media_index):
    """Bir flood'daki tweetleri tek metin + medya listesine çevirir."""
    parts, items, quote = [], [], None
    for t in tweets:
        txt = html.escape(tweet_text(t))
        quote = quote or quoted_url(t)
        if txt:
            parts.append(txt)
        items.extend(media_for(t, media_index))
    return "\n\n".join(parts), items[:10], quote


def main():
    if not DRY_RUN and (not X_BEARER or not TG_TOKEN):
        sys.exit("X_BEARER_TOKEN ve TELEGRAM_BOT_TOKEN gizli değişkenleri eksik.")

    state = load_state()
    user_id = get_user_id(state)
    data = fetch_new_posts(user_id, state.get("last_id"))
    tweets = data.get("data", [])
    media_index = {m["media_key"]: m for m in (data.get("includes") or {}).get("media", [])}

    if not state.get("last_id"):
        # İlk çalıştırma: eskileri basma, sadece başlangıç noktasını kaydet
        if tweets:
            state["last_id"] = max(tweets, key=lambda t: int(t["id"]))["id"]
        save_state(state)
        print(f"İlk kurulum tamam. Başlangıç tweeti: {state.get('last_id')}")
        return

    tweets = sorted(tweets, key=lambda t: int(t["id"]))  # eskiden yeniye
    own = [t for t in tweets if is_own_post(t, user_id)]

    # Aynı flood'a ait olanları grupla
    threads = {}
    order = []
    for t in own:
        conv = t.get("conversation_id", t["id"])
        if conv not in threads:
            threads[conv] = []
            order.append(conv)
        threads[conv].append(t)

    sent_map = state.setdefault("threads", {})  # conv_id -> {"ch": msg_id, "gr": msg_id}
    channel = {"chat_id": CHANNEL}
    group = {"chat_id": GROUP_CHAT, "thread_id": GROUP_THREAD}

    for conv in order:
        group_tweets = threads[conv]
        body, items, quote = build_body(group_tweets, media_index)
        link = tweet_url(group_tweets[0]["id"])
        prev = sent_map.get(conv)
        q_part = f" · ↪️ <a href=\"{quote}\">Alıntılanan gönderi</a>" if quote else ""
        ch_footer = f"\n\n💬 <a href=\"{SOHBET_URL}\">Sohbet grubu</a>{q_part} · <a href=\"{link}\">𝕏'te gör</a>"
        gr_footer = f"\n\n<a href=\"{link}\">𝕏'te gör</a>{q_part}"

        fails = state.setdefault("fails", {})
        try:
            if not (prev or {}).get("ch_done_" + group_tweets[-1]["id"]):
                ch_id = deliver(channel, body, items, ch_footer, reply_to=(prev or {}).get("ch"))
                prev = sent_map.setdefault(conv, prev or {})
                prev.setdefault("ch", ch_id)
                prev["ch_done_" + group_tweets[-1]["id"]] = True
                save_state(state)
            gr_id = deliver(group, body, items, gr_footer, reply_to=prev.get("gr"))
            prev.setdefault("gr", gr_id)
            prev.pop("ch_done_" + group_tweets[-1]["id"], None)
            fails.pop(conv, None)
        except Exception as e:
            fails[conv] = fails.get(conv, 0) + 1
            save_state(state)
            if fails[conv] < 3:
                raise
            print(f"3 denemede gönderilemedi, atlanıyor: {link} ({e})")
            fails.pop(conv, None)

        # Her gönderiden sonra kaydet: hata olursa aynı tweet iki kez gitmez
        state["last_id"] = max(group_tweets, key=lambda t: int(t["id"]))["id"]
        save_state(state)
        print(f"Gönderildi: {link}")

    # Başkalarına cevaplar da atlanmış olsa bile ilerle
    if tweets:
        state["last_id"] = str(max(int(state["last_id"]), max(int(t["id"]) for t in tweets)))
    # flood haritasını küçük tut
    if len(sent_map) > 50:
        for k in sorted(sent_map, key=int)[:-50]:
            del sent_map[k]
    save_state(state)


def loop():
    """LOOP_MINUTES boyunca her POLL_SECONDS'ta bir kontrol et."""
    minutes = float(os.environ.get("LOOP_MINUTES", "0"))
    every = int(os.environ.get("POLL_SECONDS", "60"))
    if minutes <= 0:
        main()
        return
    end = float(os.environ.get("LOOP_END") or (time.time() + minutes * 60))
    os.environ["LOOP_END"] = str(end)
    me = os.path.abspath(__file__)
    while time.time() < end:
        started = time.time()
        # GitHub'da yeni kod varsa kendini onunla yeniden başlat
        if os.environ.get("GIT_COMMIT_STATE") == "1":
            before = open(me, "rb").read()
            subprocess.run(["git", "pull", "-q", "--rebase"], check=False)
            if open(me, "rb").read() != before:
                print("Yeni kod bulundu, bot yeniden başlatılıyor.")
                os.execv(sys.executable, [sys.executable, me])
        try:
            main()
        except RateLimited:
            print("X rate limit; 5 dk bekleniyor.")
            time.sleep(300)
            continue
        except Exception as e:  # tek hatada döngü durmasın
            print(f"Hata: {e}")
        time.sleep(max(5, every - (time.time() - started)))


if __name__ == "__main__":
    loop()
