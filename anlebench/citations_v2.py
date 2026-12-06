"""Giai đoạn trích dẫn án lệ bằng LLM (chạy tiếp được) + gộp vào judgments.jsonl.

  citations_llm   : duyệt các bản án đã xử lý ở giai đoạn cũ (outputs/judgments/shards/part-*.jsonl, KHÔNG bị sửa) →
                    outputs/judgments/llm_cache/part-*.jsonl (mỗi dòng = 1 bản án; khoá = judgment_id + text_sha256 + cfg_hash).
                    Bị ngắt (hết quota Colab, ngắt kết nối) → chạy lại: bản án đã có trong cache được bỏ qua.
  citations_merge : cache + kết quả theo luật → judgments.jsonl (mới), judgment_texts.jsonl, citations_flat.csv, review_queue.csv,
                    extraction_report(.json|_v2.json), precedents.jsonl (+ cited_by). Chạy lại bao nhiêu lần cũng cho cùng kết quả,
                    và PHẢI chạy lại sau mỗi lần judgments_process (vì finalize cũ ghi đè judgments.jsonl bằng kết quả theo luật).

Chế độ (cfg['mode']):  rules  = không LLM (số án lệ rõ ràng + BM25 gợi ý, CPU)
                       hybrid = LLM cho đoạn thuộc lời Hội đồng xét xử hoặc đoạn không nêu số; còn lại dùng luật   [mặc định]
                       llm    = LLM cho mọi đoạn có chữ 'án lệ'
"""
from __future__ import annotations
import csv, io, json, re, time
from collections import Counter, defaultdict
from pathlib import Path

from .common import ensure_dir, read_jsonl, append_jsonl, repair_jsonl, write_jsonl, write_json, atomic_write_bytes, now_iso, today_iso, sha1
from .citations import sentence_span, classify_usage
from .vnlegal import fold_same_len
from .llm_extract import (PROMPT_VERSION, find_windows, build_prompt, parse_mentions, verify_window, rules_mentions, LLM)
from .anle_retrieval import PrecedentIndex, num2year_from

DEFAULT_CFG = {"mode": "hybrid", "candidates_k": 4, "max_windows": 8, "max_chars": 1100, "min_confidence": 0.55, "max_new_tokens": 320,
               "rules_min_score": 6.0, "rules_margin": 1.3, "chunk": 6}


def cfg_hash(cfg: dict, llm_name: str | None) -> str:
    keys = ("mode", "candidates_k", "max_windows", "max_chars", "rules_min_score", "rules_margin")
    return sha1(json.dumps({**{k: cfg.get(k, DEFAULT_CFG.get(k)) for k in keys}, "llm": llm_name if cfg.get("mode", "hybrid") != "rules" else None,
                            "prompt": PROMPT_VERSION}, sort_keys=True))[:12]


def cache_dir(P) -> Path: return ensure_dir(P.judg_dir / "llm_cache")


def iter_base(P):
    """(judgment, text_rec) của các bản án đã xử lý theo luật — đọc thẳng từ shard (nguồn sự thật của giai đoạn cũ)."""
    for f in sorted((P.judg_dir / "shards").glob("part-*.jsonl")):
        for r in read_jsonl(f):
            if "error" in r: continue
            yield r["judgment"], r["text"]


def load_portal(P) -> dict[str, list[str]]:
    p = P.extracted / "portal_hints.jsonl"
    return {str(r["case_id"]): r.get("portal_anle_ids") or [] for r in read_jsonl(p)} if p.exists() else {}


def load_cache(P, key: str) -> dict[str, dict]:
    out = {}
    for f in sorted(cache_dir(P).glob("part-*.jsonl")):
        for r in read_jsonl(f):
            if r.get("cfg_hash") == key: out[r["judgment_id"]] = r
    return out


# ------------------------------------------------------------------ giai đoạn LLM
def _use_llm(win: dict, mode: str) -> bool:
    if mode == "llm": return True
    if mode == "hybrid": return win["court_section"] or not any(e.get("precedent_id") for e in win["explicit"])
    return False


