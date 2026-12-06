"""Bổ sung / chỉnh schema cho pipeline án lệ + bản án (chạy SAU build_schemas.py):

    python build_schemas.py && python -m anlebench.schemas_ext

- anle_json.schema.json      : định dạng dữ liệu án lệ thô NN_YYYY.json (vd 1_2016.json) — để phát hiện file sai định dạng
- judgment_texts.schema.json : text_clean của bản án — các `span` trong judgments tham chiếu vào chuỗi này
- judgments.schema.json      : thêm thuộc tính tuỳ chọn `source` (truy vết về congbobanan: case_id, url, ngày đăng, trường listing)
- precedents.schema.json     : NỚI các trường mà dữ liệu thô NN_YYYY.json không có (xem docs/PIPELINE.md):
      quyet_dinh_cong_bo.so_hieu và source_judgment.{ngay,loai,co_quan,ve_viec} thành tuỳ chọn; holdings[*].tinh_huong / giai_phap_phap_ly
      thành tuỳ chọn + thêm holdings[*].abstract (khái quát nội dung nguyên văn khi không tách được); vi_tri_noi_dung.note.
Idempotent: chạy nhiều lần cho cùng kết quả. Xoá schema cũ precedents_raw (thuộc hướng crawl/PDF đã bỏ).
"""
from __future__ import annotations
import json, sys
from pathlib import Path

DRAFT = "https://json-schema.org/draft/2020-12/schema"
ROOT = Path(__file__).resolve().parent.parent
S_DATE = {"type": ["string", "null"]}      # ngày ISO, nhưng dữ liệu thô có thể là dạng khác → adapter chuẩn hoá; ở đây chỉ kiểm kiểu
S_INT_OR_STR = {"type": ["integer", "string", "null"]}

ANLE_JSON = {
    "$schema": DRAFT, "$id": "urn:an-le-bench:anle_json", "title": "anle_json", "type": "object",
    "description": "Một án lệ đã xử lý thô, file NN_YYYY.json (mỗi file là mảng JSON, thường 1 phần tử). Khoá lạ được chấp nhận nhưng được báo cáo.",
    "required": ["id", "content"], "additionalProperties": True,
    "properties": {
        "id": {"type": "string", "pattern": r"^\d{1,3}/\d{4}/AL$", "description": "vd 01/2016/AL"},
        "adoption_date": S_DATE, "publication_date": S_DATE,
        "precedent_source": {"type": ["string", "null"], "description": "số hiệu bản án/quyết định nguồn, vd 04/2014/HS-GĐT"},
        "abstract": {"type": ["string", "null"]},
        "law_citation": {"type": "array", "items": {"type": "object", "required": ["name"], "additionalProperties": True,
                         "properties": {"type": {"type": ["string", "null"]}, "name": {"type": "string"}, "year": S_INT_OR_STR,
                                        "article": S_INT_OR_STR, "clause": S_INT_OR_STR, "point": {"type": ["string", "null"]}}}},
        "keywords": {"type": "array", "items": {"type": "string"}},
        "content": {"type": "object", "additionalProperties": True,
                    "properties": {"case_content": {"type": ["string", "null"]},
                                   "decision": {"type": "array", "items": {"type": "object", "required": ["content"],
                                                "properties": {"idx": {"type": ["integer", "null"]}, "content": {"type": "string"}}}},
                                   "precedent_content": {"type": ["string", "null"]}}},
    },
}

TEXTS = {
    "$schema": DRAFT, "$id": "urn:an-le-bench:judgment_texts", "title": "judgment_texts", "type": "object",
    "description": "text_clean của bản án; judgments[*].span là [start,end) ký tự trong text_clean này",
    "required": ["judgment_id", "text_clean", "text_sha256", "n_chars", "normalization", "source"], "additionalProperties": False,
    "properties": {"judgment_id": {"type": "string", "minLength": 3}, "text_clean": {"type": "string", "minLength": 1},
                   "text_sha256": {"type": "string"}, "n_chars": {"type": "integer", "minimum": 1},
                   "normalization": {"type": "object", "additionalProperties": True},
                   "source": {"type": "object", "additionalProperties": True}},
}

