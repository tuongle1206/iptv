#!/usr/bin/env python3
"""
Playlist đầy đủ: full.m3u
- Phần đầu: các kênh VTV / HTV / Địa phương giống tv.m3u (tên, logo, thứ tự chuẩn)
- Phần sau: mọi kênh khác trong các nguồn, gom về nhóm thống nhất
- Loại: bán hàng, phim/tập lẻ (VOD); nhóm người lớn đặt cuối playlist
- Giữ các dòng #EXTVLCOPT / #KODIPROP (user-agent, DRM) của từng kênh
- Kiểm tra link: bỏ link chắc chắn chết (không phân giải tên miền, từ chối kết nối,
  404/410). Link trả 403/timeout được giữ vì có thể chỉ bị chặn ngoài Việt Nam.
"""

import re
import sys
import time
import unicodedata
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Final, Optional
from urllib.parse import urlparse

import requests

from update_iptv import (
    EPG_URL,
    HTTP_HEADERS,
    SOURCES,
    Channel,
    _dedup_key,
    fetch,
    parse_m3u,
    sort_channels,
)

OUTPUT_FILE: Final[str] = "full.m3u"
CHECK_WORKERS: Final[int] = 64
CHECK_TIMEOUT: Final[tuple[int, int]] = (6, 10)  # (connect, read)

# ──────────────────────────────────────────────────────────────────────
# PHÂN NHÓM: (tên nhóm, từ khóa trong group-title). Thứ tự = ưu tiên khớp.
# ──────────────────────────────────────────────────────────────────────
EXCLUDE_GROUP_KEYWORDS: Final[tuple[str, ...]] = (
    "bán hàng", "ban hang", "shopping",
)
# Nhóm bắt đầu bằng các tiền tố này bị loại (nguồn dpdns: phim chiếu rạp / tập phim lẻ)
EXCLUDE_GROUP_PREFIXES: Final[tuple[str, ...]] = ("live events",)
VOD_EXTENSIONS: Final[tuple[str, ...]] = (".mp4", ".mkv", ".avi", ".mov", ".webm")

GROUP_RULES: Final[list[tuple[str, tuple[str, ...]]]] = [
    ("Người lớn (18+)", ("người lớn", "nguoi lon", "18+", "adult", "xxx")),
    ("Radio", ("radio", "phát thanh", "phat thanh", "vov")),
    ("Nhật Bản", ("japan", "nhật", "nhat ban")),
    ("Hàn Quốc", ("hàn quốc", "han quoc", "korea")),
    ("Trung Quốc & Hồng Kông", ("trung quốc", "trung quoc", "china", "tvb")),
    ("VTVcab", ("vtvcab",)),
    ("SCTV", ("sctv",)),
    ("HTVC", ("htvc",)),
    ("Phim", ("phim", "rạp", "movie", "cinema", "in the box")),
    ("Thể thao & Sự kiện", ("thể thao", "the thao", "sport", "cola tv", "antlive",
                            "gà vàng", "ga vang", "fifa", "sự kiện", "su kien",
                            "live", "⚽")),
    ("VTVgo & FAST", ("one vtv", "vtvgo", "vtvprime", "fast channels")),
    ("Thiếu nhi", ("thiếu nhi", "thieu nhi", "kids", "trẻ em")),
    ("Ca nhạc", ("ca nhạc", "ca nhac", "music", "âm nhạc")),
    ("Tin tức", ("tin tức", "tin tuc", "news")),
    ("Khám phá & Đặc sắc", ("đặc sắc", "dac sac", "khám phá", "documentary")),
    ("Giải trí", ("giải trí", "giai tri", "entertainment")),
    ("Quốc tế", ("kênh thiết yếu", "quốc tế", "quoc te", "nước ngoài", "nuoc ngoai", "nuớc ngoài",
                 "hải ngoại", "hai ngoai", "thái lan", "campuchia", "israel", "uk ")),
    ("VTV", ("vtv",)),
    ("HTV", ("htv",)),
    ("Trong nước", ("trong nước", "trong nuoc", "địa phương", "dia phuong",
                    "thiết yếu", "thiet yeu")),
]
OTHER_GROUP: Final[str] = "Khác"
CURATED_LABELS: Final[dict[str, str]] = {
    "VTV": "VTV", "HTV": "HTV", "LOCAL": "Địa phương", "QDVN": "Quốc phòng",
}
GROUP_ORDER: Final[list[str]] = (
    list(dict.fromkeys(CURATED_LABELS.values()))
    + [name for name, _ in GROUP_RULES if name not in CURATED_LABELS.values()]
    + [OTHER_GROUP]
)
# Nhóm người lớn luôn ở cuối playlist
GROUP_ORDER.append(GROUP_ORDER.pop(GROUP_ORDER.index("Người lớn (18+)")))

