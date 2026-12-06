"""Án lệ đã xử lý thô dạng NN_YYYY.json (vd 1_2016.json) → precedents.jsonl theo schemas/precedents.schema.json.

Mỗi file là một mảng JSON (thường 1 phần tử) hoặc một object:
  {"id": "01/2016/AL", "adoption_date": "2016-04-06", "publication_date": "2016-04-06", "precedent_source": "04/2014/HS-GĐT",
   "abstract": "...", "law_citation": [{"type", "name", "year", "article", "clause", "point"}], "keywords": ["..."],
   "content": {"case_content": "...", "decision": [{"idx": 1, "content": "..."}], "precedent_content": "..."}}

Ánh xạ (xem docs/PIPELINE.md):
  id → precedent_id/so_hieu · adoption_date → ngay_thong_qua · publication_date → quyet_dinh_cong_bo.ngay · precedent_source → source_judgment.so_hieu
  abstract → holdings[0] (tách "Tình huống án lệ"/"Giải pháp pháp lý" nếu có nhãn, không thì giữ nguyên ở holdings[0].abstract)
  law_citation → provisions_cited[] + holdings[0].provisions (prov_id qua bảng văn bản vnlegal) · keywords → keywords
  content.case_content → text_sections.noi_dung_vu_an (dữ liệu thô gộp nội dung vụ án + nhận định, không tách)
  content.precedent_content → text_sections.nhan_dinh[0] (in_an_le_content=true; số đoạn là SỐ GIẢ 1, không phải số đoạn chính thức)
  content.decision → text_sections.quyet_dinh
Trường dữ liệu thô không có (tên án lệ, số QĐ công bố, ngày hiệu lực, ngày/cơ quan/trích yếu bản án nguồn, số đoạn chính thức) KHÔNG bị bịa:
để trống/null và ghi vào curation.note. Bản ghi thiếu trường bắt buộc → precedents_incomplete.jsonl.
"""
from __future__ import annotations
import json, re, zipfile
from collections import Counter
from pathlib import Path
from typing import Iterator

from .common import write_jsonl, write_json, today_iso
from .vnlegal import (fold, fold_same_len, parse_date_vn, precedent_id, precedent_so_hieu, linh_vuc_from_code,
                      pick_version, build_prov_id, clean_so_hieu, SOHIEU_RE, _ALIAS_INDEX)

EXPECTED_COUNT = 90          # số án lệ dự kiến (chỉ dùng cho báo cáo bao phủ)
JSON_RE = re.compile(r"(?i)(?:^|[\\/])(\d{1,3})_(\d{4})\.json$")
KNOWN_KEYS = {"id", "adoption_date", "publication_date", "precedent_source", "abstract", "law_citation", "keywords", "content"}
KNOWN_CONTENT_KEYS = {"case_content", "decision", "precedent_content"}
_LOAI = {"gdt": "giam_doc_tham", "tt": "tai_tham", "pt": "phuc_tham", "st": "so_tham"}


# ------------------------------------------------------------------ nguồn: zip / thư mục
def _ok(name: str) -> bool:
    n = name.replace("\\", "/")
    return bool(JSON_RE.search(n)) and "__MACOSX/" not in n and not n.split("/")[-1].startswith("._")


def find_source(inputs_dir, explicit=None) -> dict:
    """Zip (hoặc thư mục / file .json rời) chứa các file NN_YYYY.json. Ưu tiên: đường dẫn truyền vào → zip trong inputs/ → thư mục trong inputs/."""
    inputs = Path(inputs_dir)
    def has_json_dir(d: Path) -> bool:
        return any(_ok(str(p.relative_to(d))) for p in d.rglob("*.json"))
    def has_json_zip(z: Path) -> bool:
        try:
            with zipfile.ZipFile(z) as f: return any(_ok(n) for n in f.namelist())
        except Exception:
            return False
    if explicit:
        p = Path(explicit)
        if p.is_file() and p.suffix.lower() == ".zip" and has_json_zip(p): return {"kind": "zip", "path": p}
        if p.is_dir() and has_json_dir(p): return {"kind": "dir", "path": p}
        raise FileNotFoundError(f"{p} không chứa file NN_YYYY.json")
    for z in sorted(inputs.glob("*.zip")):
        if has_json_zip(z): return {"kind": "zip", "path": z}
    for d in [inputs] + [x for x in sorted(inputs.iterdir()) if x.is_dir()]:
        if has_json_dir(d): return {"kind": "dir", "path": d}
    raise FileNotFoundError(f"Không thấy dữ liệu án lệ dạng NN_YYYY.json (vd 1_2016.json) trong {inputs}: đặt một file .zip chứa chúng "
                            f"(hoặc một thư mục chứa chúng) vào thư mục đó, cùng chỗ với zip bản án.")


