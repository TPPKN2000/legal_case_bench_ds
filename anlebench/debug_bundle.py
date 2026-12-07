"""Gói chẩn đoán gọn (in ra ~6-8k ký tự + lưu outputs/debug_bundle.json) để gửi lại cho người hỗ trợ.
Trả lời các câu hỏi: bản ghi lỗi vì lý do gì? văn bản nạp có đúng dạng bản án không? bản án có thật sự nhắc 'án lệ' / nêu số không?
cổng khớp văn bản ở mức nào? detail.html có cấu trúc ra sao?"""
from __future__ import annotations
import random, re
from collections import Counter

from .common import read_jsonl, write_json
from .vnlegal import fold_same_len

_AL = re.compile(r"(\d{1,3})\s*/\s*(\d{4})\s*/\s*al\b")


def collect(P, source=None, n=300, seed=0, log=print) -> dict:
    out: dict = {}
    from . import pipeline
    out["version"] = {"rebuild_after_fix": hasattr(pipeline, "rebuild_after_fix"), "merge_rec": hasattr(__import__("anlebench.judgment_sources", fromlist=["x"]), "merge_rec")}
    ex = P.extracted
    out["files_extracted"] = {f.name: f.stat().st_size for f in sorted(ex.glob("*"))} if ex.exists() else {}
    out["shards"] = len(list((P.judg_dir / "shards").glob("part-*.jsonl")))
    errs = []
    for f in sorted((P.judg_dir / "shards").glob("part-*.jsonl")):
        errs += [r for r in read_jsonl(f) if "error" in r]
    c = Counter(re.sub(r"\d+", "N", e["error"])[:160] for e in errs)
    out["errors"] = {"n": len(errs), "reasons": c.most_common(6), "samples": [{"case_id": e["case_id"], "error": e["error"][:300]} for e in errs[:2]]}
    recs = list(read_jsonl(ex / "judgments.jsonl")) if (ex / "judgments.jsonl").exists() else []
    rnd = random.Random(seed); sample = rnd.sample(recs, min(n, len(recs)))
    err_ids = {e["case_id"] for e in errs}; by_id = {str(r["case_id"]): r for r in recs}
    out["error_cases"] = []
    for cid in list(err_ids)[:4]:
        r = by_id.get(str(cid))
        if r: out["error_cases"].append({"case_id": cid, "text_len": len(r.get("full_text") or ""), "text_source": r.get("text_source"), "date": r.get("judgment_date"), "court": r.get("court"),
                                         "number": r.get("judgment_number"), "field_keys": list((r.get("fields") or {}))[:12], "head": (r.get("full_text") or "")[:160].replace("\n", " ⏎ ")})
    heads = Counter(); has_al = has_tok = both = 0; portal_all = portal_any = with_portal = 0; examples = []
    for r in sample:
        t = r.get("full_text") or ""
        for ln in t.split("\n"):
            s = ln.strip().rstrip(":.")
            if 4 <= len(s) <= 80 and s.isupper() and not s.isdigit(): heads[s] += 1
        f = fold_same_len(t); toks = {f"AL-{int(a):02d}/{int(b)}" for a, b in _AL.findall(f)}
        word = "an le" in f
        has_al += word; has_tok += bool(toks)
        pid = set(r.get("portal_anle_ids") or [])
        if pid:
            with_portal += 1; portal_all += pid <= toks; portal_any += bool(pid & toks)
        if word and len(examples) < 8:
            for m in list(re.finditer(r"\ban le\b", f))[:2]:
                examples.append({"case_id": r["case_id"], "portal": sorted(pid), "ctx": re.sub(r"\s+", " ", t[max(0, m.start() - 110):m.end() + 130])})
    out["sample"] = {"n": len(sample), "text_mentions_an_le_word": has_al, "text_has_explicit_number": has_tok, "with_portal_ids": with_portal,
                     "portal_ids_all_in_text": portal_all, "portal_ids_any_in_text": portal_any}
    out["top_uppercase_lines"] = heads.most_common(30)
    out["an_le_contexts"] = examples[:8]
    try:
        from . import judgment_sources as js
        src = js.find_cases_source(P.inputs, source); d = js.discover(src); rd = js._Reader(d); cid = next(iter(sorted(d["cases"])))
        html = js.decode_bytes(rd.read(d["cases"][cid]["html"])); rd.close()
        s = js._soup(html)
        for t in s(js._DROP): t.decompose()
        lines = [re.sub(r"\s+", " ", l).strip() for l in s.get_text("\n").splitlines()]
        out["html_probe"] = {"case_id": cid, "lines_with_an_le": [l[:140] for l in lines if re.search(r"(?i)án lệ", l)][:10],
                             "label_like_lines": [l[:100] for l in lines if re.match(r"^[^:]{2,40}:\s*\S", l)][:14]}
    except Exception as e:
        out["html_probe"] = {"error": repr(e)[:200]}
    write_json(P.judg_dir.parent / "debug_bundle.json", out)
    log("=== DEBUG BUNDLE (copy phần dưới gửi lại) ===")
    import json
    log(json.dumps(out, ensure_ascii=False, indent=1)[:9000])
    return out
