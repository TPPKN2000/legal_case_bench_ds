"""Nạp bản án đã crawl theo 3 dạng mỗi vụ:  detail.html · full_text.txt (hoặc fulltext.txt) · judgment_N.pdf

Nguồn có thể là ZIP (đọc trực tiếp từng thành viên, KHÔNG giải nén cả zip) hoặc thư mục. Mỗi vụ nằm trong một thư mục con
(thường `details/<case_id>/`); tên thư mục = case_id (cùng quy ước với judgment_ingest).

Kết quả mỗi vụ là một bản ghi `rec` cùng định dạng judgments.jsonl của crawler (case_id, url, kind, title, judgment_number,
judgment_date, court, published, fields{...}, full_text) + các trường thêm: text_source, text_sources (điểm chất lượng từng nguồn),
portal_applied / portal_anle_ids / portal_anle_raw (nhãn "Áp dụng án lệ" của chính cổng công bố, nếu detail.html có).
Vì cùng định dạng nên các giai đoạn cũ (judgments_process ...) chạy tiếp mà không cần sửa.

Lưu ý trung thực: cấu trúc HTML thật của congbobanan.toaan.gov.vn KHÔNG được kiểm chứng khi viết module này. Bộ đọc HTML là
heuristic (dl/dt/dd, bảng, dòng 'Nhãn: giá trị'); hãy dùng ô "xem thử" của notebook để kiểm tra trên vài vụ thật.
"""
from __future__ import annotations
import csv, io, json, re, shutil, time, zipfile
from collections import defaultdict
from pathlib import Path
from typing import Iterator

from .common import ensure_dir, read_jsonl, append_jsonl, repair_jsonl, write_jsonl, write_json, now_iso
from .vnlegal import fix_vn_text, fold, parse_date_vn, nfc
from .judgment_ingest import clean_judgment_text

_TXT = re.compile(r"(?i)^(?:full[_\- ]?text)\.txt$")
_HTML = re.compile(r"(?i)^detail\.html?$")
_PDF = re.compile(r"(?i)^judg?ment[_\- ]?(\d+)\.pdf$|^.+\.pdf$")


# ------------------------------------------------------------------ khám phá vụ án
def _classify(base: str):
    if _HTML.match(base): return "html", 0
    if _TXT.match(base): return "txt", 0
    m = _PDF.match(base)
    if m: return "pdf", int(m.group(1)) if m.group(1) else 0
    return None, 0


def discover(source) -> dict:
    """source: Path tới .zip hoặc thư mục. → {'kind', 'path', 'cases': {case_id: {'html': name|None, 'txt': name|None, 'pdf': [(n, name)]}}}"""
    p = Path(source); cases: dict = defaultdict(lambda: {"html": None, "txt": None, "pdf": []})
    if p.is_file() and p.suffix.lower() == ".zip":
        kind = "zip"
        with zipfile.ZipFile(p) as z: names = [n for n in z.namelist() if not n.endswith("/")]
    elif p.is_dir():
        kind = "dir"; names = [str(x.relative_to(p)) for x in p.rglob("*") if x.is_file()]
    else:
        raise FileNotFoundError(f"{p} không phải zip/thư mục")
    for n in names:
        nn = n.replace("\\", "/")
        if "__MACOSX/" in nn: continue
        parts = nn.split("/")
        if len(parts) < 2: continue
        k, idx = _classify(parts[-1])
        if not k: continue
        cid = parts[-2]
        slot = cases[cid]
        if k == "pdf": slot["pdf"].append((idx, n))
        elif slot[k] is None: slot[k] = n
    for c in cases.values(): c["pdf"].sort()
    cases = {cid: c for cid, c in cases.items() if c["html"] or c["txt"] or c["pdf"]}
    return {"kind": kind, "path": p, "cases": cases}


