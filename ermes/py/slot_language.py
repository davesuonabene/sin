"""
ERMES Deterministic Slot, Pool & Bracketed Field Operator Engine (Python)

Provides cross-language bit-identical PRNG (SplitMix32 + Mulberry32)
matching `ermes/ts/slotLanguage.ts` and evaluates hierarchical Field Operators:
- Top-level (unbracketed): Global Scope (spans or subdivides Ancestor Master Global Length `G`)
- `[ ... ]`: Cycle Scope (refreshes every Cycle Trigger `cycle_idx` and subdivides Cycle Length `C`)
- `< ... >`: Sequential Event Scope (advances 1 item per active Event Request `event_idx`)
"""

import math
import random as _py_random
import re
from typing import Any, Callable, Dict, List, Optional, Tuple


def _imul32(a: int, b: int) -> int:
    return ((a & 0xFFFFFFFF) * (b & 0xFFFFFFFF)) & 0xFFFFFFFF


def hash_seed(base_seed: int, index: int = 0, salt: int = 0, extra_salt: int = 0) -> int:
    """32-bit SplitMix32 avalanching hash (bit-identical to TypeScript `hashSeed`)."""
    h = (
        (int(base_seed) & 0xFFFFFFFF)
        ^ _imul32(int(index) & 0xFFFFFFFF, 0x9E3779B9)
        ^ _imul32(int(salt) & 0xFFFFFFFF, 0x85EBCA6B)
        ^ _imul32(int(extra_salt) & 0xFFFFFFFF, 0xC2B2AE35)
    ) & 0xFFFFFFFF
    h = _imul32(h ^ (h >> 16), 0x7FEB352D)
    h = _imul32(h ^ (h >> 15), 0x846CA68B)
    return (h ^ (h >> 16)) & 0xFFFFFFFF


def mulberry32(seed: int) -> Callable[[], float]:
    """Fast, deterministic 32-bit PRNG returning floats in [0, 1) (bit-identical to TypeScript `mulberry32`)."""
    state = (int(seed) & 0xFFFFFFFF) or 1

    def next_float() -> float:
        nonlocal state
        state = (state + 0x6D2B79F5) & 0xFFFFFFFF
        t = _imul32(state ^ (state >> 15), 1 | state)
        t = ((t + _imul32(t ^ (t >> 7), 61 | t)) ^ t) & 0xFFFFFFFF
        return ((t ^ (t >> 14)) & 0xFFFFFFFF) / 4294967296.0

    return next_float


def normalize_numeric_seed(val: Any, fallback: int = 0) -> int:
    """Convert any string or numeric seed value into a stable 32-bit unsigned integer."""
    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
        fval = float(val)
        if 0.0 < fval < 1.0:
            return int(math.floor(fval * 10000.0))
        return int(math.floor(fval + 0.5)) & 0xFFFFFFFF

    s = str(val if val is not None else "").strip()
    if not s:
        return int(fallback) & 0xFFFFFFFF

    try:
        parsed = float(s)
        if math.isfinite(parsed):
            if 0.0 < parsed < 1.0:
                return int(math.floor(parsed * 10000.0))
            return int(math.floor(parsed + 0.5)) & 0xFFFFFFFF
    except (ValueError, TypeError):
        pass

    # FNV-1a string hash for non-numeric tokens
    h = 0x811C9DC5
    for ch in s:
        h ^= ord(ch)
        h = _imul32(h, 0x01000193)
    return h & 0xFFFFFFFF


def wrap_slot_index(slot_index: Any, upstream_slot_count: Any) -> int:
    """Modulo-wraps a requested slot index around the available upstream slot count N >= 1."""
    try:
        safe_count = max(1, int(math.floor(float(upstream_slot_count or 1))))
    except (ValueError, TypeError):
        safe_count = 1
    try:
        idx = int(math.floor(float(slot_index or 0)))
    except (ValueError, TypeError):
        idx = 0
    return ((idx % safe_count) + safe_count) % safe_count


def get_pool_permutation_order(length: int, pool_seed: Any, node_id: int = 0) -> List[int]:
    """
    Computes a deterministic Fisher-Yates permutation of `[0, 1, ..., length - 1]`
    driven by `pool_seed` and `node_id` (bit-identical to TypeScript `getPoolPermutationOrder`).
    - When `pool_seed <= 0` (`global_seed == 0`), returns the identity order `[0, 1, ..., length - 1]`.
    - When `pool_seed > 0`, returns a deterministically shuffled index mapping.
    """
    n = max(0, int(length or 0))
    indices = list(range(n))
    seed_int = normalize_numeric_seed(pool_seed, 0)
    if seed_int <= 0 or n <= 1:
        return indices
    prng = mulberry32(hash_seed(seed_int, int(node_id or 0), 0x7001))
    for i in range(n - 1, 0, -1):
        j = int(math.floor(prng() * (i + 1)))
        indices[i], indices[j] = indices[j], indices[i]
    return indices


def permute_pool_items(items: List[Any], pool_seed: Any, node_id: int = 0) -> List[Any]:
    """Returns a copy of `items` reordered deterministically by `pool_seed` (keeping `pool_seed == 0` as user order)."""
    if not isinstance(items, list) or len(items) <= 1:
        return list(items) if isinstance(items, list) else []
    order = get_pool_permutation_order(len(items), pool_seed, node_id)
    return [items[idx] for idx in order]


def is_random_token(token: Any) -> bool:
    t = str(token if token is not None else "").strip().lower()
    return t in ("rand", "random")


def is_default_slot_token(token: Any) -> bool:
    t = str(token if token is not None else "").strip().lower()
    return t in ("*", "default", "active")


def is_pool_index_token(expr: Any) -> bool:
    raw = str(expr if expr is not None else "").strip()
    return bool(re.match(r"^-?\d+$", raw))