def _rules_for_window(win: dict, index: PrecedentIndex, cfg: dict) -> list[dict]:
    ms = rules_mentions(win)
    if ms or not index or not len(index): return ms
    q = re.sub(r"(?i)án\s+lệ", " ", win["text"]); hits = index.search(q, k=2)
    if hits and hits[0][1] >= cfg["rules_min_score"] and (len(hits) == 1 or hits[0][1] >= cfg["rules_margin"] * hits[1][1]):
        usage, _ = classify_usage(win["text"]); usage = "not_applied" if usage == "considered_not_applied" else usage
        return [{"precedent_id": hits[0][0], "who": "court" if win["court_section"] else "other", "usage": usage, "similar_facts": None,
                 "evidence": None, "evidence_ok": False, "resolution": "retrieval", "confidence": 0.4, "flags": ["rules_retrieval", f"bm25={hits[0][1]}"]}]
    return []


def process_batch(items: list[tuple[dict, dict]], llm: LLM | None, index: PrecedentIndex, cfg: dict, portal: dict, key: str, model_name: str) -> list[dict]:
    """items: [(judgment, text_rec)] → danh sách bản ghi cache (cùng thứ tự). Gom MỌI prompt của lô vào các lần generate theo batch."""
    t0 = time.monotonic(); mode = cfg["mode"]; recs = []; jobs = []     # jobs: (rec_idx, win_idx, prompt)
    n2y = num2year_from(list(index.by_id.values())) if index else {}
    for j, t in items:
        wins = find_windows(t["text_clean"], j["sections"], n2y, cfg["max_windows"], cfg["max_chars"])
        pids = portal.get(str(j["source"]["case_id"]), [])
        rec = {"judgment_id": j["judgment_id"], "case_id": j["source"]["case_id"], "text_sha256": t["text_sha256"], "cfg_hash": key, "mode": mode,
               "model": model_name, "prompt_version": PROMPT_VERSION, "windows": [], "created_at": now_iso()}
        for wi, w in enumerate(wins):
            ex = [e["precedent_id"] for e in w["explicit"] if e.get("precedent_id")]
            cands = list(dict.fromkeys(ex + [p for p in pids if p in index.by_id] + [p for p, _ in index.search(re.sub(r"(?i)án\s+lệ", " ", w["text"]), cfg["candidates_k"])]))[:6]
            entry = {"span": w["span"], "section": w["section"], "section_type": w["section_type"], "paragraph": w["paragraph"], "court_section": w["court_section"],
                     "mention_spans": w["mention_spans"], "explicit": ex, "candidates": cands, "used": "rules", "raw": None, "mentions": [], "_win": w}
            rec["windows"].append(entry)
            if llm is not None and _use_llm(w, mode):
                jobs.append((len(recs), wi, build_prompt(w, [index.describe(c) for c in cands])))
        recs.append(rec)
    outs = llm.generate([p for _, _, p in jobs], cfg["max_new_tokens"]) if jobs else []
    parsed = [parse_mentions(o) for o in outs]
    redo = [k for k, p in enumerate(parsed) if p is None]
    if redo:     # thử lại 1 lần với nhắc nhở
        outs2 = llm.generate([jobs[k][2] + "\n\nLưu ý: lần trước bạn không trả về JSON hợp lệ. Chỉ trả JSON đúng định dạng." for k in redo], cfg["max_new_tokens"])
        for k, o in zip(redo, outs2): outs[k] = o; parsed[k] = parse_mentions(o)
    for (ri, wi, _), raw, pm in zip(jobs, outs, parsed):
        e = recs[ri]["windows"][wi]; w = e["_win"]; e["raw"] = (raw or "")[:1500]
        if pm is None:
            e["used"] = "rules_fallback"; e["mentions"] = _rules_for_window(w, index, cfg)
            for m in e["mentions"]: m["flags"] = list(m.get("flags", [])) + ["llm_parse_failed"]
        else:
            e["used"] = "llm"; e["mentions"] = verify_window(pm, w, set(e["candidates"]) | set(e["explicit"]))
    for rec in recs:
        for e in rec["windows"]:
            w = e.pop("_win")
            if e["used"] == "rules": e["mentions"] = _rules_for_window(w, index, cfg)
        rec["elapsed_s"] = round((time.monotonic() - t0) / max(len(recs), 1), 2); rec["n_llm_prompts"] = sum(1 for e in rec["windows"] if e["used"] != "rules")
    return recs