def find_cases_source(inputs_dir, explicit=None) -> Path:
    """Ưu tiên đường dẫn truyền vào; không thì zip/thư mục trong inputs/ có ≥1 vụ (details/<id>/...)."""
    if explicit:
        d = discover(explicit)
        if d["cases"]: return Path(explicit)
        raise FileNotFoundError(f"{explicit} không chứa thư mục vụ án (detail.html / full_text.txt / *.pdf)")
    inputs = Path(inputs_dir)
    cands = sorted(inputs.glob("*.zip")) + [d for d in sorted(inputs.iterdir()) if d.is_dir()]
    for c in cands:
        try:
            if discover(c)["cases"]: return c
        except Exception:
            continue
    raise FileNotFoundError(f"Không thấy zip/thư mục bản án (details/<case_id>/detail.html|full_text.txt|judgment_N.pdf) trong {inputs}")


class _Reader:
    def __init__(self, d):
        self.d = d; self.z = zipfile.ZipFile(d["path"]) if d["kind"] == "zip" else None
    def read(self, name) -> bytes:
        return self.z.read(name) if self.z else (Path(self.d["path"]) / name).read_bytes()
    def listing(self) -> dict:
        """listing.csv (nếu nằm cùng nguồn) → {case_id: row}; chỉ dùng để bổ sung url/số hiệu/ngày/toà."""
        names = self.z.namelist() if self.z else [str(x.relative_to(self.d["path"])) for x in Path(self.d["path"]).rglob("listing.csv")]
        n = next((x for x in names if x.replace("\\", "/").lower().endswith("listing.csv")), None)
        if not n: return {}
        try: raw = self.read(n).decode("utf-8-sig", "replace")
        except Exception: return {}
        return {r.get("case_id"): r for r in csv.DictReader(io.StringIO(raw)) if r.get("case_id")}
    def close(self):
        if self.z: self.z.close()


# ------------------------------------------------------------------ giải mã văn bản
def decode_bytes(b: bytes) -> str:
    for enc in ("utf-8-sig", "utf-16"):
        try: return b.decode(enc)
        except UnicodeDecodeError: continue
    return b.decode("cp1258", "replace")


def text_from_pdf(data: bytes, ocr: bool = False, ocr_lang: str = "vie", dpi: int = 200, min_chars_per_page: int = 80) -> dict:
    """→ {'text', 'n_pages', 'chars_per_page', 'ocr_used', 'error'}. Lớp văn bản của PDF; PDF quét (ít chữ) chỉ OCR nếu ocr=True."""
    try:
        try: import pymupdf as fitz
        except ImportError: import fitz
    except ImportError:
        return {"text": "", "n_pages": 0, "chars_per_page": 0, "ocr_used": False, "error": "thiếu pymupdf (pip install pymupdf)"}
    try:
        doc = fitz.open(stream=data, filetype="pdf")
    except Exception as e:
        return {"text": "", "n_pages": 0, "chars_per_page": 0, "ocr_used": False, "error": f"không mở được PDF: {e!r}"[:200]}
    pages = [pg.get_text("text") or "" for pg in doc]; n = len(pages)
    cpp = sum(len(p.strip()) for p in pages) / max(n, 1); used = False; err = None
    if ocr and n and cpp < min_chars_per_page:
        try:
            import pytesseract
            from PIL import Image
            out = []
            for pg in doc:
                pix = pg.get_pixmap(dpi=dpi)
                img = Image.open(io.BytesIO(pix.tobytes("png")))
                out.append(pytesseract.image_to_string(img, lang=ocr_lang))
            pages, used = out, True
            cpp = sum(len(p.strip()) for p in pages) / max(n, 1)
        except Exception as e:
            err = f"OCR lỗi/thiếu pytesseract+tesseract-ocr-vie: {e!r}"[:200]
    doc.close()
    return {"text": "\n".join(pages), "n_pages": n, "chars_per_page": round(cpp, 1), "ocr_used": used, "error": err}


_DROP = ("script", "style", "noscript", "nav", "header", "footer", "form", "aside", "svg")


def _soup(html: str):
    from bs4 import BeautifulSoup
    for parser in ("lxml", "html.parser"):
        try: return BeautifulSoup(html, parser)
        except Exception: continue
    raise RuntimeError("bs4 không đọc được HTML")