_GROUP_TITLE_RE = re.compile(r'group-title="([^"]*)"')
_UA_RE = re.compile(r"#EXTVLCOPT:http-user-agent=\"?([^\"\n]+)\"?", re.I)
_REF_RE = re.compile(r"#EXTVLCOPT:http-referr?er=\"?([^\"\n]+)\"?", re.I)


@dataclass
class Entry:
    extinf: str
    opts: list[str]
    url: str
    name: str
    src_group: str
    group: str = ""


@dataclass
class Check:
    alive: bool
    reason: str


# ──────────────────────────────────────────────────────────────────────
# PARSE
# ──────────────────────────────────────────────────────────────────────
def parse_entries(text: str) -> list[Entry]:
    entries: list[Entry] = []
    extinf: Optional[str] = None
    opts: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line:
            continue
        if line.startswith("#EXTINF"):
            extinf, opts = line, []
        elif line.startswith(("#EXTVLCOPT", "#KODIPROP", "#EXTHTTP")):
            if extinf:
                opts.append(line)
        elif line.startswith("#"):
            continue
        elif extinf:
            m = _GROUP_TITLE_RE.search(extinf)
            name = extinf.split(",", 1)[-1].strip() if "," in extinf else ""
            entries.append(Entry(extinf, opts, line, name, m.group(1).strip() if m else ""))
            extinf, opts = None, []
    return entries


def classify(entry: Entry) -> Optional[str]:
    grp = unicodedata.normalize("NFC", entry.src_group).lower()
    if any(kw in grp for kw in EXCLUDE_GROUP_KEYWORDS) or grp.startswith(EXCLUDE_GROUP_PREFIXES):
        return None
    if urlparse(entry.url).path.lower().endswith(VOD_EXTENSIONS):
        return None
    if not grp:
        return "Trong nước"  # iptv-org vn.m3u không có group-title
    for name, kws in GROUP_RULES:
        if any(kw in grp for kw in kws):
            return name
    return OTHER_GROUP


# ──────────────────────────────────────────────────────────────────────
# KIỂM TRA LINK
# ──────────────────────────────────────────────────────────────────────
def check_url(url: str, opts: list[str]) -> Check:
    if not url.lower().startswith(("http://", "https://")):
        return Check(True, "không-phải-http")
    headers = dict(HTTP_HEADERS)
    for o in opts:
        if m := _UA_RE.match(o):
            headers["User-Agent"] = m.group(1).strip()
        elif m := _REF_RE.match(o):
            headers["Referer"] = m.group(1).strip()
    try:
        with requests.get(url, headers=headers, timeout=CHECK_TIMEOUT,
                          stream=True, allow_redirects=True) as r:
            if r.status_code in (404, 410):
                return Check(False, f"http-{r.status_code}")
            if r.status_code >= 400:
                return Check(True, f"http-{r.status_code}")  # có thể chặn vùng
            next(r.iter_content(1024), b"")
            return Check(True, "ok")
    except requests.exceptions.Timeout:
        return Check(True, "timeout")
    except requests.exceptions.ConnectionError as e:
        msg = str(e)
        if "Name or service not known" in msg or "NameResolutionError" in msg \
                or "Connection refused" in msg or "No address associated" in msg:
            return Check(False, "không-kết-nối")
        return Check(True, "lỗi-kết-nối-khác")
    except Exception:
        return Check(True, "lỗi-khác")


def check_all(pairs: dict[str, list[str]]) -> dict[str, Check]:
    t0 = time.time()
    with ThreadPoolExecutor(CHECK_WORKERS) as ex:
        results = dict(zip(pairs, ex.map(lambda u: check_url(u, pairs[u]), pairs)))
    stats = Counter(c.reason for c in results.values())
    print(f"🔎  Kiểm tra {len(results)} link trong {time.time() - t0:.0f}s: "
          + ", ".join(f"{k}={v}" for k, v in stats.most_common()))
    return results


