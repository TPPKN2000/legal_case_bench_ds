"""Crawl án lệ từ anle.toaan.gov.vn (hoặc bản sao ở trang khác có cùng khuôn mẫu công bố) → precedents_raw.jsonl.

Parser dựa trên NHÃN VĂN BẢN của mẫu công bố án lệ ("Vị trí nội dung án lệ", "Khái quát nội dung của án lệ",
"NỘI DUNG VỤ ÁN", "NHẬN ĐỊNH CỦA TÒA ÁN", "QUYẾT ĐỊNH"...) chứ không dựa vào CSS selector, nên dùng được cho cả
anle.toaan.gov.vn lẫn các bản sao (lsvn.vn, thuvienphapluat.vn...). Mỗi bản ghi giữ nguyên văn (verbatim) — việc thay
trường diễn đạt lại bằng nguyên văn do anle_merge.py làm.

CLI (chạy trên máy có IP Việt Nam nếu Colab bị chặn):
    python -m anlebench.anle_crawl --urls anle_urls.txt --out anle_raw.jsonl --cache cache_html [--discover]
"""
from __future__ import annotations
import argparse, io, json, os, re, sys, time, random, subprocess
from html import unescape
from pathlib import Path
from urllib.parse import urljoin, urlparse, parse_qs, unquote
from typing import Iterable

from .common import (read_jsonl, append_jsonl, repair_jsonl, ensure_dir, now_iso, sha1, atomic_write_text)
from .vnlegal import (fold, fold_same_len, nfc, fix_vn_text, parse_date_vn, precedent_id, precedent_so_hieu)

PORTAL = "https://anle.toaan.gov.vn"
DETAIL_URL = PORTAL + "/webcenter/portal/anle/chitietanle?dDocName={ddoc}"
LIST_URLS = [PORTAL + "/webcenter/portal/anle/anle", PORTAL + "/webcenter/portal/anle/home"]  # best-effort, chưa kiểm chứng
DDOC_RE = re.compile(r"chitietanle\?dDocName=(TAND\d+)", re.I)
EXPECTED_COUNT = 91


class FetchError(RuntimeError):
    pass


# ------------------------------------------------------------------ HTTP
def make_session():
    import requests
    from requests.adapters import HTTPAdapter
    s = requests.Session()
    try:   # site gov.vn thường thiếu chứng chỉ trung gian → dùng kho chứng chỉ hệ điều hành nếu có truststore
        import ssl, truststore

        class _TS(HTTPAdapter):
            def init_poolmanager(self, *a, **k):
                k["ssl_context"] = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                return super().init_poolmanager(*a, **k)
        s.mount("https://", _TS())
    except Exception:
        pass
    s.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                      "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                      "Accept-Language": "vi-VN,vi;q=0.9,en;q=0.5"})
    return s


def fetch(session, url: str, cache_dir, delay=(2.0, 4.0), timeout=(15, 90), retries=3, use_cache=True) -> str:
    cache_dir = ensure_dir(cache_dir)
    cf = Path(cache_dir) / (sha1(url) + ".html")
    if use_cache and cf.exists():
        return cf.read_text(encoding="utf-8")
    import requests
    last = None
    for i in range(retries):
        try:
            time.sleep(random.uniform(*delay))
            r = session.get(url, timeout=timeout)
            if r.status_code == 200:
                # requests mặc định ISO-8859-1 khi Content-Type thiếu charset → hỏng tiếng Việt; chỉ tin charset khi header khai báo rõ
                enc = r.encoding if "charset" in (r.headers.get("Content-Type", "") or "").lower() and r.encoding else "utf-8"
                text = r.content.decode(enc, errors="replace")
                atomic_write_text(cf, text)
                return text
            last = f"HTTP {r.status_code}"
            if r.status_code in (403, 429, 500, 502, 503):
                time.sleep(20 * (i + 1))
        except requests.RequestException as e:
            last = repr(e)[:200]
            time.sleep(20 * (i + 1))
    raise FetchError(f"GET {url} thất bại: {last}")


# ------------------------------------------------------------------ HTML → dòng văn bản
def html_to_lines(html: str) -> list[str]:
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "lxml")
    for t in soup(["script", "style", "noscript"]):
        t.decompose()
    for br in soup.find_all("br"):
        br.replace_with("\n")
    text = soup.get_text("\n")
    return text_to_lines(text)


def text_to_lines(text: str) -> list[str]:
    out = []
    for raw in (text or "").replace("\r", "\n").split("\n"):
        s, _ = fix_vn_text(raw.replace("\xa0", " "))
        s = re.sub(r"[ \t]+", " ", s).strip()
        if s:
            out.append(s)
    return out


# ------------------------------------------------------------------ parser
_H = re.compile(r"^\s*(?:an le (?:so )?)?(\d{1,3})\s*/\s*(\d{4})\s*/\s*al\d{0,2}(?![a-z0-9])\s*[:\-–*†‡]?\s*")   # chịu được "AL1", "AL*", dòng chỉ có "82/2025/AL"
_SRC = re.compile(r"(?P<loai>quyet dinh giam doc tham|quyet dinh tai tham|ban an phuc tham|ban an so tham|ban an|quyet dinh)\b.{0,80}?"
                  r"\bso\s*(?P<so>[^\s,;]+)\s*,?\s*(?:ngay\s*)?(?P<date>\d{1,2}\s*[/\-.]\s*\d{1,2}\s*[/\-.]\s*\d{4}|\d{1,2}\s*thang\s*\d{1,2}\s*nam\s*\d{4})\s*,?\s*"
                  r"(?:cua|do)\s+(?P<co>.+?)\s+(?:ve|trong)\s+(?P<ve>.+)$", re.S)
_FOOTER = ("noi nhan", "tm. hoi dong", "tm hoi dong", "tm. hdtp", "chu toa phien toa", "tai ve", "tin lien quan",
           "an le khac", "ban quyen", "copyright", "luot truy cap", "bai viet lien quan")
_LOAI = {"quyet dinh giam doc tham": "giam_doc_tham", "quyet dinh tai tham": "tai_tham",
         "ban an phuc tham": "phuc_tham", "ban an so tham": "so_tham"}


def _after_colon(line: str) -> str:
    if ":" in line[:80]:
        return line.split(":", 1)[1].strip()
    return ""


def _is_head(fl: str, names) -> bool:
    return fl.strip(" :.-–*#") in names


def _clean_quotes(s: str) -> str:
    return re.sub(r'^[\s“”"\'‘’.]+|[\s“”"\'‘’.]+$', "", s or "").strip()


