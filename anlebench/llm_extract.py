"""Trích dẫn án lệ trong bản án bằng LLM nhỏ (Colab T4) + kiểm chứng chống bịa.

Luồng cho mỗi bản án (text_clean đã có từ giai đoạn cũ):
  find_windows   → các 'cửa sổ' quanh mọi chỗ nhắc 'án lệ' (kể cả 'AL 08/2016', '08/2016/AL'), kèm vị trí mục/đoạn
  build_prompt   → đoạn văn + DANH SÁCH ỨNG VIÊN (BM25 + số rõ ràng trong đoạn + gợi ý của cổng) → LLM trả JSON
  verify_window  → chỉ chấp nhận: (a) án lệ nằm trong danh sách ứng viên/được nêu số rõ ràng; (b) 'evidence' phải là đoạn
                   trích NGUYÊN VĂN có trong cửa sổ. Không đạt → hạ độ tin cậy / bỏ, không bao giờ tự thêm án lệ.
LLM chỉ quyết định: ai nói (Hội đồng xét xử hay đương sự/VKS), dùng như thế nào (áp dụng / không áp dụng / đề nghị) và
(khi bản án không nêu số) chọn trong danh sách ứng viên. Mã án lệ không bao giờ do LLM tự sinh.
"""
from __future__ import annotations
import bisect, gc, json, re
from .citations import _SENT_B, extract_precedent_mentions, classify_usage
from .judgment_ingest import locate, COURT_VOICE
from .vnlegal import fold, fold_same_len, precedent_id

PROMPT_VERSION = "v2.1"
SYSTEM = ("Bạn là trợ lý pháp lý chỉ làm nhiệm vụ trích xuất thông tin từ bản án Việt Nam. Chỉ dùng thông tin có trong ĐOẠN VĂN. "
          "Không suy đoán, không dùng kiến thức bên ngoài. Chỉ trả về JSON hợp lệ, không giải thích.")

MODEL_PRESETS = {                       # (model_id, load_in_4bit, batch_size) — ước lượng cho T4 16 GB; chưa đo trên dữ liệu của bạn
    "fast": ("Qwen/Qwen2.5-1.5B-Instruct", False, 12),
    "balanced": ("Qwen/Qwen2.5-3B-Instruct", False, 6),
    "quality": ("Qwen/Qwen2.5-7B-Instruct", True, 4),
}

_AL_WORD = re.compile(r"\ban le\b(?!\s*phi)")
_AL_TOKEN = re.compile(r"\b\d{1,3}\s*/\s*\d{4}\s*/\s*al\b|\bal\s*(?:so\s*)?\d{1,3}\s*/\s*\d{4}\b")


# ------------------------------------------------------------------ cửa sổ
def _sentences(text: str) -> list[tuple[int, int]]:
    bounds = [0]; spans = []
    for m in _SENT_B.finditer(text):
        spans.append((bounds[-1], m.start())); bounds.append(m.end())
    spans.append((bounds[-1], len(text)))
    return [(a, b) for a, b in spans if b > a]


def find_windows(text: str, sections: list[dict], num2year: dict | None = None, max_windows: int = 8, max_chars: int = 1100) -> list[dict]:
    f = fold_same_len(text)
    hits = [(m.start(), m.end()) for m in _AL_WORD.finditer(f)] + [(m.start(), m.end()) for m in _AL_TOKEN.finditer(f)]
    if not hits: return []
    hits.sort(); sents = _sentences(text); starts = [a for a, _ in sents]
    def sid(pos): return max(0, bisect.bisect_right(starts, pos) - 1)
    groups: list[list[int]] = []
    for a, _ in hits:
        i = sid(a)
        if groups and i - groups[-1][-1] <= 1: groups[-1].append(i)
        else: groups.append([i])
    explicit_all = extract_precedent_mentions(text, num2year)
    out = []
    for g in groups:
        lo, hi = max(0, g[0] - 1), min(len(sents) - 1, g[-1] + 1)
        while hi > lo and sents[hi][1] - sents[lo][0] > max_chars:      # cắt bớt câu ở hai đầu, giữ câu chứa nhắc
            if lo < g[0]: lo += 1
            elif hi > g[-1]: hi -= 1
            else: break
        a, b = sents[lo][0], sents[hi][1]
        if b - a > max_chars * 1.5: b = min(b, a + int(max_chars * 1.5))
        ms = [[x, y] for x, y in hits if a <= x < b]
        if not ms: continue
        s_id, s_type, para = locate(ms[0][0], sections)
        out.append({"span": [a, b], "text": text[a:b], "section": s_id, "section_type": s_type, "paragraph": para,
                    "mention_spans": ms, "court_section": s_type in COURT_VOICE,
                    "explicit": [e for e in explicit_all if a <= e["span"][0] < b]})
    out.sort(key=lambda w: (not w["court_section"], w["span"][0]))
    return out[:max_windows]


