#!/usr/bin/env python3
"""
Playlist đầy đủ: full.m3u
- Phần đầu: các kênh VTV / HTV / Địa phương giống tv.m3u (tên, logo, thứ tự chuẩn)
- Phần sau: mọi kênh khác trong các nguồn, gom về nhóm thống nhất
- Loại: người lớn, bán hàng, phim/tập lẻ (VOD)
- Nhóm Việt Nam lên đầu; trong nhóm hỗn hợp: kênh tiếng Việt, rồi kênh quốc tế
  phát qua nguồn Việt Nam (thường có phụ đề Việt), rồi các kênh còn lại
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
    "người lớn", "nguoi lon", "18+", "adult", "xxx",
    "bán hàng", "ban hang", "shopping",
)
# Nhóm bắt đầu bằng các tiền tố này bị loại (nguồn dpdns: phim chiếu rạp / tập phim lẻ)
EXCLUDE_GROUP_PREFIXES: Final[tuple[str, ...]] = ("live events",)
VOD_EXTENSIONS: Final[tuple[str, ...]] = (".mp4", ".mkv", ".avi", ".mov", ".webm")

GROUP_RULES: Final[list[tuple[str, tuple[str, ...]]]] = [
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
# Thứ tự nhóm trong playlist: nhóm Việt Nam trước, quốc tế sau
GROUP_ORDER: Final[list[str]] = [
    "VTV", "HTV", "Địa phương", "Quốc phòng", "Trong nước",
    "VTVcab", "SCTV", "HTVC", "VTVgo & FAST",
    "Phim", "Thể thao & Sự kiện", "Thiếu nhi", "Ca nhạc", "Giải trí",
    "Tin tức", "Khám phá & Đặc sắc", "Radio",
    "Quốc tế", "Hàn Quốc", "Nhật Bản", "Trung Quốc & Hồng Kông",
    OTHER_GROUP,
]
assert set(GROUP_ORDER) >= {n for n, _ in GROUP_RULES} | set(CURATED_LABELS.values())

# Nhận diện kênh tiếng Việt (để đưa lên đầu trong các nhóm hỗn hợp)
_VN_CHARS_RE = re.compile("[đĐơƠưƯăĂĩĨũŨ\u1EA0-\u1EF9]")
_ACCENT_RE = re.compile("[àáâãèéêìíòóôõùúýÀÁÂÃÈÉÊÌÍÒÓÔÕÙÚÝ]")
_VN_BRAND_RE = re.compile(
    r"\b(VTV\w*|HTV\w*|SCTV\w*|VOV\w*|VOH\w*|THVL\w*|VTC\d*|ANTV|QPVN|VNEWS|VIE\s?\w*|"
    r"TV360\S*|BLV|MC|SGLive|VN|PT\.|FPT\w*|K\+\w*|ON\s\w+|VBS|IBC|VNA|Vietoday|POPS\w*|VinhLong)(?!\w)",
    re.I,
)


# Máy chủ phát lại của nhà cung cấp Việt Nam (MyTV, FPT Play, VTVprime, SeeNow…):
# kênh quốc tế qua đây thường đã có phụ đề / thuyết minh tiếng Việt
VN_SOURCE_HOST_KEYWORDS: Final[tuple[str, ...]] = (
    "fptplay", "freem3u.xyz", "vmttv", "tv360", "vieon", "mytv", "sctv", "vtvcab",
)


_VN_TVG_ID_RE = re.compile(r'tvg-id="[^"]*\.vn(@[^"]*)?"', re.I)  # iptv-org: <Kênh>.vn@SD


def is_vietnamese(e: "Entry") -> bool:
    name = unicodedata.normalize("NFC", e.name)
    return bool(_VN_CHARS_RE.search(name) or _VN_BRAND_RE.search(name)
                or _VN_TVG_ID_RE.search(f'tvg-id="{e.attrs.get("tvg-id", "")}"'))


# Đuôi kỹ thuật trong tên (iptv-org): "(1080p)", "[Geo-blocked]", "[Not 24/7]"
_NAME_TAG_RE = re.compile(r"\s*(\(\d{3,4}[pi]\)|\[[^\]]*\])")
_QUALITY_SUFFIX_RE = re.compile(r"(fhd|uhd|hd|sd|4k)$")


def clean_name(name: str) -> str:
    return re.sub(r"\s{2,}", " ", _NAME_TAG_RE.sub("", name)).strip()


def name_key(name: str) -> str:
    """Khóa lọc trùng: bỏ mô tả sau " - ", chữ "TV" đứng riêng, dấu, ký tự đặc biệt, đuôi HD/SD…"""
    s = clean_name(name).split(" - ", 1)[0]
    s = re.sub(r"(?i)^(th|truyền hình)\s+", "", s)            # "TH Đồng Nai 3"
    s = re.sub(r"(?i)\btv(?=\s|\d|$)", " ", s)               # "Dong Nai TV 1" ≡ "Đồng Nai 1"
    s = unicodedata.normalize("NFD", s.replace("đ", "d").replace("Đ", "D"))
    s = re.sub(r"[\W_]", "", "".join(c for c in s if not unicodedata.combining(c))).lower()
    while (t := _QUALITY_SUFFIX_RE.sub("", s)) != s and t:
        s = t
    return s


def is_vn_source(e: "Entry") -> bool:
    host = (urlparse(e.url).hostname or "").lower()
    return host.endswith(".vn") or any(k in host for k in VN_SOURCE_HOST_KEYWORDS)


def vn_tier(e: "Entry") -> int:
    """0: kênh tiếng Việt · 1: kênh quốc tế phát qua nguồn Việt Nam · 2: còn lại"""
    if is_vietnamese(e):
        return 0
    if is_vn_source(e) and _ACCENT_RE.search(unicodedata.normalize("NFC", e.name)):
        return 0  # tên có dấu + nguồn Việt Nam → kênh tiếng Việt (vd. "Cà Mau")
    return 1 if is_vn_source(e) else 2

# group-title đọc dễ dãi: chấp nhận thiếu ngoặc mở, vd. group-title=Radio"
_GROUP_TITLE_RE = re.compile(r'group-title\s*=\s*"?([^"]*?)"')
_ATTR_RE = re.compile(r'([A-Za-z][\w-]*)\s*=\s*"([^"]*)"')
_DURATION_RE = re.compile(r"#EXTINF:\s*(-?\d+(?:\.\d+)?)")
# Chỉ giữ các thuộc tính chuẩn; dòng #EXTINF được dựng lại hoàn toàn khi ghi
KEEP_ATTRS: Final[tuple[str, ...]] = (
    "tvg-id", "tvg-name", "tvg-logo", "tvg-chno", "tvg-shift", "tvg-country",
    "tvg-language", "tvg-rec", "catchup", "catchup-type", "catchup-days",
    "catchup-source", "timeshift", "group-logo",
)
_VALID_EXTINF_RE = re.compile(r'#EXTINF:-?\d+(?:\.\d+)?(?: [a-z][\w-]*="[^"]*")*,[^\r\n]+')
_UA_RE = re.compile(r"#EXTVLCOPT:http-user-agent=\"?([^\"\n]+)\"?", re.I)
_REF_RE = re.compile(r"#EXTVLCOPT:http-referr?er=\"?([^\"\n]+)\"?", re.I)


@dataclass
class Entry:
    duration: str
    attrs: dict[str, str]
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
            # Tên kênh sau dấu phẩy cuối các thuộc tính (logo có thể chứa dấu phẩy)
            if '",' in extinf:
                attr_str, name = extinf.rsplit('",', 1)
                attr_str += '"'
            else:
                attr_str, _, name = extinf.partition(",")
            attr_str = attr_str.replace("#$#", "")  # rác trong nguồn: tvg-log#$#o=
            m_grp = _GROUP_TITLE_RE.search(attr_str)
            m_dur = _DURATION_RE.match(attr_str)
            attrs: dict[str, str] = {}
            for k, v in _ATTR_RE.findall(attr_str):
                k = k.lower()
                if k in KEEP_ATTRS and v.strip():
                    attrs.setdefault(k, v.strip())
            name = clean_name(name).replace('"', "'")
            if name:
                entries.append(Entry(m_dur.group(1) if m_dur else "-1", attrs, opts, line,
                                     name, m_grp.group(1).strip() if m_grp else ""))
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
def build_extinf(duration: str, attrs: dict[str, str], group: str, name: str) -> str:
    parts = [f'{k}="{v}"' for k, v in attrs.items()] + [f'group-title="{group}"']
    line = f"#EXTINF:{duration} {' '.join(parts)},{name}"
    if not _VALID_EXTINF_RE.fullmatch(line):
        raise ValueError(f"EXTINF không hợp lệ: {line}")
    return line


def write_full(curated: list[tuple[Channel, list[str]]], others: list[Entry]) -> None:
    with open(OUTPUT_FILE, "w", encoding="utf-8") as f:
        f.write(f'#EXTM3U url-tvg="{EPG_URL}"\n')
        f.write(f'#EXTM3U x-tvg-url="{EPG_URL}"\n')
        for ch, opts in curated:
            attrs = {k: v for k, v in (("tvg-id", ch.tvg_id), ("tvg-logo", ch.tvg_logo)) if v}
            f.write(build_extinf("-1", attrs, CURATED_LABELS[ch.group_key],
                                 clean_name(ch.name)) + "\n")
            for o in opts:
                f.write(o + "\n")
            f.write(ch.url + "\n")
        for e in others:
            try:
                line = build_extinf(e.duration, e.attrs, e.group, e.name)
            except ValueError as err:
                print(f"  ⚠  Bỏ kênh lỗi định dạng: {err}", file=sys.stderr)
                continue
            f.write(line + "\n")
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
    curated_keys = {name_key(ch.name) for lst in curated_cands.values() for ch in lst}

    # Phần 2: kênh còn lại
    others: list[Entry] = []
    excluded = 0
    for e in raw:
        if e.url in curated_urls or name_key(e.name) in curated_keys:
            continue
        group = classify(e)
        if group is None:
            excluded += 1
            continue
        if group == "Trong nước" and vn_tier(e) == 2:
            group = "Quốc tế"  # nguồn coban66 xếp lẫn kênh Nga… vào "trong nước"
        elif group == "Quốc tế" and "thiết yếu" in unicodedata.normalize(
                "NFC", e.src_group).lower() and is_vietnamese(e):
            group = "Trong nước"  # "KÊNH THIẾT YẾU" lẫn ANTV, QPVN, Vietnam Today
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
        chosen.setdefault(name_key(e.name) or e.url, e)
    order = {g: i for i, g in enumerate(GROUP_ORDER)}
    # Theo nhóm; trong mỗi nhóm: tiếng Việt → nguồn Việt Nam → còn lại (giữ thứ tự nguồn)
    final_others = sorted(chosen.values(), key=lambda e: (order[e.group], vn_tier(e)))

    write_full([(ch, opts_by_url.get(ch.url, [])) for ch in curated], final_others)

    gcnt = Counter(CURATED_LABELS[ch.group_key] for ch in curated)
    gcnt.update(e.group for e in final_others)
    print(f"🚫  Loại theo nhóm/VOD: {excluded} | Link chết: {dead}")
    print("📋  " + " | ".join(f"{g}: {gcnt[g]}" for g in GROUP_ORDER if gcnt[g]))
    print(f"✅  Đã ghi {len(curated) + len(final_others)} kênh → {OUTPUT_FILE}")


if __name__ == "__main__":
    main()