def parse_anle_lines(lines: list[str], url: str | None = None, hint: tuple | None = None) -> tuple[dict | None, list[str]]:
    """hint = (num, year, title) lấy từ HTML (h3 '90/2026/AL' + dòng 'Về ...') — dùng khi văn bản PDF không có dòng 'Án lệ số'."""
    warns: list[str] = []
    if hint and not any(_H.match(fold_same_len(l)) for l in lines):
        lines = [f"Án lệ số {hint[0]:02d}/{hint[1]}/AL"] + ([hint[2]] if hint[2] else []) + lines
        warns.append("tiêu đề án lệ lấy từ HTML (PDF không có dòng 'Án lệ số')")
    F = [fold_same_len(l) for l in lines]          # cùng độ dài với dòng gốc
    FF = [fold(l) for l in lines]                  # đã gộp khoảng trắng (so sánh nhãn)

    # --- vị trí tiêu đề
    anchor = next((i for i, f in enumerate(FF) if f.startswith("vi tri noi dung an le")), None)
    if anchor is None:
        anchor = next((i for i, f in enumerate(FF) if f.startswith("khai quat noi dung")), None)
    h = None
    rng = range(anchor, -1, -1) if anchor is not None else range(len(lines))
    for i in rng:
        if _H.match(F[i]):
            h = i; break
    if h is None:
        return None, ["không tìm thấy dòng tiêu đề 'Án lệ số NN/YYYY/AL'"]
    m = _H.match(F[h]); num, year = int(m.group(1)), int(m.group(2))
    title = lines[h][m.end():].strip(" -–:*†‡¹²³⁰⁴⁵⁶⁷⁸⁹") or ""
    if not re.search(r"[^\W\d_]", title): title = ""        # chỉ còn số/ký hiệu chú thích → lấy tên ở dòng sau
    if not title and h + 1 < len(lines) and FF[h + 1].startswith("ve "):
        title = lines[h + 1].strip()
    elif title and fold(title).startswith("ve ") is False and h + 1 < len(lines) and FF[h + 1].startswith("ve "):
        title = lines[h + 1].strip()

    # --- định vị các nhãn
    key_of = {}   # idx -> key
    def mark(i, key):
        key_of.setdefault(i, key)
    seen_keys = set()
    nd_start = None
    for i in range(h + 1, len(lines)):
        f = FF[i]
        key = None
        if f.startswith("nguon an le") and "nguon" not in seen_keys: key = "nguon"
        elif f.startswith("vi tri noi dung an le") and "vitri" not in seen_keys: key = "vitri"
        elif (f.startswith("khai quat noi dung an le") or f.startswith("khai quat noi dung cua an le")) and "khaiquat" not in seen_keys: key = "khaiquat"
        elif f.startswith("noi dung an le") and "ndal" not in seen_keys: key = "ndal"
        elif (f.startswith("quy dinh cua phap luat lien quan") or (f.startswith(("quy dinh", "cac quy dinh")) and "phap luat" in f and "lien quan" in f)) and "quydinh" not in seen_keys: key = "quydinh"
        elif f.startswith("tu khoa") and "tukhoa" not in seen_keys: key = "tukhoa"
        elif _is_head(f, {"noi dung vu an", "noi dung vu viec"}) and "ndva" not in seen_keys: key = "ndva"; nd_start = i
        elif _is_head(f, {"nhan dinh cua toa an", "nhan dinh cua toa"}) and "nhandinh" not in seen_keys: key = "nhandinh"
        elif _is_head(f, {"quyet dinh"}) and "nhandinh" in seen_keys: key = "quyetdinh"
        if key:
            mark(i, key); seen_keys.add(key if key != "quyetdinh" else "qd_seen")
    order = sorted(key_of)
    def block(key):
        """(dòng nội dung gồm cả phần sau dấu ':' của dòng nhãn) của nhãn đầu tiên khớp."""
        for n, i in enumerate(order):
            if key_of[i] == key:
                j = order[n + 1] if n + 1 < len(order) else len(lines)
                inline = _after_colon(lines[i]) if key not in ("ndva", "nhandinh", "quyetdinh") else ""
                return ([inline] if inline else []) + lines[i + 1:j], i, j
        return None, None, None

    rec = {"precedent_id": precedent_id(num, year), "so_hieu": precedent_so_hieu(num, year), "num": num, "year": year,
           "ten": title}

    # --- khối giới thiệu (giữa tiêu đề và nhãn đầu tiên) + nguồn
    first_label = order[0] if order else len(lines)
    intro = lines[h + 1:first_label]
    nguon_lines = (block("nguon")[0] or [])
    ctx_lines = intro + nguon_lines
    ctx = " ".join(ctx_lines); ctx_f = fold_same_len(ctx)
    mt = re.search(r"thong qua\s+(?:vao\s+)?ngay\s+", ctx_f)
    rec["ngay_thong_qua"] = parse_date_vn(ctx[mt.end():mt.end() + 40]) if mt else None
    if not rec["ngay_thong_qua"]: warns.append("thiếu ngay_thong_qua")
    mc = re.search(r"cong bo\b", ctx_f)
    rec["quyet_dinh_cong_bo"] = None
    if mc:
        mq = re.search(r"quyet dinh\s+so\s*([^\s,;]+)", ctx_f[mc.end():])
        if mq:
            so = ctx[mc.end() + mq.start(1): mc.end() + mq.end(1)].strip(" ,;.")
            ngay = parse_date_vn(ctx[mc.end() + mq.end(): mc.end() + mq.end() + 60])
            if so and ngay: rec["quyet_dinh_cong_bo"] = {"so_hieu": so, "ngay": ngay}
    if not rec["quyet_dinh_cong_bo"]: warns.append("thiếu quyet_dinh_cong_bo")
    mh = re.search(r"(?:co hieu luc|ap dung)[^.;]{0,80}?tu ngay\s+", ctx_f)
    rec["ngay_hieu_luc"] = parse_date_vn(ctx[mh.end():mh.end() + 40]) if mh else None

    # --- nguồn án lệ (bản án/quyết định gốc)
    src_text = " ".join(nguon_lines) if nguon_lines else " ".join(intro)
    rec["source_judgment"] = None
    for cand in (src_text, " ".join(intro), ctx):
        cf = fold_same_len(cand)
        ms = _SRC.search(cf)
        if ms:
            loai = _LOAI.get(ms.group("loai"), "khac")
            ve = cand[ms.start("ve"):ms.end("ve")].strip()
            ve = re.sub(r"^(?:vụ án|việc)\s*", "", ve, flags=re.I)
            qm = re.search(r"[“\"]([^”\"]+)[”\"]", ve)
            ve = qm.group(1) if qm else ve
            rec["source_judgment"] = {"so_hieu": cand[ms.start("so"):ms.end("so")].strip(" ,;."),
                                      "ngay": parse_date_vn(ms.group("date")), "loai": loai,
                                      "co_quan": cand[ms.start("co"):ms.end("co")].strip(" ,;."),
                                      "ve_viec": _clean_quotes(ve)}
            break
    if not rec["source_judgment"] or not rec["source_judgment"].get("ngay"):
        warns.append("không parse được source_judgment")

    # --- vị trí nội dung án lệ
    vt, _, _ = block("vitri"); rec["vi_tri_noi_dung"] = None
    if vt:
        t = " ".join(vt); tf = fold_same_len(t)
        mp = re.search(r"\bphan\b", tf)
        nums_part = t[:mp.start()] if mp else t
        tail = tf[mp.end():] if mp else ""
        doan = []
        nf = fold_same_len(nums_part)
        for rm in re.finditer(r"(\d+)\s*(?:den|-|–)\s*(?:doan\s*)?(\d+)", nf):
            doan.extend(range(int(rm.group(1)), int(rm.group(2)) + 1))
        nf2 = re.sub(r"(\d+)\s*(?:den|-|–)\s*(?:doan\s*)?(\d+)", " ", nf)
        doan.extend(int(x) for x in re.findall(r"\d+", nf2))
        phan = ("nhan_dinh_cua_toa_an" if "nhan dinh" in tail else "noi_dung_vu_an" if "noi dung vu an" in tail else "khac")
        doan = sorted(set(doan))
        if doan: rec["vi_tri_noi_dung"] = {"phan": phan, "doan": doan}
    if not rec["vi_tri_noi_dung"]: warns.append("thiếu vi_tri_noi_dung")

    # --- khái quát nội dung (tình huống / giải pháp)
    kq, _, _ = block("khaiquat"); holdings = {}
    if kq:
        items = []; cur = None; thc = gpc = 0
        mk = re.compile(r"^[-–•*\s]*(tinh huong an le|tinh huong|giai phap phap ly|giai phap)\s*(\d+)?\s*[:.]?\s*")
        for ln in kq:
            fl = fold_same_len(ln); mm = mk.match(fl)
            if mm:
                kind = "tinh_huong" if mm.group(1).startswith("tinh") else "giai_phap_phap_ly"
                if mm.group(2): idx = int(mm.group(2))
                elif kind == "tinh_huong": thc += 1; idx = thc
                else: gpc += 1; idx = gpc
                cur = {"kind": kind, "idx": idx, "lines": [ln[mm.end():].strip()] if ln[mm.end():].strip() else []}
                items.append(cur)
            elif cur is not None:
                cur["lines"].append(ln)
        for it in items:
            holdings.setdefault(it["idx"], {"idx": it["idx"]})[it["kind"]] = "\n".join(it["lines"]).strip()
    rec["holdings_raw"] = [holdings[k] for k in sorted(holdings)]
    if not rec["holdings_raw"]: warns.append("thiếu khái quát nội dung (tình huống/giải pháp)")

    # --- quy định pháp luật liên quan
    qd, _, _ = block("quydinh"); refs = []
    for ln in qd or []:
        s = re.sub(r"^[-–•*_\s]+", "", ln).strip()
        if len(s) < 6 or not re.search(r"[^\W\d_]{3}", s) or "an le nay do" in fold(s)[:20] or "an le nay duoc" in fold(s)[:22]: continue   # rác OCR / chú thích cuối trang
        if not s: continue
        if refs and not re.search(r"[.;:]$", refs[-1]) and s[:1].islower():
            refs[-1] += " " + s
        else:
            refs.append(s)
    rec["quy_dinh_lien_quan"] = refs

    # --- từ khóa
    tk, _, _ = block("tukhoa")
    kws = []
    if tk:
        t = " ".join(tk)
        kws = [x.strip() for x in re.findall(r"[“\"]([^”\"]+)[”\"]", t)] or [x.strip(" .") for x in t.split(";") if x.strip(" .")]
    rec["keywords"] = kws
    if not kws: warns.append("thiếu từ khóa")

    # --- nội dung án lệ (mẫu cũ), nội dung vụ án, nhận định, quyết định
    nd, _, _ = block("ndal"); rec["noi_dung_an_le"] = "\n".join(nd).strip() if nd else None
    nv, _, _ = block("ndva"); rec["noi_dung_vu_an"] = "\n".join(nv or []).strip()
    if not rec["noi_dung_vu_an"]: warns.append("thiếu NỘI DUNG VỤ ÁN")
    nh, _, _ = block("nhandinh"); paras = []
    for ln in nh or []:
        mm = re.match(r"^\[(\d+)\]\s*(.*)$", ln)
        if mm:
            paras.append({"no": int(mm.group(1)), "text": mm.group(2).strip()})
        elif paras:
            paras[-1]["text"] += "\n" + ln
        else:
            warns.append("dòng nhận định không có số đoạn trước đoạn [1]: " + ln[:40])
    rec["nhan_dinh"] = paras
    if not paras: warns.append("thiếu NHẬN ĐỊNH CỦA TÒA ÁN")
    qdl, _, _ = block("quyetdinh"); qd_lines = []
    for ln in qdl or []:
        if any(fold(ln).startswith(fm) for fm in _FOOTER): break
        qd_lines.append(ln)
    rec["quyet_dinh"] = "\n".join(qd_lines).strip()
    if not rec["quyet_dinh"]: warns.append("thiếu QUYẾT ĐỊNH")
    # đối chiếu: các đoạn 'vị trí nội dung' phải có mặt trong nhận định
    if rec["vi_tri_noi_dung"] and paras and rec["vi_tri_noi_dung"]["phan"] == "nhan_dinh_cua_toa_an":
        nos = {p["no"] for p in paras}
        miss = [d for d in rec["vi_tri_noi_dung"]["doan"] if d not in nos]
        if miss: warns.append(f"vi_tri_noi_dung nhắc các đoạn {miss} không có trong nhận định đã parse")
    return rec, warns