def text_from_html(html: str) -> str:
    """Chữ nhìn thấy của trang (đã bỏ script/nav/footer) — nguồn dự phòng cuối cùng."""
    s = _soup(html)
    for t in s(_DROP): t.decompose()
    node = s.find(attrs={"id": re.compile(r"(?i)content|noi.?dung|detail|ban.?an")}) or s.body or s
    lines = [re.sub(r"[ \t\u00a0]+", " ", l).strip() for l in node.get_text("\n").splitlines()]
    return "\n".join(l for l in lines if l)


# ------------------------------------------------------------------ đọc detail.html
_KNOWN = ("ten ban an", "so ban an", "so quyet dinh", "ban an so", "ngay tuyen an", "ngay ban hanh", "ngay xet xu", "toa an xet xu", "toa an",
          "co quan ban hanh", "cap xet xu", "loai vu/viec", "loai vu viec", "quan he phap luat", "ap dung an le", "an le",
          "thong tin ve vu/viec", "thong tin ve vu viec", "ngay cong bo", "ngay dang", "dinh chinh", "tinh trang", "loai")
_LABEL_LINE = re.compile(r"^\s*([^:：\n]{2,60}?)\s*[:：]\s*(.{1,600})$")


def _txt(el) -> str:
    return re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip() if el is not None else ""


def parse_detail_html(html: str) -> dict:
    """→ {'title', 'fields', 'url', 'anle_links', 'ok'}. Heuristic: dl, bảng 2 cột, 'Nhãn: giá trị' (nhãn thuộc danh sách quen thuộc hoặc có 'án lệ')."""
    s = _soup(html); fields: dict[str, str] = {}
    def put(k, v):
        k, v = nfc(k).strip(" :：\u00a0"), nfc(v).strip()
        if k and v and k not in fields and len(k) <= 80: fields[k] = v
    for dl in s.find_all("dl"):
        for dt in dl.find_all("dt"):
            dd = dt.find_next_sibling("dd")
            if dd is not None: put(_txt(dt), _txt(dd))
    for tr in s.find_all("tr"):
        cells = tr.find_all(["th", "td"], recursive=False)
        if len(cells) >= 2 and len(_txt(cells[0])) <= 80: put(_txt(cells[0]), _txt(cells[1]))
    for el in s.find_all(["li", "p", "div", "span", "label"]):
        if el.find(["li", "p", "div", "table"]) is not None: continue      # chỉ lấy khối lá
        t = _txt(el)
        if not t or len(t) > 700: continue
        m = _LABEL_LINE.match(t)
        if m:
            f = fold(m.group(1))
            if any(f == k or f.startswith(k) for k in _KNOWN) or "an le" in f: put(m.group(1), m.group(2))
        else:   # nhãn và giá trị ở hai phần tử anh em: <strong>Nhãn:</strong> giá trị
            lab = el.find(["strong", "b", "label"])
            if lab is not None and _txt(lab).endswith((":", "：")):
                rest = t[len(_txt(lab)):].strip()
                if rest: put(_txt(lab), rest)
    def known(k): f = fold(k); return "an le" in f or any(f == x or f.startswith(x) for x in _KNOWN)
    extra = {k: v for k, v in fields.items() if not known(k)}; fields = {k: v for k, v in fields.items() if known(k)}
    title = _txt(s.find("h1")) or _txt(s.find("h2")) or _txt(s.title)
    canon = s.find("link", rel="canonical"); og = s.find("meta", property="og:url")
    url = (canon.get("href") if canon else None) or (og.get("content") if og else None)
    links = [{"text": _txt(a)[:200], "href": a.get("href")} for a in s.find_all("a", href=True)
             if re.search(r"(?i)an.?le|án lệ", a.get("href", "") + " " + _txt(a))]
    return {"title": title, "fields": fields, "fields_extra": dict(list(extra.items())[:40]), "url": url, "anle_links": links[:20], "ok": bool(fields or title)}


_AL_TOKEN = re.compile(r"(\d{1,3})\s*/\s*(\d{4})\s*/\s*AL\b", re.I)