def is_external_pool_item(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    return bool(
        item.get("is_external")
        or item.get("source") == "external"
        or str(item.get("id") or "").startswith("ext:")
    )


def is_inline_pool_item(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    fp = str(item.get("absolute_path") or item.get("filepath") or item.get("path") or "").strip()
    return bool(
        item.get("is_inline")
        or item.get("source") == "inline"
        or str(item.get("id") or "").startswith("inline:")
        or (isinstance(item.get("sequence"), list) and not fp)
    )


DEFAULT_REGION_RAMP_SEC = 0.010

_REGION_OUTER_RE = re.compile(r"^(?:@|at)\s*\((.*)\)$", re.IGNORECASE)
_REGION_CANDIDATE_RE = re.compile(r"^(?:@|\bat\s*\()", re.IGNORECASE)
_REGION_RANGE_RE = re.compile(
    r"^\s*([+-]?(?:\d+(?:\.\d+)?|\.\d+))\s*(ms|s|bars?|b)?\s*\.\.\s*([+-]?(?:\d+(?:\.\d+)?|\.\d+))\s*(ms|s|bars?|b)?\s*$",
    re.IGNORECASE,
)
_REGION_NUMBER_RE = re.compile(r"^\s*([+-]?(?:\d+(?:\.\d+)?|\.\d+))\s*$")
_REGION_RAMP_RE = re.compile(
    r"^\s*(?:ramp\s*=\s*)?([+-]?(?:\d+(?:\.\d+)?|\.\d+))\s*(ms|s)?\s*$",
    re.IGNORECASE,
)


def _norm_region_time_unit(raw_unit: Optional[str]) -> str:
    u = (raw_unit or "s").strip().lower()
    if u == "ms":
        return "ms"
    if u in ("b", "bar", "bars"):
        return "bar"
    return "s"


def _clean_zero(val: float, digits: int = 9) -> float:
    r = round(float(val), digits)
    return 0.0 if r == 0.0 else r


def is_region_token_candidate(token: Any) -> bool:
    """Returns True if `token` looks like a `@(...)` or `at(...)` region selector (valid or malformed)."""
    raw = str(token if token is not None else "").strip()
    if not raw:
        return False
    return bool(_REGION_CANDIDATE_RE.match(raw))


def parse_region_selector_token(token: Any) -> Optional[Dict[str, Any]]:
    """Parses `@(start..end, value[, ramp])` or `at(start..end, value[, ramp])` identically."""
    raw = str(token if token is not None else "").strip()
    if not raw:
        return None
    m_outer = _REGION_OUTER_RE.match(raw)
    if not m_outer:
        return None
    inner = m_outer.group(1)
    parts = [p.strip() for p in inner.split(",")]
    if len(parts) not in (2, 3) or any(not p for p in parts):
        return None

    m_range = _REGION_RANGE_RE.match(parts[0])
    if not m_range:
        return None
    try:
        start_val = float(m_range.group(1))
        end_val = float(m_range.group(3))
    except (ValueError, TypeError):
        return None
    if not (math.isfinite(start_val) and math.isfinite(end_val)):
        return None
    start_unit = _norm_region_time_unit(m_range.group(2))
    end_unit = _norm_region_time_unit(m_range.group(4))
    if start_val < 0.0 or end_val < 0.0:
        return None

    start_is_bar = start_unit == "bar"
    end_is_bar = end_unit == "bar"
    if start_is_bar == end_is_bar:
        cmp_start = start_val * 0.001 if start_unit == "ms" else start_val
        cmp_end = end_val * 0.001 if end_unit == "ms" else end_val
        if cmp_end <= cmp_start:
            return None

    m_val = _REGION_NUMBER_RE.match(parts[1])
    if not m_val:
        return None
    try:
        value = float(m_val.group(1))
    except (ValueError, TypeError):
        return None
    if not math.isfinite(value):
        return None

    ramp_val: Optional[float] = None
    ramp_unit: Optional[str] = None
    if len(parts) == 3:
        m_ramp = _REGION_RAMP_RE.match(parts[2])
        if not m_ramp:
            return None
        try:
            ramp_val = float(m_ramp.group(1))
        except (ValueError, TypeError):
            return None
        if not math.isfinite(ramp_val) or ramp_val < 0.0:
            return None
        ramp_unit = _norm_region_time_unit(m_ramp.group(2))

    return {
        "raw": raw,
        "start": start_val,
        "startUnit": start_unit,
        "end": end_val,
        "endUnit": end_unit,
        "ramp": ramp_val,
        "rampUnit": ramp_unit,
        "value": value,
    }


def is_region_selector_token(token: Any) -> bool:
    return parse_region_selector_token(token) is not None


def has_region_selector(expr: Any) -> bool:
    """Returns True if `expr` contains any `@(...)` or `at(...)` region selector token."""
    raw = str(expr if expr is not None else "").strip()
    if not raw or ("@" not in raw and "at" not in raw.lower()):
        return False
    return any(is_region_token_candidate(tok) for tok in lex_field_operator(raw))


def is_range_operator_token(token: Any) -> Optional[Tuple[float, float]]:
    """Parses a range operator token such as '-12..12', '0.1..0.9', or 'rand(-5, 5)'."""
    raw = str(token if token is not None else "").strip()
    if not raw:
        return None

    func_match = re.match(
        r"^(?:rand|random)\s*\(\s*(-?\d+(?:\.\d+)?)\s*[,;:]\s*(-?\d+(?:\.\d+)?)\s*\)$",
        raw,
        re.IGNORECASE,
    )
    if func_match:
        try:
            a = float(func_match.group(1))
            b = float(func_match.group(2))
            if math.isfinite(a) and math.isfinite(b):
                return (min(a, b), max(a, b))
        except (ValueError, TypeError):
            pass

    dot_match = re.match(r"^(-?\d+(?:\.\d+)?)\s*\.\.\s*(-?\d+(?:\.\d+)?)$", raw)
    if dot_match:
        try:
            a = float(dot_match.group(1))
            b = float(dot_match.group(2))
            if math.isfinite(a) and math.isfinite(b):
                return (min(a, b), max(a, b))
        except (ValueError, TypeError):
            pass

    return None


_SINGLE_ASSET_FILENAME_RE = re.compile(
    r"^[^,\[\]<>]+\.(?:wav|mp3|ogg|flac|aif|aiff|m4a|mid|midi|seq)$",
    re.IGNORECASE,
)
_EXT_COUNT_RE = re.compile(
    r"\.(?:wav|mp3|ogg|flac|aif|aiff|m4a|mid|midi|seq)\b",
    re.IGNORECASE,
)


def is_single_asset_filename_literal(raw: str) -> bool:
    trimmed = raw.strip()
    if not trimmed or re.search(r"[,\[\]<>]", trimmed):
        return False
    if not _SINGLE_ASSET_FILENAME_RE.match(trimmed):
        return False
    return len(_EXT_COUNT_RE.findall(trimmed)) == 1


def lex_field_operator(expr: Any) -> List[str]:
    """
    Lexical scanner for Field Operator strings.
    Treats whitespace, commas (`,`), and bracket boundaries (`[`, `]`, `<`, `>`) as element dividers,
    while preserving quoted strings and `rand(a, b)` function calls as atomic tokens.
    """
    raw = str(expr if expr is not None else "").strip()
    if not raw:
        return []
    if is_single_asset_filename_literal(raw):
        return [raw]

    pattern = re.compile(
        r'"([^"]+)"|\'([^\']+)\'|((?:rand|random)\s*\([^)]+\))|((?:@|\bat)\s*\([^)]*\))|(\[|\]|<|>)|[^\s,\[\]<>]+',
        re.IGNORECASE,
    )
    tokens: List[str] = []
    for match in pattern.finditer(raw):
        if match.group(1) is not None:
            q = match.group(1).strip()
            if q:
                tokens.append(q)
        elif match.group(2) is not None:
            q = match.group(2).strip()
            if q:
                tokens.append(q)
        elif match.group(3) is not None:
            tokens.append(match.group(3).strip())
        elif match.group(4) is not None:
            tokens.append(match.group(4))
        else:
            atom = (match.group(0) or "").strip()
            if atom:
                tokens.append(atom)
    return tokens


def tokenize_field_operator(expr: Any) -> List[str]:
    """Flat tokenizer returning leaf tokens (stripping structural brackets) for legacy callers."""
    return [tok for tok in lex_field_operator(expr) if tok not in ("[", "]", "<", ">")]


_AST_CACHE_MAX = 256
_ast_cache: Dict[str, Dict[str, Any]] = {}


def parse_field_operator_ast(expr: Any) -> Dict[str, Any]:
    """
    Parses a Field Operator string into a hierarchical AST:
    - Outer `wrapper_group` subdivides the Parent Master's Wrapper Cycle (`W`)
    - `[ ... ]` `cycle_group` refreshes each Local Cycle Trigger and subdivides the Local Cycle Length (`C`)
    - `< ... >` `event_group` advances sequentially on each active Event Request
    """
    if isinstance(expr, dict) and "kind" in expr:
        if expr["kind"] == "wrapper_group":
            return expr
        if expr["kind"] == "global_group":
            return {"kind": "wrapper_group", "items": expr.get("items", [])}
        return {"kind": "wrapper_group", "items": [expr]}

    cache_key = str(expr if expr is not None else "").strip()
    cached = _ast_cache.get(cache_key)
    if cached is not None:
        return cached

    lexemes = lex_field_operator(cache_key)
    pos = 0
    next_token_index = 0
    next_group_index = 0

    def parse_items(closing_bracket: Optional[str] = None) -> List[Dict[str, Any]]:
        nonlocal pos, next_token_index, next_group_index
        items: List[Dict[str, Any]] = []
        while pos < len(lexemes):
            tok = lexemes[pos]
            if closing_bracket and tok == closing_bracket:
                pos += 1
                break
            if tok in ("]", ">"):
                pos += 1
                continue
            if tok == "[":
                pos += 1
                g_idx = next_group_index
                next_group_index += 1
                children = parse_items("]")
                if children:
                    items.append({"kind": "cycle_group", "items": children, "groupIndex": g_idx})
            elif tok == "<":
                pos += 1
                g_idx = next_group_index
                next_group_index += 1
                children = parse_items(">")
                if children:
                    items.append({"kind": "event_group", "items": children, "groupIndex": g_idx})
            else:
                pos += 1
                t_idx = next_token_index
                next_token_index += 1
                parsed_reg = parse_region_selector_token(tok)
                if parsed_reg is not None:
                    items.append({"kind": "region", **parsed_reg, "tokenIndex": t_idx})
                else:
                    items.append({"kind": "atom", "value": tok, "tokenIndex": t_idx})
        return items

    ast = {"kind": "wrapper_group", "items": parse_items(None)}
    if len(_ast_cache) >= _AST_CACHE_MAX:
        oldest_key = next(iter(_ast_cache))
        _ast_cache.pop(oldest_key, None)
    _ast_cache[cache_key] = ast
    return ast


def is_field_operator_expression(expr: Any, pool_items: Optional[List[Any]] = None) -> bool:
    """Returns True if `expr` is an active Field Operator (brackets, rand, range, or multi-token list)."""
    raw = str(expr if expr is not None else "").strip()
    if not raw:
        return False

    unwrapped: Optional[str] = None
    if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"' and '"' not in raw[1:-1]:
        unwrapped = raw[1:-1].strip()
    elif len(raw) >= 2 and raw[0] == "'" and raw[-1] == "'" and "'" not in raw[1:-1]:
        unwrapped = raw[1:-1].strip()
    if unwrapped is not None:
        return is_random_token(unwrapped) or (is_range_operator_token(unwrapped) is not None)

    if (
        isinstance(pool_items, list)
        and pool_items
        and not re.search(r"[,\[\]<>]", raw)
        and not is_random_token(raw)
        and is_range_operator_token(raw) is None
    ):
        lower = raw.lower()
        for item in pool_items:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip().lower()
            name_stem = re.sub(r"\.[^.]+$", "", name)
            fp = str(item.get("filepath") or item.get("absolute_path") or "").strip()
            base = re.split(r"[\\/]", fp)[-1].lower() if fp else ""
            base_stem = re.sub(r"\.[^.]+$", "", base)
            if lower in (name, name_stem, base, base_stem):
                return False

    if re.search(r"[\[\]<>]", raw):
        return len(tokenize_field_operator(raw)) > 0

    tokens = tokenize_field_operator(raw)
    if not tokens:
        return False
    if len(tokens) > 1:
        return True
    single = tokens[0]
    return (
        is_random_token(single)
        or (is_range_operator_token(single) is not None)
        or is_region_token_candidate(single)
    )


def is_calculated_pool_query(expr: Any, pool_items: Optional[List[Any]] = None) -> bool:
    """Returns True when `expr` is a calculated pool lookup (index or field operator, not a direct name call)."""
    raw = str(expr if expr is not None else "").strip()
    if not raw:
        return False
    if is_pool_index_token(raw):
        return True
    return is_field_operator_expression(raw, pool_items)


def _region_error_message(tok: str) -> str:
    if "(" in tok and ")" not in tok:
        return (
            f"Unclosed '(' in region selector '{tok}'. "
            "Hint: use '@(start..end, value)' or 'at(start..end, value, ramp)'."
        )
    m_outer = _REGION_OUTER_RE.match(tok.strip())
    if m_outer:
        parts = [p.strip() for p in m_outer.group(1).split(",")]
        if len(parts) in (2, 3) and parts[0]:
            m_range = _REGION_RANGE_RE.match(parts[0])
            if m_range:
                try:
                    sv = float(m_range.group(1))
                    ev = float(m_range.group(3))
                    su = _norm_region_time_unit(m_range.group(2))
                    eu = _norm_region_time_unit(m_range.group(4))
                    if sv < 0.0:
                        return f"Region start must be >= 0 in '{tok}'."
                    if (su == "bar") == (eu == "bar"):
                        cs = sv * 0.001 if su == "ms" else sv
                        ce = ev * 0.001 if eu == "ms" else ev
                        if ce <= cs:
                            return f"Region end must be strictly greater than start in '{tok}'."
                except (ValueError, TypeError):
                    pass
            if len(parts) == 3 and parts[2]:
                m_ramp = _REGION_RAMP_RE.match(parts[2])
                if m_ramp:
                    try:
                        if float(m_ramp.group(1)) < 0.0:
                            return f"Region ramp must be >= 0 in '{tok}'."
                    except (ValueError, TypeError):
                        pass
    return (
        f"Invalid region selector '{tok}'. "
        "Hint: use '@(start..end, value)' or 'at(start..end, value, ramp)' "
        "(units: s, ms, or b/bar/bars when tempo is set)."
    )


def validate_field_operator_expression(
    expr: Any,
    kind: str = "numeric",
    *,
    allow_regions: bool = True,
    has_tempo: Optional[bool] = None,
) -> Optional[str]:
    """Validate a Field Operator expression string; returns an error message or None when valid."""
    if not isinstance(expr, str) or not expr.strip():
        return "Field Operator expression must be a non-empty string."
    raw = expr.strip()
    if kind == "pool" and is_single_asset_filename_literal(raw):
        return None

    lexemes = lex_field_operator(raw)

    stack: List[List[Any]] = []
    leaf_count = 0
    region_tokens: List[Dict[str, Any]] = []
    non_region_tokens: List[str] = []

    for tok in lexemes:
        if not tok:
            continue
        if tok in ("[", "<"):
            if stack:
                stack[-1][1] += 1
            stack.append([tok, 0])
            continue
        if tok in ("]", ">"):
            if not stack:
                return f"Unmatched closing bracket '{tok}' in Field Operator '{raw}'."
            opener, count = stack.pop()
            expected = "]" if opener == "[" else ">"
            if tok != expected:
                return f"Mismatched bracket '{opener}...{tok}' in Field Operator '{raw}' (expected '{expected}')."
            if count == 0:
                return f"Empty bracket group '{opener}{tok}' in Field Operator '{raw}'."
            continue

        if is_region_token_candidate(tok):
            if kind != "numeric" or not allow_regions:
                return (
                    f"Region selectors ('@(...)' / 'at(...)') are only supported on bus gain chain parameters "
                    "(pre/post/fader 'gain_db' or 'gain')."
                )
            if stack:
                return f"Region selector cannot be nested inside '[...]' or '<...>' brackets in '{raw}'."
            parsed = parse_region_selector_token(tok)
            if parsed is None:
                return _region_error_message(tok)
            if (parsed["startUnit"] == "bar" or parsed["endUnit"] == "bar") and has_tempo is False:
                return (
                    f"Region selector uses bar units ('{tok}') but the graph has no tempo (BPM). "
                    "Hint: set a valid BPM or specify times in seconds ('s'/'ms')."
                )
            region_tokens.append(parsed)
            leaf_count += 1
            continue

        if stack:
            stack[-1][1] += 1
        leaf_count += 1
        non_region_tokens.append(tok)
        if kind == "numeric":
            if not is_random_token(tok) and is_range_operator_token(tok) is None:
                try:
                    num = float(tok)
                    if not math.isfinite(num):
                        raise ValueError("non-finite")
                except (ValueError, TypeError):
                    return (
                        f"Invalid numeric token '{tok}' in Field Operator '{raw}'. "
                        "Hint: use finite numbers, 'rand'/'random', 'min..max', 'rand(min, max)', "
                        "or '@(start..end, value)' / 'at(start..end, value)'."
                    )
        elif kind == "slot":
            if (
                not is_default_slot_token(tok)
                and not is_pool_index_token(tok)
                and not is_random_token(tok)
                and is_range_operator_token(tok) is None
            ):
                return (
                    f"Invalid slot token '{tok}' in Field Operator '{raw}'. "
                    "Hint: use integers, '*', 'rand'/'random', 'min..max', or 'rand(min, max)'."
                )

    if stack:
        opener = stack[-1][0]
        expected = "]" if opener == "[" else ">"
        return f"Unclosed bracket '{opener}' in Field Operator '{raw}' (missing '{expected}')."
    if leaf_count == 0:
        return f"Field Operator '{raw}' contains no tokens."
    if region_tokens:
        if len(non_region_tokens) > 1:
            return (
                "Region expressions accept at most one finite numeric base value plus one or more "
                "'@(start..end, value)' / 'at(start..end, value)' clauses."
            )
        if len(non_region_tokens) == 1:
            bt = non_region_tokens[0]
            if is_random_token(bt) or is_range_operator_token(bt) is not None:
                return (
                    "Region expressions accept at most one finite numeric base value plus one or more "
                    "'@(start..end, value)' / 'at(start..end, value)' clauses."
                )
    return None


def _region_time_to_sec(val: float, unit: str, bpm: Optional[float]) -> float:
    if unit == "ms":
        return float(val) * 0.001
    if unit == "bar":
        if bpm is None or not math.isfinite(float(bpm)) or float(bpm) <= 0.0:
            raise ValueError(
                "Region selector uses bar units but the graph has no tempo (BPM). "
                "Hint: set a valid BPM or specify times in seconds ('s'/'ms')."
            )
        return float(val) * 4.0 * (60.0 / float(bpm))
    return float(val)


def parse_region_expression(
    expr: Any,
    *,
    fallback: float = 0.0,
    bpm: Optional[float] = None,
) -> Dict[str, Any]:
    """Parse a region expression into a base value plus normalized second-domain regions."""
    has_tempo = bpm is not None and math.isfinite(float(bpm)) and float(bpm) > 0.0
    err = validate_field_operator_expression(expr, kind="numeric", allow_regions=True, has_tempo=has_tempo)
    if err:
        raise ValueError(err)

    lexemes = lex_field_operator(expr)
    base_value = float(fallback)
    has_explicit_base = False
    regions: List[Dict[str, Any]] = []

    for tok in lexemes:
        parsed = parse_region_selector_token(tok)
        if parsed is not None:
            start_sec = _region_time_to_sec(parsed["start"], parsed["startUnit"], bpm)
            end_sec = _region_time_to_sec(parsed["end"], parsed["endUnit"], bpm)
            if end_sec <= start_sec:
                raise ValueError(f"Region end must be strictly greater than start in '{parsed['raw']}'.")
            if parsed["ramp"] is None:
                ramp_sec = DEFAULT_REGION_RAMP_SEC
            else:
                ramp_sec = _region_time_to_sec(parsed["ramp"], parsed["rampUnit"] or "s", bpm)
            regions.append({
                "raw": parsed["raw"],
                "start_sec": start_sec,
                "end_sec": end_sec,
                "ramp_sec": ramp_sec,
                "value": float(parsed["value"]),
            })
        else:
            base_value = float(tok)
            has_explicit_base = True

    return {
        "base_value": base_value,
        "has_explicit_base": has_explicit_base,
        "regions": regions,
    }


def _region_alpha(region: Dict[str, Any], t: float, side: str) -> float:
    s = float(region["start_sec"])
    e = float(region["end_sec"])
    dur = e - s
    if dur <= 0.0:
        return 0.0
    eff_ramp = min(float(region["ramp_sec"]), 0.5 * dur)
    if eff_ramp <= 1e-12:
        if side == "left":
            return 1.0 if (s < t <= e) else 0.0
        return 1.0 if (s <= t < e) else 0.0
    if t <= s or t >= e:
        return 0.0
    if t < s + eff_ramp:
        return (t - s) / eff_ramp
    if t > e - eff_ramp:
        return (e - t) / eff_ramp
    return 1.0


def resolve_region_breakpoints(
    expr: Any,
    *,
    fallback: float = 0.0,
    bpm: Optional[float] = None,
    cut_start_sec: float = 0.0,
    cut_end_sec: Optional[float] = None,
) -> Dict[str, Any]:
    """Resolve a region expression into simplified piecewise-linear breakpoints (cut-relative & absolute source time)."""
    parsed = parse_region_expression(expr, fallback=fallback, bpm=bpm)
    base_val = float(parsed["base_value"])
    c_start = max(0.0, float(cut_start_sec))
    c_end: Optional[float] = float(cut_end_sec) if (cut_end_sec is not None and math.isfinite(float(cut_end_sec))) else None
    cut_dur: Optional[float] = max(0.0, c_end - c_start) if c_end is not None else None

    active_regions: List[Dict[str, Any]] = []
    for r in parsed["regions"]:
        if r["end_sec"] <= 0.0:
            continue
        if cut_dur is not None and r["start_sec"] >= cut_dur:
            continue
        active_regions.append(r)

    if not active_regions:
        return {
            "base_value": base_val,
            "cut_start_sec": _clean_zero(c_start),
            "cut_end_sec": _clean_zero(c_end) if c_end is not None else None,
            "breakpoints": [],
        }

    times: List[float] = []
    for r in active_regions:
        s = float(r["start_sec"])
        e = float(r["end_sec"])
        eff_r = min(float(r["ramp_sec"]), 0.5 * (e - s))
        times.extend([s, s + eff_r, e - eff_r, e])
    if cut_dur is not None:
        times.extend([0.0, cut_dur])

    def _in_cut(t: float) -> bool:
        if t < -1e-12:
            return False
        if cut_dur is not None and t > cut_dur + 1e-12:
            return False
        return True

    clamped_times = [
        0.0 if t < 0.0 else (cut_dur if (cut_dur is not None and t > cut_dur) else t)
        for t in times
        if _in_cut(t)
    ]
    clamped_times.sort()
    unique_times: List[float] = []
    for t in clamped_times:
        if not unique_times or abs(t - unique_times[-1]) > 1e-12:
            unique_times.append(t)

    def _eval_at(t: float, side: str) -> float:
        v = base_val
        for r in active_regions:
            a = _region_alpha(r, t, side)
            if a > 0.0:
                v = (1.0 - a) * v + a * float(r["value"])
        return v

    raw_pts: List[Tuple[float, float]] = []
    for t in unique_times:
        v_minus = _eval_at(t, "left")
        v_plus = _eval_at(t, "right")
        raw_pts.append((t, v_minus))
        if abs(v_plus - v_minus) > 1e-9:
            raw_pts.append((t, v_plus))

    # Drop exact duplicate (t, v) pairs
    dedup: List[Tuple[float, float]] = []
    for t, v in raw_pts:
        if dedup and abs(t - dedup[-1][0]) <= 1e-12 and abs(v - dedup[-1][1]) <= 1e-9:
            continue
        dedup.append((t, v))

    # Remove redundant collinear interior points
    simplified: List[Tuple[float, float]] = []
    for pt in dedup:
        while len(simplified) >= 2:
            t0, v0 = simplified[-2]
            t1, v1 = simplified[-1]
            t2, v2 = pt
            if abs(t2 - t0) > 1e-12 and t0 < t1 < t2:
                expected = v0 + (v2 - v0) * ((t1 - t0) / (t2 - t0))
                if abs(v1 - expected) <= 1e-6:
                    simplified.pop()
                    continue
            break
        simplified.append(pt)

    # Check if curve is effectively constant base
    if all(abs(v - base_val) <= 1e-6 for _, v in simplified):
        return {
            "base_value": base_val,
            "cut_start_sec": _clean_zero(c_start),
            "cut_end_sec": _clean_zero(c_end) if c_end is not None else None,
            "breakpoints": [],
        }

    # Trim leading base points except the last one before a change
    first_non_base = 0
    while first_non_base < len(simplified) and abs(simplified[first_non_base][1] - base_val) <= 1e-6:
        first_non_base += 1
    if first_non_base > 1:
        simplified = simplified[first_non_base - 1 :]

    # Trim trailing base points except the first one returning to base
    last_non_base = len(simplified) - 1
    while last_non_base >= 0 and abs(simplified[last_non_base][1] - base_val) <= 1e-6:
        last_non_base -= 1
    if last_non_base < len(simplified) - 2:
        simplified = simplified[: last_non_base + 2]

    breakpoints = [
        {
            "cut_time_sec": _clean_zero(t),
            "source_time_sec": _clean_zero(c_start + t),
            "value": _clean_zero(v),
        }
        for t, v in simplified
    ]

    return {
        "base_value": base_val,
        "cut_start_sec": _clean_zero(c_start),
        "cut_end_sec": _clean_zero(c_end) if c_end is not None else None,
        "breakpoints": breakpoints,
    }


def eval_breakpoints_at(
    breakpoints: List[Dict[str, Any]],
    t_sec: float,
    base_value: float,
    time_key: str = "source_time_sec",
) -> float:
    """Evaluate a sorted breakpoint lane at `t_sec` with half-open `[start, end)` step semantics."""
    if not breakpoints:
        return float(base_value)
    n = len(breakpoints)
    if t_sec < float(breakpoints[0][time_key]):
        return float(breakpoints[0]["value"])
    if t_sec >= float(breakpoints[-1][time_key]):
        return float(breakpoints[-1]["value"])
    # Upper bound: first index where bp[idx][time_key] > t_sec
    lo, hi = 0, n
    while lo < hi:
        mid = (lo + hi) // 2
        if float(breakpoints[mid][time_key]) <= t_sec:
            lo = mid + 1
        else:
            hi = mid
    if lo == 0:
        return float(breakpoints[0]["value"])
    if lo >= n:
        return float(breakpoints[-1]["value"])
    p0 = breakpoints[lo - 1]
    p1 = breakpoints[lo]
    t0 = float(p0[time_key])
    t1 = float(p1[time_key])
    if t1 <= t0 + 1e-12:
        return float(p1["value"])
    frac = (t_sec - t0) / (t1 - t0)
    return float(p0["value"]) + (float(p1["value"]) - float(p0["value"])) * frac


def resolve_field_operator_leaf(
    expr: Any,
    trigger_count: Optional[int] = None,
    global_idx: Optional[int] = None,
    global_progress: Optional[float] = None,
    cycle_idx: Optional[int] = None,
    cycle_progress: Optional[float] = None,
    event_idx: Optional[int] = None,
    window_event_idx: Optional[int] = None,
    wrapper_idx: Optional[int] = None,
    wrapper_progress: Optional[float] = None,
) -> Optional[Dict[str, Any]]:
    """
    Evaluates a parsed Field Operator AST at the given hierarchical trigger context,
    returning the selected leaf token and its deterministic evaluation scope.
    """
    ast = parse_field_operator_ast(expr)
    if not ast["items"]:
        return None

    legacy_trigger = max(0, int(trigger_count or 0)) if trigger_count is not None else None
    eff_cycle_idx = max(0, int(cycle_idx if cycle_idx is not None else (legacy_trigger if legacy_trigger is not None else 0)))
    eff_event_idx = max(0, int(event_idx if event_idx is not None else (legacy_trigger if legacy_trigger is not None else 0)))
    eff_window_event_idx = max(0, int(window_event_idx if window_event_idx is not None else eff_event_idx))

    raw_w_prog = wrapper_progress if wrapper_progress is not None else global_progress
    has_explicit_w_prog = raw_w_prog is not None and math.isfinite(float(raw_w_prog))
    has_explicit_c_prog = cycle_progress is not None and math.isfinite(float(cycle_progress))

    w_prog_init = max(0.0, min(0.999999, float(raw_w_prog))) if has_explicit_w_prog else 0.0
    c_prog_init = max(0.0, min(0.999999, float(cycle_progress))) if has_explicit_c_prog else 0.0

    def eval_node(
        node: Dict[str, Any],
        current_scope: str,
        w_prog: float,
        c_prog: float,
        active_slice_idx: int,
        in_subdivided_window: bool,
    ) -> Optional[Dict[str, Any]]:
        kind = node["kind"]
        if kind == "region":
            return None
        if kind == "atom":
            return {
                "token": node["value"],
                "tokenIndex": node["tokenIndex"],
                "scope": current_scope,
                "sliceIndex": active_slice_idx,
                "isSubdividedWindow": in_subdivided_window,
                "effectiveEventIdx": eff_window_event_idx if in_subdivided_window else eff_event_idx,
            }

        items = node["items"]
        count = len(items)
        if count == 0:
            return None

        if kind in ("wrapper_group", "global_group"):
            if count == 1:
                return eval_node(items[0], "wrapper", w_prog, c_prog, 0, in_subdivided_window)
            if has_explicit_w_prog:
                scaled = w_prog * count
                slice_idx = min(count - 1, max(0, int(math.floor(scaled))))
                local_w_prog = scaled - slice_idx
            else:
                fb_idx = legacy_trigger if legacy_trigger is not None else eff_cycle_idx
                slice_idx = wrap_slot_index(fb_idx, count)
                local_w_prog = 0.0
            return eval_node(items[slice_idx], "wrapper", local_w_prog, c_prog, slice_idx, True)

        if kind == "cycle_group":
            if count == 1:
                return eval_node(items[0], "cycle", w_prog, c_prog, active_slice_idx, in_subdivided_window)
            if has_explicit_c_prog:
                scaled = c_prog * count
                slice_idx = min(count - 1, max(0, int(math.floor(scaled))))
                local_c_prog = scaled - slice_idx
            else:
                fb_idx = legacy_trigger if legacy_trigger is not None else eff_event_idx
                slice_idx = wrap_slot_index(fb_idx, count)
                local_c_prog = 0.0
            return eval_node(items[slice_idx], "cycle", w_prog, local_c_prog, slice_idx, True)

        # kind == "event_group" (`< ... >`)
        eff_evt = eff_window_event_idx if in_subdivided_window else eff_event_idx
        chosen_idx = wrap_slot_index(eff_evt, count)
        return eval_node(items[chosen_idx], "event", w_prog, c_prog, chosen_idx, in_subdivided_window)

    return eval_node(ast, "wrapper", w_prog_init, c_prog_init, 0, False)


def compute_leaf_prng_seed(
    leaf: Dict[str, Any],
    seed: Any = 0,
    salt: int = 0xF1E1,
    trigger_count: Optional[int] = None,
    global_idx: Optional[int] = None,
    cycle_idx: Optional[int] = None,
    wrapper_idx: Optional[int] = None,
) -> int:
    """Computes the deterministic 32-bit PRNG seed for a resolved AST leaf (bit-identical to TypeScript)."""
    base_seed = normalize_numeric_seed(seed, 0)
    eff_salt = int(salt if salt is not None else 0xF1E1) & 0xFFFFFFFF
    legacy_trigger = max(0, int(trigger_count or 0)) if trigger_count is not None else 0
    raw_w_idx = wrapper_idx if wrapper_idx is not None else global_idx
    eff_wrapper_idx = max(0, int(raw_w_idx or 0))
    eff_cycle_idx = max(0, int(cycle_idx if cycle_idx is not None else legacy_trigger))
    token_salt = hash_seed(eff_salt, int(leaf["tokenIndex"]) + 1, int(leaf["sliceIndex"]) + 1)

    scope = leaf["scope"]
    if scope in ("wrapper", "global"):
        effective_w = eff_wrapper_idx if raw_w_idx is not None else legacy_trigger
        return hash_seed(base_seed, effective_w, token_salt, 0x1001)
    if scope == "cycle":
        combo = hash_seed(eff_wrapper_idx, eff_cycle_idx, 0x2002)
        return hash_seed(base_seed, combo, token_salt, 0x2002)
    combo = hash_seed(eff_wrapper_idx, eff_cycle_idx, int(leaf["effectiveEventIdx"]) + 1)
    return hash_seed(base_seed, combo, token_salt, 0x3003)


def evaluate_numeric_field_operator(
    expr: Any,
    trigger_count: Optional[int] = None,
    seed: Any = 0,
    salt: int = 0xF1E1,
    min_val: Optional[float] = None,
    max_val: Optional[float] = None,
    step: Optional[float] = None,
    is_integer: bool = False,
    fallback: float = 0.0,
    global_idx: Optional[int] = None,
    global_progress: Optional[float] = None,
    cycle_idx: Optional[int] = None,
    cycle_progress: Optional[float] = None,
    event_idx: Optional[int] = None,
    window_event_idx: Optional[int] = None,
    wrapper_idx: Optional[int] = None,
    wrapper_progress: Optional[float] = None,
) -> float:
    """Evaluates a numeric Field Operator expression across unbracketed wrapper, `[]` cycle, and `<>` event scopes."""
    eff_w_idx = wrapper_idx if wrapper_idx is not None else global_idx
    eff_w_prog = wrapper_progress if wrapper_progress is not None else global_progress
    leaf = resolve_field_operator_leaf(
        expr,
        trigger_count=trigger_count,
        wrapper_idx=eff_w_idx,
        wrapper_progress=eff_w_prog,
        cycle_idx=cycle_idx,
        cycle_progress=cycle_progress,
        event_idx=event_idx,
        window_event_idx=window_event_idx,
    )
    if not leaf:
        return float(fallback)

    token = leaf["token"]
    range_spec = is_range_operator_token(token)
    if range_spec is not None:
        r_min, r_max = range_spec
        prng = mulberry32(
            compute_leaf_prng_seed(
                leaf,
                seed=seed,
                salt=salt,
                trigger_count=trigger_count,
                wrapper_idx=eff_w_idx,
                cycle_idx=cycle_idx,
            )
        )
        raw_val = r_min + prng() * (r_max - r_min)
    elif is_random_token(token):
        lo = float(min_val) if min_val is not None else -1.0
        hi = float(max_val) if max_val is not None else 1.0
        prng = mulberry32(
            compute_leaf_prng_seed(
                leaf,
                seed=seed,
                salt=salt,
                trigger_count=trigger_count,
                wrapper_idx=eff_w_idx,
                cycle_idx=cycle_idx,
            )
        )
        if is_integer:
            min_int = int(math.ceil(min(lo, hi)))
            max_int = int(math.floor(max(lo, hi)))
            span = max(1, max_int - min_int + 1)
            raw_val = float(min_int + int(math.floor(prng() * span)))
        else:
            raw_val = min(lo, hi) + prng() * abs(hi - lo)
    else:
        try:
            raw_val = float(token)
        except (ValueError, TypeError):
            raw_val = float(fallback)

    if is_integer:
        raw_val = float(round(raw_val))
    elif step is not None and step > 0:
        step_str = str(step)
        precision = len(step_str.split(".")[1]) if "." in step_str else 0
        raw_val = round(round(raw_val / step) * step, precision)
    else:
        raw_val = round(raw_val, 4)

    if min_val is not None:
        raw_val = max(float(min_val), raw_val)
    if max_val is not None:
        raw_val = min(float(max_val), raw_val)
    return raw_val


def resolve_pool_item_by_query(
    items: List[Any],
    query: Any,
    slot_index: int = 0,
    slot_seed: Any = 0,
    is_sequential: bool = False,
    trigger_count: Optional[int] = None,
    global_idx: Optional[int] = None,
    global_progress: Optional[float] = None,
    cycle_idx: Optional[int] = None,
    cycle_progress: Optional[float] = None,
    event_idx: Optional[int] = None,
    window_event_idx: Optional[int] = None,
    pool_seed: Optional[Any] = None,
    node_id: int = 0,
    wrapper_idx: Optional[int] = None,
    wrapper_progress: Optional[float] = None,
) -> Optional[Any]:
    """Resolves a single item from an asset pool using a selector query or bracketed Field Operator."""
    if not items:
        return None

    active_items = permute_pool_items(items, pool_seed, node_id) if pool_seed is not None else items
    raw = str(query if query is not None else "").strip()
    lower = raw.lower()
    numeric_seed = normalize_numeric_seed(slot_seed, 0)

    def _extract_names(item: Any) -> dict:
        if not isinstance(item, dict):
            return {"name": "", "name_stem": "", "base": "", "base_stem": "", "fp_lower": ""}
        name = str(item.get("name") or "").strip().lower()
        name_stem = re.sub(r"\.[^.]+$", "", name)
        fp = str(item.get("filepath") or item.get("absolute_path") or "").strip()
        base = re.split(r"[\\/]", fp)[-1].lower() if fp else ""
        base_stem = re.sub(r"\.[^.]+$", "", base)
        return {"name": name, "name_stem": name_stem, "base": base, "base_stem": base_stem, "fp_lower": fp.lower()}

    # 1. Check if raw is an exact match for a single item name (even if it contains spaces or quotes)
    unquoted = raw
    if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"' and '"' not in raw[1:-1]:
        unquoted = raw[1:-1].strip()
    elif len(raw) >= 2 and raw[0] == "'" and raw[-1] == "'" and "'" not in raw[1:-1]:
        unquoted = raw[1:-1].strip()
    unquoted_lower = unquoted.lower()
    if unquoted and not re.search(r"[,\[\]<>]", unquoted) and not is_random_token(unquoted) and is_range_operator_token(unquoted) is None:
        for item in active_items:
            n = _extract_names(item)
            if unquoted_lower in (n["name"], n["name_stem"], n["base"], n["base_stem"]):
                return item

    eff_w_idx = wrapper_idx if wrapper_idx is not None else global_idx
    eff_w_prog = wrapper_progress if wrapper_progress is not None else global_progress

    # 2. Evaluate AST leaf for bracketed or multi-token expressions
    leaf = resolve_field_operator_leaf(
        raw,
        trigger_count=trigger_count,
        wrapper_idx=eff_w_idx,
        wrapper_progress=eff_w_prog,
        cycle_idx=cycle_idx,
        cycle_progress=cycle_progress,
        event_idx=event_idx,
        window_event_idx=window_event_idx,
    )
    active_token = leaf["token"] if leaf else raw
    active_lower = active_token.lower()

    range_spec = is_range_operator_token(active_token)
    if range_spec is not None and leaf is not None:
        lo_idx = int(math.floor(range_spec[0]))
        hi_idx = int(math.floor(range_spec[1]))
        span = max(1, hi_idx - lo_idx + 1)
        leaf_seed = compute_leaf_prng_seed(
            leaf,
            seed=numeric_seed,
            salt=0xA55E + int(slot_index or 0),
            trigger_count=trigger_count,
            wrapper_idx=eff_w_idx,
            cycle_idx=cycle_idx,
        )
        prng = mulberry32(leaf_seed)
        chosen_idx = lo_idx + int(math.floor(prng() * span))
        return active_items[wrap_slot_index(chosen_idx, len(active_items))]

    if not active_token or active_lower in ("rand", "random"):
        if is_sequential:
            trig_i = max(0, int(trigger_count or 0))
            idx = wrap_slot_index(numeric_seed + slot_index + trig_i, len(active_items))
            return active_items[idx]
        if leaf is not None:
            leaf_seed = compute_leaf_prng_seed(
                leaf,
                seed=numeric_seed,
                salt=0xA55E + int(slot_index or 0),
                trigger_count=trigger_count,
                wrapper_idx=eff_w_idx,
                cycle_idx=cycle_idx,
            )
            prng = mulberry32(leaf_seed)
        else:
            trig_i = max(0, int(trigger_count or 0))
            prng = mulberry32(hash_seed(numeric_seed, slot_index + trig_i, 0xA55E))
        idx = int(math.floor(prng() * len(active_items)))
        return active_items[idx]

    if re.match(r"^-?\d+$", active_token):
        parsed_idx = int(active_token, 10)
        return active_items[wrap_slot_index(parsed_idx, len(active_items))]

    for item in active_items:
        n = _extract_names(item)
        if active_lower in (n["name"], n["name_stem"], n["base"], n["base_stem"]):
            return item
    for item in active_items:
        n = _extract_names(item)
        if (n["name"] and n["name"].startswith(active_lower)) or (n["base"] and n["base"].startswith(active_lower)):
            return item
    for item in active_items:
        n = _extract_names(item)
        if (
            (n["name"] and active_lower in n["name"])
            or (n["base"] and active_lower in n["base"])
            or (n["fp_lower"] and active_lower in n["fp_lower"])
        ):
            return item
    return None


def tokenize_expression(expr: Any, default_token: str = "*") -> List[str]:
    """Tokenizes a whitespace-separated pseudo-language string (or number)."""
    tokens = tokenize_field_operator(expr)
    return tokens if tokens else [default_token]


def resolve_cycle_seeds(
    seed_expr: Any,
    num_cycles: int,
    runtime_salt: Any = 0,
) -> List[int]:
    """Resolves a seed expression across `num_cycles` repetitions of a pattern."""
    count = max(1, int(num_cycles or 1))
    tokens = tokenize_expression(seed_expr, "0")
    base_salt = normalize_numeric_seed(runtime_salt, 0)
    result: List[int] = []

    for c in range(count):
        token = tokens[c % len(tokens)]
        if is_random_token(token):
            result.append((hash_seed(base_salt, c, 0xCAFE) % 9999) + 1)
        else:
            result.append(normalize_numeric_seed(token, 0))
    return result


def resolve_modifier_slot_seeds(
    seed_expr: Any,
    slot_count: int,
    runtime_salt: Any = 0,
) -> List[int]:
    """Resolves per-slot seeds when a Modifier (Asset Pool or Random) populates `slot_count` slots."""
    count = max(1, int(slot_count or 1))
    tokens = tokenize_expression(seed_expr, "0")
    base_salt = normalize_numeric_seed(runtime_salt, 0)
    result: List[int] = []

    if len(tokens) == 1 and not is_random_token(tokens[0]):
        base_seed = normalize_numeric_seed(tokens[0], 0)
        for s in range(count):
            result.append(base_seed if s == 0 else ((hash_seed(base_seed, s, 0x7777) % 9999) + 1))
        return result

    for s in range(count):
        token = tokens[s % len(tokens)]
        if is_random_token(token):
            result.append((hash_seed(base_salt, s, 0xBEEF) % 9999) + 1)
        else:
            result.append(normalize_numeric_seed(token, 0))
    return result


def resolve_step_slots(
    slot_expr: Any,
    step_count: int,
    upstream_slot_count: int,
    cycle_seed: Any = 0,
    upstream_active_slot: Any = 0,
    global_idx: Optional[int] = None,
    cycle_idx: Optional[int] = None,
    num_cycles: Optional[int] = None,
    active_sequence: Optional[List[int]] = None,
    start_event_idx: Optional[int] = None,
    wrapper_idx: Optional[int] = None,
) -> List[int]:
    """
    Resolves a `sample_slot` expression across `step_count` steps, wrapping modulo `upstream_slot_count`,
    supporting unbracketed Wrapper Cycle scope, `[...]` Local Cycle scope, and `<...>` Sequential Event scope.
    """
    count = max(1, int(step_count or 16))
    safe_slot_count = max(1, int(upstream_slot_count or 1))
    safe_active_slot = wrap_slot_index(upstream_active_slot, safe_slot_count)
    raw = str(slot_expr if slot_expr is not None else "*").strip()
    if not raw or is_default_slot_token(raw):
        return [safe_active_slot] * count

    numeric_seed = normalize_numeric_seed(cycle_seed, 0)
    has_brackets = bool(re.search(r"[\[\]<>]", raw))
    raw_w_idx = wrapper_idx if wrapper_idx is not None else global_idx
    has_hier_opts = any(
        x is not None for x in (raw_w_idx, cycle_idx, num_cycles, active_sequence, start_event_idx)
    )

    if not has_hier_opts and not has_brackets:
        tokens = tokenize_expression(raw, "*")
        result: List[int] = []
        for i in range(count):
            token = tokens[i % len(tokens)]
            if is_random_token(token):
                prng = mulberry32(hash_seed(numeric_seed, i, 0x5107))
                raw_slot = int(math.floor(prng() * safe_slot_count))
            elif is_default_slot_token(token):
                raw_slot = safe_active_slot
            else:
                try:
                    raw_slot = int(token, 10)
                except (ValueError, TypeError):
                    raw_slot = safe_active_slot
            result.append(wrap_slot_index(raw_slot, safe_slot_count))
        return result

    ast = parse_field_operator_ast(raw)
    eff_w_idx = max(0, int(raw_w_idx or 0))
    eff_c_idx = max(0, int(cycle_idx or 0))
    eff_num_cycles = max(1, int(num_cycles or 1))
    running_event_idx = max(0, int(start_event_idx or 0))
    running_window_event_idx = 0
    last_slice_key = ""
    result = []

    local_cycle_in_wrapper = eff_c_idx % eff_num_cycles
    for i in range(count):
        is_step_active = bool(active_sequence[i]) if (active_sequence is not None and i < len(active_sequence)) else True
        c_prog = float(i) / float(count)
        w_prog = (float(local_cycle_in_wrapper) + c_prog) / float(eff_num_cycles)

        leaf = resolve_field_operator_leaf(
            ast,
            wrapper_idx=eff_w_idx,
            wrapper_progress=w_prog,
            cycle_idx=eff_c_idx,
            cycle_progress=c_prog,
            event_idx=running_event_idx,
            window_event_idx=running_window_event_idx,
        )
        slice_key = f"{leaf['scope']}:{leaf['sliceIndex']}" if leaf else ""
        if slice_key != last_slice_key:
            last_slice_key = slice_key
            if running_window_event_idx != 0:
                running_window_event_idx = 0
                leaf = resolve_field_operator_leaf(
                    ast,
                    wrapper_idx=eff_w_idx,
                    wrapper_progress=w_prog,
                    cycle_idx=eff_c_idx,
                    cycle_progress=c_prog,
                    event_idx=running_event_idx,
                    window_event_idx=0,
                )
        raw_slot = safe_active_slot
        if leaf:
            tok = leaf["token"]
            range_spec = is_range_operator_token(tok)
            if is_default_slot_token(tok):
                raw_slot = safe_active_slot
            elif range_spec is not None:
                prng = mulberry32(
                    compute_leaf_prng_seed(
                        leaf,
                        seed=numeric_seed,
                        salt=0x5107,
                        wrapper_idx=eff_w_idx,
                        cycle_idx=eff_c_idx,
                    )
                )
                lo = int(math.floor(range_spec[0]))
                hi = int(math.floor(range_spec[1]))
                raw_slot = lo + int(math.floor(prng() * max(1, hi - lo + 1)))
            elif is_random_token(tok):
                prng = mulberry32(
                    compute_leaf_prng_seed(
                        leaf,
                        seed=numeric_seed,
                        salt=0x5107,
                        wrapper_idx=eff_w_idx,
                        cycle_idx=eff_c_idx,
                    )
                )
                raw_slot = int(math.floor(prng() * safe_slot_count))
            else:
                try:
                    raw_slot = int(tok, 10)
                except (ValueError, TypeError):
                    raw_slot = safe_active_slot

        result.append(wrap_slot_index(raw_slot, safe_slot_count))
        if is_step_active:
            running_event_idx += 1
            running_window_event_idx += 1

    return result


def resolve_section_slot(
    slot_value: Any,
    upstream_slot_count: Any,
    upstream_active_slot: Any = 0,
    section_seed: Any = 0,
    section_index: int = 0,
) -> int:
    """Resolves a single section slot value ('*', integer, 'rand', or bracketed expression)."""
    safe_slot_count = max(1, int(upstream_slot_count or 1))
    safe_active_slot = wrap_slot_index(upstream_active_slot, safe_slot_count)
    if slot_value is None or is_default_slot_token(slot_value):
        return safe_active_slot
    raw = str(slot_value).strip()
    if is_random_token(raw):
        numeric_seed = normalize_numeric_seed(section_seed, 0)
        prng = mulberry32(hash_seed(numeric_seed, section_index, 0x5107))
        return wrap_slot_index(int(math.floor(prng() * safe_slot_count)), safe_slot_count)
    if is_field_operator_expression(raw):
        val = evaluate_numeric_field_operator(
            raw,
            trigger_count=section_index,
            seed=section_seed,
            salt=0x5107 + section_index,
            min_val=0,
            max_val=max(0, safe_slot_count - 1),
            step=1,
            is_integer=True,
            fallback=float(safe_active_slot),
            global_idx=0,
            cycle_idx=section_index,
            event_idx=section_index,
        )
        return wrap_slot_index(int(round(val)), safe_slot_count)
    return wrap_slot_index(slot_value, safe_slot_count)


def roll_seed_expression(
    seed_expr: Any,
    random_fn: Optional[Callable[[], float]] = None,
) -> str:
    """Re-rolls all numeric tokens in a seed expression while preserving 'rand'/'random' tokens."""
    rng_fn = random_fn or _py_random.random
    tokens = tokenize_expression(seed_expr, "0")
    next_tokens: List[str] = []
    for token in tokens:
        if is_random_token(token):
            next_tokens.append("rand")
        else:
            next_int = int(math.floor(rng_fn() * 9999)) + 1
            next_tokens.append(str(next_int))
    return " ".join(next_tokens)
