"""Các GIAI ĐOẠN của pipeline (gọi từ notebook hoặc CLI). Mọi dữ liệu nằm dưới DRIVE_ROOT; PROGRESS ghi tiến độ.

    DRIVE_ROOT/
      PROGRESS                         # JSON tiến trình (đọc/ghi bởi anlebench.progress.Progress)
      inputs/                          # bạn đặt vào, CÙNG THƯ MỤC: zip bản án (anle_judgments.zip) + zip/thư mục án lệ NN_YYYY.json
      work/judgments_extracted/        # listing.csv + judgments.jsonl giải nén từ zip bản án
      outputs/precedents/              # anle_json_raw.jsonl, anle_json_report.json, precedents.jsonl|.json, precedents_incomplete.jsonl
      outputs/judgments/               # shards/, judgments.jsonl, judgment_texts.jsonl, citations_flat.csv, extraction_report.json
      outputs/validation_report.json
"""
from __future__ import annotations
import json
from dataclasses import dataclass
from pathlib import Path

from .common import ensure_dir, read_jsonl, write_json, write_jsonl
from .progress import Progress
from . import anle_json, judgment_ingest, validate_outputs, schemas_ext, judgment_sources, citations_v2

STAGES = ["setup", "schemas", "anle_json", "judgments_unzip", "judgments_ingest", "judgments_process", "citations_llm", "citations_merge", "validate"]


@dataclass
class Paths:
    root: Path
    @property
    def progress(self): return self.root / "PROGRESS"
    @property
    def inputs(self): return ensure_dir(self.root / "inputs")
    @property
    def extracted(self): return ensure_dir(self.root / "work" / "judgments_extracted")
    @property
    def prec_dir(self): return ensure_dir(self.root / "outputs" / "precedents")
    @property
    def judg_dir(self): return ensure_dir(self.root / "outputs" / "judgments")
    @property
    def raw(self): return self.prec_dir / "anle_json_raw.jsonl"
    @property
    def precedents(self): return self.prec_dir / "precedents.jsonl"


def make_paths(drive_root) -> Paths:
    p = Paths(Path(drive_root)); [getattr(p, a) for a in ("inputs", "extracted", "prec_dir", "judg_dir")]
    return p


# ---------------------------------------------------------------- schemas
def stage_schemas(repo_dir, P: Paths, prog: Progress, log=print):
    import subprocess, sys
    repo_dir = Path(repo_dir)
    prog.start("schemas")
    subprocess.run([sys.executable, "build_schemas.py"], cwd=repo_dir, check=True, capture_output=True)
    done = schemas_ext.apply(repo_dir / "schemas")
    prog.done("schemas", built=done); log("schemas OK:", done)


# ---------------------------------------------------------------- án lệ (NN_YYYY.json)
def stage_anle_json(P: Paths, prog: Progress, repo_dir=None, source=None, log=print) -> dict:
    """Đọc các file NN_YYYY.json (zip / thư mục trong inputs/) → anle_json_raw.jsonl + precedents.jsonl (+ báo cáo, danh sách thiếu)."""
    stage = "anle_json"; prog.start(stage)
    try:
        src = anle_json.find_source(P.inputs, source)
    except FileNotFoundError as e:
        prog.pause(stage, str(e)[:300]); raise
    items, load_errors = anle_json.load_records(src)
    write_jsonl(P.raw, items)
    raw_errors = []
    sp = Path(repo_dir) / "schemas" / "anle_json.schema.json" if repo_dir else None
    if sp and sp.exists():
        from jsonschema import Draft202012Validator
        v = Draft202012Validator(json.loads(sp.read_text(encoding="utf-8")))
        for it in items:
            for e in v.iter_errors(it["record"]):
                raw_errors.append(f"{it['file']} /{'/'.join(map(str, e.absolute_path))}: {e.message[:140]}")
    else:
        log("[anle_json] (bỏ qua kiểm schema thô: chưa dựng schemas/anle_json.schema.json)")
    rep = anle_json.build_precedents(items, P.precedents, P.prec_dir / "precedents_incomplete.jsonl", P.prec_dir / "anle_json_report.json")
    rep.update(source={"kind": src["kind"], "path": str(src["path"])}, load_errors=load_errors, raw_schema_errors=raw_errors[:50], n_raw_schema_errors=len(raw_errors))
    write_json(P.prec_dir / "anle_json_report.json", rep)
    write_json(P.prec_dir / "precedents.json", list(read_jsonl(P.precedents)), indent=1)
    bad = rep["n_incomplete"] + len(load_errors)
    prog.done(stage, n_ok=rep["n_precedents"], errors=bad, n_missing=len(rep["coverage"]["missing_numbers"]), source=str(src["path"]))
    log(f"[anle_json] nguồn {src['kind']}: {src['path']} → {rep['n_precedents']} án lệ ({rep['n_incomplete']} thiếu trường bắt buộc, "
        f"{len(load_errors)} file lỗi, {rep['n_duplicates']} trùng id); bao phủ {rep['coverage']['n_precedents']}/{rep['coverage']['expected']}")
    return rep


# ---------------------------------------------------------------- bản án
def find_judgment_zip(P: Paths, explicit=None) -> Path:
    cands = [Path(explicit)] if explicit else sorted(P.inputs.glob("*.zip"))
    for c in cands:
        if c.exists():
            try:
                info = judgment_ingest.inspect_zip(c)
                if info["jsonl"] or info["n_full_text"]:
                    return c
            except Exception:
                continue
    raise FileNotFoundError(f"Không thấy zip bản án (có judgments.jsonl hoặc details/*/full_text.txt) trong {P.inputs}. "
                            f"Đặt anle_judgments.zip vào thư mục đó hoặc truyền đường dẫn.")