# ──────────────────────────────────────────────────────────────────────
# OUTPUT
# ──────────────────────────────────────────────────────────────────────
def set_group(extinf: str, group: str) -> str:
    if _GROUP_TITLE_RE.search(extinf):
        return _GROUP_TITLE_RE.sub(f'group-title="{group}"', extinf, count=1)
    head, sep, tail = extinf.partition(",")
    return f'{head} group-title="{group}"{sep}{tail}'


def write_full(curated: list[tuple[Channel, list[str]]], others: list[Entry]) -> None:
    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        f.write(f'#EXTM3U url-tvg="{EPG_URL}"\n')
        f.write(f'#EXTM3U x-tvg-url="{EPG_URL}"\n')
        for ch, opts in curated:
            f.write(f'#EXTINF:-1 tvg-id="{ch.tvg_id}" tvg-logo="{ch.tvg_logo}" '
                    f'group-title="{CURATED_LABELS[ch.group_key]}",{ch.name}\n')
            for o in opts:
                f.write(o + "\n")
            f.write(ch.url + "\n")
        for e in others:
            f.write(set_group(e.extinf, e.group) + "\n")
            for o in e.opts:
                f.write(o + "\n")
            f.write(e.url + "\n")


def main() -> None:
    texts: list[str] = []
    for idx, src in enumerate(SOURCES, 1):
        print(f"[{idx}/{len(SOURCES)}] Tải: {src}")
        text = fetch(src)
        if text and "#EXTM3U" in text:
            texts.append(text)
        else:
            print("  ⚠  Bỏ qua (không phải M3U hợp lệ)")
    if not texts:
        print("❌  Không có nguồn nào hợp lệ.", file=sys.stderr)
        sys.exit(1)

    # Mọi entry thô, giữ thứ tự nguồn
    raw: list[Entry] = [e for t in texts for e in parse_entries(t)]
    opts_by_url: dict[str, list[str]] = {}
    for e in raw:
        opts_by_url.setdefault(e.url, e.opts)

    # Phần 1: kênh chuẩn như tv.m3u, mỗi kênh giữ mọi link ứng viên
    curated_cands: dict[str, list[Channel]] = {}
    for t in texts:
        for ch in parse_m3u(t):
            curated_cands.setdefault(_dedup_key(ch.name), []).append(ch)
    curated_urls = {ch.url for lst in curated_cands.values() for ch in lst}

    # Phần 2: kênh còn lại
    others: list[Entry] = []
    excluded = 0
    for e in raw:
        if e.url in curated_urls or _dedup_key(e.name) in curated_cands:
            continue
        group = classify(e)
        if group is None:
            excluded += 1
            continue
        e.group = group
        others.append(e)

    to_check = {ch.url: opts_by_url.get(ch.url, []) for lst in curated_cands.values() for ch in lst}
    to_check.update({e.url: e.opts for e in others})
    results = check_all(to_check)

    curated: list[Channel] = []
    for cands in curated_cands.values():
        ranked = sorted(cands, key=lambda c: c.quality, reverse=True)  # stable
        alive = [c for c in ranked if results[c.url].alive]
        if alive:
            curated.append(alive[0])
    curated = sort_channels(curated)

    chosen: dict[str, Entry] = {}
    dead = 0
    for e in others:
        if not results[e.url].alive:
            dead += 1
            continue
        chosen.setdefault(_dedup_key(e.name) or e.url, e)
    order = {g: i for i, g in enumerate(GROUP_ORDER)}
    final_others = sorted(chosen.values(), key=lambda e: order[e.group])  # stable

    write_full([(ch, opts_by_url.get(ch.url, [])) for ch in curated], final_others)

    gcnt = Counter(CURATED_LABELS[ch.group_key] for ch in curated)
    gcnt.update(e.group for e in final_others)
    print(f"🚫  Loại theo nhóm/VOD: {excluded} | Link chết: {dead}")
    print("📋  " + " | ".join(f"{g}: {gcnt[g]}" for g in GROUP_ORDER if gcnt[g]))
    print(f"✅  Đã ghi {len(curated) + len(final_others)} kênh → {OUTPUT_FILE}")


if __name__ == "__main__":
    main()