def portal_anle_hint(fields: dict, links: list[dict]) -> dict:
    """Nhãn 'Áp dụng án lệ' / 'Án lệ' của cổng công bố → {applied: bool|None, ids: ['AL-08/2016'], raw: str}."""
    raws = [v for k, v in fields.items() if "an le" in fold(k)] + [l["text"] for l in links]
    raw = " | ".join(dict.fromkeys(r for r in raws if r))
    ids = sorted({f"AL-{int(a):02d}/{int(b)}" for a, b in _AL_TOKEN.findall(raw)})
    applied = None
    for k, v in fields.items():
        if "ap dung an le" in fold(k):
            f = fold(v); applied = False if f.startswith(("khong", "chua")) else (True if f else None)
    if applied is None and ids: applied = True
    return {"applied": applied, "ids": ids, "raw": raw[:500]}


# ------------------------------------------------------------------ chất lượng văn bản
def text_quality(raw: str) -> dict:
    """Điểm 0..1 'giống bản án' của một ứng viên văn bản (sau sửa font + làm sạch)."""
    if not raw or not raw.strip(): return {"score": 0.0, "n_chars": 0}
    moji = sum(raw.count(c) for c in "ñÑðÐ\ufffd")
    text, _ = clean_judgment_text(raw); n = len(text)
    lines = [fold(l).strip(" :.-–") for l in text.split("\n")]
    has_reason = any(l in ("nhan dinh cua toa an", "xet thay", "nhan dinh", "nhan dinh cua toa") for l in lines)
    has_dec = any(l == "quyet dinh" for l in lines); has_head = any(l.startswith("cong hoa xa hoi chu nghia viet nam") for l in lines[:12])
    score = 0.4 * min(n / 3000, 1) + 0.2 * has_reason + 0.2 * has_dec + 0.1 * has_head + 0.1 * (1 - min(moji / max(len(raw), 1) * 50, 1))
    return {"score": round(score, 3), "n_chars": n, "has_reasoning": has_reason, "has_decision": has_dec, "mojibake_chars": moji}


# ------------------------------------------------------------------ 1 vụ → rec
def build_rec(cid: str, case: dict, rd: _Reader, listing_row: dict | None = None, pdf_mode: str = "fallback", ocr: bool = False,
              good_score: float = 0.7) -> dict:
    """pdf_mode: 'fallback' (chỉ đọc PDF khi full_text thiếu/kém) | 'always' | 'never'."""
    listing_row = listing_row or {}; info: dict = {}; cand: dict[str, str] = {}; sources: dict = {}
    det = {"title": "", "fields": {}, "fields_extra": {}, "url": None, "anle_links": [], "ok": False}; html = ""
    if case["html"]:
        try:
            html = decode_bytes(rd.read(case["html"])); det = parse_detail_html(html)
        except Exception as e:
            sources["html_error"] = repr(e)[:160]
    if case["txt"]:
        t = decode_bytes(rd.read(case["txt"])); cand["fulltext"] = t; sources["fulltext"] = text_quality(t)
    need_pdf = case["pdf"] and (pdf_mode == "always" or (pdf_mode == "fallback" and sources.get("fulltext", {}).get("score", 0) < good_score))
    if need_pdf:
        parts, pinfo = [], []
        for idx, name in case["pdf"]:
            r = text_from_pdf(rd.read(name), ocr=ocr); parts.append(r["text"]); pinfo.append({"file": name.split("/")[-1], **{k: r[k] for k in ("n_pages", "chars_per_page", "ocr_used", "error")}})
        t = "\n".join(parts)
        if t.strip(): cand["pdf"] = t; sources["pdf"] = {**text_quality(t), "files": pinfo}
        else: sources["pdf"] = {"score": 0.0, "n_chars": 0, "files": pinfo}
    if (not cand or max(sources[k]["score"] for k in cand) < 0.3) and html:
        t = text_from_html(html)
        if t.strip(): cand["html"] = t; sources["html"] = text_quality(t)
    order = {"fulltext": 0, "pdf": 1, "html": 2}
    best = min(cand, key=lambda k: (-sources[k]["score"], order[k])) if cand else None
    fields = {k: v for k, v in det["fields"].items() if isinstance(v, str)}
    f_ = {fold(k): v for k, v in fields.items()}
    def pick(*keys):
        for k in keys:
            for fk, v in f_.items():
                if fk == k or fk.startswith(k): return v
        return ""
    title = det["title"] or listing_row.get("title", "")
    num = pick("so ban an", "so quyet dinh", "ban an so") or listing_row.get("judgment_number", "")
    date = pick("ngay tuyen an", "ngay ban hanh", "ngay xet xu") or listing_row.get("judgment_date", "")
    court = pick("toa an xet xu", "co quan ban hanh", "toa an") or listing_row.get("court", "")
    kind = "Quyết định" if fold(title).startswith("quyet dinh") else "Bản án"
    for lk, fk in (("case_type", "Loại vụ/việc"), ("legal_relation", "Quan hệ pháp luật"), ("level", "Cấp xét xử")):
        if listing_row.get(lk) and fk not in fields: fields[fk] = listing_row[lk]
    hint = portal_anle_hint(det["fields"], det["anle_links"])
    return {"case_id": cid, "url": det["url"] or listing_row.get("url"), "kind": listing_row.get("kind") or kind, "title": title,
            "judgment_number": num, "judgment_date": date, "court": court, "published": pick("ngay cong bo", "ngay dang") or listing_row.get("published", ""),
            "fields": fields, "full_text": cand.get(best, "") if best else "", "text_source": best, "text_sources": sources,
            "portal_applied": hint["applied"], "portal_anle_ids": hint["ids"], "portal_anle_raw": hint["raw"], "html_parsed": det["ok"], "fields_extra": det["fields_extra"]}