def parse_anle_html(html: str, url: str | None = None) -> tuple[dict | None, list[str]]:
    rec, warns = parse_anle_lines(html_to_lines(html), url)
    if rec is not None:
        mm = DDOC_RE.search(url or "")
        rec["source"] = {"site": re.sub(r"^https?://([^/]+).*$", r"\1", url or "") or "unknown", "url": url,
                         "ddocname": mm.group(1) if mm else None, "fetched_at": now_iso(), "html_sha1": sha1(html)}
        rec["parse_warnings"] = warns
    return rec, warns



# ------------------------------------------------------------------ PDF (trang chi tiết nhúng bản PDF, HTML không có văn bản)
class PdfNotFound(RuntimeError):
    pass


def _pdf_lib():
    """PyMuPDF nếu có, không thì pypdf; tự pip install khi thiếu cả hai."""
    for name in ("pymupdf", "fitz"):
        try:
            return "pymupdf", __import__(name)
        except ImportError:
            pass
    try:
        import pypdf
        return "pypdf", pypdf
    except ImportError:
        pass
    for pkg in ("pymupdf", "pypdf"):
        for extra in ([], ["--break-system-packages"]):
            if subprocess.run([sys.executable, "-m", "pip", "install", "-q", pkg, *extra], capture_output=True).returncode == 0:
                return _pdf_lib()
    raise RuntimeError("Cần PyMuPDF hoặc pypdf để đọc PDF án lệ:  pip install pymupdf")


# ------------------------------------------------------------------ OCR (PDF scan không có lớp chữ)
#   ANLE_OCR=auto (mặc định) | off ;  TESSERACT_CMD=<đường dẫn tesseract> ;  ANLE_TESSDATA=<thư mục chứa vie.traineddata>
#   ANLE_OCR_DPI=300 ; ANLE_OCR_WORKERS=4 ; ANLE_OCR_MODEL=best|fast
OCR_MODE = os.environ.get("ANLE_OCR", "auto").lower()
_TESS_CACHE: dict = {}
_NOWIN = {"creationflags": 0x08000000} if os.name == "nt" else {}      # Windows: không bật cửa sổ console cho tiến trình con
_TESSDATA_URL = "https://raw.githubusercontent.com/tesseract-ocr/tessdata_{model}/main/vie.traineddata"


def _find_tesseract() -> str:
    import shutil
    cands = [os.environ.get("TESSERACT_CMD"), shutil.which("tesseract"),
             r"C:\Program Files\Tesseract-OCR\tesseract.exe", r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
             os.path.expandvars(r"%LOCALAPPDATA%\Programs\Tesseract-OCR\tesseract.exe"), "/usr/bin/tesseract", "/usr/local/bin/tesseract", "/opt/homebrew/bin/tesseract"]
    for c in cands:
        if c and Path(c).exists(): return str(c)
    raise RuntimeError("PDF án lệ là bản scan (không có lớp chữ) → cần OCR nhưng chưa tìm thấy Tesseract.\n"
                       "  Windows:  winget install -e --id UB-Mannheim.TesseractOCR   (rồi mở lại terminal/Jupyter)\n"
                       "  Ubuntu/Colab:  apt-get install -y tesseract-ocr\n"
                       "  macOS:  brew install tesseract\n"
                       "  Hoặc đặt biến môi trường TESSERACT_CMD=<đường dẫn tesseract.exe>. Dữ liệu tiếng Việt (vie) sẽ được tự tải về.")


def _tess_env(cache_dir) -> tuple[str, list[str], dict]:
    """(đường dẫn tesseract, tham số --tessdata-dir nếu cần, env). Tự tải vie.traineddata nếu máy chưa có."""
    key = "tess"
    if key in _TESS_CACHE: return _TESS_CACHE[key]
    exe = _find_tesseract()
    env = dict(os.environ, OMP_THREAD_LIMIT="1")
    flags: list[str] = []
    td = os.environ.get("ANLE_TESSDATA")
    if td: flags = ["--tessdata-dir", td]
    def langs(extra):
        r = subprocess.run([exe, "--list-langs", *extra], capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, **_NOWIN)
        return set((r.stdout or "").split()[1:]) | set((r.stderr or "").split())
    if "vie" not in langs(flags):
        model = os.environ.get("ANLE_OCR_MODEL", "best")
        d = Path(ensure_dir(Path(cache_dir) / "tessdata")); f = d / "vie.traineddata"
        if not f.exists() or f.stat().st_size < 400_000:
            import urllib.request
            url = _TESSDATA_URL.format(model=model)
            try:
                with urllib.request.urlopen(url, timeout=180) as r_, open(f.with_suffix(".tmp"), "wb") as o: shutil_copy(r_, o)
                f.with_suffix(".tmp").replace(f)
            except Exception as e:
                raise RuntimeError(f"Tesseract chưa có dữ liệu tiếng Việt (vie) và không tự tải được từ {url}: {e!r}\n"
                                   f"→ Tải tay vie.traineddata vào một thư mục rồi đặt ANLE_TESSDATA=<thư mục đó>.")
        flags = ["--tessdata-dir", str(d)]
    _TESS_CACHE[key] = (exe, flags, env)
    return _TESS_CACHE[key]


def shutil_copy(src, dst, n=1 << 20):
    while True:
        b = src.read(n)
        if not b: break
        dst.write(b)


