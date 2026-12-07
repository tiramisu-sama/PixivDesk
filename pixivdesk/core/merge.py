"""TXT 合并引擎（自研）。

要求：
- 按文件名数字序号整数排序（兼容 ``1`` 与 ``001`` 两种补零格式）；
- 章节正文逐字节保留，不做 strip / rstrip，不去空行、不重编号、不改标题；
- 章节之间插入一个空行作为分隔；
- 合并结果头部写入作品元数据（含作者名）。

合集检测与覆盖替换：``plan_merge`` 按序扫描生成合并计划，
``merge_for_output`` 据此产出成品总集；归一化仅用于匹配，绝不回写原始正文。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Iterator

from .models import WorkMeta, WorkType

_CHAPTER_FILE_RE = re.compile(r"^(?P<num>\d+)\s+(?P<title>.+)\.txt$", re.IGNORECASE)


@dataclass
class Chapter:
    """单个章节：编号、标题与正文原始字节。"""

    number: str
    title: str
    content_bytes: bytes


def parse_chapter_filename(filename: str) -> tuple[str, str]:
    """从章节文件名 ``{编号} {标题}.txt`` 拆出编号与标题。

    无法匹配数字前缀时，整段作为标题、编号为空。
    """
    match = _CHAPTER_FILE_RE.match(filename)
    if match:
        return match.group("num"), match.group("title")
    stem = filename[:-4] if filename.lower().endswith(".txt") else filename
    return "", stem


def sort_chapters(chapters: list[Chapter]) -> list[Chapter]:
    """按数字序号整数排序；非数字编号排在最后并保持原相对顺序。"""

    def key(ch: Chapter):
        if ch.number.isdigit():
            return (0, int(ch.number))
        return (1, 0)

    return sorted(chapters, key=key)


def _type_label(work_type: WorkType) -> str:
    return "系列" if work_type is WorkType.SERIES else "单篇"


def render_header(meta: WorkMeta, timestamp: str) -> str:
    """生成合并文件头部的作品元数据（含作者名）。"""
    lines = [
        "# PixivDesk 导出",
        f"# 作品名称：{meta.title}",
        f"# 作者：{meta.author or '未知作者'}",
        f"# 类型：{_type_label(meta.work_type)}",
        f"# 作品 ID：{meta.work_id}",
        f"# 章节数：{meta.chapter_count}",
        f"# 导出时间：{timestamp}",
        "#",
    ]
    return "\n".join(lines)


def merge_chapters(
    chapters: list[Chapter],
    meta: WorkMeta,
    timestamp: str,
) -> bytes:
    """把章节按序合并为单个 TXT 字节流。

    章节正文以原始字节拼入，仅在其间插入空行；头部追加元数据。
    """
    return _merge_ordered(sort_chapters(chapters), meta, timestamp)


def _merge_ordered(ordered: list[Chapter], meta: WorkMeta, timestamp: str) -> bytes:
    """按给定顺序合并（不再排序），供总集把独立作品挪到末尾时复用同一格式。"""
    parts: list[bytes] = []
    parts.append((render_header(meta, timestamp) + "\n\n").encode("utf-8"))

    last = len(ordered) - 1
    for index, chapter in enumerate(ordered):
        # 保留原始章节标题与编号（与文件名一致）。
        heading = chapter.number + (" " if chapter.number else "") + chapter.title
        parts.append((heading + "\n\n").encode("utf-8"))
        parts.append(chapter.content_bytes)
        if index != last:
            parts.append(b"\n\n")  # 章节间空行分隔
    parts.append(b"\n")
    return b"".join(parts)


def merge_in_order(chapters: list[Chapter], meta: WorkMeta, timestamp: str) -> bytes:
    """按调用方给定顺序合并（不排序、不做总集检测），供手动合并使用。"""
    return _merge_ordered(chapters, meta, timestamp)


# ---- 作者自写总集检测 ----

# 标题关键词预筛选：命中即作为合集候选，覆盖范围仍由正文覆盖判定区分。
_COLLECTION_KEYWORDS = ("总集", "总合集", "合集", "全文", "総集編", "まとめ")


def _decode_text(content_bytes: bytes) -> str:
    return content_bytes.decode("utf-8", errors="replace")


def _title_has_keyword(title: str) -> bool:
    return any(keyword in title for keyword in _COLLECTION_KEYWORDS)


# 独立作品（请假/番外等）标题信号：未被合集吸收而独立保留时，总 TXT 把它们
# 挪到末尾，避免故事开头出现请假/番外。已被合集收录的随合集原文，不在此列。
_INDEPENDENT_KEYWORDS = ("请假", "番外", "休載", "休载", "通知", "お知らせ")


def _is_independent(title: str) -> bool:
    return any(keyword in title for keyword in _INDEPENDENT_KEYWORDS)


# ---- 合集检测与覆盖替换 ----
# 选篇模型：系列前两篇按普通分章；从第三篇起，标题含合集关键词、或正文达到前两篇
# 普通分章合计字数 90% 的作品进入合集查找（_is_candidate）。查找用 首尾锚点定位
# （_anchor_locate），确认清单直接决定总 TXT：合集只替换确认覆盖的分章；合集之间
# 不互相替换，重叠时保留先选中的合集、由原分章补齐；查不到已发表分章的作品整篇
# 保留。仅当 plan 只剩单项且真实覆盖其余全部作品时才直接采用。章间与卷末满 100
# 归一化字符的剩余段另存番外副本。归一化仅用于匹配和计数，绝不回写原始正文。
# _match_segment 等整章 98% 匹配原语保留供单元测试与手动合并复用。

_SIM_DENOM = 50                 # 覆盖判据：50 * d <= len(章)（整章 98%，整数）
_EXTRA_MIN_CHARS = 100          # 番外副本最小连续剩余（归一化字符）
_MAX_BLOCK_HITS = 256           # 单个锚点块命中上限，超出则整段扫描兜底
_MAX_MATCH_CANDIDATES = 8       # 候选起点上限，超出视为未覆盖（保守）
_ILLUSTRATION_PLACEHOLDER = "￼"
_ILLUSTRATION_RE = re.compile(r"【插图(?:获取失败|失效)?\s*[:：][^】\n]*】")


def _normalize_for_match(text: str) -> str:
    """仅用于匹配的归一化；绝不回写 Chapter.content_bytes。"""
    text = _ILLUSTRATION_RE.sub(_ILLUSTRATION_PLACEHOLDER, text)
    text = unicodedata.normalize("NFKC", text)
    return "".join(
        ch for ch in text
        if not ch.isspace() and unicodedata.category(ch) != "Cf"
    )


def _budget(length: int) -> int:
    """长度为 length 的模式最多允许的编辑数（50 * d <= length）。"""
    return length // _SIM_DENOM


# ---- 位并行 Myers（Python 大整数）----

def _build_peq(pattern: str) -> dict[str, int]:
    m = len(pattern)
    positions: dict[str, list[int]] = {}
    for i, ch in enumerate(pattern):
        positions.setdefault(ch, []).append(i)
    peq: dict[str, int] = {}
    for ch, idxs in positions.items():
        buf = bytearray((m + 7) // 8)
        for i in idxs:
            buf[i >> 3] |= 1 << (i & 7)
        peq[ch] = int.from_bytes(buf, "little")
    return peq


def _myers_scores(pattern: str, text: str, global_start: bool) -> list[int]:
    """返回 scores[j] = D[m][j+1]。

    global_start=False（search）：文本起点自由，即 min_s d(pattern, text[s:j+1])；
    global_start=True（global）：文本起点固定为 0，即 d(pattern, text[0:j+1])。
    pattern 必须非空。
    """
    m = len(pattern)
    mask = (1 << m) - 1
    high = 1 << (m - 1)
    peq = _build_peq(pattern)
    pv, mv, score = mask, 0, m
    carry = 1 if global_start else 0
    out: list[int] = []
    for ch in text:
        eq = peq.get(ch, 0)
        xv = eq | mv
        xh = (((eq & pv) + pv) ^ pv) | eq
        ph = mv | (~(xh | pv) & mask)
        mh = pv & xh
        if ph & high:
            score += 1
        elif mh & high:
            score -= 1
        ph = ((ph << 1) | carry) & mask
        mh = (mh << 1) & mask
        pv = mh | (~(xv | ph) & mask)
        mv = ph & xv
        out.append(score)
    return out


def _start_scores(q: str, text: str, lo: int, hi: int) -> list[int]:
    """反向 search：r[j] 对应起点 s = hi-1-j，值为 min_{e<=hi} d(q, text[s:e])。"""
    return _myers_scores(q[::-1], text[lo:hi][::-1], global_start=False)


def _align_start_anchored(q: str, text: str, s: int, hi: int, k: int) -> tuple[int, int]:
    """起点固定为 s、终点自由：返回 (最小 d, 终点 e)，并列取最小 e。"""
    stop = min(hi, s + len(q) + k)
    best = (len(q), s)
    if stop > s:
        scores = _myers_scores(q, text[s:stop], global_start=True)
        for j, sc in enumerate(scores):
            if sc < best[0]:
                best = (sc, s + j + 1)
    return best


def _anchor_regions(q: str, text: str, hi: int, k: int) -> list[tuple[int, int]]:
    """鸽巢锚点：k+1 个定长块至少一块精确命中。返回按右端降序、互不重叠的扫描区间。"""
    m = len(q)
    blocks = k + 1
    blen = m // blocks                      # k = m // 50 时 blen >= 25
    projections: list[int] = []
    for i in range(blocks):
        off = i * blen
        block = q[off:off + blen]
        pos = text.find(block, 0, hi)
        hits = 0
        while pos != -1:
            hits += 1
            if hits > _MAX_BLOCK_HITS:
                return [(0, hi)]            # 低复杂度块：整段扫描兜底（仍完备）
            projections.append(pos - off)
            pos = text.find(block, pos + 1, hi)
    regions: list[tuple[int, int]] = []
    for p in sorted(projections):
        a, b = max(0, p - k), min(hi, p + m + k)
        if b <= a:
            continue
        if regions and a <= regions[-1][1]:
            regions[-1] = (regions[-1][0], max(regions[-1][1], b))
        else:
            regions.append((a, b))
    regions.reverse()
    return regions


def _first_chunk_candidates(q: str, text: str, lo: int, hi: int, k: int) -> Iterator[tuple[int, int]]:
    """自左向右产出 q 在 text[lo:hi) 内的候选起点 (s, d)，每个 s 已就近精修。

    正向（最左优先）匹配：合集序言若原样引用了后章，靠下界 lo 自然跳过；
    某候选复核失败时回退到更靠右的合法候选（评论要求的回退机制）。
    """
    if k == 0:
        pos = text.find(q, lo, hi)
        while pos != -1:
            yield pos, 0
            nxt = pos + len(q) - 1
            pos = text.find(q, nxt, hi) if nxt < hi else -1
        return
    ceiling: int | None = None
    for a, b in reversed(_anchor_regions(q, text, hi, k)):  # 区间改为左→右
        a = max(a, lo)
        if b <= a:
            continue
        rev = _start_scores(q, text, a, b)
        valid = sorted((b - 1 - j, sc) for j, sc in enumerate(rev) if sc <= k)  # s 升序
        for s, _ in valid:
            if ceiling is not None and s < ceiling:
                continue
            # 精修：在 [s, s+2k] 内取 d 最小、并列取最小 s，避免把起点推右。
            best_d, best_s = min((sc2, s2) for s2, sc2 in valid if s <= s2 <= s + 2 * k)
            yield best_s, best_d
            ceiling = best_s + 2 * k + 1


# 稀疏短片段索引（猫猫方案，仅定位层）：对大合集按需建一次，查询逐位置投票。
# 索引步长 11、片段长 14；查询必须步长 1 才能命中任意偏移。高命中片段（重复
# 后记/分隔线）跳过防投票爆炸；索引无有效候选时回退锚点扫描保完备。
_INDEX_STRIDE = 11
_INDEX_FLEN = 14
_INDEX_HIT_CAP = 256
_INDEX_MIN_CHARS = 50000        # 合集够大才建索引，小合集直接走锚点


def _build_fragment_index(text: str) -> dict[str, list[int]]:
    idx: dict[str, list[int]] = {}
    flen = _INDEX_FLEN
    for i in range(0, len(text) - flen + 1, _INDEX_STRIDE):
        idx.setdefault(text[i:i + flen], []).append(i)
    return idx


def _vote_starts(p: str, idx: dict, upper: int, k: int) -> list[int]:
    votes: dict[int, int] = {}
    flen = _INDEX_FLEN
    limit = upper - len(p) + k
    for j in range(len(p) - flen + 1):
        positions = idx.get(p[j:j + flen])
        if not positions or len(positions) > _INDEX_HIT_CAP:
            continue
        for pos in positions:
            s = pos - j
            if 0 <= s <= limit:
                votes[s] = votes.get(s, 0) + 1
    return sorted(votes, key=lambda s: (-votes[s], s))[:_MAX_MATCH_CANDIDATES]


def _match_segment(p: str, text: str, lo: int, upper: int,
                   idx: dict | None = None) -> tuple[int, int, int] | None:
    """在 text[lo:upper) 内找 p 的整章 98% 覆盖匹配，返回 (s, e, d)；失败返回 None。

    判据 50 * d <= len(p)。精确命中走 find 快路径；模糊时优先用稀疏索引投票定位
    （idx 非 None），无有效候选回退鸽巢锚点扫描（完备兜底），复核复用现有 Myers，
    最左优先、失败回退靠右。
    """
    if not p:
        return upper, upper, 0
    pos = text.find(p, lo, upper)
    if pos != -1:
        return pos, pos + len(p), 0
    k = _budget(len(p))
    if k == 0:
        return None
    if idx is not None:
        for s in _vote_starts(p, idx, upper, k):
            if s < lo:
                continue
            d, e = _align_start_anchored(p, text, s, upper, k)
            if d <= k:
                return s, e, d
    for tried, (s, _d) in enumerate(_first_chunk_candidates(p, text, lo, upper, k)):
        if tried >= _MAX_MATCH_CANDIDATES:
            return None
        d, e = _align_start_anchored(p, text, s, upper, k)
        if d <= k:
            return s, e, d
    return None


# ---- 首尾锚点定位 ----
# 每篇合集候选按「整章精确查找 → 有序短片段锚点链」定位已发表分章：
#   1. 整章原文能精确找到就直接记录区间（首尾边界确定）；
#   2. 否则用 14 字短片段索引收集锚点，按章内顺序与合集内顺序串成共线锚点链，
#      链首／链尾所夹的中间改写视为该章正文；链首之前、链尾之后还没对上的章首／
#      章尾用 Myers 局部补查是否对齐；
#   3. 认定章节（决定总 TXT 去重）与边界可信（决定切番外）解耦：首尾都对齐时去重
#      锚点对上 ≥ 15% 即认定（容中段大改）；只有一端对齐时须对上 ≥ 65%（容删章尾
#      后记、改写章尾），未对齐那一端标为不可信，不在该侧切番外，并在提示里写明；
#   4. 各章独立定位，某章未命中继续查其他章；按章序取一组在合集内互不重叠、顺序
#      一致、总证据最多的定位作为确认清单；
#   5. 短章（不足 _ANCHOR_MIN_CHARS）证据太弱，只在已确认邻章之间按顺序精确查找；
#      整篇合集只确认到短章时，要求它们合计占合集正文一半以上。
# 章间、卷末剩余段须两侧边界可信、满 _EXTRA_MIN_CHARS 归一化字符、且不含任何未认定
# 已发表作品的 14 字片段，才映射回原文按整行逐字节复制为番外；否则整段随合集保留。

_ANCHOR_MIN_CHARS = 100         # 参与锚点链定位的分章长度下限（归一化字符）
_CHAIN_SHIFT_MIN = 1000         # 相邻锚点间允许的插入/删除漂移下限（实取 max(章长, 本值)）
_CHAIN_SHIFT_COST = 100         # 漂移每 100 字扣 1 分：同等证据时优先就近的锚点
_CHAIN_FULL_DP = 800            # 锚点段数不超过此值做全量链 DP，否则只回看最近 _CHAIN_BAND 段
_CHAIN_BAND = 200
_SHARE_BOTH_ENDS = 15           # 首尾都对齐：去重后锚点至少对上章长的 15%
_SHARE_ONE_END = 65             # 只有一端对齐：去重后锚点至少对上章长的 65%
_FRAG_MIN_DISTINCT = 3          # 片段内不同字符少于此值（分隔线等低复杂度）不作锚点
_MAX_EXACT_HITS = 8             # 整章精确命中的候选位置上限


@dataclass
class _Run:
    """一段精确相同的锚点：分章 [j, j+n) == 合集 [pos, pos+n)。"""

    j: int
    pos: int
    n: int


@dataclass
class _Hit:
    """某分章在合集中的一个候选定位。"""

    order: int          # 分章在 pool 中的章序
    a: int              # 首锚起点（合集归一化位置）
    b: int              # 尾锚终点
    head: str           # 首锚之前尚未对上的章首（归一化）
    tail: str           # 尾锚之后尚未对上的章尾
    weight: int         # 证据：去重后精确对上的字符数
    head_ok: bool       # 章首对齐（锚定或局部 Myers 在预算内且切点唯一）
    tail_ok: bool


@dataclass
class _Located:
    """确认分章的最终区间与边界可信度。"""

    chapter: Chapter
    start: int
    end: int
    start_ok: bool
    end_ok: bool
    missing_head: int = 0   # 章首未对齐时，原章首未找到的字数（提示用）
    missing_tail: int = 0


def _extend_run(p: str, text: str, j0: int, j1: int, diag: int) -> _Run:
    while j0 > 0 and j0 + diag > 0 and p[j0 - 1] == text[j0 - 1 + diag]:
        j0 -= 1
    while j1 < len(p) and j1 + diag < len(text) and p[j1] == text[j1 + diag]:
        j1 += 1
    return _Run(j0, j0 + diag, j1 - j0)


def _fragment_runs(p: str, text: str, idx: dict[str, list[int]]) -> list[_Run]:
    """用稀疏短片段索引收集 p 在 text 中的精确锚点段（同对角线相邻锚点合并并延伸）。"""
    flen = _INDEX_FLEN
    by_diag: dict[int, list[int]] = {}
    for j in range(len(p) - flen + 1):
        frag = p[j:j + flen]
        positions = idx.get(frag)
        if not positions or len(positions) > _INDEX_HIT_CAP:
            continue
        if len(set(frag)) < _FRAG_MIN_DISTINCT:
            continue
        for pos in positions:
            by_diag.setdefault(pos - j, []).append(j)
    seen: set[tuple[int, int, int]] = set()
    runs: list[_Run] = []

    def add(run: _Run) -> None:
        key = (run.j, run.pos, run.n)
        if key not in seen:
            seen.add(key)
            runs.append(run)

    for diag, js in by_diag.items():
        first = last = js[0]
        for j in js[1:]:
            # 索引步长 11、片段长 14：同对角线相距不超过步长的锚点必然连续重叠。
            if j - last > _INDEX_STRIDE:
                add(_extend_run(p, text, first, last + flen, diag))
                first = j
            last = j
        add(_extend_run(p, text, first, last + flen, diag))
    return runs


def _best_chain(runs: list[_Run], plen: int) -> list[_Run]:
    """章内顺序与合集内顺序都递增的最重锚点链（漂移过大的锚点不相连）。"""
    runs.sort(key=lambda r: (r.j, r.pos))
    max_shift = max(plen, _CHAIN_SHIFT_MIN)
    count = len(runs)
    score = [0.0] * count
    back = [-1] * count
    for i, r in enumerate(runs):
        best, best_t = float(r.n), -1
        lo = 0 if count <= _CHAIN_FULL_DP else max(0, i - _CHAIN_BAND)
        r_end_j, r_end_pos = r.j + r.n, r.pos + r.n
        for t in range(lo, i):
            q = runs[t]
            if q.j >= r.j or q.pos >= r.pos:
                continue
            q_end_j, q_end_pos = q.j + q.n, q.pos + q.n
            if q_end_j >= r_end_j or q_end_pos >= r_end_pos:
                continue
            gap_j, gap_pos = r.j - q_end_j, r.pos - q_end_pos
            shift = abs(gap_pos - gap_j)
            if shift > max_shift:
                continue
            overlap = max(0, -gap_j, -gap_pos)
            cand = score[t] + r.n - overlap - shift / _CHAIN_SHIFT_COST
            if cand > best:
                best, best_t = cand, t
        score[i], back[i] = best, best_t
    i = max(range(count), key=lambda x: (score[x], -x))
    chain: list[_Run] = []
    while i != -1:
        chain.append(runs[i])
        i = back[i]
    chain.reverse()
    return chain


def _covered(chain: list[_Run]) -> int:
    """链上精确对上的字数，原章轴与合集轴同时去重（一段合集文字只计一次）。"""
    total, src_reach, col_reach = 0, 0, 0
    for r in chain:                     # 链按 j、pos 递增
        skip = max(0, src_reach - r.j, col_reach - r.pos)
        if r.n > skip:
            total += r.n - skip
        src_reach = max(src_reach, r.j + r.n)
        col_reach = max(col_reach, r.pos + r.n)
    return total


def _exact_hits(p: str, text: str, lo: int, hi: int) -> list[int]:
    out: list[int] = []
    pos = text.find(p, lo, hi)
    while pos != -1 and len(out) < _MAX_EXACT_HITS:
        out.append(pos)
        pos = text.find(p, pos + 1, hi)
    return out


def _edge_ok(d: int, length: int) -> bool:
    """局部补查的章首/章尾差异是否在预算内（超出视为未对齐）。"""
    return d <= max(2, length // 3)


def _line_breaks(raw: bytes) -> set[int] | None:
    """原文在归一化位置 i（norm[i-1] 与 norm[i] 之间）有换行的 i 集合，含 0 与末尾。"""
    mapped = _norm_byte_offsets(raw)
    if mapped is None:
        return None
    norm, starts, ends = mapped
    out = {0, len(norm)}
    for i in range(1, len(norm)):
        a, b = ends[i - 1], starts[i]
        if b > a and (raw.find(b"\n", a, b) != -1 or raw.find(b"\r", a, b) != -1):
            out.add(i)
    return out


def _pick_cut(costs: list[tuple[int, int]], qlen: int, target: int,
              breaks) -> tuple[int, bool]:
    """从 (代价, 切点) 中选切点并判断是否可信。

    最小代价切点唯一就用它。并列时（如「章尾删 k 字」与「章尾改 k 字」代价相同，
    单看文本分不出），取唯一落在原文换行处的切点；没有或不止一个落在换行处，
    返回最接近原长的切点但标为不可信，不在该侧切番外。
    """
    d = min(c for c, _ in costs)
    cands = sorted({e for c, e in costs if c == d})
    if len(cands) > 1:
        lines = breaks()
        at_break = [e for e in cands if lines is not None and e in lines]
        if len(at_break) != 1:
            return min(cands, key=lambda e: (abs(e - target), e)), False
        cands = at_break
    return cands[0], _edge_ok(d, qlen)


def _crosses_into_line(anchor: int, cut: int, breaks) -> bool:
    """切点从锚点处跨过了原文换行、却落在另一行中间（偶合吞字），视为不可信。"""
    if abs(cut - anchor) < 2:
        return False
    lines = breaks()
    if lines is None or cut in lines:
        return False
    # 被吞的字是锚点与切点之间那截；换行落在锚点处同样算跨行，落在切点处则正好切在行界。
    span = range(anchor, cut) if cut > anchor else range(cut + 1, anchor + 1)
    return any(i in lines for i in span)


def _tail_cut(q: str, text: str, s: int, hi: int, breaks) -> tuple[int, bool]:
    """章尾 q 起点固定在 s、终点自由（不超过 hi）：返回 (切点, 可信)。"""
    stop = min(hi, s + 2 * len(q) + 16)
    costs = [(len(q), s)]                       # 空匹配：章尾整段缺失
    if stop > s:
        scores = _myers_scores(q, text[s:stop], global_start=True)
        costs += [(sc, s + j + 1) for j, sc in enumerate(scores)]
    cut, ok = _pick_cut(costs, len(q), s + len(q), breaks)
    return cut, ok and not _crosses_into_line(s, cut, breaks)


def _head_cut(q: str, text: str, e: int, lo: int, breaks) -> tuple[int, bool]:
    """章首 q 终点固定在 e、起点自由（不早于 lo）：返回 (切点, 可信)。"""
    start = max(lo, e - 2 * len(q) - 16)
    costs = [(len(q), e)]
    if e > start:
        scores = _myers_scores(q[::-1], text[start:e][::-1], global_start=True)
        costs += [(sc, e - j - 1) for j, sc in enumerate(scores)]
    cut, ok = _pick_cut(costs, len(q), e - len(q), breaks)
    return cut, ok and not _crosses_into_line(e, cut, breaks)


def _share_ok(covered: int, plen: int, head_ok: bool, tail_ok: bool) -> bool:
    """认定门槛：首尾都对齐 ≥ 15%，只有一端对齐 ≥ 65%，两端都没对齐不认定。"""
    if head_ok and tail_ok:
        need = _SHARE_BOTH_ENDS
    elif head_ok or tail_ok:
        need = _SHARE_ONE_END
    else:
        return False
    return 100 * covered >= need * plen


def _refine(chosen: list[_Hit], pool: list[Chapter], text: str,
            breaks) -> list[_Located]:
    """在相邻已定位章之间精修切点，并按最终两端可信度记下未找到的章首/章尾字数。"""
    located: list[_Located] = []
    for k, h in enumerate(chosen):
        lo = chosen[k - 1].b if k else 0
        hi = chosen[k + 1].a if k + 1 < len(chosen) else len(text)
        start, start_ok = h.a, h.head_ok
        if h.head and h.head_ok:
            start, start_ok = _head_cut(h.head, text, h.a, lo, breaks)
        end, end_ok = h.b, h.tail_ok
        if h.tail and h.tail_ok:
            end, end_ok = _tail_cut(h.tail, text, h.b, hi, breaks)
        located.append(_Located(pool[h.order], start, end, start_ok, end_ok))
    for prev, nxt in zip(located, located[1:]):
        if prev.end > nxt.start:        # 两边都想要同一截：边界拿不准
            prev.end_ok = nxt.start_ok = False
    for h, loc in zip(chosen, located):
        loc.missing_head = 0 if loc.start_ok else len(h.head)
        loc.missing_tail = 0 if loc.end_ok else len(h.tail)
    return located


def _anchor_locate(pool: list[Chapter], norms: dict, text: str,
                   raw: bytes) -> list[_Located]:
    """首尾锚点定位：返回按合集内顺序排列的确认分章及其区间。"""
    idx: dict[str, list[int]] | None = (
        _build_fragment_index(text) if len(text) >= _INDEX_MIN_CHARS else None
    )
    cache: list[set[int] | None] = []

    def breaks() -> set[int] | None:            # 换行位置按需计算一次
        if not cache:
            cache.append(_line_breaks(raw))
        return cache[0]

    longs: list[tuple[int, Chapter]] = []
    shorts: list[tuple[int, Chapter]] = []
    for order, orig in enumerate(pool):
        if _is_independent(orig.title) or not norms[id(orig)]:
            continue
        if len(norms[id(orig)]) >= _ANCHOR_MIN_CHARS:
            longs.append((order, orig))
        else:
            shorts.append((order, orig))

    # 1. 各长章独立定位（精确优先，否则锚点链），某章未命中不影响其他章。
    hits: list[_Hit] = []
    for order, orig in longs:
        p = norms[id(orig)]
        exact = _exact_hits(p, text, 0, len(text))
        if exact:
            hits.extend(_Hit(order, pos, pos + len(p), "", "", len(p), True, True)
                        for pos in exact)
            continue
        if idx is None:
            idx = _build_fragment_index(text)
        runs = _fragment_runs(p, text, idx)
        if not runs:
            continue
        chain = _best_chain(runs, len(p))
        covered = _covered(chain)
        a = chain[0].pos
        b = max(r.pos + r.n for r in chain)
        head, tail = p[:chain[0].j], p[max(r.j + r.n for r in chain):]
        head_ok = not head or _head_cut(head, text, a, 0, breaks)[1]
        tail_ok = not tail or _tail_cut(tail, text, b, len(text), breaks)[1]
        if not _share_ok(covered, len(p), head_ok, tail_ok):
            continue
        hits.append(_Hit(order, a, b, head, tail, covered, head_ok, tail_ok))

    # 2. 按章序取合集内顺序一致、互不重叠、证据总量最大的一组定位。
    hits.sort(key=lambda h: (h.order, h.a))
    best = [0] * len(hits)
    back = [-1] * len(hits)
    for i, h in enumerate(hits):
        best[i] = h.weight
        for t in range(i):
            g = hits[t]
            if g.order < h.order and g.b <= h.a and best[t] + h.weight > best[i]:
                best[i], back[i] = best[t] + h.weight, t
    chosen: list[_Hit] = []
    if hits:
        i = max(range(len(hits)), key=lambda x: (best[x], x))   # 同分偏向较新的章
        while i != -1:
            chosen.append(hits[i])
            i = back[i]
        chosen.reverse()

    # 3. 已对齐的一端在相邻已定位章之间精修切点；未对齐的一端停在锚点处、不可信。
    #    精修（含相邻两章争同一截）可能把一端翻成不可信：按最终两端重检认定门槛，
    #    不达标的锚点链章剔除后重算相邻边界，直到稳定。精确整章命中始终保留。
    while True:
        located = _refine(chosen, pool, text, breaks)
        keep = [h for h, loc in zip(chosen, located)
                if not (h.head or h.tail)
                or _share_ok(h.weight, len(norms[id(pool[h.order])]),
                             loc.start_ok, loc.end_ok)]
        if len(keep) == len(chosen):
            break
        chosen = keep

    # 4. 短章只在章序相邻的已确认章之间按顺序精确查找。
    order_of = {id(c): o for o, c in enumerate(pool)}
    short_found: list[_Located] = []
    for order, orig in shorts:
        p = norms[id(orig)]
        before = [loc for loc in located if order_of[id(loc.chapter)] < order]
        after = [loc for loc in located if order_of[id(loc.chapter)] > order]
        lo = before[-1].end if before else 0
        if short_found and order_of[id(short_found[-1].chapter)] < order:
            lo = max(lo, short_found[-1].end)
        hi = after[0].start if after else len(text)
        pos = text.find(p, lo, hi) if hi > lo else -1
        if pos != -1:
            short_found.append(_Located(orig, pos, pos + len(p), True, True))
    if short_found and not located:
        if 2 * sum(len(norms[id(loc.chapter)]) for loc in short_found) < len(text):
            short_found = []            # 只有零星短章命中：证据不足，不算合集
    located.extend(short_found)
    located.sort(key=lambda loc: loc.start)
    return located


def _has_published_fragment(segment: str, works: list[str]) -> bool:
    """segment 是否含任一已发表作品的 14 字精确片段（低复杂度片段不算）。"""
    flen = _INDEX_FLEN
    grams = {segment[i:i + flen] for i in range(len(segment) - flen + 1)}
    if not grams:
        return False
    for p in works:
        for j in range(len(p) - flen + 1):
            frag = p[j:j + flen]
            if frag in grams and len(set(frag)) >= _FRAG_MIN_DISTINCT:
                return True
    return False


def _extra_spans(located: list[_Located], text: str,
                 unconfirmed: list[str]) -> list[tuple[int, int]]:
    """章间与卷末的番外区间：两侧边界可信、满 _EXTRA_MIN_CHARS 归一化字符，且不含
    任何未认定已发表作品的 14 字片段（残篇、长引用、半截正篇留在合集里）。卷首不复制。"""
    spans: list[tuple[int, int]] = []
    for prev, nxt in zip(located, located[1:]):
        if prev.end_ok and nxt.start_ok and nxt.start - prev.end >= _EXTRA_MIN_CHARS:
            spans.append((prev.end, nxt.start))
    if located:
        last = located[-1]
        if last.end_ok and len(text) - last.end >= _EXTRA_MIN_CHARS:
            spans.append((last.end, len(text)))
    return [(g0, g1) for g0, g1 in spans
            if not _has_published_fragment(text[g0:g1], unconfirmed)]


# ---- 主循环 ----

@dataclass
class MergeItem:
    chapter: Chapter
    absorbed: list[Chapter] = field(default_factory=list)  # 被替换的原分章
    # 番外剩余区间（合集归一化坐标，章间/卷末，边界可信、满 100 字、无已发表来源）
    extra_spans: list[tuple[int, int]] = field(default_factory=list)
    # 部分认定：(分章, 章首未找到字数, 章尾未找到字数)，供提示文案
    partial: list[tuple[Chapter, int, int]] = field(default_factory=list)

    @property
    def replaced(self) -> bool:
        return bool(self.absorbed)


@dataclass
class MergePlan:
    items: list[MergeItem]
    unconfirmed: list[Chapter]                      # 关键词候选但覆盖数为 0
    overlaps: list[tuple[Chapter, Chapter]]         # (未选新合集, 先选合集)
    uncertain: list[Chapter]                        # 保留字段，恒空


def _is_candidate(index: int, cur: Chapter, cur_norm: str, base_lens: list[int]) -> bool:
    """合集入口筛选：系列前两篇按普通分章；从第三篇起，标题含合集关键词直接查，
    否则正文达到之前最近两篇普通分章（跳过已识别合集与独立通知）合计字数的 90%
    就查。之前不足两篇普通分章时不按字数查（单篇基数太容易误入）。"""
    if index < 2:
        return False
    if _title_has_keyword(cur.title):
        return True
    if len(base_lens) < 2:
        return False
    total = base_lens[-1] + base_lens[-2]
    return total > 0 and 10 * len(cur_norm) >= 9 * total


def plan_merge(chapters: list[Chapter]) -> MergePlan:
    ordered = sort_chapters(chapters)
    norms = {id(c): _normalize_for_match(_decode_text(c.content_bytes)) for c in ordered}
    active: list[MergeItem] = []
    pool: list[Chapter] = []                        # 可被合集覆盖的普通作品
    base_lens: list[int] = []                       # 普通分章字数（90% 入口筛选用）
    covered: dict[int, MergeItem] = {}              # 已吸收分章 id → 选中合集项
    unconfirmed: list[Chapter] = []
    overlaps: list[tuple[Chapter, Chapter]] = []
    uncertain: list[Chapter] = []

    def ordinary(ch: Chapter) -> None:
        if (norms[id(ch)] and not _title_has_keyword(ch.title)
                and not _is_independent(ch.title)):
            base_lens.append(len(norms[id(ch)]))

    for index, ch in enumerate(ordered):
        norm = norms[id(ch)]
        if not _is_candidate(index, ch, norm, base_lens):
            active.append(MergeItem(ch))
            pool.append(ch)
            ordinary(ch)
            continue
        located = _anchor_locate(pool, norms, norm, ch.content_bytes)
        if not located:
            active.append(MergeItem(ch))
            if _title_has_keyword(ch.title):
                unconfirmed.append(ch)
            else:
                # 过了字数门却查不到已发表分章：照常作为普通作品保留。
                pool.append(ch)
                ordinary(ch)
            continue
        mids = {id(loc.chapter) for loc in located}
        matched = [c for c in pool if id(c) in mids]   # 章序
        kept = next((covered[id(o)] for o in matched if id(o) in covered), None)
        if kept is not None:
            # 重叠：保留先选合集，后发合集不入总 TXT，其余由原分章补齐。
            overlaps.append((ch, kept.chapter))
            continue
        # 无重叠：选中合集整篇，替换被覆盖分章，插在被替换的最后一章位置。
        others = ([norms[id(c)] for c in pool if id(c) not in mids]
                  + [norms[id(c)] for c in unconfirmed])
        item = MergeItem(
            ch, absorbed=matched,
            extra_spans=_extra_spans(located, norm, others),
            partial=[(loc.chapter, loc.missing_head, loc.missing_tail)
                     for loc in located if loc.missing_head or loc.missing_tail],
        )
        last = matched[-1]
        new_active: list[MergeItem] = []
        for it in active:
            if id(it.chapter) in mids:
                if it.chapter is last:
                    new_active.append(item)
            else:
                new_active.append(it)
        active = new_active
        for o in matched:
            covered[id(o)] = item
    return MergePlan(active, unconfirmed, overlaps, uncertain)


def _label(chapter: Chapter) -> str:
    return chapter.title or chapter.number


def _norm_byte_offsets(content_bytes: bytes) -> tuple[str, list[int], list[int]] | None:
    """归一化文本 ＋ 每个归一化字符对应原文的起止字节（番外逐字节切点）。

    starts[i] / ends[i] = 产生 norm[i] 的原文字符（或插图提示整段）的起止字节。
    原文非合法 UTF-8，或逐字符重建与 _normalize_for_match 整体结果不一致（组合标记
    等 NFKC 交互）时返回 None——切点不可信，调用方让剩余内容整段随合集保留。
    """
    try:
        text = content_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return None
    char_byte: list[int] = []
    b = 0
    for ch in text:
        char_byte.append(b)
        b += len(ch.encode("utf-8"))
    char_byte.append(b)
    illus = {m.start(): m.end() for m in _ILLUSTRATION_RE.finditer(text)}
    norm_chars: list[str] = []
    starts: list[int] = []
    ends: list[int] = []
    i, n = 0, len(text)
    while i < n:
        if i in illus:
            norm_chars.append(_ILLUSTRATION_PLACEHOLDER)
            starts.append(char_byte[i])
            ends.append(char_byte[illus[i]])
            i = illus[i]
            continue
        for c in unicodedata.normalize("NFKC", text[i]):
            if not c.isspace() and unicodedata.category(c) != "Cf":
                norm_chars.append(c)
                starts.append(char_byte[i])
                ends.append(char_byte[i + 1])
        i += 1
    norm = "".join(norm_chars)
    if norm != _normalize_for_match(text):
        return None
    return norm, starts, ends


def _last_line_start(raw: bytes, a: int, b: int) -> int | None:
    """raw[a:b]（纯空白）里最后一个换行之后的位置；没有换行返回 None。"""
    cut = max(raw.rfind(b"\n", a, b), raw.rfind(b"\r", a, b))
    return None if cut == -1 else cut + 1


def _first_line_end(raw: bytes, a: int, b: int) -> int | None:
    """raw[a:b]（纯空白）里第一个换行符（\\r\\n、\\n 或单独 \\r）之后的位置；没有返回 None。"""
    found = [x for x in (raw.find(b"\n", a, b), raw.find(b"\r", a, b)) if x != -1]
    if not found:
        return None
    i = min(found)
    if raw[i:i + 2] == b"\r\n" and i + 2 <= b:
        return i + 2
    return i + 1


def _span_bytes(raw: bytes, starts: list[int], ends: list[int],
                g0: int, g1: int) -> bytes:
    """把归一化区间 [g0, g1) 按整行切回原文字节。

    起点：番外首字与上一章末字之间有换行时，从首字所在行的行首开切（保留行首
    缩进、不带前面的空行）；同一行时紧接上一章末字。终点：末字之后有换行时切到
    第一个换行符之后（保留番外自身的行尾 \\r\\n / \\n，剥离多余空行）；同一行紧接
    下一章（或卷末没有换行）时止于末字。章间、卷末同一规则。
    """
    prev_end, first = ends[g0 - 1], starts[g0]
    line = _last_line_start(raw, prev_end, first)
    lo = prev_end if line is None else line
    last_end = ends[g1 - 1]
    limit = starts[g1] if g1 < len(starts) else len(raw)
    line = _first_line_end(raw, last_end, limit)
    hi = last_end if line is None else line
    return raw[lo:hi]


def _extra_copy_bytes(items: list[MergeItem]) -> list[bytes]:
    """入选合集里章间、卷末的番外区间 → 逐字节番外副本（无标题包裹）。

    计数与定位用归一化文本，复制时按原文字节整行切片，保留缩进与原始换行符。
    切点映射不可信时整段随合集保留，不另存。
    """
    copies: list[bytes] = []
    for it in items:
        if not it.replaced or not it.extra_spans:
            continue
        raw = it.chapter.content_bytes
        mapped = _norm_byte_offsets(raw)
        if mapped is None:
            continue
        _norm, starts, ends = mapped
        for g0, g1 in it.extra_spans:
            inside = ends[g0 - 1] > starts[g0] if 0 < g0 < len(starts) else True
            if g1 < len(starts) and ends[g1 - 1] > starts[g1]:
                inside = True               # 切点落在一个原文字符（如 ﬃ）展开的中间
            if 0 < g0 < g1 <= len(starts) and not inside:
                copies.append(_span_bytes(raw, starts, ends, g0, g1))
    return copies


def _partial_notes(items: list[MergeItem]) -> list[str]:
    """部分认定提示：某章只有一端对齐，总 TXT 以合集为准，未找到的那截写明字数。"""
    notes: list[str] = []
    for it in items:
        for chapter, head, tail in it.partial:
            missing = "、".join(
                f"{side}约 {n} 字" for side, n in (("章首", head), ("章尾", tail)) if n
            )
            notes.append(
                f"合集「{_label(it.chapter)}」中「{_label(chapter)}」{missing}未找到，"
                f"总 TXT 以合集为准，原分章文件已保留"
            )
    return notes


def merge_for_output_full(chapters, meta, timestamp) -> tuple[bytes, str, list[bytes]]:
    """产出总 TXT 字节、提示文案，以及番外副本字节列表（章间/卷末，无则空）。"""
    header = (render_header(meta, timestamp) + "\n\n").encode("utf-8")
    adopt = "检测到作者完整总集「{}」，直接采用，不再重复合并章节。"
    plan = plan_merge(chapters)
    items = plan.items
    extras = _extra_copy_bytes(items)
    # 唯一直接采用路径：plan 只剩单项且该合集真实覆盖了其余全部作品
    # （基于逐章匹配结果，而非标题关键词/首章包含的启发式）。
    # 阶段合集与总合集统一走覆盖逻辑，末尾合集只含部分章节时不会丢章。
    if len(items) == 1 and items[0].replaced:
        chosen = items[0].chapter
        note = "；".join([adopt.format(_label(chosen))] + _partial_notes(items))
        # 直接采用时若有后发合集因重叠被跳过，必须告知（其内容不进总 TXT）。
        for new, _ in plan.overlaps:
            note += (f"；合集「{_label(new)}」与已选合集重叠，"
                     f"未纳入总 TXT（作者原文件仍保留）")
        return header + chosen.content_bytes + b"\n", note, extras
    # 故事内容（合集＋分章）在前，独立保留的请假/番外挪到末尾，各自保持相对顺序。
    # 已发生替换的合集即使标题含「番外」也属于故事线，不得挪到末尾。
    story = [it.chapter for it in items
             if it.replaced or not _is_independent(it.chapter.title)]
    indep = [it.chapter for it in items
             if not it.replaced and _is_independent(it.chapter.title)]
    data = _merge_ordered(story + indep, meta, timestamp)
    notes: list[str] = []
    final_ids = {id(it.chapter) for it in items}
    for it in items:
        if it.replaced:
            names = "、".join(_label(c) for c in it.absorbed)
            notes.append(f"合集「{_label(it.chapter)}」已替换其覆盖的作品：{names}")
    notes.extend(_partial_notes(items))
    for new, kept in plan.overlaps:
        notes.append(
            f"合集「{_label(new)}」与已选合集「{_label(kept)}」重叠，"
            f"保留先选合集，其余章节由原分章补齐"
        )
    kept = [c for c in plan.unconfirmed if id(c) in final_ids]
    if kept:
        notes.append("保留覆盖范围未确认的作品（可能含独有正文）："
                     + "、".join(_label(c) for c in kept))
    return data, "；".join(notes), extras


def merge_for_output(chapters, meta, timestamp) -> tuple[bytes, str]:
    """总 TXT 字节与提示文案（番外副本由 merge_for_output_full 另行返回）。"""
    data, note, _extras = merge_for_output_full(chapters, meta, timestamp)
    return data, note
