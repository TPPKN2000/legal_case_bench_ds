"""Chỉ mục BM25 (CPU, không phụ thuộc ngoài) trên các án lệ trong precedents.jsonl.

Dùng để: (1) rút ngắn danh sách ứng viên đưa vào prompt LLM (không đưa cả 90 án lệ), (2) gợi ý án lệ khi bản án chỉ mô tả
('áp dụng án lệ về …') mà không nêu số, (3) chọn holding khớp nhất. Tiếng Việt được bỏ dấu và thêm bigram âm tiết để xấp xỉ từ ghép.
"""
from __future__ import annotations
import math, re
from collections import Counter

from .vnlegal import fold

_STOP = set("""va hoac la cua cho cac nhung mot trong khi thi neu do bi duoc co khong da se voi tu den theo nay nhu tai ve nguoi
vu an le ap dung toa hoi dong xet xu ban quyet dinh nguyen don bi don nam so dieu khoan diem luat bo""".split())


def tokens(text: str, bigrams: bool = True) -> list[str]:
    w = [t for t in re.findall(r"[a-z0-9]+", fold(text)) if t not in _STOP and len(t) > 1]
    return w + ([f"{a}_{b}" for a, b in zip(w, w[1:])] if bigrams else [])


def precedent_text(p: dict, max_body: int = 700) -> str:
    h = (p.get("holdings") or [{}])[0]
    kw = " ".join(p.get("keywords") or [])
    parts = [p.get("ten", ""), kw, kw, h.get("abstract", ""), h.get("abstract", ""), h.get("tinh_huong", ""), h.get("giai_phap_phap_ly", ""), h.get("legal_issue", "")]
    parts += [x.get("ref", "") for x in p.get("provisions_cited") or []]
    ts = p.get("text_sections") or {}
    parts.append(" ".join(x.get("text", "") for x in ts.get("nhan_dinh") or [])[:max_body])
    return " ".join(x for x in parts if x)


class PrecedentIndex:
    def __init__(self, precedents: list[dict], k1: float = 1.2, b: float = 0.75):
        self.ids = [p["precedent_id"] for p in precedents]; self.by_id = {p["precedent_id"]: p for p in precedents}
        self.toks = [tokens(precedent_text(p)) for p in precedents]
        self.tf = [Counter(t) for t in self.toks]; self.k1, self.b = k1, b
        n = len(self.toks); self.avg = sum(len(t) for t in self.toks) / max(n, 1)
        df = Counter(w for t in self.toks for w in set(t))
        self.idf = {w: math.log(1 + (n - c + 0.5) / (c + 0.5)) for w, c in df.items()}

    def __len__(self): return len(self.ids)

    def search(self, query: str, k: int = 4) -> list[tuple[str, float]]:
        q = Counter(tokens(query)); out = []
        for pid, tf, t in zip(self.ids, self.tf, self.toks):
            s = 0.0
            for w, qc in q.items():
                f = tf.get(w)
                if f: s += self.idf[w] * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * len(t) / (self.avg or 1)))
            if s > 0: out.append((pid, round(s, 3)))
        out.sort(key=lambda x: -x[1]); return out[:k]

    def describe(self, pid: str, max_chars: int = 230) -> str:
        p = self.by_id.get(pid)
        if not p: return pid
        h = (p.get("holdings") or [{}])[0]
        gist = h.get("tinh_huong") or h.get("abstract") or ""
        s = f"{pid} | từ khoá: {'; '.join((p.get('keywords') or [])[:5])} | {gist}"
        return re.sub(r"\s+", " ", s)[:max_chars]

    def best_holding(self, pid: str, text: str) -> str | None:
        hs = (self.by_id.get(pid) or {}).get("holdings") or []
        if not hs: return None
        if len(hs) == 1: return hs[0].get("id")
        q = Counter(tokens(text)); best, bs = hs[0].get("id"), -1.0
        for h in hs:
            ht = Counter(tokens(" ".join(str(h.get(k, "")) for k in ("abstract", "tinh_huong", "giai_phap_phap_ly", "legal_issue"))))
            s = sum(min(c, ht.get(w, 0)) * self.idf.get(w, 0.5) for w, c in q.items())
            if s > bs: best, bs = h.get("id"), s
        return best


def num2year_from(precedents: list[dict]) -> dict[int, int]:
    out = {}
    for p in precedents:
        m = re.fullmatch(r"AL-(\d{2,3})/(\d{4})", p.get("precedent_id", ""))
        if m: out[int(m.group(1))] = int(m.group(2))
    return out