def _tsv_to_text(tsv: str) -> tuple[str, list[float]]:
    """TSV của tesseract → (văn bản theo dòng, độ tin cậy từng từ)."""
    if not tsv.startswith("level"):                      # tesseract trả văn bản thường (không có TSV) → vẫn dùng được, không có độ tin cậy
        return tsv.strip(), []
    lines: dict = {}; order = []
    for row in tsv.splitlines()[1:]:
        c = row.split("\t")
        if len(c) < 12 or c[0] != "5": continue
        txt = c[11].strip()
        if not txt: continue
        k = (c[2], c[3], c[4])
        if k not in lines: lines[k] = []; order.append(k)
        try: lines[k].append((txt, float(c[10])))
        except ValueError: lines[k].append((txt, -1.0))
    return "\n".join(" ".join(w for w, _ in lines[k]) for k in order), [cf for k in order for _, cf in lines[k] if cf >= 0]


def _render_page_png(doc, lib, i: int, dpi: int, out_png: str):
    """Trang PDF → PNG xám: lấy kênh ĐỎ (con dấu đỏ biến mất, chữ đen giữ nguyên) + tăng tương phản + làm nét."""
    page = doc[i]
    try:
        from PIL import Image, ImageOps, ImageFilter
    except ImportError:
        for extra in ([], ["--break-system-packages"]):
            if subprocess.run([sys.executable, "-m", "pip", "install", "-q", "pillow", *extra], capture_output=True).returncode == 0: break
        try:
            from PIL import Image, ImageOps, ImageFilter
        except ImportError:
            page.get_pixmap(dpi=dpi, colorspace=lib.csGRAY).save(out_png); return
    pix = page.get_pixmap(dpi=dpi, colorspace=lib.csRGB)
    im = Image.frombytes("RGB", (pix.width, pix.height), pix.samples).split()[0]
    ImageOps.autocontrast(im, cutoff=2).filter(ImageFilter.SHARPEN).save(out_png)


def ocr_pdf_pages(data: bytes, page_idx: list[int], cache_dir, log=print) -> tuple[dict[int, str], dict]:
    """OCR các trang `page_idx` của PDF → ({chỉ_số_trang: văn bản}, thống kê). Kết quả cache theo hash PDF."""
    import hashlib, tempfile
    from concurrent.futures import ThreadPoolExecutor
    kind, lib = _pdf_lib()
    if kind != "pymupdf":
        for extra in ([], ["--break-system-packages"]):
            if subprocess.run([sys.executable, "-m", "pip", "install", "-q", "pymupdf", *extra], capture_output=True).returncode == 0: break
        kind, lib = _pdf_lib()
        if kind != "pymupdf": raise RuntimeError("OCR cần PyMuPDF để dựng ảnh trang:  pip install pymupdf")
    dpi = int(os.environ.get("ANLE_OCR_DPI", "300")); model = os.environ.get("ANLE_OCR_MODEL", "best")
    cache_dir = Path(ensure_dir(cache_dir)).resolve()
    cf = cache_dir / f"ocr_{hashlib.sha1(data).hexdigest()[:16]}_{dpi}_{model}.json"
    store: dict = {}
    if cf.exists():
        try: store = json.loads(cf.read_text(encoding="utf-8"))
        except Exception: store = {}
    todo = [i for i in page_idx if str(i) not in store]
    if todo:
        exe, flags, env = _tess_env(cache_dir)
        doc = lib.open(stream=data, filetype="pdf")
        tmp = Path(tempfile.mkdtemp(prefix="anle_ocr_"))
        for i in todo: _render_page_png(doc, lib, i, dpi, str(tmp / f"p{i}.png"))          # dựng ảnh tuần tự (PyMuPDF không an toàn đa luồng)
        def run(i):
            r = subprocess.run([exe, str(tmp / f"p{i}.png"), "stdout", "-l", "vie", "--psm", "4", *flags, "-c", "tessedit_create_tsv=1"],
                               capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, **_NOWIN)
            if r.returncode != 0: raise RuntimeError(f"tesseract lỗi trang {i + 1}: {(r.stderr or '')[-300:]}")
            text, confs = _tsv_to_text(r.stdout)
            return i, {"text": text, "n_words": len(confs), "n_low": sum(1 for c in confs if c < 60), "conf_sum": round(sum(confs), 1)}
        workers = int(os.environ.get("ANLE_OCR_WORKERS", min(4, os.cpu_count() or 2)))
        log(f"  [ocr] {len(todo)} trang, {workers} luồng, dpi={dpi}, model={model} ...")
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for i, res in ex.map(run, todo): store[str(i)] = res
        try: atomic_write_text(cf, json.dumps(store, ensure_ascii=False))
        except Exception: pass
        import shutil as _sh; _sh.rmtree(tmp, ignore_errors=True)
    used = [store[str(i)] for i in page_idx]
    nw = sum(u["n_words"] for u in used) or 1
    stats = {"engine": "tesseract", "lang": "vie", "dpi": dpi, "model": model, "n_pages": len(page_idx),
             "mean_conf": round(sum(u["conf_sum"] for u in used) / nw, 1), "low_conf_pct": round(100 * sum(u["n_low"] for u in used) / nw, 1)}
    return {i: store[str(i)]["text"] for i in page_idx}, stats


def pdf_pages_text(data: bytes, cache_dir=None, info: dict | None = None, log=print) -> list[str]:
    """Văn bản từng trang. Trang không có lớp chữ (PDF scan) → OCR bằng Tesseract (tắt bằng ANLE_OCR=off)."""
    kind, lib = _pdf_lib()
    if kind == "pymupdf":
        doc = lib.open(stream=data, filetype="pdf")
        pages = [p.get_text("text") for p in doc]
    else:
        pages = [(p.extract_text() or "") for p in lib.PdfReader(io.BytesIO(data)).pages]
    if info is not None: info["origin"] = "text"
    need = [i for i, p in enumerate(pages) if len(p.strip()) < 30]
    if need:
        if OCR_MODE == "off":
            if sum(len(p.strip()) for p in pages) < 200: raise ValueError("PDF không có lớp chữ (bản scan) và OCR đang tắt (ANLE_OCR=off)")
        else:
            texts, stats = ocr_pdf_pages(data, need, cache_dir or ".", log=log)
            for i, t in texts.items(): pages[i] = t
            if info is not None: info.update(stats, origin="ocr" if len(need) == len(pages) else "mixed")
    if sum(len(p.strip()) for p in pages) < 200:
        raise ValueError("PDF không có chữ (kể cả sau OCR)")
    return pages


def ocr_sanity(rec: dict) -> list[str]:
    """Kiểm tra chéo các giá trị dễ bị OCR đọc sai chữ số (ngày thông qua / ngày công bố)."""
    import datetime as dt, itertools
    w = []
    a, b = rec.get("ngay_thong_qua"), (rec.get("quyet_dinh_cong_bo") or {}).get("ngay")
    if a and b:
        try:
            da, db = dt.date.fromisoformat(a), dt.date.fromisoformat(b); d = (db - da).days
            if d < 0 or d > 45:
                conf = {"3": "58", "5": "368", "8": "5630", "6": "58", "0": "86", "1": "7", "7": "1", "9": "48", "4": "9", "2": "7"}   # chữ số hay bị đọc nhầm
                digs = list(a); sug = set()
                for i, ch in enumerate(digs):
                    for alt in conf.get(ch, ""):
                        t = digs.copy(); t[i] = alt
                        try:
                            dd = (db - dt.date.fromisoformat("".join(t))).days
                            if 0 <= dd <= 45: sug.add("".join(t))
                        except ValueError:
                            pass
                hint = f"; gợi ý có thể là {sorted(sug)[0]}" if len(sug) == 1 else ""
                w.append(f"ngày thông qua {a} và ngày công bố {b} cách nhau {d} ngày (bất thường) — OCR có thể đọc sai chữ số{hint}")
        except ValueError:
            w.append("ngày thông qua/công bố không hợp lệ — OCR có thể đọc sai chữ số")
    return w


