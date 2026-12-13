# -*- coding: utf-8 -*-

import asyncio
import csv
import httpx
import json
import os
import re
import sys
import time
from datetime import datetime
from math import ceil
from typing import Any, Dict, List, Optional, Tuple
from tqdm import tqdm

from login import (
    login_instagram,
    read_cookie_json,
    write_cookie_json,
    cookie_json_valid,
    prompt_cookie_interactive,
    create_session_from_cookie_input,
    load_env_config,
    save_to_env_file,
    LoginError,
)

BASE_API_URL = "https://www.instagram.com/api/v1/media"
COMMENTS_PER_PAGE = 15

class ScrapeError(Exception):
    pass

class AuthenticationError(ScrapeError):
    pass

class RateLimitError(ScrapeError):
    pass

def extract_shortcode(url: str) -> Optional[str]:
    """
    Extract the Instagram shortcode from various URL formats or raw shortcode input.
    Supports:
      - https://www.instagram.com/reel/SHORTCODE/
      - https://www.instagram.com/reels/SHORTCODE/
      - https://www.instagram.com/p/SHORTCODE/
      - https://www.instagram.com/tv/SHORTCODE/
      - https://www.instagram.com/share/reel/SHORTCODE/
      - Raw shortcode string directly
    """
    url = url.strip()
    if not url:
        return None
    # If it is formatted like a URL (contains / or .), extract shortcode via path
    if "/" in url or "." in url:
        m = re.search(r"(?:reel|reels|p|tv)/([^/?#&]+)", url)
        return m.group(1) if m else None
    # Direct shortcode input (alphanumeric characters, underscores, hyphens)
    if re.fullmatch(r"[A-Za-z0-9_-]{5,40}", url):
        return url
    return None

def shortcode_to_media_id(shortcode: str) -> int:
    """Convert an Instagram shortcode into its numeric media_id."""
    alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    media_id = 0
    for ch in shortcode:
        if ch not in alphabet:
            raise ScrapeError(f"Shortcode tidak valid: {shortcode}")
        media_id = media_id * 64 + alphabet.index(ch)
    return media_id

def cookies_string(sessionid: str, csrftoken: str, mid: str, dsuserid: str) -> str:
    return f"sessionid={sessionid}; ds_user_id={dsuserid}; csrftoken={csrftoken}; mid={mid}"