def iter_files(src: dict) -> Iterator[tuple[str, bytes]]:
    if src["kind"] == "zip":
        with zipfile.ZipFile(src["path"]) as z:
            for n in z.namelist():
                if _ok(n): yield n, z.read(n)
    else:
        d = Path(src["path"])
        for p in sorted(d.rglob("*.json")):
            if _ok(str(p.relative_to(d))): yield str(p.relative_to(d)), p.read_bytes()


def load_records(src: dict) -> tuple[list[dict], list[dict]]:
    """→ (items, lỗi). item = {"file": 'tên.json', "member": đường dẫn trong zip, "index": i, "record": dict gốc}."""
    items, errors = [], []
    for name, data in iter_files(src):
        base = name.replace("\\", "/").split("/")[-1]
        try:
            obj = json.loads(data.decode("utf-8-sig"))
        except Exception as e:
            errors.append({"file": base, "error": f"JSON không đọc được: {e!r}"[:300]}); continue
        recs = obj if isinstance(obj, list) else [obj]
        if not recs or not all(isinstance(r, dict) for r in recs):
            errors.append({"file": base, "error": "nội dung phải là object hoặc mảng các object"}); continue
        for i, r in enumerate(recs): items.append({"file": base, "member": name, "index": i, "record": r})
    def key(it):
        m = JSON_RE.search(it["file"]); return (int(m.group(2)), int(m.group(1)), it["index"]) if m else (9999, 9999, it["index"])
    return sorted(items, key=key), errors


# ------------------------------------------------------------------ chuyển 1 bản ghi
def _iso(s) -> str | None:
    if not s or not isinstance(s, str): return None
    s = s.strip()
    return s if re.fullmatch(r"\d{4}-\d{2}-\d{2}", s) else parse_date_vn(s)


def split_abstract(text: str) -> tuple[str, str] | None:
    """Tách 'Tình huống án lệ: … Giải pháp pháp lý: …' nếu abstract có đủ hai nhãn; không thì None."""
    f = fold_same_len(text)
    th = re.search(r"tinh huong(?: an le)?\s*\d*\s*:", f); gp = re.search(r"giai phap(?: phap ly)?\s*\d*\s*:", f)
    if th and gp and th.start() < gp.start():
        a, b = text[th.end():gp.start()].strip(" \n-–•"), text[gp.end():].strip()
        if a and b: return a, b
    return None


def law_to_prov(c: dict, ref_date: str | None) -> dict:
    """1 phần tử law_citation → {"ref", "prov_id", "so_hieu"}; prov_id None nếu văn bản không có trong bảng vnlegal."""
    name = str(c.get("name") or "").strip()
    y = c.get("year"); year = int(re.search(r"\d{4}", str(y)).group()) if y not in (None, "") and re.search(r"\d{4}", str(y)) else None
    if year is None:
        m = re.search(r"năm\s+(\d{4})", name, re.I); year = int(m.group(1)) if m else None
    f = re.sub(r"\bnam \d{4}\b", "", fold(name)).strip()
    so_hieu = None
    for alias, fi in _ALIAS_INDEX:
        if f == alias:
            so_hieu = pick_version(fi, year, ref_date).so_hieu; break
    if so_hieu is None:
        raw = c.get("number") or c.get("so_hieu") or (SOHIEU_RE.search(name).group(1) if SOHIEU_RE.search(name) else None)
        if raw: so_hieu = clean_so_hieu(str(raw))
    art, cl, pt = c.get("article"), c.get("clause"), c.get("point")
    num = lambda v: int(re.search(r"\d+", str(v)).group()) if v not in (None, "") and re.search(r"\d+", str(v)) else None
    dieu, khoan, diem = num(art), num(cl), (str(pt).strip().lower() if pt not in (None, "") else None)
    parts = ([f"điểm {pt}"] if diem else []) + ([f"khoản {cl}"] if khoan else []) + ([f"Điều {art}"] if dieu else [])
    ref = " ".join(parts + [name] + ([f"năm {year}"] if year and str(year) not in name else [])).strip()
    ref = ref[:1].upper() + ref[1:]
    return {"ref": ref, "prov_id": build_prov_id(so_hieu, dieu, khoan, diem) if so_hieu else None, "so_hieu": so_hieu}