def stage_citations_llm(P, prog, cfg: dict | None = None, llm: LLM | None = None, index: PrecedentIndex | None = None,
                        time_budget_s=None, limit=None, log=print) -> dict:
    stage = "citations_llm"; cfg = {**DEFAULT_CFG, **(cfg or {})}
    if cfg["mode"] != "rules" and llm is None: raise ValueError("mode != 'rules' cần truyền llm (HFChatLLM/MockLLM)")
    if index is None:
        precs = list(read_jsonl(P.precedents))
        if not precs: raise FileNotFoundError(f"{P.precedents} trống — chạy giai đoạn anle_json trước")
        index = PrecedentIndex(precs)
    name = llm.name if (llm and cfg["mode"] != "rules") else "rules"; key = cfg_hash(cfg, name)
    cdir = cache_dir(P); [repair_jsonl(f) for f in cdir.glob("part-*.jsonl")]
    done = {(r["judgment_id"], r["text_sha256"]) for f in cdir.glob("part-*.jsonl") for r in read_jsonl(f) if r.get("cfg_hash") == key}
    base = list(iter_base(P)); total = len(base); portal = load_portal(P)
    todo = [(j, t) for j, t in base if (j["judgment_id"], t["text_sha256"]) not in done]
    prog.start(stage, total=total, done=total - len(todo), cfg_hash=key, mode=cfg["mode"], model=name)
    log(f"[citations_llm] chế độ={cfg['mode']} model={name} cfg_hash={key}: {total - len(todo)}/{total} đã có trong cache, còn {len(todo)}")
    t0 = time.monotonic(); n_new = 0; stopped = False; shard = len(list(cdir.glob("part-*.jsonl")))
    for i in range(0, len(todo), cfg["chunk"]):
        if limit and n_new >= limit: break
        if time_budget_s and time.monotonic() - t0 > time_budget_s: stopped = True; break
        chunk = todo[i:i + cfg["chunk"]]
        if limit: chunk = chunk[: limit - n_new]
        recs = process_batch(chunk, llm if cfg["mode"] != "rules" else None, index, cfg, portal, key, name)
        write_jsonl(cdir / f"part-{key}-{shard:05d}.jsonl", recs); shard += 1; n_new += len(recs)
        prog.update(stage, force=True, done=total - len(todo) + n_new, total=total)
        log(f"  [citations_llm] {total - len(todo) + n_new}/{total}  ({time.monotonic() - t0:.0f}s)")
    complete = (not stopped) and (not limit or total - len(todo) + n_new >= total) and (n_new >= len(todo))
    (prog.done(stage, done=total - len(todo) + n_new, total=total) if complete else
     prog.pause(stage, "hết ngân sách thời gian" if stopped else "đã đạt giới hạn thử", done=total - len(todo) + n_new, total=total))
    return {"cfg_hash": key, "n_total": total, "n_new": n_new, "n_cached_before": total - len(todo), "complete": complete}


# ------------------------------------------------------------------ gộp
def _citing_span(text: str, w: dict, evidence: str | None) -> list[int]:
    f = fold_same_len(text); a0, b0 = w["span"]; pos = None
    if evidence:
        needle = fold_same_len(evidence)[:40]
        k = f.find(needle, a0, b0) if needle.strip() else -1
        if k >= 0: pos = k
    cands = [pos] if pos is not None else [m[0] for m in w["mention_spans"]]
    for p in cands:
        a, b = sentence_span(text, p, p + 1)
        if re.search(r"án\s+lệ|/\s*AL\b", text[a:b], re.I): return [a, b]
    a, b = sentence_span(text, w["mention_spans"][0][0], w["mention_spans"][0][1]); return [a, b]