# ------------------------------------------------------------------ prompt
_SEC_LABEL = {"court_reasoning": "phần NHẬN ĐỊNH của Tòa án", "decision": "phần QUYẾT ĐỊNH", "header": "phần đầu bản án", "other": "phần nội dung vụ án / lời trình bày"}


def build_prompt(win: dict, cand_desc: list[str]) -> str:
    ex = [e["precedent_id"] for e in win["explicit"] if e.get("precedent_id")]
    hint = f"\nSố án lệ nêu rõ trong đoạn văn (đã phát hiện bằng quy tắc): {', '.join(dict.fromkeys(ex))}." if ex else ""
    cands = "\n".join(f"- {d}" for d in cand_desc) or "- (không có ứng viên)"
    return (f"ĐOẠN VĂN (vị trí: {_SEC_LABEL.get(win['section_type'], 'khác')}):\n\"\"\"\n{win['text']}\n\"\"\"\n\n"
            f"DANH SÁCH ÁN LỆ ỨNG VIÊN (chỉ được chọn mã trong danh sách này):\n{cands}{hint}\n\n"
            "Nhiệm vụ: liệt kê MỌI chỗ trong đoạn văn nhắc đến án lệ. Với mỗi chỗ, trả về một đối tượng:\n"
            "- \"precedent\": mã dạng AL-NN/YYYY, chọn từ danh sách ứng viên; null nếu đoạn văn không đủ cơ sở để biết là án lệ nào.\n"
            "- \"who\": ai nhắc/áp dụng án lệ: \"court\" (Hội đồng xét xử/Toà án/Thẩm phán), \"party\" (nguyên đơn, bị đơn, đương sự, luật sư), \"prosecutor\" (Viện kiểm sát), \"other\".\n"
            "- \"usage\": \"applied\" (Toà án dùng án lệ để giải quyết vụ án), \"not_applied\" (Toà nêu rõ không áp dụng được), \"requested\" (đương sự/VKS đề nghị hoặc viện dẫn), \"other\".\n"
            "- \"similar_facts\": tối đa 30 từ nêu tình tiết mà đoạn văn cho là tương tự án lệ; null nếu không có.\n"
            "- \"evidence\": trích NGUYÊN VĂN (không sửa chữ) tối đa 25 từ từ đoạn văn, nơi nhắc đến án lệ.\n"
            "Nếu không có chỗ nào nhắc án lệ, trả về {\"mentions\": []}.\n"
            "Chỉ trả JSON dạng: {\"mentions\": [{\"precedent\": ..., \"who\": ..., \"usage\": ..., \"similar_facts\": ..., \"evidence\": ...}]}")


# ------------------------------------------------------------------ phân tích + kiểm chứng
def extract_json_obj(raw: str):
    t = re.sub(r"```(?:json)?", "", raw or "").strip()
    a, b = t.find("{"), t.rfind("}")
    if a == -1 or b <= a:
        a, b = t.find("["), t.rfind("]")
        if a == -1 or b <= a: return None
    s = t[a:b + 1]
    for cand in (s, re.sub(r",\s*([}\]])", r"\1", s)):
        try: return json.loads(cand)
        except json.JSONDecodeError: continue
    return None


def parse_mentions(raw: str):
    """→ list[dict] hoặc None nếu không phân tích được (None ≠ danh sách rỗng)."""
    obj = extract_json_obj(raw)
    if obj is None: return None
    ms = obj.get("mentions") if isinstance(obj, dict) else obj
    return [m for m in ms if isinstance(m, dict)] if isinstance(ms, list) else None


_WHO = (("court", ("court", "toa", "hoi dong", "hdxx", "tham phan")), ("prosecutor", ("prosecutor", "vks", "kiem sat")),
        ("party", ("party", "nguyen don", "bi don", "duong su", "luat su", "nguoi")))
_USAGE = (("not_applied", ("not_applied", "khong ap dung", "not applied")), ("applied", ("applied", "ap dung")), ("requested", ("requested", "de nghi", "vien dan")))