def to_precedent(rec: dict, filename: str) -> tuple[dict | None, list[str], dict]:
    """→ (bản ghi precedents | None nếu thiếu trường bắt buộc, vấn đề, thông tin phụ cho báo cáo)."""
    issues: list[str] = []; info = {"unmapped_laws": [], "unknown_keys": sorted(set(rec) - KNOWN_KEYS)}
    mid = re.fullmatch(r"\s*(\d{1,3})\s*/\s*(\d{4})\s*/\s*AL\s*", str(rec.get("id") or ""))
    if not mid: return None, [f"id không đúng dạng NN/YYYY/AL: {rec.get('id')!r}"], info
    num, year = int(mid.group(1)), int(mid.group(2))
    mf = JSON_RE.search(filename)
    if mf and (int(mf.group(1)), int(mf.group(2))) != (num, year):
        issues.append(f"tên file ({filename}) khác id ({rec['id']}) → dùng id")
    content = rec.get("content") if isinstance(rec.get("content"), dict) else {}
    info["unknown_keys"] += [f"content.{k}" for k in sorted(set(content) - KNOWN_CONTENT_KEYS)]
    adoption, pub = _iso(rec.get("adoption_date")), _iso(rec.get("publication_date"))
    src_no = (rec.get("precedent_source") or "").strip() if isinstance(rec.get("precedent_source"), str) else ""
    kws = [k.strip() for k in (rec.get("keywords") or []) if isinstance(k, str) and k.strip()]
    pc = (content.get("precedent_content") or "").strip(); cc = (content.get("case_content") or "").strip()
    abs_ = (rec.get("abstract") or "").strip()
    missing = [n for n, ok in (("adoption_date", adoption), ("publication_date", pub), ("precedent_source", src_no), ("keywords", kws),
                               ("content.precedent_content", pc)) if not ok]
    if missing: return None, issues + [f"thiếu trường bắt buộc: {missing}"], info

    laws = [law_to_prov(c, adoption) for c in (rec.get("law_citation") or []) if isinstance(c, dict) and c.get("name")]
    seen, prov_cited, prov_ids = set(), [], []
    for l in laws:
        if (l["prov_id"], l["ref"]) in seen: continue
        seen.add((l["prov_id"], l["ref"]))
        prov_cited.append({"ref": l["ref"], "prov_id": l["prov_id"], "role": "an_le_quy_dinh_lien_quan", "paragraph": None})
        if l["prov_id"]: prov_ids.append(l["prov_id"])
        else: info["unmapped_laws"].append(l["ref"])
    prov_ids = list(dict.fromkeys(prov_ids))

    m = re.search(r"/([A-ZĐ]+)(?:-|$)", src_no); code = m.group(1) if m else ""
    linh_vuc = linh_vuc_from_code(code, "" if code else " ".join(str(c.get("name") or "") for c in rec.get("law_citation") or []))
    suffix = fold(src_no.split("-")[-1]).replace(" ", "") if "-" in src_no else ""
    sj = {"so_hieu": src_no, "loai": _LOAI.get(suffix, "khac")}

    cur = {"status": "draft_unreviewed", "by": "json_adapter", "date": today_iso(),
           "note": (f"Dữ liệu thô từ {filename}. Dữ liệu không có: tên án lệ (ten để trống), số quyết định công bố, ngày hiệu lực, ngày/cơ quan/trích yếu "
                    "của bản án nguồn, số đoạn nhận định chính thức. nhan_dinh[1] = toàn bộ content.precedent_content (số đoạn 1 là số giả); "
                    "noi_dung_vu_an = content.case_content (dữ liệu thô gộp nội dung vụ án + nhận định, không tách); key_facts chưa gán.")}
    holding = {"id": "H1", "key_facts": [], "provisions": prov_ids, "applies_to_paragraphs": [1],
               "curation": {"status": "draft_unreviewed", "by": "json_adapter", "date": today_iso(), "note": "key_facts chưa gán."}}
    sp = split_abstract(abs_) if abs_ else None
    if sp: holding["tinh_huong"], holding["giai_phap_phap_ly"] = sp
    elif abs_: holding["abstract"] = abs_
    decisions = sorted([d for d in (content.get("decision") or []) if isinstance(d, dict) and d.get("content")], key=lambda d: d.get("idx") or 0)
    prec = {
        "precedent_id": precedent_id(num, year), "so_hieu": precedent_so_hieu(num, year), "ten": str(rec.get("title") or rec.get("name") or ""),
        "linh_vuc": linh_vuc, "status": "unknown", "ngay_thong_qua": adoption, "quyet_dinh_cong_bo": {"ngay": pub}, "ngay_hieu_luc": None,
        "ngay_hieu_luc_note": "Không có trong dữ liệu thô.", "source_judgment": sj,
        "vi_tri_noi_dung": {"phan": "nhan_dinh_cua_toa_an", "doan": [1],
                            "note": "dữ liệu thô không có số đoạn chính thức: đoạn 1 = toàn bộ content.precedent_content"},
        "keywords": kws, "holdings": [holding], "provisions_cited": prov_cited,
        "text_sections": {"noi_dung_vu_an": cc,
                          "nhan_dinh": [{"no": 1, "text": pc, "in_an_le_content": True, "stance": "adopted", "cites_provisions": prov_ids}],
                          "quyet_dinh": "\n".join(f"{d.get('idx') or i + 1}. {d['content']}" for i, d in enumerate(decisions))},
        "text_mode": "verbatim", "source_url": f"local_json:{filename}", "official_source_url": None,
        "entities": [{"type": "PRECEDENT_NO", "text": f"Án lệ số {precedent_so_hieu(num, year)}", "norm": precedent_id(num, year), "span": None},
                     {"type": "JUDGMENT_NO", "text": src_no, "norm": src_no, "span": None}],
        "cited_by": [], "curation": cur,
    }
    return prec, issues, info