def merge_one(j: dict, t: dict, rec: dict, index: PrecedentIndex, cfg: dict, portal_ids: list[str]) -> tuple[dict, list[dict], list[dict]]:
    """→ (judgment mới, các dòng review, các dòng flat). Không sửa j gốc."""
    j = json.loads(json.dumps(j)); text = t["text_clean"]; review = []; flat = []
    ce = j["quality"]["citation_extraction"]
    items = [{**x, "method": "rule", "confidence": 0.9, "resolution": "explicit"} for x in j["citations_precedent"]]
    party = list(ce.get("party_or_other_mentions", [])); low, other = [], []; stats = Counter(); jid = j["judgment_id"]
    for w in rec["windows"]:
        for m in w["mentions"]:
            pid = m["precedent_id"]
            if not pid: stats["unresolved"] += 1; continue
            a, b = _citing_span(text, w, m.get("evidence")); sent = re.sub(r"\s+", " ", text[a:b])[:400]
            if "llm_parse_failed" in m.get("flags", []): review.append({"judgment_id": jid, "issue": "llm_parse_failed", "precedent_id": pid, "detail": "", "sentence": sent})
            if m["who"] in ("party", "prosecutor"):
                party.append({"precedent_id": pid, "section": w["section"], "span": [a, b], "who": m["who"], "method": rec["mode"]})
                if m.get("evidence_ok"):      # lời đương sự/VKS nằm trong phần nhận định: không tính là Hội đồng xét xử áp dụng
                    before = len(items)
                    items = [it for it in items if not (it["precedent_id"] == pid and it["citing_sentence_span"][0] < w["span"][1] and it["citing_sentence_span"][1] > w["span"][0])]
                    stats["demoted_to_party"] += before - len(items)
                flat.append({"judgment_id": jid, "precedent_id": pid, "voice": "other", "usage": m["usage"], "section": w["section"], "paragraph": w["paragraph"],
                             "span_start": a, "span_end": b, "sentence": sent, "method": rec["mode"], "confidence": m["confidence"], "resolution": m["resolution"], "who": m["who"]})
                continue
            if m["who"] == "other" or m["usage"] not in ("applied", "not_applied"):
                other.append({"precedent_id": pid, "usage": m["usage"], "who": m["who"], "span": [a, b]}); continue
            usage = {"applied": "applied", "not_applied": "considered_not_applied"}[m["usage"]]      # từ vựng của schema judgments
            if m["confidence"] < cfg["min_confidence"]:
                low.append({"precedent_id": pid, "confidence": m["confidence"], "flags": m.get("flags", []), "span": [a, b]})
                review.append({"judgment_id": jid, "issue": "low_confidence", "precedent_id": pid, "detail": f"conf={m['confidence']} {m.get('flags', [])}", "sentence": sent}); continue
            ex = next((it for it in items if it["precedent_id"] == pid and it["citing_sentence_span"][0] < w["span"][1] and it["citing_sentence_span"][1] > w["span"][0]), None)
            if ex:
                ex["method"] = "rule+llm" if rec["mode"] != "rules" else "rule"; ex["confidence"] = max(ex["confidence"], m["confidence"])
                if usage != ex["usage"] and m.get("evidence_ok") and rec["mode"] != "rules":
                    review.append({"judgment_id": jid, "issue": "usage_conflict", "precedent_id": pid, "detail": f"luật={ex['usage']} llm={usage}", "sentence": sent})
                    ex["usage"] = usage; ex["needs_review"] = True; stats["usage_changed"] += 1
                    if usage == "considered_not_applied": ex["reason_if_not_applied"] = sent
                    else: ex.pop("reason_if_not_applied", None)
                if m.get("similar_facts") and not ex.get("similar_facts"): ex["similar_facts"] = [m["similar_facts"]]
                if m.get("evidence"): ex["evidence"] = m["evidence"]
                stats["confirmed"] += 1; method = ex["method"]
            else:
                it = {"precedent_id": pid, "usage": usage, "paragraph": w["paragraph"], "citing_sentence_span": [a, b],
                      "similar_facts": [m["similar_facts"]] if m.get("similar_facts") else [], "matched_holding": index.best_holding(pid, (m.get("similar_facts") or "") + " " + sent) if index else None,
                      "method": "llm" if rec["mode"] != "rules" else "rules_retrieval", "confidence": m["confidence"], "resolution": m["resolution"]}
                if m.get("evidence"): it["evidence"] = m["evidence"]
                if usage == "considered_not_applied": it["reason_if_not_applied"] = sent
                if m["confidence"] < 0.8 or m.get("flags"): it["needs_review"] = True
                items.append(it); stats["added"] += 1; method = it["method"]
            flat.append({"judgment_id": jid, "precedent_id": pid, "voice": "court", "usage": usage, "section": w["section"], "paragraph": w["paragraph"],
                         "span_start": a, "span_end": b, "sentence": sent, "method": method, "confidence": m["confidence"], "resolution": m["resolution"], "who": "court"})
    seen, final = set(), []
    for it in items:
        k = (it["precedent_id"], it.get("paragraph"), it["usage"])
        if k in seen: continue
        seen.add(k); final.append(it)
    for it in final:
        for k in ("method", "confidence", "resolution", "evidence", "needs_review"):
            if it.get(k) is None: it.pop(k, None)
    final_ids = {it["precedent_id"] for it in final}
    miss = [p for p in portal_ids if p not in final_ids]
    if miss: review.append({"judgment_id": jid, "issue": "portal_missing", "precedent_id": ",".join(miss), "detail": "cổng ghi áp dụng nhưng chưa tìm thấy trong văn bản", "sentence": ""})
    usages = {c["usage"] for c in final}
    j["citations_precedent"] = final
    j["precedent_usage"] = "applied" if "applied" in usages else ("considered_not_applied" if usages else "none")
    j["role_in_benchmark"] = "provenance_only" if final else "non_citing_reference"
    j["entities"] = [e for e in j["entities"] if e["type"] != "PRECEDENT_NO"] + [
        {"type": "PRECEDENT_NO", "text": c["precedent_id"], "norm": c["precedent_id"], "span": c["citing_sentence_span"]} for c in final]
    ce["party_or_other_mentions"] = party; ce["n_court_voice"] = len(final); ce["zero_court_voice_citation"] = len(final) == 0
    ce["llm"] = {"mode": rec["mode"], "model": rec["model"], "cfg_hash": rec["cfg_hash"], "n_windows": len(rec["windows"]), "stats": dict(stats),
                 "low_confidence": low, "other_mentions": other, "portal_ids": portal_ids, "portal_missing": miss}
    j["curation"] = {**j["curation"], "by": f"rule_based_pipeline+{rec['mode']}:{rec['model']}", "date": today_iso(),
                     "note": "Trích dẫn án lệ: luật + LLM nhỏ có kiểm chứng (mã án lệ chỉ lấy từ danh sách ứng viên/số nêu rõ; 'evidence' phải có nguyên văn trong bản án). "
                             "Mục needs_review và review_queue.csv cần người kiểm tra. 'applied' chỉ tính lời Hội đồng xét xử."}
    return j, review, flat