def _norm_enum(v, table, default="other"):
    f = fold(str(v or ""))
    for name, keys in table:
        if any(k in f for k in keys): return name
    return default


def norm_pid(v) -> str | None:
    if not v: return None
    m = re.search(r"(\d{1,3})\s*/\s*(\d{4})", str(v))
    return precedent_id(int(m.group(1)), int(m.group(2))) if m and 2015 <= int(m.group(2)) <= 2100 else None


def _squash(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", " ", fold(s))).strip()


def verify_window(mentions: list[dict], win: dict, allowed: set[str]) -> list[dict]:
    """Lọc/chuẩn hoá mention do LLM trả về. allowed = ứng viên ∪ số nêu rõ trong đoạn."""
    explicit = {e["precedent_id"] for e in win["explicit"] if e.get("precedent_id")}
    wsq = _squash(win["text"]); out, seen = [], set()
    for m in mentions:
        pid = norm_pid(m.get("precedent")); flags = []
        if pid and pid not in allowed: flags.append("pid_not_in_candidates"); pid = None
        ev = str(m.get("evidence") or "").strip(); esq = _squash(ev)
        ev_ok = len(esq) >= 8 and esq in wsq
        if not ev_ok: flags.append("evidence_not_verbatim")
        res = "explicit" if pid in explicit else ("retrieval_llm" if pid else None)
        conf = {("explicit", True): 0.95, ("explicit", False): 0.85, ("retrieval_llm", True): 0.6, ("retrieval_llm", False): 0.35}.get((res, ev_ok), 0.0)
        sf = m.get("similar_facts"); sf = re.sub(r"\s+", " ", str(sf)).strip()[:300] if sf and str(sf).lower() not in ("null", "none") else None
        item = {"precedent_id": pid, "who": _norm_enum(m.get("who"), _WHO), "usage": _norm_enum(m.get("usage"), _USAGE), "similar_facts": sf,
                "evidence": ev[:300] if ev_ok else None, "evidence_ok": ev_ok, "resolution": res, "confidence": conf, "flags": flags}
        key = (item["precedent_id"], item["who"], item["usage"])
        if key in seen: continue
        seen.add(key); out.append(item)
    return out


def rules_mentions(win: dict) -> list[dict]:
    """Chế độ không LLM: số án lệ nêu rõ + câu chứa nó; who suy từ mục; usage theo mẫu phủ định."""
    out = []; f = fold(win["text"])
    for e in win["explicit"]:
        if not e.get("precedent_id"): continue
        a = max(win["span"][0], e["span"][0] - 120) - win["span"][0]; b = min(len(win["text"]), e["span"][1] - win["span"][0] + 120)
        usage, _ = classify_usage(win["text"]); usage = "not_applied" if usage == "considered_not_applied" else usage      # từ vựng của LLM
        who = "court" if win["court_section"] else "other"
        if re.search(r"(?i)(nguyên đơn|bị đơn|đương sự|luật sư|người bảo vệ|người có quyền lợi)[^.;]{0,80}(đề nghị|yêu cầu|viện dẫn|cho rằng)", win["text"]): who, usage = "party", "requested"
        out.append({"precedent_id": e["precedent_id"], "who": who, "usage": usage, "similar_facts": None, "evidence": win["text"][a:b].strip(),
                    "evidence_ok": True, "resolution": "explicit", "confidence": 0.8, "flags": ["rules_only"]})
    return out


# ------------------------------------------------------------------ backends
class LLM:
    name = "llm"
    def generate(self, prompts: list[str], max_new_tokens: int = 320) -> list[str]: raise NotImplementedError
    def close(self): pass


class HFChatLLM(LLM):
    """transformers + (tuỳ chọn) bitsandbytes 4-bit; greedy; batch theo độ dài; tự giảm batch khi hết VRAM."""
    def __init__(self, model_id: str, load_in_4bit: bool = False, batch_size: int = 6, max_input_tokens: int = 2200, dtype: str = "float16"):
        import torch
        from transformers import AutoModelForCausalLM, AutoTokenizer
        self.name = f"hf:{model_id}{'-4bit' if load_in_4bit else ''}"; self.bs, self.max_in = batch_size, max_input_tokens
        self.tok = AutoTokenizer.from_pretrained(model_id); self.tok.padding_side = "left"
        if self.tok.pad_token is None: self.tok.pad_token = self.tok.eos_token
        kw = {"device_map": "auto"}
        if load_in_4bit:
            from transformers import BitsAndBytesConfig
            kw["quantization_config"] = BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_compute_dtype=torch.float16, bnb_4bit_quant_type="nf4")
        else:
            kw["dtype"] = getattr(torch, dtype)
        try: self.model = AutoModelForCausalLM.from_pretrained(model_id, **kw).eval()
        except TypeError:       # transformers cũ chưa nhận 'dtype'
            kw["torch_dtype"] = kw.pop("dtype", torch.float16); self.model = AutoModelForCausalLM.from_pretrained(model_id, **kw).eval()
        self.torch = torch

    def _chat(self, user: str) -> str:
        return self.tok.apply_chat_template([{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}], tokenize=False, add_generation_prompt=True)

    def _run(self, texts: list[str], max_new_tokens: int) -> list[str]:
        t = self.torch
        enc = self.tok(texts, return_tensors="pt", padding=True, truncation=True, max_length=self.max_in).to(self.model.device)
        with t.inference_mode():
            out = self.model.generate(**enc, max_new_tokens=max_new_tokens, do_sample=False, pad_token_id=self.tok.pad_token_id)
        return [self.tok.decode(o[enc["input_ids"].shape[1]:], skip_special_tokens=True).strip() for o in out]

    def generate(self, prompts, max_new_tokens=320):
        texts = [self._chat(p) for p in prompts]; order = sorted(range(len(texts)), key=lambda i: -len(texts[i])); res = [None] * len(texts); i = 0; bs = self.bs
        while i < len(order):
            idx = order[i:i + bs]
            try:
                outs = self._run([texts[j] for j in idx], max_new_tokens)
            except self.torch.cuda.OutOfMemoryError:
                self.torch.cuda.empty_cache(); gc.collect()
                if bs == 1: raise
                bs = max(1, bs // 2); continue
            for j, o in zip(idx, outs): res[j] = o
            i += len(idx)
        return res

    def close(self):
        try:
            del self.model; del self.tok
        except AttributeError: pass
        gc.collect()
        try: self.torch.cuda.empty_cache()
        except Exception: pass


class MockLLM(LLM):
    """'LLM' giả xác định, dựa trên luật — để thử toàn bộ luồng (cache, resume, kiểm chứng) không cần GPU."""
    name = "mock"
    def __init__(self): self.calls = 0
    def _one(self, prompt: str) -> str:
        win = prompt.split('"""')[1] if prompt.count('"""') >= 2 else ""
        cands = re.findall(r"^- (AL-\d{2,3}/\d{4})", prompt, re.M); out = []; last = None
        for sent in re.split(r"(?<=[.;!?])\s+|\n", win):
            if not re.search(r"(?i)án lệ|/\s*AL\b", sent): continue
            toks = [f"AL-{int(m.group(1)):02d}/{int(m.group(2))}" for m in re.finditer(r"(\d{1,3})\s*/\s*(\d{4})\s*/\s*AL\b", sent)]
            if not toks and re.search(r"(?i)án lệ (này|nêu trên|đó)", sent) and last: toks = [last]
            if not toks and cands: toks = [cands[0]]
            who = "party" if re.search(r"(?i)(nguyên đơn|bị đơn|đương sự|luật sư)[^.]{0,80}(đề nghị|yêu cầu|viện dẫn)", sent) else ("prosecutor" if re.search(r"(?i)kiểm sát viên|viện kiểm sát", sent) else "court")
            usage = "requested" if who != "court" else ("not_applied" if re.search(r"(?i)không (thuộc trường hợp )?áp dụng|không\s+tương tự", sent) else "applied")
            for pid in toks:
                out.append({"precedent": pid, "who": who, "usage": usage, "similar_facts": None, "evidence": re.sub(r"\s+", " ", sent).strip()}); last = pid
        return json.dumps({"mentions": out}, ensure_ascii=False)
    def generate(self, prompts, max_new_tokens=320):
        self.calls += len(prompts); return [self._one(p) for p in prompts]


class HallucinatingMock(MockLLM):
    """Cố ý trả mã án lệ không có trong danh sách + trích dẫn không có trong đoạn — để kiểm thử bước kiểm chứng."""
    name = "mock-hallucinating"
    def generate(self, prompts, max_new_tokens=320):
        self.calls += len(prompts)
        return [json.dumps({"mentions": [{"precedent": "AL-99/2099", "who": "court", "usage": "applied", "similar_facts": "bịa", "evidence": "câu này không hề có trong bản án"}]}) for _ in prompts]