SOURCE_PROP = {
    "type": "object", "required": ["site", "case_id"], "additionalProperties": False,
    "description": "truy vết bản án về trang công bố gốc",
    "properties": {"site": {"type": "string"}, "case_id": {"type": "string"}, "url": {"type": ["string", "null"]},
                   "published": {"type": ["string", "null"]}, "listing_fields": {"type": "object", "additionalProperties": {"type": "string"}}},
}


def _patch_precedents(path: Path) -> bool:
    s = json.loads(path.read_text(encoding="utf-8")); pr = s["properties"]
    pr["quyet_dinh_cong_bo"]["required"] = ["ngay"]
    pr["source_judgment"]["required"] = ["so_hieu"]
    h = pr["holdings"]["items"]
    h["required"] = [r for r in h["required"] if r not in ("tinh_huong", "giai_phap_phap_ly")]
    h["properties"]["abstract"] = {"type": "string", "description": "khái quát nội dung án lệ nguyên văn khi dữ liệu không tách được tình huống / giải pháp"}
    pr["vi_tri_noi_dung"]["properties"]["note"] = {"type": "string"}
    path.write_text(json.dumps(s, ensure_ascii=False, indent=2), encoding="utf-8"); return True


CIT_EXTRA = {
    "method": {"type": "string", "enum": ["rule", "rule+llm", "llm", "rules_retrieval"], "description": "cách trích: luật / luật + LLM xác nhận / LLM / BM25 (không LLM)"},
    "confidence": {"type": "number", "minimum": 0, "maximum": 1},
    "evidence": {"type": "string", "description": "đoạn trích NGUYÊN VĂN trong bản án nơi nhắc án lệ (đã kiểm chứng)"},
    "resolution": {"type": "string", "enum": ["explicit", "retrieval_llm", "retrieval"], "description": "mã án lệ lấy từ số nêu rõ hay do chọn trong danh sách ứng viên"},
    "needs_review": {"type": "boolean"},
}


def _patch_judgments_v2(j: dict) -> dict:
    items = j["properties"]["citations_precedent"]["items"]
    items["properties"].update(CIT_EXTRA)
    return j


def apply(schemas_dir=None) -> list[str]:
    d = Path(schemas_dir) if schemas_dir else ROOT / "schemas"
    d.mkdir(parents=True, exist_ok=True); done = []
    for name, sch in (("anle_json", ANLE_JSON), ("judgment_texts", TEXTS)):
        (d / f"{name}.schema.json").write_text(json.dumps(sch, ensure_ascii=False, indent=2), encoding="utf-8"); done.append(name)
    old = d / "precedents_raw.schema.json"
    if old.exists(): old.unlink(); done.append("(đã xoá precedents_raw cũ)")
    jp = d / "judgments.schema.json"
    if jp.exists():
        j = json.loads(jp.read_text(encoding="utf-8"))
        j.setdefault("properties", {})["source"] = SOURCE_PROP
        _patch_judgments_v2(j)
        jp.write_text(json.dumps(j, ensure_ascii=False, indent=2), encoding="utf-8"); done.append("judgments(+source)")
    else:
        print("[WARN] chưa có judgments.schema.json — chạy build_schemas.py trước", file=sys.stderr)
    pp = d / "precedents.schema.json"
    if pp.exists(): _patch_precedents(pp); done.append("precedents(nới trường thiếu trong dữ liệu thô)")
    else: print("[WARN] chưa có precedents.schema.json — chạy build_schemas.py trước", file=sys.stderr)
    return done


if __name__ == "__main__":
    print("schemas_ext:", apply())