_NEWPARA = re.compile(r"^(\[\d+\]|[-–•*]\s|\d+[.)]\s|[ivx]+[.)]\s|dieu \d|khoan \d|diem [a-z]\b|tinh huong|giai phap|vi tri noi dung|khai quat noi dung|"
                      r"quy dinh cua phap luat|tu khoa|nguon an le|noi dung vu an|nhan dinh cua toa|quyet dinh\b|duoc hoi dong tham phan|doan \d)")


def _drop_footnotes(ls: list[str]) -> list[str]:
    """Bỏ chú thích cuối trang của án lệ ("1 Án lệ này do Vụ ... đề xuất.") kể cả dòng nối tiếp ngắn bắt đầu bằng chữ thường."""
    out, i = [], 0
    while i < len(ls):
        if re.match(r"^[\d*†‡¹²³\s]{0,4}an le nay (?:do|duoc)\b", fold(ls[i])):
            i += 1
            while i < len(ls) and ls[i][:1].islower() and len(ls[i]) < 90: i += 1
            continue
        out.append(ls[i]); i += 1
    return out


def pages_to_lines(pages: list[str]) -> list[str]:
    """Văn bản PDF (xuống dòng theo khổ giấy) → các dòng = đoạn văn: bỏ số trang/đầu cuối trang lặp, nối dòng bị ngắt giữa câu."""
    per_page = []
    for pg in pages:
        ls = []
        for raw in pg.replace("\r", "\n").split("\n"):
            s, _ = fix_vn_text(raw.replace("\xa0", " "))
            s = re.sub(r"[ \t]+", " ", s).strip()
            if s and not re.fullmatch(r"[-–]?\s*\d{1,3}\s*[-–]?|(?i:trang)\s*\d+\s*(?:/|(?i:trên))\s*\d+", s):
                ls.append(s)
        per_page.append(_drop_footnotes(ls))
    if len(per_page) >= 3:      # đầu/cuối trang lặp lại
        from collections import Counter
        cnt = Counter(fold(l) for ls in per_page for l in set(ls))
        rep = {k for k, v in cnt.items() if v >= max(3, int(0.6 * len(per_page)))}
        per_page = [[l for l in ls if fold(l) not in rep] for ls in per_page]
    lines = [l for ls in per_page for l in ls]
    if not lines: return []
    lens = sorted(len(l) for l in lines); lmax = lens[int(0.95 * (len(lens) - 1))] or 1
    out: list[str] = []
    for ln in lines:
        if not out:
            out.append(ln); continue
        prev = out[-1]
        is_new = (bool(_NEWPARA.match(fold(ln))) or len(prev) < 0.72 * lmax or prev.endswith(":")
                  or (prev.endswith((".", ";", "?", "!", "”", "\"")) and ln[:1] and (ln[0].isupper() or ln[0].isdigit()))
                  or (prev.isupper() and len(prev) < 90) or (ln.isupper() and len(ln) < 90))
        if is_new: out.append(ln)
        else: out[-1] = prev + " " + ln
    return out


def html_hint(html: str) -> tuple | None:
    """(num, year, title) từ HTML: <h3>90/2026/AL</h3> + dòng 'Về ...' ngay sau."""
    ls = html_to_lines(html)
    for i, l in enumerate(ls):
        m = re.fullmatch(r"(\d{1,3})\s*/\s*(\d{4})\s*/\s*AL", l.strip(), re.I)
        if m:
            t = ls[i + 1] if i + 1 < len(ls) and fold(ls[i + 1]).startswith("ve ") else ""
            return int(m.group(1)), int(m.group(2)), t
    return None


def _debug_hint(cache_dir, url) -> tuple | None:
    """Gợi ý (số, năm, tên) từ text của trang mà trình duyệt đã render (debug_browser_<TAND>.json → page_text)."""
    try:
        dd = DDOC_RE.search(url or ""); tag = dd.group(1) if dd else sha1(url)[:10]
        j = json.loads((Path(cache_dir) / f"debug_browser_{tag}.json").read_text(encoding="utf-8"))
        ls = [l.strip() for l in (j.get("page_text") or "").splitlines() if l.strip()]
    except Exception:
        return None
    for i, l in enumerate(ls):
        m = re.fullmatch(r"(\d{1,3})\s*/\s*(\d{4})\s*/\s*AL", l, re.I)
        if m:
            t = ls[i + 1] if i + 1 < len(ls) and fold(ls[i + 1]).startswith("ve ") else ""
            return int(m.group(1)), int(m.group(2)), t
    return None


def find_pdf_candidates(html: str, page_url: str) -> list[str]:
    """URL có thể là PDF: iframe/embed/object (kể cả viewer ?file=...), link 'Tải về', *.pdf, + vài đường dẫn suy đoán theo dDocName."""
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(html, "lxml"); cands: list[str] = []
    def add(u):
        if not u: return
        u = unescape(str(u)).strip()
        if not u or u.startswith(("javascript:", "#", "data:", "mailto:")): return
        full = urljoin(page_url, u)
        for key in ("file", "src", "url", "pdf", "doc"):          # viewer.html?file=/path/x.pdf
            for v in parse_qs(urlparse(full).query).get(key, []):
                if re.search(r"\.pdf|/ucm|/content/|download|file", v, re.I): cands.append(urljoin(page_url, unquote(v)))
        cands.append(full)
    for tag in soup.find_all(["iframe", "embed", "object", "source"]):
        add(tag.get("src") or tag.get("data"))
    pane = soup.find(id="filetaive")                      # tab 'Tải về': lấy MỌI link (tên file có thể không chứa 'pdf'/'download')
    for a in (pane.find_all("a", href=True) if pane else []):
        add(a["href"])
    for a in soup.find_all("a", href=True):
        lab = a.get_text(" ", strip=True).lower(); h = a["href"]
        if re.search(r"\.pdf|download|taive|tai-ve|showproperty|nodeid|ucm|getfile|attachment|content/conn", h, re.I) \
                or re.search(r"tải về|tải xuống|download|\bpdf\b", lab):
            add(h)
    for m in re.finditer(r"""["'(]([^"'()\s<>]+\.pdf[^"'()\s<>]*)""", html, re.I): add(m.group(1))
    for m in re.finditer(r"""[?&;](?:file|src)=([^&"'\s<>]+)""", html, re.I): add(unquote(m.group(1)))
    seen, out = set(), []
    for c in cands:
        if c not in seen and c.rstrip("/") != page_url.rstrip("/"):
            seen.add(c); out.append(c)
    return out


def fetch_pdf(session, candidates: list[str], referer: str, cache_dir, delay=(1.0, 2.0), timeout=(15, 120), max_try=14):
    """Thử lần lượt các URL ứng viên → (bytes PDF, url) hoặc ném PdfNotFound kèm danh sách đã thử."""
    import requests
    cache_dir = ensure_dir(cache_dir); tried = []
    for u in candidates[:max_try]:
        cf = Path(cache_dir) / (sha1(u) + ".pdf")
        if cf.exists():
            return cf.read_bytes(), u
        try:
            time.sleep(random.uniform(*delay))
            r = session.get(u, timeout=timeout, headers={"Referer": referer}, allow_redirects=True)
            ok = r.status_code == 200 and r.content[:4] == b"%PDF"
            tried.append(f"{u} → HTTP {r.status_code} {r.headers.get('Content-Type', '')[:40]}" + ("" if ok else " (không phải PDF)"))
            if ok:
                cf.write_bytes(r.content); return r.content, u
        except requests.RequestException as e:
            tried.append(f"{u} → {repr(e)[:80]}")
    raise PdfNotFound("; ".join(tried) or "không tìm thấy link PDF trong trang")



# ------------------------------------------------------------------ TRÌNH DUYỆT (Playwright) — khi HTML không có link PDF
# Trang chi tiết anle.toaan.gov.vn nạp khung PDF bằng JavaScript nên `requests` không thấy link. Ta mở trang bằng Chromium
# và bắt request mạng tải PDF. Chạy trong TIẾN TRÌNH CON (Playwright sync không chạy được trong vòng lặp asyncio của Jupyter).
#   ANLE_BROWSER=auto (mặc định: thử requests rồi trình duyệt) | only (chỉ trình duyệt) | off (không dùng)
#   ANLE_HEADFUL=1  → hiện cửa sổ trình duyệt (để gỡ lỗi)
BROWSER_MODE = os.environ.get("ANLE_BROWSER", "auto").lower()
_PREFER_BROWSER = False
_DIRECT_OK = True
_PW_READY = False
_PDFISH = re.compile(r"\.pdf(\?|$)|/content/conn/|[?&]download|getfile|showproperty|nodeid=|/ucm", re.I)