def stage_judgments_unzip(P: Paths, prog: Progress, zip_path=None, log=print) -> dict:
    stage = "judgments_unzip"; prog.start(stage)
    z = find_judgment_zip(P, zip_path)
    info = judgment_ingest.inspect_zip(z); log("[zip]", z.name, info)
    out = judgment_ingest.extract_zip_inputs(z, P.extracted, log=log)
    n = sum(1 for _ in read_jsonl(out["jsonl"]))
    prog.done(stage, n_ok=n, zip=z.name, zip_info=info, extracted=out); log(f"[zip] {n} bản án trong judgments.jsonl")
    return out


def stage_judgments_process(P: Paths, prog: Progress, batch=200, time_budget_s=None, limit=None, log=print) -> dict:
    stage = "judgments_process"
    src = P.extracted / "judgments.jsonl"
    if not src.exists(): raise FileNotFoundError(f"{src} chưa có — chạy judgments_unzip trước")
    n2y = judgment_ingest.load_num2year(P.precedents)
    log(f"[judgments] bảng số→năm án lệ: {len(n2y)} mục")
    res = judgment_ingest.process_all(read_jsonl(src), P.judg_dir, num2year=n2y, progress=prog, stage=stage, batch=batch,
                                      time_budget_s=time_budget_s, limit=limit, log=log)
    rep = judgment_ingest.finalize(P.judg_dir, P.judg_dir / "extraction_report.json")   # luôn gộp phần đã xong để có output dùng được
    prog.update(stage, force=True, n_ok=rep["n_judgments"], errors=rep["n_errors"])
    log(f"[judgments] gộp: {rep['n_judgments']} bản án, {rep['with_court_voice_precedent_citation']} có trích dẫn án lệ (lời HĐXX), {rep['n_zero_mentions']} không thấy 'án lệ' trong văn bản")
    return {**res, "report": rep}


def stage_validate(P: Paths, prog: Progress, repo_dir, log=print) -> dict:
    stage = "validate"; prog.start(stage)
    rep = validate_outputs.validate_outputs({"precedents": P.precedents, "judgments": P.judg_dir / "judgments.jsonl",
                                             "judgment_texts": P.judg_dir / "judgment_texts.jsonl"}, Path(repo_dir) / "schemas")
    write_json(P.root / "outputs" / "validation_report.json", rep)
    bad = {k: v.get("n_errors", 0) for k, v in rep["files"].items() if v.get("n_errors")}
    (prog.done if rep["ok"] else prog.fail)(stage, **({"n_ok": sum(v.get("n", 0) for v in rep["files"].values())} if rep["ok"] else {"error": f"schema errors: {bad}; cross: {rep['cross']['errors'][:3]}"}))
    log("[validate] OK" if rep["ok"] else f"[validate] LỖI {bad} {rep['cross']['errors'][:3]}")
    return rep


# ---------------------------------------------------------------- v2: nạp 3 dạng (detail.html / full_text.txt / judgment_N.pdf)
def stage_judgments_ingest(P: Paths, prog: Progress, source=None, pdf_mode="fallback", ocr=False, time_budget_s=None, limit=None, log=print, good_score=0.7) -> dict:
    """Thay cho judgments_unzip khi bản án ở dạng thư mục vụ án (details/<case_id>/...). Ghi work/judgments_extracted/judgments.jsonl
    cùng định dạng cũ → judgments_process chạy tiếp bình thường. Chạy lại để tiếp tục (ingest_v2.jsonl được ghi nối tiếp)."""
    try:
        src = judgment_sources.find_cases_source(P.inputs, source)
    except FileNotFoundError as e:
        prog.pause("judgments_ingest", str(e)[:300]); raise
    rep = judgment_sources.ingest(src, P.extracted, pdf_mode=pdf_mode, ocr=ocr, time_budget_s=time_budget_s, limit=limit, progress=prog, log=log, good_score=good_score)
    log(f"[ingest] {rep['n_ingested']}/{rep['n_cases_in_source']} vụ; nguồn văn bản {rep['text_source']}; không có văn bản: {rep['no_text']}; "
        f"nhãn cổng 'áp dụng án lệ' đọc được: {rep['portal_applied']}")
    return rep


def reset_judgment_shards(P: Paths, prog: Progress, log=print) -> str:
    """Đưa shard xử lý bản án (và cache LLM) sang thư mục sao lưu để xử lý lại từ đầu (vd sau khi đổi nguồn văn bản)."""
    import time
    tag = time.strftime("%Y%m%d_%H%M%S"); dst = ensure_dir(P.judg_dir / f"backup_{tag}")
    for name in ("shards", "llm_cache"):
        d = P.judg_dir / name
        if d.exists(): d.rename(dst / name)
    for st in ("judgments_process", "citations_llm", "citations_merge"): prog.reset(st)
    log("đã chuyển sang", dst); return str(dst)


def stage_citations_llm(P: Paths, prog: Progress, cfg=None, llm=None, time_budget_s=None, limit=None, log=print) -> dict:
    return citations_v2.stage_citations_llm(P, prog, cfg=cfg, llm=llm, time_budget_s=time_budget_s, limit=limit, log=log)


def stage_citations_merge(P: Paths, prog: Progress, cfg=None, llm_name=None, log=print) -> dict:
    return citations_v2.stage_citations_merge(P, prog, cfg=cfg, llm_name=llm_name, log=log)