def _empty(v): return v is None or v == "" or v == [] or v == {}


def merge_rec(old: dict | None, new: dict) -> dict:
    """Gộp bản ghi cũ (crawler) với bản mới (3 dạng): giá trị RỖNG của bản mới KHÔNG bao giờ ghi đè giá trị có của bản cũ;
    fields gộp theo khoá; văn bản chọn bản có điểm 'giống bản án' cao hơn."""
    if not old: return dict(new)
    out = dict(old)
    for k, v in new.items():
        if k in ("fields", "full_text", "text_source", "text_sources"): continue
        if not _empty(v): out[k] = v
    out["fields"] = {**(old.get("fields") or {}), **{k: v for k, v in (new.get("fields") or {}).items() if not _empty(v)}}
    ot, nt = old.get("full_text") or "", new.get("full_text") or ""
    use_new = bool(nt.strip()) and (not ot.strip() or text_quality(nt)["score"] >= text_quality(ot)["score"])
    out["full_text"] = nt if use_new else ot
    out["text_source"] = new.get("text_source") if use_new else "legacy"
    out["text_sources"] = {**(new.get("text_sources") or {}), "legacy": text_quality(ot)} if ot.strip() else new.get("text_sources")
    return out


def recover_legacy(inputs_dir, out_dir, log=print) -> str:
    """Khôi phục judgments.legacy.jsonl từ zip cũ trong inputs/ (zip có judgments.jsonl của crawler)."""
    for z in sorted(Path(inputs_dir).glob("*.zip")):
        with zipfile.ZipFile(z) as zf:
            n = next((x for x in zf.namelist() if x.replace("\\", "/").endswith("judgments.jsonl")), None)
            if n:
                dst = ensure_dir(out_dir) / "judgments.legacy.jsonl"; dst.write_bytes(zf.read(n)); log("đã khôi phục từ", z.name, "→", dst); return str(dst)
    raise FileNotFoundError("không thấy zip nào có judgments.jsonl trong inputs/")