def _ensure_playwright(log=print):
    """Cài playwright (+ Chromium của playwright nếu cài được) một lần mỗi tiến trình. Không ném lỗi khi chỉ thiếu Chromium:
    worker còn thử Chrome/Edge có sẵn trên máy (channel=chrome|msedge) hoặc ANLE_CHROMIUM_PATH."""
    global _PW_READY
    if _PW_READY: return
    try:
        import playwright  # noqa: F401
    except ImportError:
        log("[browser] cài playwright ...")
        for extra in ([], ["--break-system-packages"]):
            if subprocess.run([sys.executable, "-m", "pip", "install", "-q", "playwright", *extra], capture_output=True).returncode == 0:
                break
        else:
            raise RuntimeError("Không cài được playwright:  pip install playwright   (rồi:  python -m playwright install chromium)")
    if not os.environ.get("ANLE_CHROMIUM_PATH"):
        r = subprocess.run([sys.executable, "-m", "playwright", "install", "chromium"], capture_output=True, text=True, encoding="utf-8", errors="replace")
        if r.returncode != 0:
            log("[browser] CẢNH BÁO không cài được Chromium của playwright (" + (r.stderr or r.stdout)[-200:].strip().replace("\n", " ") +
                ") → sẽ thử Chrome/Edge có sẵn trên máy. Chạy tay:  python -m playwright install chromium")
    _PW_READY = True


# Lấy PDF thẳng từ PDF.js đang hiển thị trong trang (không phụ thuộc URL/Range/cookie):
_GETDATA_JS = """async () => {
  const app = window.PDFViewerApplication;
  if (!app) return null;
  const url = app.url || app.baseUrl || null;
  if (!app.pdfDocument) return {url: url, b64: null};
  const d = await app.pdfDocument.getData();
  let s = ''; const CH = 0x8000;
  for (let i = 0; i < d.length; i += CH) s += String.fromCharCode.apply(null, d.subarray(i, i + CH));
  return {url: url, b64: btoa(s)};
}"""


def _launch_attempts() -> list[tuple[str, dict]]:
    out = []
    exe = os.environ.get("ANLE_CHROMIUM_PATH")
    if exe: out.append((f"executable_path={exe}", {"executable_path": exe}))
    out += [("chromium của playwright", {}), ("channel=chrome", {"channel": "chrome"}), ("channel=msedge", {"channel": "msedge"})]
    return out


def _browser_worker(url: str, out_path: str, debug_path: str, wait_s: float = 30, headless: bool = True) -> int:
    """Chạy TRONG tiến trình con: mở `url`, lấy PDF → ghi out_path; luôn ghi debug (request, frame, HTML đã render).
    Thứ tự: (A) PDF.js `getData()` trong khung viewer → (B) response PDF đầy đủ → (C) tải lại các URL ứng viên bằng cookie phiên
    → (D) quét DOM + tab 'Tải về'."""
    import base64
    from playwright.sync_api import sync_playwright
    out_path, debug_path = str(Path(out_path).resolve()), str(Path(debug_path).resolve())
    Path(out_path).parent.mkdir(parents=True, exist_ok=True); Path(debug_path).parent.mkdir(parents=True, exist_ok=True)
    from urllib.parse import unquote as _uq, urljoin as _uj
    st = {"pdf": None, "pdf_url": None, "how": None}; seen: list[dict] = []; cands: list[str] = []
    dbg = {"url": url, "launch": [], "requests": seen, "frames": [], "dom": [], "cands": cands, "tried": [], "viewer": [], "error": None}

    _STATIC = re.compile(r"\.(js|mjs|css|png|gif|jpe?g|svg|ico|woff2?|ttf|ftl|json|wasm|map|html?)(\?|$)", re.I)

    def add(u):
        if u and u not in cands and not u.startswith(("data:", "javascript:", "about:", "blob:")) and not _STATIC.search(u): cands.append(u)

    def add_from_viewer_url(u):
        m = re.search(r"[?&](?:file|src|url)=([^&]+)", u or "")
        if m: add(_uj(u, _uq(m.group(1))))

    def on_resp(r):
        try:
            ct = (r.headers.get("content-type") or "").lower()
            seen.append({"url": r.url[:300], "status": r.status, "ct": ct[:60]})
            if r.status in (200, 206) and ("pdf" in ct or "octet-stream" in ct or _PDFISH.search(r.url)):
                add(r.url)
                if r.status == 200 and st["pdf"] is None:
                    body = r.body()
                    if body[:4] == b"%PDF": st["pdf"], st["pdf_url"], st["how"] = body, r.url, "response-200"
        except Exception:
            pass

    code = 1
    with sync_playwright() as p:
        args = ["--disable-blink-features=AutomationControlled"]
        if hasattr(os, "geteuid") and os.geteuid() == 0: args.append("--no-sandbox")          # root (Docker/Colab)
        args += os.environ.get("ANLE_CHROMIUM_ARGS", "").split()
        b = None
        for name, kw in _launch_attempts():
            try:
                b = p.chromium.launch(headless=headless, args=args, **kw); dbg["launch"].append(f"OK {name}"); break
            except Exception as e:
                dbg["launch"].append(f"LỖI {name}: {str(e).strip().splitlines()[0][:160] if str(e).strip() else repr(e)}")
        if b is None:
            dbg["error"] = "không khởi chạy được trình duyệt nào"
            Path(debug_path).write_text(json.dumps(dbg, ensure_ascii=False, indent=1), encoding="utf-8"); return 3
        try:
            ctx = b.new_context(user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
                                locale="vi-VN", ignore_https_errors=True, accept_downloads=True)
            page = ctx.new_page(); page.on("response", on_resp)
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=90000)
            except Exception as e:
                dbg["error"] = f"goto: {e!r}"[:300]

            def from_viewer():
                """(A) quét mọi frame tìm PDFViewerApplication; lấy bytes bằng getData()."""
                for fr in page.frames:
                    try:
                        res = fr.evaluate(_GETDATA_JS)
                    except Exception as e:
                        dbg["viewer"].append({"frame": (fr.url or "")[:200], "error": repr(e)[:120]}); continue
                    if not res: continue
                    if res.get("url"): add(_uj(fr.url or url, res["url"])); dbg["viewer"].append({"frame": (fr.url or "")[:200], "pdf.js_url": res["url"][:300], "got_bytes": bool(res.get("b64"))})
                    if res.get("b64"):
                        data = base64.b64decode(res["b64"])
                        if data[:4] == b"%PDF": return data
                return None

            t0 = time.time()
            while st["pdf"] is None and time.time() - t0 < wait_s:
                data = from_viewer()
                if data: st["pdf"], st["pdf_url"], st["how"] = data, "pdf.js getData()", "pdfjs-getData"; break
                if time.time() - t0 > 8:                       # không thấy khung viewer sau 8s nhưng có sẵn link tải → thôi chờ
                    try:
                        n_links = page.eval_on_selector_all("#filetaive a[href]", "els => els.length")
                    except Exception:
                        n_links = 0
                    if cands or n_links: break
                page.wait_for_timeout(1000)

            def dom_scan():
                try:
                    for u in page.eval_on_selector_all("iframe,embed,object,source", "els => els.map(e => e.src || e.data || '')") or []:
                        dbg["dom"].append(u); add(u); add_from_viewer_url(u)
                    for u in page.eval_on_selector_all("#filetaive a[href], a[href]", "els => els.map(e => e.href)") or []:
                        if _PDFISH.search(u or "") or "filetaive" in (u or ""): dbg["dom"].append(u)
                        if _PDFISH.search(u or ""): add(u)
                    for u in page.eval_on_selector_all("#filetaive a[href]", "els => els.map(e => e.href)") or []:
                        add(u)                                              # mọi link trong tab 'Tải về'
                except Exception as e:
                    dbg["error"] = (dbg["error"] or "") + f" dom_scan: {e!r}"[:200]
            dbg["frames"] = [f.url for f in page.frames]
            for fu in dbg["frames"]: add_from_viewer_url(fu)
            dom_scan()
            if st["pdf"] is None:                                           # tab "Tải về": link hoặc tải trực tiếp
                try:
                    with page.expect_download(timeout=6000) as dl:
                        page.get_by_text("Tải về", exact=True).first.click(timeout=4000)
                    fp = dl.value.path()
                    if fp and Path(fp).read_bytes()[:4] == b"%PDF": st["pdf"], st["pdf_url"], st["how"] = Path(fp).read_bytes(), "download-event", "download-event"
                except Exception:
                    try:
                        page.get_by_text("Tải về", exact=True).first.click(timeout=3000); page.wait_for_timeout(1500)
                    except Exception:
                        pass
                    dom_scan()
            for u in list(cands):                                           # (C) tải đầy đủ bằng cookie của phiên trình duyệt
                if st["pdf"] is not None: break
                try:
                    r = ctx.request.get(u, headers={"Referer": url}, timeout=60000)
                    body = r.body() if r.ok else b""
                    dbg["tried"].append({"url": u[:300], "status": r.status, "pdf": body[:4] == b"%PDF"})
                    if body[:4] == b"%PDF": st["pdf"], st["pdf_url"], st["how"] = body, u, "request-get"
                except Exception as e:
                    dbg["tried"].append({"url": u[:300], "error": repr(e)[:120]})
            try:
                Path(debug_path).with_suffix(".html").write_text(page.content(), encoding="utf-8")
                dbg["page_text"] = (page.inner_text("body") or "")[:20000]
            except Exception:
                pass
        finally:
            b.close()
    if st["pdf"]:
        Path(out_path).write_bytes(st["pdf"]); dbg["pdf_url"] = st["pdf_url"]; dbg["pdf_bytes"] = len(st["pdf"]); dbg["how"] = st["how"]; code = 0
    Path(debug_path).write_text(json.dumps(dbg, ensure_ascii=False, indent=1), encoding="utf-8")
    return code