def coverage_report(precedents: list[dict], expected: int | None = None) -> dict:
    expected = EXPECTED_COUNT if expected is None else expected
    nums = sorted({int(p["so_hieu"].split("/")[0]) for p in precedents}); mx = max(nums) if nums else 0
    return {"n_precedents": len(nums), "expected": expected, "max_number": mx,
            "missing_numbers": [n for n in range(1, mx + 1) if n not in set(nums)], "ok": len(nums) >= expected}


def build_precedents(items: list[dict], out_path, incomplete_path=None, report_path=None) -> dict:
    out, incomplete, per_issues, dups = [], [], [], []
    unknown, unmapped, seen = Counter(), Counter(), {}
    for it in items:
        prec, issues, info = to_precedent(it["record"], it["file"])
        unknown.update(info["unknown_keys"]); unmapped.update(info["unmapped_laws"])
        if issues: per_issues.append({"file": it["file"], "issues": issues})
        if prec is None:
            incomplete.append({"file": it["file"], "id": it["record"].get("id"), "issues": issues}); continue
        if prec["precedent_id"] in seen:
            dups.append({"precedent_id": prec["precedent_id"], "files": [seen[prec["precedent_id"]], it["file"]]}); continue
        seen[prec["precedent_id"]] = it["file"]; out.append(prec)
    out.sort(key=lambda p: (int(p["so_hieu"].split("/")[1]), int(p["so_hieu"].split("/")[0])))
    write_jsonl(out_path, out)
    if incomplete_path: write_jsonl(incomplete_path, incomplete)
    rep = {"n_records": len(items), "n_precedents": len(out), "n_incomplete": len(incomplete), "n_duplicates": len(dups), "duplicates": dups,
           "coverage": coverage_report(out), "unknown_keys": dict(unknown), "unmapped_laws": dict(unmapped.most_common()),
           "n_with_abstract_split": sum(1 for p in out if "tinh_huong" in p["holdings"][0]),
           "n_with_abstract_only": sum(1 for p in out if "abstract" in p["holdings"][0]),
           "issues": per_issues, "incomplete": incomplete}
    if report_path: write_json(report_path, rep)
    return rep