def _report(J, E, extra):
    by_prec = Counter(c["precedent_id"] for j in J for c in j["citations_precedent"])
    ce = lambda j: j["quality"]["citation_extraction"]
    rep = {"generated_at": now_iso(), "n_judgments": len(J), "n_errors": len(E), "precedent_usage": dict(Counter(j["precedent_usage"] for j in J)),
           "with_court_voice_precedent_citation": sum(1 for j in J if j["citations_precedent"]),
           "n_zero_mentions": sum(1 for j in J if ce(j)["zero_precedent_mentions"]), "n_no_court_voice_citation": sum(1 for j in J if ce(j)["zero_court_voice_citation"]),
           "unresolved_precedent_mentions": sum(len(ce(j)["unresolved_precedent_mentions"]) for j in J), "unresolved_law_refs": sum(ce(j)["unresolved_law_refs"] for j in J),
           "mentions_outside_court_voice": sum(len(ce(j)["party_or_other_mentions"]) for j in J),
           "segmentation": {k: sum(1 for j in J if j["quality"]["segmentation"][k]) for k in ("has_facts", "has_reasoning", "has_decision")},
           "top_precedents": by_prec.most_common(25), "n_distinct_precedents_cited": len(by_prec), "law_citations_total": sum(len(j["citations_law"]) for j in J),
           "errors_sample": E[:20], **extra}
    return rep