def build_headers(shortcode: str, cookies_str: str, csrftoken: str = "") -> Dict[str, str]:
    return {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept": "*/*",
        "Accept-Language": "en-US,en;q=0.9",
        "X-Requested-With": "XMLHttpRequest",
        "X-IG-App-ID": "936619743392459",
        "X-ASBD-ID": "129477",
        "X-IG-WWW-Claim": "0",
        "X-CSRFToken": csrftoken,
        "Sec-Fetch-Dest": "empty",
        "Sec-Fetch-Mode": "cors",
        "Sec-Fetch-Site": "same-origin",
        "Referer": f"https://www.instagram.com/reel/{shortcode}/",
        "Cookie": cookies_str,
    }

async def api_request(client: httpx.AsyncClient, url: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    r = await client.get(url, params=params, follow_redirects=False, timeout=25)

    if r.status_code in (301, 302, 303, 307, 308):
        raise AuthenticationError("Redirected ke halaman login (sesi kedaluwarsa atau invalid).")
    if r.status_code == 401:
        raise AuthenticationError("Unauthorized (401) - Cookie sessionid kedaluwarsa atau tidak valid.")
    if r.status_code == 403:
        raise AuthenticationError("Forbidden (403) - Sesi atau CSRF token tidak valid.")
    if r.status_code == 404:
        raise ScrapeError("Media tidak ditemukan. Kemungkinan postingan telah dihapus, shortcode salah, atau akun di-private.")
    if r.status_code == 429:
        raise RateLimitError("HTTP 429: Too Many Requests (Instagram rate limit tercapai).")
    if r.status_code != 200:
        text = r.text[:200] if r.text else f"HTTP {r.status_code}"
        raise ScrapeError(f"HTTP {r.status_code}: {text}")

    content_type = r.headers.get("content-type", "")
    if "json" not in content_type.lower():
        if "login" in r.text[:500].lower():
            raise AuthenticationError("Instagram mengarahkan ke halaman login (sesi kedaluwarsa atau invalid).")
        raise ScrapeError("Instagram mengembalikan respon non-JSON. Sesi mungkin perlu diperbarui.")

    try:
        data = r.json()
    except Exception:
        raise ScrapeError("Gagal mengurai respon JSON dari Instagram API.")

    if isinstance(data, dict):
        if data.get("require_login") or data.get("message") in ("checkpoint_required", "login_required"):
            raise AuthenticationError(f"Instagram meminta login / checkpoint: {data.get('message')}")
        if data.get("status") == "fail":
            msg = data.get("message", "Unknown error")
            if "wait a few minutes" in msg.lower() or "rate" in msg.lower():
                raise RateLimitError(f"Rate limited oleh Instagram: {msg}")
            raise ScrapeError(f"Instagram API gagal: {msg}")

    return data

def _append_reply_items(
    items: List[Dict[str, Any]],
    flat_lines: List[str],
    replies_struct: List[Dict[str, Any]],
    seen_reply_ids: set,
) -> None:
    """Append parsed v1 reply objects into flat_lines and replies_struct."""
    for r_node in items:
        r_id = str(r_node.get("pk") or r_node.get("id") or "")
        if r_id and r_id in seen_reply_ids:
            continue
        if r_id:
            seen_reply_ids.add(r_id)
        r_text = r_node.get("text", "") or ""
        r_clean = " ".join(r_text.splitlines())
        r_user = r_node.get("user", {}).get("username", "")
        r_time = r_node.get("created_at")
        flat_lines.append(f"  ↳ {r_user}: {r_clean}")
        replies_struct.append({
            "id": r_id,
            "username": r_user,
            "text": r_text,
            "created_at": r_time,
        })

async def process_comment_node(
    media_id: int,
    node: Dict[str, Any],
    include_replies: bool,
    request_fn: Any,
) -> Tuple[List[str], Dict[str, Any]]:
    """
    Parse a single v1 parent comment node, including its nested reply comments if requested.
    Returns (flat_lines, struct_item).
    """
    comment_id = str(node.get("pk") or node.get("id") or "")
    text = node.get("text", "") or ""
    clean_text = " ".join(text.splitlines())
    user = node.get("user", {}).get("username", "")
    created_at = node.get("created_at")

    flat_lines: List[str] = [f"{user}: {clean_text}"]
    replies_struct: List[Dict[str, Any]] = []
    seen_reply_ids: set = set()

    if include_replies:
        expected_replies = node.get("child_comment_count", 0) or 0
        preview_replies = node.get("preview_child_comments") or []
        _append_reply_items(preview_replies, flat_lines, replies_struct, seen_reply_ids)

        needs_more = (
            comment_id
            and expected_replies > len(replies_struct)
        ) or node.get("has_more_head_child_comments") or node.get("has_more_tail_child_comments")

        if needs_more and comment_id:
            child_url = f"{BASE_API_URL}/{media_id}/comments/{comment_id}/child_comments/"
            cursor_param: Optional[Tuple[str, str]] = None
            while True:
                params = {cursor_param[0]: cursor_param[1]} if cursor_param else None
                try:
                    res = await request_fn(child_url, params)
                except ScrapeError:
                    break
                sub_items = res.get("child_comments") or []
                _append_reply_items(sub_items, flat_lines, replies_struct, seen_reply_ids)

                if res.get("has_more_head_child_comments") and res.get("next_min_child_cursor"):
                    cursor_param = ("min_id", res["next_min_child_cursor"])
                elif res.get("has_more_tail_child_comments") and res.get("next_max_child_cursor"):
                    cursor_param = ("max_id", res["next_max_child_cursor"])
                else:
                    break

    struct_item = {
        "id": comment_id,
        "username": user,
        "text": text,
        "created_at": created_at,
        "reply_count": len(replies_struct),
        "replies": replies_struct,
    }

    return flat_lines, struct_item

async def parse_parent_comments(
    media_id: int,
    data: Dict[str, Any],
    include_replies: bool,
    request_fn: Any,
    seen_parent_ids: set,
) -> Tuple[List[str], Optional[Tuple[str, str]], List[Dict[str, Any]]]:
    if not isinstance(data, dict) or "comments" not in data:
        raise ScrapeError("Struktur respon API tidak sesuai; data komentar tidak ditemukan.")

    edges = data.get("comments") or []
    flat: List[str] = []
    struct: List[Dict[str, Any]] = []

    for node in edges:
        cid = str(node.get("pk") or node.get("id") or "")
        if cid and cid in seen_parent_ids:
            continue
        if cid:
            seen_parent_ids.add(cid)
        node_flat, node_struct = await process_comment_node(media_id, node, include_replies, request_fn)
        flat.extend(node_flat)
        struct.append(node_struct)

    next_cursor: Optional[Tuple[str, str]] = None
    if data.get("has_more_headload_comments") and data.get("next_min_id"):
        next_cursor = ("min_id", data["next_min_id"])
    elif data.get("has_more_comments") and data.get("next_max_id"):
        next_cursor = ("max_id", data["next_max_id"])

    return flat, next_cursor, struct

def get_counts_from_first_page(data: dict) -> int:
    try:
        count = data.get("comment_count")
        if isinstance(count, int) and count >= 0:
            return count
    except Exception:
        pass
    return 0

def format_timestamp(ts: Any) -> str:
    if isinstance(ts, (int, float)):
        try:
            return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            pass
    return ""

def write_outputs(
    shortcode: str,
    comments_flat: List[str],
    comments_struct: List[Dict[str, Any]],
    output_base_dir: str = "download_comments",
) -> str:
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    session_folder_name = f"{shortcode}_{timestamp}"
    session_dir = os.path.join(output_base_dir, session_folder_name)
    os.makedirs(session_dir, exist_ok=True)

    txt_path = os.path.join(session_dir, f"{shortcode}_comments.txt")
    json_path = os.path.join(session_dir, f"{shortcode}_comments.json")
    csv_path = os.path.join(session_dir, f"{shortcode}_comments.csv")

    # 1. Tulis TXT
    tmp_txt = txt_path + ".tmp"
    with open(tmp_txt, "w", encoding="utf-8") as f:
        f.write("\n".join(comments_flat))
    os.replace(tmp_txt, txt_path)

    # 2. Tulis JSON
    total_parents = len(comments_struct)
    total_replies = sum(len(c.get("replies", [])) for c in comments_struct)
    total_all = total_parents + total_replies

    tmp_json = json_path + ".tmp"
    payload = {
        "generated_at": int(time.time()),
        "shortcode": shortcode,
        "parent_comment_count": total_parents,
        "reply_comment_count": total_replies,
        "total_comments": total_all,
        "comments": comments_struct,
    }
    with open(tmp_json, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    os.replace(tmp_json, json_path)

    # 3. Tulis CSV
    tmp_csv = csv_path + ".tmp"
    csv_fieldnames = [
        "comment_id",
        "comment_type",
        "parent_id",
        "username",
        "text",
        "reply_to_username",
        "created_at",
        "created_time",
        "reply_count",
    ]
    with open(tmp_csv, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=csv_fieldnames)
        writer.writeheader()
        for parent in comments_struct:
            p_id = str(parent.get("id", ""))
            p_user = parent.get("username", "")
            p_text = parent.get("text", "")
            p_created = parent.get("created_at")
            replies = parent.get("replies", [])

            # Baris komentar utama (parent)
            writer.writerow({
                "comment_id": p_id,
                "comment_type": "parent",
                "parent_id": "",
                "username": p_user,
                "text": p_text,
                "reply_to_username": "",
                "created_at": p_created or "",
                "created_time": format_timestamp(p_created),
                "reply_count": len(replies),
            })

            # Baris setiap balasan (replies)
            for reply in replies:
                r_id = str(reply.get("id", ""))
                r_user = reply.get("username", "")
                r_text = reply.get("text", "")
                r_created = reply.get("created_at")
                writer.writerow({
                    "comment_id": r_id,
                    "comment_type": "reply",
                    "parent_id": p_id,
                    "username": r_user,
                    "text": r_text,
                    "reply_to_username": p_user,
                    "created_at": r_created or "",
                    "created_time": format_timestamp(r_created),
                    "reply_count": 0,
                })
    os.replace(tmp_csv, csv_path)

    print(f"\n📁 Sesi scraping tersimpan di folder: {session_dir}")
    print(f"   ├─ CSV  : {csv_path}")
    print(f"   ├─ JSON : {json_path}")
    print(f"   └─ TXT  : {txt_path}")
    print(f"\n📊 Total: {total_parents} komentar utama & {total_replies} balasan (total {total_all} komentar)")

    return session_dir

async def refresh_cookies_interactive(shortcode: str) -> Tuple[str, str, str, str, Dict[str, str]]:
    print("\n⚠️ Cookie kedaluwarsa atau tidak valid. Silakan perbarui cookie.")
    sessionid, csrftoken, mid, dsuserid = prompt_cookie_interactive()
    headers = build_headers(shortcode, cookies_string(sessionid, csrftoken, mid, dsuserid), csrftoken=csrftoken)
    return sessionid, csrftoken, mid, dsuserid, headers

def headers_from_store(shortcode: str, fallback: Tuple[str, str, str, str]) -> Dict[str, str]:
    dj = read_cookie_json()
    if cookie_json_valid(dj):
        c = dj["cookies"]
        ck = cookies_string(c["sessionid"], c["csrftoken"], c["mid"], c["ds_user_id"])
        csrf = c["csrftoken"]
    else:
        ck = cookies_string(*fallback)
        csrf = fallback[1]
    return build_headers(shortcode, ck, csrftoken=csrf)

class RateLimiter:
    def __init__(self, rps: float):
        self.rps = max(0.1, float(rps))
        self.interval = 1.0 / self.rps
        self._last = 0.0
        self._lock = asyncio.Lock()

    async def wait(self):
        async with self._lock:
            now = time.perf_counter()
            delta = now - self._last
            if delta < self.interval:
                await asyncio.sleep(self.interval - delta)
            self._last = time.perf_counter()

async def fetch_all_pages(
    shortcode: str,
    session_tuple: Tuple[str, str, str, str],
    rps: float,
    include_replies: bool = True,
    out_flat: Optional[List[str]] = None,
    out_struct: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[List[str], List[Dict[str, Any]]]:
    all_flat: List[str] = out_flat if out_flat is not None else []
    all_struct: List[Dict[str, Any]] = out_struct if out_struct is not None else []
    media_id = shortcode_to_media_id(shortcode)
    comments_url = f"{BASE_API_URL}/{media_id}/comments/"
    seen_parent_ids: set = set()

    limits = httpx.Limits(max_keepalive_connections=10, max_connections=20)
    async with httpx.AsyncClient(http2=True, timeout=httpx.Timeout(25.0, connect=10.0), limits=limits) as client:
        current_session = session_tuple
        headers = headers_from_store(shortcode, current_session)
        client.headers.update(headers)
        limiter = RateLimiter(rps)

        async def request_with_retry(url: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
            nonlocal current_session, headers
            tries = 0
            while True:
                tries += 1
                await limiter.wait()
                dj = read_cookie_json()
                hdrs = headers_from_store(shortcode, current_session) if cookie_json_valid(dj) else headers
                client.headers.update(hdrs)
                try:
                    return await api_request(client, url, params)
                except AuthenticationError:
                    si, ct, m, du, hdrs2 = await refresh_cookies_interactive(shortcode)
                    current_session = (si, ct, m, du)
                    headers = hdrs2
                    client.headers.update(headers)
                    tries = 0
                except RateLimitError as rle:
                    if tries >= 3:
                        raise ScrapeError(f"Terlalu sering request (Rate Limited): {rle}. Silakan turunkan RPS atau tunggu beberapa saat.")
                    wait_time = 5.0 * tries
                    print(f"\n⚠️ Rate limit terdeteksi, menunggu {wait_time} detik sebelum mencoba lagi...")
                    await asyncio.sleep(wait_time)
                except ScrapeError:
                    if tries >= 3:
                        raise
                    await asyncio.sleep(1.5 * tries)

        async def fetch_page(cursor_param: Optional[Tuple[str, str]] = None) -> Tuple[List[str], Optional[Tuple[str, str]], List[Dict[str, Any]], Dict[str, Any]]:
            params: Dict[str, Any] = {
                "can_support_threading": "true",
                "permalink_enabled": "false",
            }
            if cursor_param:
                params[cursor_param[0]] = cursor_param[1]
            data = await request_with_retry(comments_url, params)
            flat, next_cursor, struct = await parse_parent_comments(
                media_id, data, include_replies, request_with_retry, seen_parent_ids
            )
            return flat, next_cursor, struct, data

        flat, next_cursor, struct, data = await fetch_page()
        total_count = get_counts_from_first_page(data) or len(flat)
        total_pages = max(1, ceil(total_count / COMMENTS_PER_PAGE))

        all_flat.extend(flat)
        all_struct.extend(struct)

        with tqdm(total=total_pages, desc="Fetching comments", unit="page", leave=True) as bar:
            bar.set_postfix_str(f"total: {len(all_flat)}")
            bar.update(1)

            while next_cursor:
                f2, next_cursor, s2, _ = await fetch_page(next_cursor)
                all_flat.extend(f2)
                all_struct.extend(s2)
                bar.set_postfix_str(f"total: {len(all_flat)}")
                bar.update(1)
                if len(all_flat) > total_count:
                    total_count = len(all_flat)
                if bar.n >= bar.total and next_cursor:
                    bar.total = bar.n + 1
                    bar.refresh()

        return all_flat, all_struct

def prompt_rps() -> float:
    config = load_env_config()
    default_rps_str = config.get("DEFAULT_RPS", "1.0")
    try:
        default_rps = float(default_rps_str)
    except ValueError:
        default_rps = 1.0

    while True:
        val = input(f"Max requests per second (tekan Enter untuk default: {default_rps}): ").strip()
        if not val:
            return default_rps
        try:
            rps = float(val)
            if rps <= 0:
                print("Masukkan angka positif.")
                continue
            if rps > 3.0:
                print("⚠️ Peringatan: RPS > 3.0 sangat berisiko memicu rate limit (HTTP 429) Instagram.")
            return rps
        except ValueError:
            print(f"Masukkan nilai numerik seperti 0.5, 1.0, 2.0 (atau Enter untuk {default_rps}).")

def load_or_login_get_cookies_interactive() -> Tuple[str, str, str, str]:
    # 1. Prioritas utama: jika cookie.json sudah ada dan masih valid
    dj = read_cookie_json()
    if cookie_json_valid(dj):
        c = dj["cookies"]
        print("✅ Menggunakan sesi yang tersimpan dari cookie.json")
        return c["sessionid"], c["csrftoken"], c["mid"], c["ds_user_id"]

    # 2. Prioritas kedua: baca otomatis dari file .env atau config.json
    cfg = load_env_config()

    if cfg.get("IG_COOKIE"):
        print("✅ Memuat IG_COOKIE dari file .env...")
        try:
            sessionid, csrftoken, mid, dsuserid = create_session_from_cookie_input(cfg["IG_COOKIE"])
            write_cookie_json(sessionid, csrftoken, mid, dsuserid)
            return sessionid, csrftoken, mid, dsuserid
        except Exception as e:
            print(f"⚠️ Gagal memuat IG_COOKIE dari .env: {e}")

    if cfg.get("IG_SESSIONID"):
        print("✅ Memuat IG_SESSIONID dari file .env...")
        try:
            sessionid, csrftoken, mid, dsuserid = create_session_from_cookie_input(cfg["IG_SESSIONID"])
            write_cookie_json(sessionid, csrftoken, mid, dsuserid)
            return sessionid, csrftoken, mid, dsuserid
        except Exception as e:
            print(f"⚠️ Gagal memuat IG_SESSIONID dari .env: {e}")

    if cfg.get("IG_USERNAME") and cfg.get("IG_PASSWORD"):
        print(f"✅ Memuat kredensial akun ({cfg['IG_USERNAME']}) dari file .env...")
        try:
            sessionid, csrftoken, mid, dsuserid = login_instagram(cfg["IG_USERNAME"], cfg["IG_PASSWORD"])
            write_cookie_json(sessionid, csrftoken, mid, dsuserid)
            return sessionid, csrftoken, mid, dsuserid
        except LoginError as e:
            print(f"⚠️ Login otomatis dengan kredensial .env gagal: {e}")
            print("💡 Silakan masukkan cookie browser manual di bawah ini.")

    # 3. Jika belum ada kredensial sama sekali, tampilkan prompt interaktif
    return prompt_cookie_interactive()

async def amain():
    # Jika URL dimasukkan langsung sebagai argumen CLI (e.g. python3 main.py <url>)
    if len(sys.argv) > 1 and sys.argv[1].strip() and not sys.argv[1].startswith("-"):
        reel_url = sys.argv[1].strip()
        print(f"URL dari argumen: {reel_url}")
    else:
        reel_url = input("Masukkan URL Instagram Reel/Post (atau shortcode): ").strip()

    shortcode = extract_shortcode(reel_url)
    if not shortcode:
        print("\n❌ Format URL tidak valid!")
        print("Format yang didukung:")
        print(" - https://www.instagram.com/reel/<shortcode>/")
        print(" - https://www.instagram.com/reels/<shortcode>/")
        print(" - https://www.instagram.com/p/<shortcode>/")
        print(" - https://www.instagram.com/tv/<shortcode>/")
        print(" - Atau langsung masukkan shortcode (contoh: C8xyz123)")
        sys.exit(1)

    cfg = load_env_config()
    include_replies = cfg.get("INCLUDE_REPLIES", "true").lower() in ("true", "1", "yes")

    rps = prompt_rps()
    sessionid, csrftoken, mid, dsuserid = load_or_login_get_cookies_interactive()
    comments_flat: List[str] = []
    comments_struct: List[Dict[str, Any]] = []
    try:
        await fetch_all_pages(
            shortcode,
            (sessionid, csrftoken, mid, dsuserid),
            rps,
            include_replies=include_replies,
            out_flat=comments_flat,
            out_struct=comments_struct,
        )
    except (KeyboardInterrupt, ScrapeError, httpx.RequestError):
        if comments_struct:
            print("\n💾 Menyimpan hasil komentar yang sudah berhasil diambil sejauh ini...")
            write_outputs(shortcode, comments_flat, comments_struct)
        raise

    write_outputs(shortcode, comments_flat, comments_struct)

def main():
    try:
        asyncio.run(amain())
    except LoginError as le:
        print(f"\n❌ Login error: {le}")
        sys.exit(1)
    except ScrapeError as se:
        print(f"\n❌ Scrape error: {se}")
        sys.exit(1)
    except httpx.RequestError as he:
        print(f"\n❌ Network error: {he}")
        sys.exit(1)
    except KeyboardInterrupt:
        print("\n⚠️ Dibatalkan oleh pengguna.")
        sys.exit(1)
    except Exception as e:
        print(f"\n❌ Unexpected error: {e}")
        sys.exit(1)

if __name__ == "__main__":
    main()