def _debug_summary(dbg_path) -> str:
    """Tóm tắt file debug để in thẳng vào thông báo lỗi (người dùng không cần mở file)."""
    try:
        j = json.loads(Path(dbg_path).read_text(encoding="utf-8"))
    except Exception:
        return "(không đọc được file debug)"
    reqs = j.get("requests", [])
    top = [f"{r['status']} {r['ct'][:20]} {r['url'][:110]}" for r in reqs if not re.search(r"\.(js|css|png|gif|jpe?g|svg|woff2?|ico)(\?|$)", r["url"], re.I)][:10]
    return ("launch=" + " | ".join(j.get("launch", [])) + f"; frames={j.get('frames', [])[:4]}; viewer={j.get('viewer', [])[:3]}; "
            f"cands={j.get('cands', [])[:5]}; tried={j.get('tried', [])[:4]}; error={j.get('error')}; requests(không tính js/css/ảnh)={top}")


def browser_fetch_pdf(url: str, cache_dir, wait_s: float = 30, timeout_s: float = 240, log=print) -> tuple[bytes, str]:
    """Mở trang bằng trình duyệt (tiến trình con) → (bytes PDF, url PDF). Ném PdfNotFound kèm tóm tắt debug."""
    cache_dir = Path(ensure_dir(cache_dir)).resolve()           # TUYỆT ĐỐI: tiến trình con chạy với cwd khác cwd của notebook
    dd = DDOC_RE.search(url); tag = dd.group(1) if dd else sha1(url)[:10]
    out = cache_dir / f"{tag}.browser.pdf"; dbg = cache_dir / f"debug_browser_{tag}.json"
    if out.exists() and out.read_bytes()[:4] == b"%PDF":
        return out.read_bytes(), "browser-cache"
    _ensure_playwright(log)
    cmd = [sys.executable, "-m", "anlebench.anle_crawl", "--browser-pdf", url, "--out", str(out), "--debug", str(dbg), "--wait", str(wait_s)]
    if os.environ.get("ANLE_HEADFUL") == "1": cmd.append("--headful")
    cwd = str(Path(__file__).resolve().parent.parent)
    try:
        r = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout_s)
    except subprocess.TimeoutExpired:
        raise PdfNotFound(f"trình duyệt quá {timeout_s}s cho {url}; debug: {dbg}")
    if r.returncode == 0 and out.exists() and out.read_bytes()[:4] == b"%PDF":
        pu = "browser"
        try: j = json.loads(dbg.read_text(encoding="utf-8")); pu = f"{j.get('how')}:{j.get('pdf_url') or ''}"
        except Exception: pass
        return out.read_bytes(), pu
    raise PdfNotFound(f"trình duyệt không lấy được PDF cho {url} (rc={r.returncode}). {_debug_summary(dbg)}. "
                      f"Gửi 2 file: {dbg} và {dbg.with_suffix('.html')}. stderr: {(r.stderr or r.stdout)[-300:].strip()}")


def parse_anle_page(html: str, url: str, session=None, cache_dir=None, delay=(1.0, 2.0)) -> tuple[dict | None, list[str]]:
    """HTML có văn bản (trang bản sao) → parse trực tiếp; nếu không (anle.toaan.gov.vn nhúng PDF) → tải PDF rồi parse."""
    rec, warns = parse_anle_html(html, url)
    if rec is not None and rec.get("nhan_dinh") and rec.get("holdings_raw"):
        rec["source"]["text_origin"] = "html"; return rec, warns
    if session is None or cache_dir is None:
        return rec, warns + ["trang không có văn bản án lệ trong HTML (cần session + cache_dir để thử PDF)"]
    global _PREFER_BROWSER
    data = pdf_url = None; req_err = None
    global _DIRECT_OK
    if "AdfLoopbackUtils" in html:        # Oracle ADF: HTML tĩnh chỉ là stub JS đặt cookie rồi chuyển hướng → requests không thấy khung viewer
        _PREFER_BROWSER = True
        dd = DDOC_RE.search(url)
        if dd and _DIRECT_OK and BROWSER_MODE != "only" and session is not None and cache_dir is not None:
            direct = f"{PORTAL}/webcenter/ShowProperty?nodeId=/UCMServer/{dd.group(1)}//idcPrimaryFile&revision=latestreleased&rid=1"   # URL PDF thật (từ log debug)
            try:
                data, pdf_url = fetch_pdf(session, [direct], url, cache_dir, delay=delay)
            except PdfNotFound:
                _DIRECT_OK = False                                            # site cần phiên trình duyệt → dùng trình duyệt cho mọi trang
    if data is None and BROWSER_MODE != "only" and not _PREFER_BROWSER:
        cands = find_pdf_candidates(html, url)
        try:
            data, pdf_url = fetch_pdf(session, cands, url, cache_dir, delay=delay)
        except PdfNotFound as e:
            dd = DDOC_RE.search(url); tag = dd.group(1) if dd else sha1(url)[:10]
            dbg = Path(ensure_dir(cache_dir)) / f"debug_{tag}.html"; atomic_write_text(dbg, html)
            req_err = f"không tải được PDF cho {url} bằng requests; ứng viên: {cands[:6]}; thử: {e}; HTML đã lưu {dbg}"
    if data is None:
        if BROWSER_MODE == "off":
            raise PdfNotFound(req_err or "ANLE_BROWSER=off")
        try:
            data, pdf_url = browser_fetch_pdf(url, cache_dir)
            _PREFER_BROWSER = True          # các trang sau đi thẳng bằng trình duyệt
            time.sleep(random.uniform(*delay))
        except PdfNotFound as e:
            raise PdfNotFound((req_err + " | " if req_err else "") + str(e))
    pinfo: dict = {}
    pages = pdf_pages_text(data, cache_dir=cache_dir, info=pinfo)
    lines = pages_to_lines(pages)
    rec2, w2 = parse_anle_lines(lines, url, hint=html_hint(html) or _debug_hint(cache_dir, url))
    if rec2 is None:
        dd = DDOC_RE.search(url or ""); tag = dd.group(1) if dd else sha1(url)[:10]
        dump = Path(ensure_dir(cache_dir)).resolve() / f"failed_text_{tag}.txt"
        try: atomic_write_text(dump, "\n".join(lines))
        except Exception: pass
        raise ValueError("PDF đã tải nhưng không nhận ra cấu trúc án lệ: " + "; ".join(w2) + f" | toàn bộ văn bản đã lưu: {dump} | 5 dòng đầu: {lines[:5]}")
    mm = DDOC_RE.search(url or "")
    rec2["source"] = {"site": re.sub(r"^https?://([^/]+).*$", r"\1", url or "") or "unknown", "url": url,
                      "ddocname": mm.group(1) if mm else None, "fetched_at": now_iso(), "html_sha1": sha1(html),
                      "pdf_url": pdf_url, "pdf_bytes": len(data), "pdf_pages": len(pages), "text_origin": "pdf"}
    if pinfo.get("origin") in ("ocr", "mixed"):
        rec2["source"]["text_origin"] = pinfo["origin"]; rec2["source"]["ocr"] = {k: v for k, v in pinfo.items() if k != "origin"}
        w2 = list(w2) + [f"văn bản từ OCR (độ tin cậy TB {pinfo['mean_conf']}%, {pinfo['low_conf_pct']}% từ dưới 60%) — KHÔNG phải nguyên văn tuyệt đối: "
                         "soát tay dấu thanh, chữ số, ngày tháng trước khi dùng"] + ocr_sanity(rec2)
    rec2["parse_warnings"] = w2
    return rec2, w2


