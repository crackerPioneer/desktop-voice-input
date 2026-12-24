import json
import os
import re
from pathlib import Path

MAX_CONTEXT_TERMS = 300
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")

try:
    from pypinyin import Style, lazy_pinyin
    _HAS_PYPINYIN = True
except Exception:
    _HAS_PYPINYIN = False


def _fuzzy_py(py: str) -> str:
    """Normalize common Mandarin fuzzy initials/finals (used only for 3+ char hotwords)."""
    s = py
    if s.startswith(("zh", "ch", "sh")):
        s = s[0] + s[2:]
    if s.endswith("ing"):
        s = s[:-1]
    elif s.endswith("eng"):
        s = s[:-1]
    return s


class TextPostProcessor:
    """Zero-latency filler-word removal, grouped glossary + Pinyin homophone matcher, and optional LLM polish."""

    def __init__(self, glossary_path: str | Path):
        self.glossary_path = Path(glossary_path)
        self._mtime = 0.0
        self._raw_data: dict = {}
        self._context_terms: list[str] = []
        self._compiled_rules: list[tuple[re.Pattern, str]] = []
        self._pinyin_exact: dict[tuple[str, ...], str] = {}
        self._pinyin_fuzzy: dict[tuple[str, ...], str] = {}
        self._pinyin_lengths: list[int] = []
        self._pinyin_excludes: list[str] = []
        self._reload_if_needed()

    def _reload_if_needed(self):
        if not self.glossary_path.exists():
            return
        mt = self.glossary_path.stat().st_mtime
        if mt == self._mtime:
            return
        try:
            data = json.loads(self.glossary_path.read_text(encoding="utf-8"))
            self._raw_data = data
            terms: list[str] = []
            seen: set[str] = set()

            # Support grouped glossary format (exclude foreign_lang from default Chinese/English context)
            groups = data.get("groups")
            if isinstance(groups, dict):
                for gkey, ginfo in groups.items():
                    if gkey == "foreign_lang":
                        continue
                    if isinstance(ginfo, dict) and ginfo.get("enabled", True):
                        for t in ginfo.get("terms", []):
                            ts = str(t).strip()
                            if ts and ts not in seen:
                                seen.add(ts)
                                terms.append(ts)

            # Also support legacy flat context_terms list
            for t in data.get("context_terms", []):
                ts = str(t).strip()
                if ts and ts not in seen:
                    seen.add(ts)
                    terms.append(ts)

            self._context_terms = terms[:MAX_CONTEXT_TERMS]

            rules = []
            for pat, rep in data.get("replacements", {}).items():
                try:
                    rules.append((re.compile(pat), str(rep)))
                except re.error:
                    pass
            self._compiled_rules = rules

            # Build Pinyin homophone index
            exact_map: dict[tuple[str, ...], str] = {}
            fuzzy_map: dict[tuple[str, ...], str] = {}
            lengths: set[int] = set()
            if _HAS_PYPINYIN:
                for hw in data.get("pinyin_hotwords", []):
                    w = str(hw).strip()
                    if len(w) < 2 or not _CJK_RUN_RE.fullmatch(w):
                        continue
                    pys = tuple(lazy_pinyin(w, style=Style.NORMAL))
                    if len(pys) != len(w):
                        continue
                    exact_map[pys] = w
                    lengths.add(len(w))
                    if len(w) >= 3:
                        fpys = tuple(_fuzzy_py(p) for p in pys)
                        fuzzy_map.setdefault(fpys, w)
            self._pinyin_exact = exact_map
            self._pinyin_fuzzy = fuzzy_map
            self._pinyin_lengths = sorted(lengths, reverse=True)
            self._pinyin_excludes = [
                str(x).strip() for x in data.get("pinyin_excludes", []) if str(x).strip()
            ]
            self._mtime = mt
        except Exception:
            pass

    def get_groups_info(self) -> list[tuple[str, str, bool, int]]:
        self._reload_if_needed()
        groups = self._raw_data.get("groups")
        if not isinstance(groups, dict):
            return []
        res = []
        for key, info in groups.items():
            if isinstance(info, dict):
                res.append((
                    key,
                    str(info.get("label", key)),
                    bool(info.get("enabled", True)),
                    len(info.get("terms", [])),
                ))
        return res

    def toggle_group(self, group_key: str) -> bool | None:
        self._reload_if_needed()
        groups = self._raw_data.get("groups")
        if not isinstance(groups, dict) or group_key not in groups:
            return None
        new_val = not bool(groups[group_key].get("enabled", True))
        groups[group_key]["enabled"] = new_val
        self.glossary_path.write_text(
            json.dumps(self._raw_data, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        self._mtime = 0.0
        self._reload_if_needed()
        return new_val

    def get_context_prompt(self, foreign_only: bool = False) -> str:
        self._reload_if_needed()
        if foreign_only:
            groups = self._raw_data.get("groups")
            if isinstance(groups, dict):
                fg = groups.get("foreign_lang")
                if isinstance(fg, dict) and fg.get("enabled", False):
                    terms = [str(t).strip() for t in fg.get("terms", []) if str(t).strip()]
                    if terms:
                        return "Vocabulary: " + ", ".join(terms[:80])
            return ""
        if not self._context_terms:
            return ""
        return "常用专业术语与专有名词：" + "、".join(self._context_terms)

    @staticmethod
    def remove_fillers(text: str) -> str:
        if not text:
            return text
        s = text.strip()

        # 1. Leading hesitation words followed by punctuation or pause
        s = re.sub(
            r"^(?:(?:呃+|嗯+|额+|啊+|哦+|唉+|那个|就是说|然后呢|怎么说呢|这个)[，,、。\s]+)+",
            "",
            s,
        )
        # 2. Leading bare vocal fillers directly before content ("呃帮我..." / "嗯我想...")
        s = re.sub(r"^(?:呃+|额+|嗯+)(?=[\u4e00-\u9fffA-Za-z])", "", s)

        # 3. Mid-sentence punctuated hesitation fillers: "，呃，" / "，那个，" / "，就是说，"
        s = re.sub(
            r"([，,、；;\s])(?:呃+|嗯+|额+|啊+|那个|就是说|然后呢|怎么说呢)(?=[，,、。！？；;\s])",
            r"\1",
            s,
        )
        # 4. Inline bare "呃"/"额" surrounded by text
        s = re.sub(r"(?<=[\u4e00-\u9fffA-Za-z0-9])(?:呃+|额+)(?=[\u4e00-\u9fffA-Za-z0-9])", "", s)

        # 5. Trailing filler after comma ("...，呃。" / "...，嗯。")
        s = re.sub(r"[，,、\s]+(?:呃+|嗯+|额+|啊+|那个)[。！!？?]?$", "", s)

        # 6. English verbal hesitation fillers (uh / um / erm / uhh / umm) with strict word boundaries
        def _cap_next(m: re.Match) -> str:
            nxt = m.group(1)
            return nxt.upper() if nxt else ""

        s = re.sub(r"^(?:(?:uh+|um+|erm+)(?:[,，\s]+|$))+([a-z])?", _cap_next, s, flags=re.IGNORECASE)
        s = re.sub(r"([,，;；\s])(?:uh+|um+|erm+)(?=[,，.。!?！？;；\s])", r"\1", s, flags=re.IGNORECASE)
        s = re.sub(r"(?:^|(?<=[\s\u4e00-\u9fff]))(?:uh+|um+|erm+)(?=$|[\s,，.。!?！？;；\u4e00-\u9fff])", "", s, flags=re.IGNORECASE)
        s = re.sub(r"\s+([,，.。!?！？;；])", r"\1", s)

        # 7. Clean duplicate/orphan punctuation created by removals
        s = re.sub(r"([，,、])\1+", r"\1", s)
        s = re.sub(r"[，,、]+([。！？!?.])", r"\1", s)
        s = re.sub(r"([。！？!?])[，,、]+", r"\1", s)
        s = re.sub(r"^[，,、；;：\s]+", "", s)
        s = re.sub(r"\s{2,}", " ", s)
        return s.strip()

    def apply_pinyin_hotwords(self, text: str) -> str:
        if not _HAS_PYPINYIN or not self._pinyin_lengths or not text:
            return text

        def _replace_run(m: re.Match) -> str:
            run = m.group(0)
            n = len(run)
            if n < 2:
                return run

            # Mark protected character spans from pinyin_excludes
            protected = [False] * n
            for ex in self._pinyin_excludes:
                start = 0
                while True:
                    pos = run.find(ex, start)
                    if pos == -1:
                        break
                    for k in range(pos, pos + len(ex)):
                        protected[k] = True
                    start = pos + 1

            pys = lazy_pinyin(run, style=Style.NORMAL)
            if len(pys) != n:
                return run
            fpys = [_fuzzy_py(p) for p in pys]

            out: list[str] = []
            i = 0
            while i < n:
                matched = None
                matched_len = 0
                for L in self._pinyin_lengths:
                    if i + L > n:
                        continue
                    if any(protected[i : i + L]):
                        continue
                    seg_py = tuple(pys[i : i + L])
                    cand = self._pinyin_exact.get(seg_py)
                    if cand is None and L >= 3:
                        seg_fpy = tuple(fpys[i : i + L])
                        cand = self._pinyin_fuzzy.get(seg_fpy)
                    if cand is not None:
                        matched = cand
                        matched_len = L
                        break
                if matched is not None:
                    out.append(matched)
                    i += matched_len
                else:
                    out.append(run[i])
                    i += 1
            return "".join(out)

        return _CJK_RUN_RE.sub(_replace_run, text)

    def apply_glossary(self, text: str) -> str:
        self._reload_if_needed()
        s = text
        for pat, rep in self._compiled_rules:
            s = pat.sub(rep, s)
        s = self.apply_pinyin_hotwords(s)
        return s

    @staticmethod
    def llm_polish(text: str, cfg: dict, context_terms: list[str]) -> str:
        if not cfg.get("enabled"):
            return text
        min_chars = int(cfg.get("min_chars", 20))
        if len(text) < min_chars:
            return text
        base_url = (cfg.get("base_url") or "").strip()
        api_key = (cfg.get("api_key") or os.environ.get("VOICE_INPUT_LLM_KEY", "")).strip()
        model = (cfg.get("model") or "gpt-4o-mini").strip()
        if not base_url or not api_key:
            return text
        try:
            from openai import OpenAI

            client = OpenAI(base_url=base_url, api_key=api_key, timeout=6.0)
            terms_hint = "、".join(context_terms[:40]) if context_terms else ""
            sys_prompt = (
                "你是语音转文字后处理助手。请仅做极轻量整理：去除口癖、重复和语病，修正明显谐音错别字与标点，"
                "严格保留原意和所有中英文专业术语，不要扩写、不要回答问题、只输出整理后的纯文本。"
            )
            if terms_hint:
                sys_prompt += f" 优先参考术语表：{terms_hint}。"
            resp = client.chat.completions.create(
                model=model,
                temperature=0.0,
                max_tokens=max(256, len(text) * 2),
                messages=[
                    {"role": "system", "content": sys_prompt},
                    {"role": "user", "content": text},
                ],
            )
            cleaned = (resp.choices[0].message.content or "").strip()
            return cleaned if cleaned else text
        except Exception:
            return text

    def process(self, text: str, post_cfg: dict) -> str:
        s = (text or "").strip()
        if not s:
            return ""
        if post_cfg.get("remove_fillers", True):
            s = self.remove_fillers(s)
        if post_cfg.get("use_glossary", True):
            s = self.apply_glossary(s)
        llm_cfg = post_cfg.get("llm_polish") or {}
        if llm_cfg.get("enabled"):
            s = self.llm_polish(s, llm_cfg, self._context_terms)
            if post_cfg.get("use_glossary", True):
                s = self.apply_glossary(s)
        return s.strip()