# ------------------------------------------------------------------ giai đoạn (chạy tiếp được)
def ingest(source, out_dir, pdf_mode="fallback", ocr=False, time_budget_s=None, limit=None, progress=None, stage="judgments_ingest", log=print, good_score=0.7) -> dict:
    """Ghi nối tiếp work/judgments_extracted/ingest_v2.jsonl (bỏ qua case_id đã có) rồi gộp ra judgments.jsonl + portal_hints.jsonl.

    judgments.jsonl cũ (nếu có) được GIỮ cho các case_id mà lần nạp này không có; case_id trùng → bản mới thắng."""
    out_dir = ensure_dir(out_dir); stream = out_dir / "ingest_v2.jsonl"
    repair_jsonl(stream); first_run_had_stream = stream.exists() and stream.stat().st_size > 0
    done = {str(r.get("case_id")) for r in read_jsonl(stream)}
    d = discover(source); rd = _Reader(d); listing = rd.listing(); ids = sorted(d["cases"], key=lambda x: (len(x), x))
    t0 = time.monotonic(); n_new = 0; stopped = False
    if progress: progress.start(stage, total=len(ids), done=len(done), source=str(source))
    try:
        buf = []
        for cid in ids:
            if cid in done: continue
            if limit and n_new >= limit: break
            if time_budget_s and time.monotonic() - t0 > time_budget_s: stopped = True; break
            try: rec = build_rec(cid, d["cases"][cid], rd, listing.get(cid), pdf_mode, ocr, good_score)
            except Exception as e: rec = {"case_id": cid, "full_text": "", "error": f"exception: {e!r}"[:300], "fields": {}}
            buf.append(rec); done.add(cid); n_new += 1
            if len(buf) >= 25:
                append_jsonl(stream, buf); buf = []
                if progress: progress.update(stage, force=True, done=len(done), total=len(ids))
                if len(done) // 250 != (len(done) - 25) // 250 or len(done) == len(ids): log(f"  [ingest] {len(done)}/{len(ids)}")
        if buf: append_jsonl(stream, buf)
    finally:
        rd.close()
    complete = (not stopped) and (not limit or len(done) >= len(ids))
    latest = {}
    for r in read_jsonl(stream): latest[str(r["case_id"])] = r
    cur, leg = out_dir / "judgments.jsonl", out_dir / "judgments.legacy.jsonl"
    if not leg.exists() and cur.exists() and not first_run_had_stream:      # lần nạp đầu: sao lưu bản cũ (nguồn sự thật cho metadata)
        shutil.copyfile(cur, leg)
    legacy = {str(r.get("case_id")): r for r in read_jsonl(leg)} if leg.exists() else {}
    if not legacy and cur.exists() and first_run_had_stream:
        log("  ⚠ không còn bản judgments.jsonl cũ để bổ sung metadata: chạy pipeline.recover_legacy(P, prog) rồi chạy lại ô nạp")
    merged = dict(legacy)
    for cid, r in latest.items():
        if r.get("error") and cid in legacy: continue      # bản mới lỗi → giữ bản cũ
        merged[cid] = merge_rec(legacy.get(cid), r)
    write_jsonl(out_dir / "judgments.jsonl", merged.values())
    write_jsonl(out_dir / "portal_hints.jsonl", ({"case_id": c, "portal_applied": r.get("portal_applied"), "portal_anle_ids": r.get("portal_anle_ids") or [],
                                                  "portal_anle_raw": r.get("portal_anle_raw") or ""} for c, r in merged.items()))
    from collections import Counter
    rep = {"n_cases_in_source": len(ids), "n_ingested": len(latest), "n_new": n_new, "n_errors": sum(1 for r in latest.values() if r.get("error")),
           "text_source": dict(Counter(r.get("text_source") or "none" for r in latest.values())),
           "no_text": sum(1 for r in latest.values() if not (r.get("full_text") or "").strip()),
           "html_parsed": sum(1 for r in latest.values() if r.get("html_parsed")),
           "portal_applied": dict(Counter(str(r.get("portal_applied")) for r in latest.values())),
           "portal_with_ids": sum(1 for r in latest.values() if r.get("portal_anle_ids")),
           "n_legacy_kept": sum(1 for c in legacy if c not in latest), "complete": complete, "generated_at": now_iso()}
    write_json(out_dir / "ingest_report.json", rep)
    if progress:
        (progress.done if complete else progress.pause)(*([stage] if complete else [stage, "hết ngân sách thời gian" if stopped else "giới hạn thử"]),
                                                         done=len(done), total=len(ids), n_ok=len(latest), errors=rep["n_errors"])
    return rep