def stage_citations_merge(P, prog, cfg: dict | None = None, llm_name: str | None = None, log=print) -> dict:
    stage = "citations_merge"; cfg = {**DEFAULT_CFG, **(cfg or {})}; prog.start(stage)
    key = cfg_hash(cfg, llm_name if cfg["mode"] != "rules" else None); cache = load_cache(P, key)
    precs = list(read_jsonl(P.precedents)); index = PrecedentIndex(precs); portal = load_portal(P)
    J, T, flat, review, E = [], [], [], [], []; n_cached = 0; methods = Counter(); rule_ids = 0
    for f in sorted((P.judg_dir / "shards").glob("part-*.jsonl")):
        for r in read_jsonl(f):
            if "error" in r: E.append({"case_id": r["case_id"], "error": r["error"]}); continue
            j, t = r["judgment"], r["text"]; rec = cache.get(j["judgment_id"]); rule_ids += len(j["citations_precedent"])
            for c in j["citations_precedent"]:   # dòng flat theo luật của giai đoạn cũ
                pass
            if rec and rec["text_sha256"] == t["text_sha256"]:
                j2, rv, fl = merge_one(j, t, rec, index, cfg, portal.get(str(j["source"]["case_id"]), [])); n_cached += 1
            else:
                j2, rv, fl = j, [], []
            for c in j2["citations_precedent"]: methods[c.get("method", "rule")] += 1
            J.append(j2); T.append(t); flat += fl; review += rv
    write_jsonl(P.judg_dir / "judgments.jsonl", J); write_jsonl(P.judg_dir / "judgment_texts.jsonl", T); write_jsonl(P.judg_dir / "judgments_errors.jsonl", E)
    cols = ["judgment_id", "case_id", "url", "precedent_id", "voice", "usage", "section", "paragraph", "span_start", "span_end", "sentence", "method", "confidence", "resolution", "who"]
    meta = {j["judgment_id"]: j["source"] for j in J}
    buf = io.StringIO(newline=""); w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore"); w.writeheader()
    for r in flat: w.writerow({**r, "case_id": meta[r["judgment_id"]]["case_id"], "url": meta[r["judgment_id"]].get("url")})
    atomic_write_bytes(P.judg_dir / "citations_flat.csv", ("\ufeff" + buf.getvalue()).encode("utf-8"))
    rcols = ["judgment_id", "issue", "precedent_id", "detail", "sentence"]; buf = io.StringIO(newline=""); w = csv.DictWriter(buf, fieldnames=rcols); w.writeheader(); w.writerows(review)
    atomic_write_bytes(P.judg_dir / "review_queue.csv", ("\ufeff" + buf.getvalue()).encode("utf-8"))
    # cited_by (chỉ 'applied'), idempotent: ghi đè trường theo kết quả hiện tại
    cb = defaultdict(list)
    for j in J:
        for c in j["citations_precedent"]:
            if c["usage"] == "applied": cb[c["precedent_id"]].append(j["judgment_id"])
    for p in precs: p["cited_by"] = sorted(set(cb.get(p["precedent_id"], [])))
    write_jsonl(P.precedents, precs); write_json(P.prec_dir / "precedents.json", precs, indent=1)
    # đối chiếu với nhãn của cổng
    pm = {j["judgment_id"]: portal.get(str(j["source"]["case_id"]), []) for j in J}; with_p = [k for k, v in pm.items() if v]
    cites = {j["judgment_id"]: {c["precedent_id"] for c in j["citations_precedent"]} for j in J}
    hit = sum(1 for k in with_p if set(pm[k]) <= cites[k]); issues = Counter(r["issue"] for r in review)
    extra = {"cfg_hash": key, "n_with_llm_cache": n_cached, "n_without_llm_cache": len(J) - n_cached, "citation_methods": dict(methods),
             "n_rule_based_citations_before": rule_ids, "n_final_citations": sum(methods.values()), "review_issues": dict(issues),
             "portal": {"n_judgments_with_portal_ids": len(with_p), "all_portal_ids_found": hit, "recall_vs_portal": round(hit / len(with_p), 3) if with_p else None},
             "n_precedents_with_cited_by": sum(1 for p in precs if p["cited_by"])}
    rep = _report(J, E, extra); write_json(P.judg_dir / "extraction_report.json", rep); write_json(P.judg_dir / "extraction_report_v2.json", rep)
    prog.done(stage, n_ok=len(J), errors=len(E), n_review=len(review), n_with_llm=n_cached)
    log(f"[citations_merge] {len(J)} bản án ({n_cached} có kết quả LLM/cache); trích dẫn {rule_ids} (luật) → {sum(methods.values())} (cuối); review {len(review)}")
    return rep