# ------------------------------------------------------------------ khám phá URL + chạy crawl
def discover_urls(session, cache_dir, log=print, max_list_pages=40) -> list[str]:
    """Best-effort: gom link chitietanle?dDocName=TAND... từ trang danh sách án lệ. Trang là Oracle WebCenter (ADF)
    nên phân trang có thể không theo URL; nếu không đủ EXPECTED_COUNT → dùng --urls / anle_urls.txt."""
    found: dict[str, str] = {}
    queue = list(LIST_URLS); seen = set()
    while queue and len(seen) < max_list_pages:
        u = queue.pop(0)
        if u in seen: continue
        seen.add(u)
        try:
            html = fetch(session, u, cache_dir)
        except FetchError as e:
            log(f"  [discover] {e}"); continue
        for m in DDOC_RE.finditer(html):
            found.setdefault(m.group(1), DETAIL_URL.format(ddoc=m.group(1)))
        for m in re.finditer(r'href="([^"]*anle[^"]*(?:page|trang)[^"]*)"', html, re.I):
            nu = re.sub(r"&amp;", "&", m.group(1))
            nu = nu if nu.startswith("http") else PORTAL + nu
            if nu not in seen: queue.append(nu)
    log(f"  [discover] tìm thấy {len(found)} án lệ từ {len(seen)} trang danh sách")
    return list(found.values())


def load_url_file(path) -> list[str]:
    out = []
    for ln in Path(path).read_text(encoding="utf-8").splitlines():
        s = ln.strip()
        if not s or s.startswith("#"): continue
        out.append(DETAIL_URL.format(ddoc=s) if re.fullmatch(r"TAND\d+", s) else s)
    return list(dict.fromkeys(out))


def coverage_report(records: Iterable[dict], expected: int | None = None) -> dict:
    expected = EXPECTED_COUNT if expected is None else expected
    nums = sorted({r["num"] for r in records})
    mx = max(nums) if nums else 0
    return {"n_records": len(nums), "expected": expected, "max_number": mx,
            "missing_numbers": [n for n in range(1, mx + 1) if n not in set(nums)],
            "ok": len(nums) >= expected}


def crawl(urls: list[str], out_jsonl, cache_dir, session=None, delay=(2.0, 4.0), progress=None,
          stage="anle_crawl", max_consec_err=3, time_budget_s: float | None = None, log=print) -> dict:
    """Crawl tuần tự, ghi NGAY từng bản ghi vào out_jsonl (append) → bị ngắt vẫn giữ được phần đã xong."""
    out_jsonl = Path(out_jsonl); repair_jsonl(out_jsonl)
    session = session or make_session()
    done_urls = {r.get("source", {}).get("url") for r in read_jsonl(out_jsonl)}
    done_ids = {r["precedent_id"] for r in read_jsonl(out_jsonl)}
    todo = [u for u in urls if u not in done_urls]
    t0 = time.monotonic(); errs = []; consec = 0; n_ok = 0
    if progress: progress.start(stage, total=len(urls), done=len(done_urls))
    for k, u in enumerate(todo, 1):
        if time_budget_s and time.monotonic() - t0 > time_budget_s:
            if progress: progress.pause(stage, "hết ngân sách thời gian của phiên", done=len(done_urls) + n_ok, total=len(urls))
            log(f"[crawl] hết ngân sách thời gian — dừng sau {n_ok} bản ghi mới"); break
        try:
            html = fetch(session, u, cache_dir, delay=delay)
            rec, warns = parse_anle_page(html, u, session=session, cache_dir=cache_dir, delay=delay)
            if rec is None:
                raise ValueError("; ".join(warns))
            if rec["precedent_id"] in done_ids:
                log(f"  bỏ qua trùng {rec['precedent_id']} ({u})"); continue
            append_jsonl(out_jsonl, [rec]); done_ids.add(rec["precedent_id"]); n_ok += 1; consec = 0
            log(f"  [{k}/{len(todo)}] {rec['precedent_id']} ok" + (f" | cảnh báo: {len(warns)}" if warns else ""))
            if progress: progress.update(stage, done=len(done_ids), total=len(urls))
        except Exception as e:
            soft = isinstance(e, ValueError)          # lỗi cấu trúc văn bản (không phải lỗi mạng/trình duyệt) → bỏ qua án lệ này, chạy tiếp
            if not soft: consec += 1
            errs.append({"url": u, "error": repr(e)[:300]})
            log(f"  [{k}/{len(todo)}] LỖI {u}: {e!r}"[:3000])
            try:
                append_jsonl(Path(cache_dir) / "crawl_errors.jsonl", [{"url": u, "error": repr(e)[:6000], "t": now_iso()}])
            except Exception:
                pass
            if consec >= max_consec_err:
                if progress: progress.pause(stage, f"{consec} lỗi liên tiếp (có thể bị chặn IP)", done=len(done_ids), total=len(urls), errors=len(errs))
                log("[crawl] dừng vì lỗi liên tiếp — kiểm tra mạng/IP rồi chạy lại (phần đã xong được giữ)"); break
    recs = list(read_jsonl(out_jsonl)); cov = coverage_report(recs)
    summary = {"n_ok_new": n_ok, "n_total": len(recs), "errors": errs, "coverage": cov}
    if progress and not errs and len(recs) >= len(urls):
        progress.done(stage, done=len(recs), total=len(urls), n_missing=len(cov["missing_numbers"]))
    return summary


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--urls", help="file chứa URL hoặc mã TANDxxxxxx (mỗi dòng một mục)")
    ap.add_argument("--discover", action="store_true", help="thử tự khám phá danh sách từ trang chủ án lệ")
    ap.add_argument("--out", default="anle_raw.jsonl"); ap.add_argument("--cache", default="anle_html_cache")
    ap.add_argument("--browser-pdf", help="(nội bộ) mở URL bằng Chromium, bắt PDF → --out; ghi debug → --debug")
    ap.add_argument("--debug", default="debug_browser.json"); ap.add_argument("--wait", type=float, default=30)
    ap.add_argument("--headful", action="store_true")
    a = ap.parse_args(argv)
    if a.browser_pdf:
        return _browser_worker(a.browser_pdf, a.out, a.debug, wait_s=a.wait, headless=not a.headful)
    s = make_session(); urls = []
    if a.urls: urls += load_url_file(a.urls)
    if a.discover: urls += discover_urls(s, a.cache)
    urls = list(dict.fromkeys(urls))
    if not urls:
        print("Không có URL: dùng --urls hoặc --discover"); return 2
    res = crawl(urls, a.out, a.cache, session=s)
    print({k: v for k, v in res.items() if k != "errors"}, "| lỗi:", len(res["errors"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
