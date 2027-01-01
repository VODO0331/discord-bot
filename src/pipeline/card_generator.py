"""
每日股市視覺圖卡生成模組 (src/pipeline/card_generator.py)
採用混合架構：
1. 主路徑：直連 Google Gemini Nano Banana Interactions REST API 產出 3:2 橫式寬版資訊圖卡。
2. 保底主力：若 API 為免費層無產圖額度 (429)、權限不足 (403) 或超時，自動無縫降級至
   本機 Python / Pillow 高質感深色金融雙欄儀表板渲染器（1600x1060、2x 超取樣抗鋸齒、
   大字體高可讀性、台灣股市「紅漲綠跌」配色、零 Emoji 方塊）。
3. 安全降級：若停用本機保底或繪圖發生未預期異常，回傳 None 讓系統安全降級回文字 Embed，絕不中斷管線。
"""

import base64
import glob
import io
import logging
import math
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import requests

from src.config import config

logger = logging.getLogger(__name__)

# Nano Banana Interactions API 端點與版本標頭規範
NANO_BANANA_V1_URL = "https://generativelanguage.googleapis.com/v1/interactions"
NANO_BANANA_V1BETA_URL = "https://generativelanguage.googleapis.com/v1beta/interactions"
NANO_BANANA_API_REVISION = "2026-05-20"

# Nano Banana 官方支援之 14 種長寬比白名單
SUPPORTED_ASPECT_RATIOS = {
    "1:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4",
    "9:16", "16:9", "21:9", "1:4", "4:1", "1:8", "8:1",
}

# 預設 Nano Banana 備援模型順序
DEFAULT_NANO_BANANA_FALLBACK_MODELS = [
    "gemini-nano-banana-2.1",
    "gemini-nano-banana-3",
    "gemini-3.1-flash-lite-image",
]

# 延長時段優先展示之核心權值股代號
PRIORITY_EXTENDED_SYMBOLS = ["TSM", "NVDA", "ANT"]

# 本機 Pillow 渲染畫布規格（3:2 橫式寬版 1600x1060，最適合 Discord 獨立附檔大圖顯示；以 2x 超取樣降採樣確保極致銳利）
CARD_WIDTH = 1600
CARD_HEIGHT = 1060
SUPERSAMPLE_SCALE = 2

# 台灣星期中文對照
WEEKDAY_ZH = ["週一", "週二", "週三", "週四", "週五", "週六", "週日"]

# 一般深色金融儀表板配色（統一採用台灣股市「紅漲綠跌」視覺語意）
THEME_NORMAL = {
    "bg": "#0D1117",
    "card": "#161B22",
    "tile": "#1C232D",
    "border": "#30363D",
    "divider": "#262D37",
    "text_primary": "#F0F6FC",
    "text_secondary": "#B6C2CF",
    "text_muted": "#7D8590",
    # 台股紅：上漲／偏多／買超／強勢領漲
    "up": "#FF5252",
    "up_bg": "#3A1B1E",
    "up_border": "#7A2E35",
    # 台股綠：下跌／偏空／賣超／弱勢承壓
    "down": "#2ECC71",
    "down_bg": "#143326",
    "down_border": "#226347",
    "flat": "#8B949E",
    "flat_bg": "#21262D",
    "flat_border": "#3B434E",
    "accent": "#F59E0B",
    "accent_bg": "#332611",
    "accent_border": "#664B1C",
    "info": "#38BDF8",
    "info_bg": "#122938",
    "info_border": "#1F4F6B",
    "alert": "#FF5252",
    "alert_bg": "#3A1B1E",
    "alert_border": "#7A2E35",
}

# 國喪避難模式深炭黑沉穩默哀配色（維持台股紅漲綠跌數據語意＋沉重琥珀警示框）
THEME_PANIC = {
    "bg": "#111318",
    "card": "#181B22",
    "tile": "#1F232C",
    "border": "#2E3440",
    "divider": "#272C36",
    "text_primary": "#E5E7EB",
    "text_secondary": "#B0B7C3",
    "text_muted": "#767F8D",
    # 沉穩暗紅：逆勢上漲／買超
    "up": "#F87171",
    "up_bg": "#321C1F",
    "up_border": "#5C2A30",
    # 沉穩暗綠：重挫下跌／賣超（台股一片慘綠語意）
    "down": "#34D399",
    "down_bg": "#142B22",
    "down_border": "#265341",
    "flat": "#94A3B8",
    "flat_bg": "#222731",
    "flat_border": "#384152",
    "accent": "#94A3B8",
    "accent_bg": "#232936",
    "accent_border": "#3F495C",
    "info": "#94A3B8",
    "info_bg": "#232936",
    "info_border": "#3F495C",
    # 沉重緊急避難警示色（與漲跌紅綠明確區隔）
    "alert": "#E59400",
    "alert_bg": "#2D2111",
    "alert_border": "#66481C",
}

# 正體中文字型解析快取（避免每次產圖重複掃描系統字型）
_FONT_CACHE: Dict[str, Optional[Tuple[str, int]]] = {}

# Emoji 與不可列印控制字元清理正則（避免 Pillow 渲染出現方塊 □）
_EMOJI_PATTERN = re.compile(
    "["
    "\U00010000-\U0010FFFF"
    "\u2600-\u27BF"
    "\u2300-\u23FF"
    "\u2B00-\u2BFF"
    "\uFE00-\uFE0F"
    "\u200D"
    "\u20E3"
    "]+",
    flags=re.UNICODE,
)

# 標點不可落於行首的避頭點字元集合
_NO_LINE_START_CHARS = set("，。、：；！？）」】》〉％%.,:;!?)]}…")


# =============================================================================
# 文字與數據精煉輔助函式
# =============================================================================


def _get_tw_date_label() -> Tuple[str, str]:
    """取得台灣時區 (UTC+8) 之日期字串與星期標籤"""
    tw_tz = timezone(timedelta(hours=8))
    now = datetime.now(tw_tz)
    date_str = now.strftime("%Y-%m-%d")
    weekday_str = WEEKDAY_ZH[now.weekday()]
    return date_str, f"{date_str}  {weekday_str}"


def _clean_text_for_card(text: str) -> str:
    """移除 Emoji 與 Markdown 語法標記，保留乾淨的正體中文與數字"""
    if not text:
        return ""
    cleaned = _EMOJI_PATTERN.sub("", str(text))
    # 去除 Markdown 粗體、斜體、行內程式碼與標題符號
    cleaned = re.sub(r"[*_`~]+", "", cleaned)
    cleaned = re.sub(r"^#+\s*", "", cleaned)
    # 統一空白與分隔符號
    cleaned = cleaned.replace("\u3000", " ")
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    return cleaned.strip()


def _shorten_sector_name(name: str, max_chars: int = 16) -> str:
    """精簡產業族群名稱以利圖卡橫向排版，避免冗長市場括號文字"""
    cleaned = _clean_text_for_card(name)
    cleaned = re.sub(r"\s*[（(]美股[)）]", "", cleaned).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    no_paren = re.sub(r"\s*[（(][^()（）]+[)）]", "", cleaned).strip()
    if no_paren and len(no_paren) <= max_chars:
        return no_paren
    return cleaned[: max_chars - 1] + "…"


def _shorten_stock_name(name: str, max_chars: int = 14) -> str:
    """精簡個股名稱（去除括號內重複英文代號），交由像素寬度控制實際顯示長度"""
    cleaned = _clean_text_for_card(name)
    cleaned = re.sub(r"\s*[（(][^()（）]+[)）]", "", cleaned).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    return cleaned[:max_chars]


def _fmt_price(price: Any, is_currency_usd: bool = False) -> str:
    """將價格格式化為易讀之千分位小數字串"""
    try:
        val = float(price)
    except (TypeError, ValueError):
        return "--"
    if val == 0:
        return "--"
    prefix = "$" if is_currency_usd else ""
    if abs(val) >= 1000:
        return f"{prefix}{val:,.2f}"
    return f"{prefix}{val:.2f}"


def _fmt_pct(pct: Any) -> str:
    """將漲跌幅格式化為明確附帶正負號之百分比字串"""
    try:
        val = float(pct)
    except (TypeError, ValueError):
        return "0.00%"
    sign = "+" if val > 0 else ""
    return f"{sign}{val:.2f}%"


def _fmt_pct_short(pct: Any) -> str:
    """將族群代表個股漲跌幅格式化為精簡一位小數百分比字串（如 +4.2%、-3.1%）"""
    try:
        val = float(pct)
    except (TypeError, ValueError):
        return "0.0%"
    if not math.isfinite(val):
        return "0.0%"
    sign = "+" if val > 0 else ""
    return f"{sign}{val:.1f}%"


def _fmt_yi(val: Any) -> str:
    """將台股三大法人買賣超金額格式化為億元字串"""
    try:
        num = float(val)
    except (TypeError, ValueError):
        return "--"
    sign = "+" if num > 0 else ""
    return f"{sign}{num:,.2f} 億"


def _macro_signal_hint(symbol: str, price: float, change_pct: float) -> str:
    """依總經風險指標數值與漲跌提供一句精簡市場解讀"""
    if symbol == "^VIX":
        if price >= 25:
            return "恐慌升溫・留意震盪"
        if price >= 18:
            return "波動警戒・中性觀望"
        return "低波動・風險偏好佳"
    if symbol == "^TNX":
        if change_pct > 0.3:
            return "殖利率走揚・估值承壓"
        if change_pct < -0.3:
            return "殖利率回落・利好科技"
        return "殖利率平穩・影響中性"
    if symbol == "DX-Y.NYB":
        if change_pct > 0.25:
            return "美元偏強・資金保守"
        if change_pct < -0.25:
            return "美元回軟・有利熱錢"
        return "美元橫盤・匯市平穩"
    return "指標走揚偏逆風" if change_pct > 0 else "指標回落偏緩和"


def _extract_ai_bullets(
    ai_summary: str,
    max_items: int = 3,
    max_body_chars: int = 140,
) -> List[Tuple[str, str]]:
    """
    將 AI 摘要字串提煉為最多 max_items 條「(精簡小標題, 精簡內文)」結構，
    供 Nano Banana Prompt 與本機 Pillow 圖卡共用。
    """
    if not ai_summary:
        return []

    raw_lines = [line.strip() for line in ai_summary.splitlines() if line.strip()]
    items: List[Tuple[str, str]] = []
    pending_heading: Optional[str] = None

    for raw in raw_lines:
        cleaned = _clean_text_for_card(raw)
        cleaned = re.sub(r"^(?:[-•·▪▸▶]|(?:\d+[.)、]))\s*", "", cleaned).strip()
        if not cleaned or len(cleaned) < 4:
            continue

        colon_match = re.match(r"^([^：:]{2,18})[：:]\s*(.+)$", cleaned)
        if colon_match:
            heading = colon_match.group(1).strip()
            body = colon_match.group(2).strip()
            if len(body) > max_body_chars:
                body = body[: max_body_chars - 1].rstrip("，、； ") + "…"
            items.append((heading, body))
            pending_heading = None
        elif len(cleaned) <= 18 and not any(p in cleaned for p in ("。", "，", "！")):
            pending_heading = cleaned
        else:
            heading = pending_heading or f"重點 {len(items) + 1}"
            body = cleaned
            if len(body) > max_body_chars:
                body = body[: max_body_chars - 1].rstrip("，、； ") + "…"
            items.append((heading, body))
            pending_heading = None

        if len(items) >= max_items:
            break

    if not items:
        flat = _clean_text_for_card(ai_summary)
        sentences = [s.strip() for s in re.split(r"[。！？]", flat) if len(s.strip()) >= 8]
        for idx, sent in enumerate(sentences[:max_items], 1):
            body = sent + "。"
            if len(body) > max_body_chars:
                body = body[: max_body_chars - 1] + "…"
            items.append((f"重點 {idx}", body))

    return items[:max_items]


def _select_extended_highlights(
    extended_hours: List[Dict[str, Any]],
    limit: int = 6,
) -> List[Dict[str, Any]]:
    """
    篩選 23/5 延長時段焦點股：
    優先納入 TSM / NVDA / ANT，其餘依漲跌幅絕對值由大到小補齊至 limit 檔。
    """
    valid = [
        item for item in (extended_hours or [])
        if item.get("symbol") and item.get("price") is not None
    ]
    if not valid:
        return []

    selected: List[Dict[str, Any]] = []
    seen = set()

    by_symbol = {str(item["symbol"]).upper(): item for item in valid}
    for sym in PRIORITY_EXTENDED_SYMBOLS:
        if sym in by_symbol and sym not in seen:
            selected.append(by_symbol[sym])
            seen.add(sym)

    remaining = [
        item for item in valid
        if str(item["symbol"]).upper() not in seen
    ]
    remaining.sort(key=lambda x: abs(float(x.get("change_percent", 0.0))), reverse=True)

    for item in remaining:
        if len(selected) >= limit:
            break
        selected.append(item)
        seen.add(str(item["symbol"]).upper())

    return selected[:limit]


def _fallback_us_movers_from_sectors(
    sector_groups: List[Dict[str, Any]],
    limit: int = 6,
) -> List[Dict[str, Any]]:
    """當盤後／盤前延長時段暫無報價時，自美股焦點族群萃取代表權值股作為備援"""
    all_quotes: List[Dict[str, Any]] = []
    seen = set()
    for grp in sector_groups or []:
        for q in grp.get("quotes", []):
            sym = str(q.get("symbol", "")).upper()
            if q.get("status") == "ok" and sym and sym not in seen:
                seen.add(sym)
                all_quotes.append(q)
    if not all_quotes:
        return []

    selected: List[Dict[str, Any]] = []
    picked = set()
    by_sym = {str(q["symbol"]).upper(): q for q in all_quotes}
    for sym in ["NVDA", "TSM", "ANT", "AAPL", "MSFT", "AVGO", "AMD", "META"]:
        if sym in by_sym and len(selected) < limit:
            selected.append(by_sym[sym])
            picked.add(sym)

    rest = [q for q in all_quotes if str(q["symbol"]).upper() not in picked]
    rest.sort(key=lambda x: abs(float(x.get("change_percent", 0.0))), reverse=True)
    for q in rest:
        if len(selected) >= limit:
            break
        selected.append(q)
    return selected[:limit]


def _rank_sectors(sector_groups: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    透過共用函式 compute_sector_strength 計算各產業族群之「對數市值加權漲跌幅」與
    「漲跌家數廣度一致性排序分 (rank_score)」，並回傳 (強勢 Top 3, 弱勢 Top 3)。
    - 優先僅納入 is_eligible (有效成分股 >= 2 檔) 之族群參與強弱排行；若全體皆無則退回全部。
    - 依 (rank_score, avg_pct) 由高至低排序；族群少於 6 時依正負分流避免誤置。
    - 強勢族群自動萃取漲幅前 2 檔領漲代表股；弱勢族群自動萃取跌幅最重前 2 檔領跌代表股（存入 top_stocks）。
    """
    try:
        from src.data_sources.market import compute_sector_strength
    except Exception:
        compute_sector_strength = None  # type: ignore[assignment]

    all_items: List[Dict[str, Any]] = []
    for grp in sector_groups or []:
        quotes = grp.get("quotes", [])

        # 萃取該族群所有有效成分股供後續挑出代表領漲／領跌股（依代號去重避免重複顯示）
        valid_stocks: List[Dict[str, Any]] = []
        seen_symbols = set()
        for q in quotes:
            if q.get("status") != "ok":
                continue
            sym = str(q.get("symbol", "")).strip()
            sym_key = sym.upper()
            if sym_key and sym_key in seen_symbols:
                continue
            if sym_key:
                seen_symbols.add(sym_key)
            try:
                q_pct = float(q.get("change_percent", 0.0))
                if not math.isfinite(q_pct):
                    q_pct = 0.0
            except (TypeError, ValueError):
                q_pct = 0.0
            valid_stocks.append({
                "symbol": sym,
                "name": _shorten_stock_name(q.get("name") or sym, max_chars=8),
                "change_percent": round(q_pct, 2),
            })

        if compute_sector_strength is not None:
            metrics = compute_sector_strength(quotes)
            total_count = int(metrics.get("total_count", 0))
            if total_count <= 0:
                continue
            weighted_pct = float(metrics.get("weighted_pct", 0.0))
            rank_score = float(metrics.get("rank_score", weighted_pct))
            up_count = int(metrics.get("up_count", 0))
            down_count = int(metrics.get("down_count", 0))
            breadth_label = str(metrics.get("breadth_label", f"{up_count}/{total_count}紅"))
            is_eligible = bool(metrics.get("is_eligible", total_count >= 2))
        else:
            # 安全備援：若無法載入共用行情模組時退回等權＋廣度一致性計算
            total_count = len(valid_stocks)
            if total_count <= 0:
                continue
            pcts = [float(s["change_percent"]) for s in valid_stocks]
            weighted_pct = round(sum(pcts) / total_count, 2)
            up_count = sum(1 for p in pcts if p > 0.0)
            down_count = sum(1 for p in pcts if p < 0.0)
            aligned_ratio = (up_count / total_count) if weighted_pct >= 0.0 else (down_count / total_count)
            rank_score = round(weighted_pct * (0.5 + 0.5 * aligned_ratio), 3)
            breadth_label = f"{up_count}/{total_count}紅"
            is_eligible = total_count >= 2

        all_items.append({
            "name": _shorten_sector_name(grp.get("sector_name", "一般族群"), max_chars=16),
            "avg_pct": weighted_pct,
            "rank_score": rank_score,
            "up_count": up_count,
            "down_count": down_count,
            "total_count": total_count,
            "breadth_label": breadth_label,
            "is_eligible": is_eligible,
            "count": total_count,
            "_valid_stocks": valid_stocks,
        })

    if not all_items:
        return [], []

    # 僅納入有效成分股 >= 2 檔之族群進排行；若全體皆未達標則退回全部避免空白
    eligible = [s for s in all_items if s["is_eligible"]]
    pool = eligible if eligible else all_items

    pool.sort(key=lambda x: (x["rank_score"], x["avg_pct"]), reverse=True)
    if len(pool) >= 6:
        raw_strong = pool[:3]
        raw_weak = list(reversed(pool[-3:]))
    else:
        positives = [s for s in pool if s["rank_score"] >= 0]
        negatives = [s for s in pool if s["rank_score"] < 0]
        raw_strong = positives[:3]
        raw_weak = list(reversed(negatives))[:3]

    def _attach_top_stocks(items: List[Dict[str, Any]], pick_leaders: bool) -> List[Dict[str, Any]]:
        """依強勢領漲或弱勢領跌方向，自有效成分股萃取前 2 檔代表個股並清理暫存鍵"""
        out: List[Dict[str, Any]] = []
        for sec in items:
            stocks = list(sec.get("_valid_stocks") or [])
            stocks.sort(key=lambda s: float(s.get("change_percent", 0.0)), reverse=pick_leaders)
            cleaned = {k: v for k, v in sec.items() if k != "_valid_stocks"}
            cleaned["top_stocks"] = stocks[:2]
            out.append(cleaned)
        return out

    top_strong = _attach_top_stocks(raw_strong, pick_leaders=True)
    top_weak = _attach_top_stocks(raw_weak, pick_leaders=False)
    return top_strong, top_weak


def _distill_morning_data(
    market_data: Dict[str, Any],
    ai_summary: str,
    is_panic: bool,
) -> Dict[str, Any]:
    """濃縮開盤晨報 (Morning Brief) 關鍵數據結構"""
    date_iso, date_display = _get_tw_date_label()

    raw_indices = (market_data.get("indices") or [])[:4]
    indices: List[Dict[str, Any]] = []
    total_pct = 0.0
    for idx in raw_indices:
        pct = float(idx.get("change_percent", 0.0))
        total_pct += pct
        indices.append({
            "symbol": str(idx.get("symbol", "")).lstrip("^"),
            "name": _clean_text_for_card(idx.get("name", idx.get("symbol", ""))),
            "price": float(idx.get("price", 0.0)),
            "change": float(idx.get("change", 0.0)),
            "change_percent": pct,
            "is_up": pct >= 0,
            "status": idx.get("status", "ok"),
        })

    raw_tsm = market_data.get("tsm_adr") or {}
    tsm_adr: Optional[Dict[str, Any]] = None
    if raw_tsm and raw_tsm.get("status") == "ok":
        t_pct = float(raw_tsm.get("change_percent", 0.0))
        tsm_adr = {
            "symbol": "TSM",
            "name": "台積電 ADR",
            "price": float(raw_tsm.get("price", 0.0)),
            "change": float(raw_tsm.get("change", 0.0)),
            "change_percent": t_pct,
            "is_up": t_pct >= 0,
        }

    macro_list: List[Dict[str, Any]] = []
    for m in (market_data.get("macro_sentiment") or [])[:3]:
        sym = str(m.get("symbol", ""))
        m_price = float(m.get("price", 0.0))
        m_pct = float(m.get("change_percent", 0.0))
        label_map = {
            "^VIX": "恐慌指數 VIX",
            "^TNX": "美債 10Y 殖利率",
            "DX-Y.NYB": "美元指數 DXY",
        }
        macro_list.append({
            "symbol": sym,
            "name": label_map.get(sym, _clean_text_for_card(m.get("name", sym))),
            "price": m_price,
            "suffix": "%" if sym == "^TNX" else "",
            "change_percent": m_pct,
            "is_up": m_pct >= 0,
            "hint": _macro_signal_hint(sym, m_price, m_pct),
        })

    ext_items: List[Dict[str, Any]] = []
    ext_section_title = "美股 23/5 延長時段焦點"
    ext_session_tag = "延長交易"
    if not is_panic:
        ext_selected = _select_extended_highlights(market_data.get("extended_hours") or [], limit=6)
        if ext_selected:
            ext_session_tag = f"{ext_selected[0].get('session', '延長時段')}即時"
            for e in ext_selected:
                e_pct = float(e.get("change_percent", 0.0))
                ext_items.append({
                    "symbol": str(e.get("symbol", "")).upper(),
                    "name": _shorten_stock_name(e.get("name", e.get("symbol", ""))),
                    "price": float(e.get("price", 0.0)),
                    "change_percent": e_pct,
                    "is_up": e_pct >= 0,
                    "is_hot": abs(e_pct) >= 2.0,
                })
        else:
            fallback_movers = _fallback_us_movers_from_sectors(
                market_data.get("sector_groups") or [], limit=6
            )
            ext_section_title = "美股核心科技權值速覽"
            ext_session_tag = "常規收盤"
            for q in fallback_movers:
                q_pct = float(q.get("change_percent", 0.0))
                ext_items.append({
                    "symbol": str(q.get("symbol", "")).upper(),
                    "name": _shorten_stock_name(q.get("name", q.get("symbol", ""))),
                    "price": float(q.get("price", 0.0)),
                    "change_percent": q_pct,
                    "is_up": q_pct >= 0,
                    "is_hot": abs(q_pct) >= 2.5,
                })

    ai_bullets = _extract_ai_bullets(ai_summary, max_items=3, max_body_chars=140)
    if not ai_bullets:
        ai_bullets = [
            ("隔夜美股觀察", "美股指數波動整理，聚焦半導體與大型科技權值股表現。"),
            ("台股開盤前瞻", "參考台積電 ADR 與資金避險情緒，留意早盤電子權值承接力道。"),
        ]

    return {
        "mode": "morning",
        "is_panic": is_panic,
        "date_iso": date_iso,
        "date_display": date_display,
        "is_market_up": total_pct >= 0,
        "indices": indices,
        "tsm_adr": tsm_adr,
        "macro_sentiment": macro_list,
        "extended_title": ext_section_title,
        "extended_session": ext_session_tag,
        "extended_items": ext_items,
        "ai_bullets": ai_bullets,
    }


def _distill_wrap_data(
    market_data: Dict[str, Any],
    ai_summary: str,
    is_panic: bool,
) -> Dict[str, Any]:
    """濃縮盤後綜述 (Market Wrap) 關鍵數據結構"""
    date_iso, date_display = _get_tw_date_label()

    raw_tw = market_data.get("tw_index") or {}
    tw_pct = float(raw_tw.get("change_percent", 0.0))
    tw_change = float(raw_tw.get("change", 0.0))
    tw_index = {
        "price": float(raw_tw.get("price", 0.0)),
        "change": tw_change,
        "change_percent": tw_pct,
        "is_up": tw_pct >= 0,
        "status": raw_tw.get("status", "ok"),
    }

    raw_inst = market_data.get("institutional") or {}
    institutional: Optional[Dict[str, Any]] = None
    if raw_inst and raw_inst.get("status") == "ok":
        institutional = {
            "date": str(raw_inst.get("date", date_iso)),
            "foreign": float(raw_inst.get("foreign", 0.0)),
            "trust": float(raw_inst.get("trust", 0.0)),
            "dealer": float(raw_inst.get("dealer", 0.0)),
            "dealer_self": float(raw_inst.get("dealer_self", 0.0)),
            "dealer_hedge": float(raw_inst.get("dealer_hedge", 0.0)),
            "total": float(raw_inst.get("total", 0.0)),
        }

    strong_sectors: List[Dict[str, Any]] = []
    weak_sectors: List[Dict[str, Any]] = []
    us_premarket: List[Dict[str, Any]] = []
    us_section_title = "美股盤前核心指標速覽"
    us_session_tag = "23/5 延長交易"

    if not is_panic:
        strong_sectors, weak_sectors = _rank_sectors(market_data.get("sector_groups") or [])
        ext_selected = _select_extended_highlights(market_data.get("extended_hours") or [], limit=4)
        if ext_selected:
            us_session_tag = f"{ext_selected[0].get('session', '盤前')}即時"
            for e in ext_selected:
                e_pct = float(e.get("change_percent", 0.0))
                us_premarket.append({
                    "symbol": str(e.get("symbol", "")).upper(),
                    "name": _shorten_stock_name(e.get("name", e.get("symbol", ""))),
                    "price": float(e.get("price", 0.0)),
                    "is_usd": True,
                    "change_percent": e_pct,
                    "is_up": e_pct >= 0,
                })
        else:
            us_section_title = "美股核心指數晚間前瞻"
            us_session_tag = "前日收盤參考"
            for idx in (market_data.get("us_preview") or [])[:4]:
                if idx.get("status") == "ok":
                    i_pct = float(idx.get("change_percent", 0.0))
                    us_premarket.append({
                        "symbol": str(idx.get("symbol", "")).lstrip("^"),
                        "name": _clean_text_for_card(idx.get("name", "")),
                        "price": float(idx.get("price", 0.0)),
                        "is_usd": False,
                        "change_percent": i_pct,
                        "is_up": i_pct >= 0,
                    })

    ai_bullets = _extract_ai_bullets(ai_summary, max_items=3, max_body_chars=140)
    if not ai_bullets:
        ai_bullets = [
            ("盤後籌碼觀察", "台股收盤呈現類股輪動，持續追蹤外資與投信籌碼延續性。"),
            ("晚間美股前瞻", "留意美股科技權值開盤動向與美債殖利率變化。"),
        ]

    return {
        "mode": "wrap",
        "is_panic": is_panic,
        "date_iso": date_iso,
        "date_display": date_display,
        "is_market_up": tw_index["is_up"],
        "tw_index": tw_index,
        "institutional": institutional,
        "strong_sectors": strong_sectors,
        "weak_sectors": weak_sectors,
        "us_title": us_section_title,
        "us_session": us_session_tag,
        "us_premarket": us_premarket,
        "ai_bullets": ai_bullets,
    }


# =============================================================================
# 主路徑：Google Gemini Nano Banana Interactions REST API
# =============================================================================


def _build_morning_prompt(digest: Dict[str, Any]) -> str:
    """組裝開盤晨報 Nano Banana 3:2 橫式寬版正體中文提示詞（嚴格採用台灣股市紅漲綠跌）"""
    idx_lines = [
        f"{item['name']} {_fmt_price(item['price'])} ({_fmt_pct(item['change_percent'])})"
        for item in digest["indices"]
    ]
    tsm = digest.get("tsm_adr")
    tsm_line = (
        f"台積電ADR {_fmt_price(tsm['price'], True)} ({_fmt_pct(tsm['change_percent'])})"
        if tsm else ""
    )
    macro_line = "｜".join(
        f"{m['name']} {m['price']:.2f}{m['suffix']} ({_fmt_pct(m['change_percent'])})"
        for m in digest["macro_sentiment"]
    )
    bullets_text = "\n".join(
        f"- {title}：{body[:24]}" for title, body in digest["ai_bullets"][:3]
    )

    if digest["is_panic"]:
        return (
            "請設計一張橫式寬版 3:2 雙欄深炭黑（#111318）極簡默哀金融避難通報圖卡，風格莊嚴克制，灰白大字搭配沉重琥珀警示框，"
            "數據遵循台灣股市配色「紅漲綠跌」（大跌數據使用沉穩暗綠色、上漲使用暗紅色），"
            "所有中文嚴格使用台灣正體中文（繁體字）與大字號現代無襯線粗黑體，逐字精準渲染以下數據，絕不額外編造或顯示個股清單：\n\n"
            f"【標題】台股開盤晨報・緊急避難模式 ({digest['date_iso']})\n"
            f"【左欄－隔夜美股重災區】{' / '.join(idx_lines)}\n"
            f"【左欄－風向球與避險】{tsm_line}｜{macro_line}\n"
            f"【左欄－AI 重挫解讀】\n{bullets_text}\n"
            "【右欄－避難提示】已封存個股明細，少看少痛，深呼吸控管風險。\n"
            "版面留白充裕、大字清晰好讀、適合電腦與手機寬幅預覽。"
        )

    ext_line = "｜".join(
        f"{e['symbol']} {_fmt_pct(e['change_percent'])}"
        for e in digest["extended_items"][:6]
    )
    return (
        "請設計一張橫式寬版 3:2 雙欄深色現代金融儀表板資訊圖卡（背景 #0D1117、圓角卡片 #161B22；"
        "嚴格採用台灣股市配色「紅漲綠跌」：上漲與偏多使用紅色 #FF5252、下跌與偏空使用綠色 #2ECC71、重點標籤金色 #F59E0B），"
        "所有中文嚴格使用台灣正體中文（繁體字）與大字號現代粗黑體（Sans-serif），逐字精準呈現以下數字與正負號，不可錯字或增添未提供之個股：\n\n"
        f"【標題】台股開盤晨報 ({digest['date_iso']})\n"
        f"【左欄－美股四大指數】{' / '.join(idx_lines)}\n"
        f"【左欄－台積電前瞻】{tsm_line}\n"
        f"【左欄－風險情緒】{macro_line}\n"
        f"【右欄－{digest['extended_title']}】{ext_line}\n"
        f"【右欄－AI 開盤重點】\n{bullets_text}\n"
        "雙欄配置清晰、大字體高對比、適合 Discord 寬幅大圖直覺閱讀、頁尾附小字「僅供研究參考，不構成投資建議」。"
    )


def _build_wrap_prompt(digest: Dict[str, Any]) -> str:
    """組裝盤後綜述 Nano Banana 3:2 橫式寬版正體中文提示詞（嚴格採用台灣股市紅漲綠跌）"""
    tw = digest["tw_index"]
    tw_sign = "+" if tw["change"] > 0 else ""
    tw_line = f"加權指數 {_fmt_price(tw['price'])} ({tw_sign}{tw['change']:.1f}點 / {_fmt_pct(tw['change_percent'])})"

    inst = digest.get("institutional")
    if inst:
        inst_line = (
            f"外資 {_fmt_yi(inst['foreign'])}｜投信 {_fmt_yi(inst['trust'])}｜"
            f"自營 {_fmt_yi(inst['dealer'])}｜合計 {_fmt_yi(inst['total'])}"
        )
    else:
        inst_line = "三大法人資料待更新"

    bullets_text = "\n".join(
        f"- {title}：{body[:24]}" for title, body in digest["ai_bullets"][:3]
    )

    if digest["is_panic"]:
        return (
            "請設計一張橫式寬版 3:2 雙欄深炭黑（#111318）極簡默哀金融災情避難圖卡，風格沉穩莊嚴，灰白大字配沉重琥珀警示框，"
            "數據遵循台灣股市配色「紅漲綠跌」（重挫下跌與賣超使用沉穩暗綠色、逆勢買超使用暗紅色），"
            "所有中文嚴格使用台灣正體中文（繁體字）與大字號現代無襯線粗黑體，逐字精準渲染以下數據，嚴禁顯示個股或族群明細：\n\n"
            f"【標題】台股盤後綜述・休市默哀避難 ({digest['date_iso']})\n"
            f"【左欄－今日災情】{tw_line}\n"
            f"【左欄－三大法人】{inst_line}\n"
            f"【左欄－AI 盤後解讀】\n{bullets_text}\n"
            "【右欄－避難指南】已封存個股與族群明細，暫別看盤，穩住心態明日再戰。\n"
            "版面留白充裕、雙欄大字清晰銳利無雜訊。"
        )

    def _fmt_sector_prompt_item(sec: Dict[str, Any]) -> str:
        breadth = sec.get("breadth_label", "").strip()
        head = (
            f"{sec['name']}({_fmt_pct(sec['avg_pct'])} {breadth})"
            if breadth
            else f"{sec['name']}({_fmt_pct(sec['avg_pct'])})"
        )
        top_stocks = sec.get("top_stocks") or []
        if top_stocks:
            stk_str = "/".join(
                f"{st['name']}{_fmt_pct_short(st['change_percent'])}"
                for st in top_stocks[:2]
            )
            return f"{head}[{stk_str}]"
        return head

    strong_line = "、".join(_fmt_sector_prompt_item(s) for s in digest["strong_sectors"][:3])
    weak_line = "、".join(_fmt_sector_prompt_item(s) for s in digest["weak_sectors"][:3])
    us_line = "｜".join(
        f"{u['symbol']} {_fmt_pct(u['change_percent'])}" for u in digest["us_premarket"][:4]
    )
    return (
        "請設計一張橫式寬版 3:2 雙欄深色現代金融儀表板資訊圖卡（背景 #0D1117、圓角卡片 #161B22；"
        "嚴格採用台灣股市配色「紅漲綠跌」：上漲與買超使用紅色 #FF5252、下跌與賣超使用綠色 #2ECC71、重點標籤金色 #F59E0B），"
        "所有中文嚴格使用台灣正體中文（繁體字）與大字號現代粗黑體（Sans-serif），逐字精準呈現所有數字、正負號、家數廣度與代表個股，切勿額外擴充清單：\n\n"
        f"【標題】台股盤後綜述 ({digest['date_iso']})\n"
        f"【左欄－大盤收盤】{tw_line}\n"
        f"【左欄－三大法人】{inst_line}\n"
        f"【左欄－強勢族群（對數市值加權＋廣度排序＋代表股）】{strong_line}\n"
        f"【左欄－弱勢族群（對數市值加權＋廣度排序＋代表股）】{weak_line}\n"
        f"【右欄－{digest['us_title']}】{us_line}\n"
        f"【右欄－AI 盤後重點】\n{bullets_text}\n"
        "雙欄大字版面清晰、適合 Discord 寬幅大圖直覺閱讀、頁尾附小字「僅供研究參考，不構成投資建議」。"
    )


def _extract_image_from_interaction(response_json: Dict[str, Any]) -> Optional[bytes]:
    """
    依 Nano Banana Interactions API 規範解析回應：
    遍歷 steps 篩選 type == 'model_output'，取 content 中最後一個 type == 'image' 之 base64 影像。
    """
    image_b64: Optional[str] = None
    for step in response_json.get("steps", []):
        if step.get("type") != "model_output":
            continue
        for item in step.get("content", []):
            if item.get("type") == "image" and item.get("data"):
                image_b64 = item["data"]

    if not image_b64:
        for item in response_json.get("outputs", []):
            if item.get("type") == "image" and item.get("data"):
                image_b64 = item["data"]

    if not image_b64:
        return None

    try:
        raw_bytes = base64.b64decode(image_b64)
        is_png = raw_bytes[:8] == b"\x89PNG\r\n\x1a\n"
        is_jpg = raw_bytes[:2] == b"\xff\xd8"
        is_webp = len(raw_bytes) >= 12 and raw_bytes[:4] == b"RIFF" and raw_bytes[8:12] == b"WEBP"
        if raw_bytes and (is_png or is_jpg or is_webp):
            return raw_bytes
        logger.warning("Nano Banana 回傳之解碼位元組不具合法影像檔頭")
        return None
    except Exception as e:
        logger.warning(f"解碼 Nano Banana Base64 影像失敗: {e}")
        return None


def _call_nano_banana_api(prompt: str) -> Optional[bytes]:
    """
    透過 requests.post 直連 Nano Banana Interactions REST API 生成視覺圖卡。
    具備多模型備援降級鏈，並嚴格遵守官方參數規範：
    - 必填 Api-Revision: 2026-05-20
    - 嚴禁傳遞 max_output_tokens / temperature / top_p / top_k
    - thinking_level 嚴禁使用 "low"；gemini-3.1-flash-lite-image 僅使用 "minimal" 與 "1K"
    - image_size 必須為大寫 K（如 "1K"、"2K"）
    """
    api_key = getattr(config, "llm_api_key", "").strip()
    if not api_key:
        logger.warning("未設定 LLM_API_KEY / GEMINI_API_KEY，跳過 Nano Banana API 呼叫")
        return None

    primary_model = str(getattr(config, "daily_card_model", "gemini-nano-banana-2.1")).strip()
    aspect_ratio = str(getattr(config, "daily_card_aspect_ratio", "3:2")).strip()
    if aspect_ratio not in SUPPORTED_ASPECT_RATIOS:
        logger.warning(f"不支援的圖卡長寬比 '{aspect_ratio}'，自動改採預設 '3:2'")
        aspect_ratio = "3:2"

    raw_size = str(getattr(config, "daily_card_image_size", "1K")).strip().upper()
    image_size = raw_size if raw_size in {"1K", "2K", "4K", "8K"} else "1K"

    candidate_models: List[str] = []
    for m in [primary_model] + DEFAULT_NANO_BANANA_FALLBACK_MODELS:
        if m and m not in candidate_models:
            candidate_models.append(m)

    headers = {
        "x-goog-api-key": api_key,
        "Content-Type": "application/json",
        "Api-Revision": NANO_BANANA_API_REVISION,
    }

    for model in candidate_models:
        is_flash_lite = model == "gemini-3.1-flash-lite-image"
        is_nb3 = model == "gemini-nano-banana-3"

        endpoint = NANO_BANANA_V1BETA_URL if is_nb3 else NANO_BANANA_V1_URL
        model_size = "1K" if is_flash_lite else (image_size if (is_nb3 or image_size != "8K") else "4K")
        thinking_level = "minimal" if is_flash_lite else "medium"

        response_format: Dict[str, Any] = {
            "type": "image",
            "aspect_ratio": aspect_ratio,
            "image_size": model_size,
        }
        if is_nb3:
            response_format["mime_type"] = "image/png"

        payload = {
            "model": model,
            "input": prompt,
            "generation_config": {
                "thinking_level": thinking_level,
            },
            "response_format": response_format,
        }

        try:
            resp = requests.post(endpoint, json=payload, headers=headers, timeout=45)
            if resp.status_code == 200:
                img_bytes = _extract_image_from_interaction(resp.json())
                if img_bytes:
                    logger.info(
                        f"✅ Nano Banana 圖卡生成成功 (模型: {model}, 比例: {aspect_ratio}, "
                        f"解析度: {model_size}, 大小: {len(img_bytes) / 1024:.1f} KB)"
                    )
                    return img_bytes
                logger.warning(f"⚠️ Nano Banana ({model}) 回傳 200 但未包含有效影像內容")
            else:
                snippet = resp.text[:220].replace("\n", " ")
                logger.warning(
                    f"⚠️ Nano Banana ({model}) 回傳 HTTP {resp.status_code}: {snippet}"
                )
                if resp.status_code in (401, 403):
                    logger.warning("偵測到 API 金鑰權限不足，停止重試其餘 Nano Banana 模型")
                    break
                if resp.status_code == 429 and "limit: 0" in snippet.lower():
                    logger.info("偵測到目前 API 金鑰為 Free Tier（無原生影像模型額度），將切換至本機圖卡渲染保底")
                    break
        except requests.Timeout:
            logger.warning(f"⚠️ Nano Banana ({model}) 請求逾時 (45s)，嘗試下一個備援模型")
        except Exception as e:
            logger.warning(f"⚠️ 呼叫 Nano Banana API ({model}) 發生連線異常: {e}")

    return None


# =============================================================================
# 保底主力：本機 Python / Pillow 高質感深色金融雙欄儀表板渲染器 (1600x1060)
# =============================================================================


def _find_best_ttc_index(font_path: str, weight: str) -> int:
    """
    自動探測 .ttc 字型集合內最適合正體中文 (TC) 與目標字重的子字型索引，
    同時相容 macOS PingFang.ttc / STHeiti 與 Linux Ubuntu NotoSansCJK.ttc。
    """
    from PIL import ImageFont

    best_idx = 0
    best_score = -1

    for idx in range(25):
        try:
            font = ImageFont.truetype(font_path, 24, index=idx)
            family, style = font.getname()
            fam_l = (family or "").lower()
            sty_l = (style or "").lower()
        except Exception:
            break

        score = 0
        if " tc" in fam_l or fam_l.endswith("tc") or "traditional" in fam_l:
            score += 100
        elif " hk" in fam_l or fam_l.endswith("hk"):
            score += 60
        elif " sc" in fam_l or fam_l.endswith("sc"):
            score += 30
        elif "cjk" in fam_l or "heiti" in fam_l or "pingfang" in fam_l or "hiragino" in fam_l:
            score += 40

        if weight == "bold":
            if any(k in sty_l for k in ("semibold", "bold", "heavy")):
                score += 40
            elif "medium" in sty_l:
                score += 25
        elif weight == "medium":
            if "medium" in sty_l:
                score += 40
            elif "semibold" in sty_l or "regular" in sty_l:
                score += 25
        else:
            if "regular" in sty_l or "normal" in sty_l:
                score += 40
            elif "light" in sty_l or "medium" in sty_l:
                score += 20

        if score > best_score:
            best_score = score
            best_idx = idx

    return best_idx


def _resolve_cjk_font_spec(weight: str) -> Optional[Tuple[str, int]]:
    """探索跨平台（Ubuntu CI / macOS）最佳正體中文字型路徑與索引"""
    if weight in _FONT_CACHE:
        return _FONT_CACHE[weight]

    pingfang_assets = sorted(
        glob.glob("/System/Library/AssetsV2/com_apple_MobileAsset_Font*/*.asset/AssetData/PingFang.ttc")
    )

    if weight == "bold":
        candidates = [
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
            "/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc",
            "/usr/share/fonts/opentype/noto/NotoSansTC-Bold.otf",
            "/usr/share/fonts/truetype/noto/NotoSansTC-Bold.ttf",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Medium.ttc",
            "/System/Library/Fonts/PingFang.ttc",
            *pingfang_assets,
            "/System/Library/Fonts/STHeiti Medium.ttc",
            "/System/Library/Fonts/Hiragino Sans GB.ttc",
            "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
            "/Library/Fonts/Arial Unicode.ttf",
            "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
            "/usr/share/fonts/truetype/arphic/uming.ttc",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        ]
    elif weight == "medium":
        candidates = [
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Medium.ttc",
            "/usr/share/fonts/noto-cjk/NotoSansCJK-Medium.ttc",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
            "/usr/share/fonts/opentype/noto/NotoSansTC-Medium.otf",
            "/usr/share/fonts/truetype/noto/NotoSansTC-Medium.ttf",
            "/System/Library/Fonts/PingFang.ttc",
            *pingfang_assets,
            "/System/Library/Fonts/STHeiti Medium.ttc",
            "/System/Library/Fonts/Hiragino Sans GB.ttc",
            "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ]
    else:
        candidates = [
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc",
            "/usr/share/fonts/opentype/noto/NotoSansTC-Regular.otf",
            "/usr/share/fonts/truetype/noto/NotoSansTC-Regular.ttf",
            "/System/Library/Fonts/PingFang.ttc",
            *pingfang_assets,
            "/System/Library/Fonts/STHeiti Light.ttc",
            "/System/Library/Fonts/STHeiti Medium.ttc",
            "/System/Library/Fonts/Hiragino Sans GB.ttc",
            "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
            "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        ]

    for path in candidates:
        if os.path.isfile(path):
            idx = _find_best_ttc_index(path, weight) if path.lower().endswith(".ttc") else 0
            _FONT_CACHE[weight] = (path, idx)
            logger.debug(f"已載入圖卡字型 ({weight}): {path} [index={idx}]")
            return _FONT_CACHE[weight]

    logger.warning("系統中未找到正體中文字型，將使用 Pillow 預設字型（中文可能無法正確顯示）")
    _FONT_CACHE[weight] = None
    return None


def _load_font(size: int, weight: str = "regular"):
    """載入指定大小與字重的正體中文字型（自動套用 2x 超取樣比例）"""
    from PIL import ImageFont

    scaled_size = max(10, int(round(size * SUPERSAMPLE_SCALE)))
    spec = _resolve_cjk_font_spec(weight)
    if spec:
        path, idx = spec
        try:
            return ImageFont.truetype(path, scaled_size, index=idx)
        except Exception as e:
            logger.warning(f"載入字型 {path} (index={idx}) 失敗: {e}")
    return ImageFont.load_default()


def _s(val: float) -> int:
    """將 1600x1060 邏輯座標換算為超取樣實體畫布像素座標"""
    return int(round(val * SUPERSAMPLE_SCALE))


def _tokenize_mixed_text(text: str) -> List[str]:
    """
    將中英文混排文字切分為語意單元，避免英文單字與數字百分比從中間斷行，
    同時將避頭點標點附著於前一字元以符合中文排版規範。
    """
    raw_tokens = re.findall(r"[A-Za-z0-9$%+\-.,/()&]+|\s+|.", text)
    merged: List[str] = []
    for tok in raw_tokens:
        if tok in _NO_LINE_START_CHARS and merged and not merged[-1].isspace():
            merged[-1] += tok
        else:
            merged.append(tok)
    return merged


def _wrap_text(
    draw: Any,
    text: str,
    font: Any,
    max_width_logical: float,
    max_lines: int = 3,
) -> List[str]:
    """依實際像素寬度進行精準中英文混排自動換行，超出最大行數時安全加上省略號"""
    clean = _clean_text_for_card(text)
    if not clean:
        return []

    max_w = _s(max_width_logical)
    tokens = _tokenize_mixed_text(clean)
    lines: List[str] = []
    current = ""

    for tok in tokens:
        if not current and tok.isspace():
            continue
        candidate = current + tok
        if draw.textlength(candidate, font=font) <= max_w:
            current = candidate
        else:
            if current.strip():
                lines.append(current.rstrip())
                current = "" if tok.isspace() else tok
                if draw.textlength(current, font=font) > max_w:
                    piece = ""
                    for ch in current:
                        if draw.textlength(piece + ch, font=font) <= max_w:
                            piece += ch
                        else:
                            if piece:
                                lines.append(piece)
                            piece = ch
                    current = piece
            else:
                piece = ""
                for ch in tok:
                    if draw.textlength(piece + ch, font=font) <= max_w:
                        piece += ch
                    else:
                        if piece:
                            lines.append(piece)
                        piece = ch
                current = piece

    if current.strip():
        lines.append(current.rstrip())

    if len(lines) <= max_lines:
        return lines

    clipped = lines[:max_lines]
    last = clipped[-1]
    while last and draw.textlength(last + "…", font=font) > max_w:
        last = last[:-1]
    clipped[-1] = (last.rstrip("，、；： ") + "…") if last else "…"
    return clipped


def _fit_single_line(draw: Any, text: str, font: Any, max_width_logical: float) -> str:
    """確保單行文字嚴格不超過指定寬度"""
    clean = _clean_text_for_card(text)
    max_w = _s(max_width_logical)
    if draw.textlength(clean, font=font) <= max_w:
        return clean
    trimmed = clean
    while trimmed and draw.textlength(trimmed + "…", font=font) > max_w:
        trimmed = trimmed[:-1]
    return (trimmed + "…") if trimmed else "…"


def _draw_rounded_card(
    draw: Any,
    x: float,
    y: float,
    w: float,
    h: float,
    radius: float,
    fill: str,
    outline: Optional[str] = None,
    outline_width: float = 1.2,
) -> None:
    """繪製平滑圓角卡片"""
    draw.rounded_rectangle(
        [_s(x), _s(y), _s(x + w), _s(y + h)],
        radius=_s(radius),
        fill=fill,
        outline=outline,
        width=max(1, _s(outline_width)) if outline else 0,
    )


def _draw_trend_triangle(
    draw: Any,
    cx: float,
    cy: float,
    size: float,
    direction: str,
    color: str,
) -> None:
    """使用原生多邊形繪製銳利實心漲跌三角形（絕不依賴 Emoji）"""
    half_w = size * 0.56
    half_h = size * 0.48
    if direction == "up":
        pts = [
            (_s(cx), _s(cy - half_h)),
            (_s(cx - half_w), _s(cy + half_h)),
            (_s(cx + half_w), _s(cy + half_h)),
        ]
    else:
        pts = [
            (_s(cx), _s(cy + half_h)),
            (_s(cx - half_w), _s(cy - half_h)),
            (_s(cx + half_w), _s(cy - half_h)),
        ]
    draw.polygon(pts, fill=color)


def _draw_pill_badge(
    draw: Any,
    x: float,
    y: float,
    text: str,
    font: Any,
    fg_color: str,
    bg_color: str,
    border_color: Optional[str] = None,
    pad_x: float = 14,
    height: float = 34,
    align_right: bool = False,
    trend: Optional[str] = None,
) -> float:
    """
    繪製圓角膠囊徽章（可附帶原生向量漲跌箭頭，絕不使用 Emoji）。
    回傳實際繪製寬度（邏輯像素）。
    """
    clean = _clean_text_for_card(text)
    text_w_logical = draw.textlength(clean, font=font) / SUPERSAMPLE_SCALE
    arrow_size = max(8.5, height * 0.25)
    arrow_w = (arrow_size + 7.0) if trend in ("up", "down") else 0.0
    total_w = pad_x * 2 + arrow_w + text_w_logical
    left_x = (x - total_w) if align_right else x

    _draw_rounded_card(
        draw,
        left_x,
        y,
        total_w,
        height,
        radius=height / 2,
        fill=bg_color,
        outline=border_color,
        outline_width=1.2,
    )

    content_x = left_x + pad_x
    center_y = y + height / 2

    if trend in ("up", "down"):
        _draw_trend_triangle(
            draw,
            content_x + arrow_size * 0.5,
            center_y,
            size=arrow_size,
            direction=trend,
            color=fg_color,
        )
        content_x += arrow_w

    draw.text(
        (_s(content_x), _s(center_y)),
        clean,
        font=font,
        fill=fg_color,
        anchor="lm",
    )
    return total_w


def _draw_section_header(
    draw: Any,
    x: float,
    y: float,
    width: float,
    title: str,
    bar_color: str,
    theme: Dict[str, str],
    subtitle: str = "",
) -> None:
    """繪製大字體區塊標題列（左側彩色色條＋粗體標題＋右側補充說明）"""
    _draw_rounded_card(draw, x, y + 3, 6, 23, radius=3, fill=bar_color)
    f_title = _load_font(22, "bold")
    draw.text(
        (_s(x + 16), _s(y + 14)),
        _clean_text_for_card(title),
        font=f_title,
        fill=theme["text_primary"],
        anchor="lm",
    )

    if subtitle:
        f_sub = _load_font(15, "regular")
        draw.text(
            (_s(x + width), _s(y + 15)),
            _clean_text_for_card(subtitle),
            font=f_sub,
            fill=theme["text_muted"],
            anchor="rm",
        )


def _draw_ai_bullets_card(
    draw: Any,
    x: float,
    y: float,
    w: float,
    h: float,
    bullets: List[Tuple[str, str]],
    theme: Dict[str, str],
    is_panic: bool = False,
) -> None:
    """
    繪製大字體 AI 核心重點條列卡片（含圓形序號徽章與精準幾何防重疊保護）：
    依據卡片實際單格高度動態調整字級與允許行數，並對每一行套用單格底部硬邊界，
    確保任何情境下文字皆清晰易讀且絕不與下一條分隔線重疊。
    """
    _draw_rounded_card(draw, x, y, w, h, radius=16, fill=theme["card"], outline=theme["border"], outline_width=1.3)

    if not bullets:
        f_empty = _load_font(18, "regular")
        draw.text((_s(x + 28), _s(y + h / 2)), "暫無 AI 重點摘要", font=f_empty, fill=theme["text_muted"], anchor="lm")
        return

    badge_colors = (
        [theme["accent"], theme["accent"], theme["accent"]]
        if is_panic
        else [theme["info"], theme["accent"], "#818CF8"]
    )

    count = min(len(bullets), 3)
    pad_top = 22
    pad_bottom = 20
    usable_h = h - pad_top - pad_bottom
    slot_h = usable_h / max(count, 1)

    # 依單格可用高度自動選配最佳字級與行距，放大閱讀舒適度
    if slot_h >= 135:
        head_size, body_size, body_offset, line_step, glyph_h, div_offset, circle_r = 21, 18, 40, 26, 19, 10, 14
    elif slot_h >= 110:
        head_size, body_size, body_offset, line_step, glyph_h, div_offset, circle_r = 20, 17, 36, 24, 18, 9, 13
    else:
        head_size, body_size, body_offset, line_step, glyph_h, div_offset, circle_r = 18, 16, 32, 22, 17, 8, 12

    # 數學保證：最末行底部與下一條分隔線 (slot_h - div_offset) 保持至少 10px 淨空
    avail_for_body = slot_h - body_offset - div_offset - 10
    if avail_for_body >= 2 * line_step + glyph_h:
        max_lines_per_item = 3
    elif avail_for_body >= line_step + glyph_h:
        max_lines_per_item = 2
    else:
        max_lines_per_item = 1

    f_num = _load_font(max(13, circle_r + 2), "bold")
    f_head = _load_font(head_size, "bold")
    f_body = _load_font(body_size, "regular")

    for idx, (heading, body) in enumerate(bullets[:count]):
        row_y = y + pad_top + idx * slot_h
        b_color = badge_colors[idx % len(badge_colors)]

        if idx > 0:
            div_y = row_y - div_offset
            draw.line([_s(x + 24), _s(div_y), _s(x + w - 24), _s(div_y)], fill=theme["divider"], width=_s(1.2))

        cx = x + 34
        cy = row_y + circle_r + 3
        draw.ellipse(
            [_s(cx - circle_r), _s(cy - circle_r), _s(cx + circle_r), _s(cy + circle_r)],
            fill=b_color,
        )
        draw.text((_s(cx), _s(cy)), str(idx + 1), font=f_num, fill=theme["bg"], anchor="mm")

        text_x = x + 60
        text_w = w - 84
        safe_head = _fit_single_line(draw, heading, f_head, text_w)
        draw.text((_s(text_x), _s(cy - 1)), safe_head, font=f_head, fill=theme["text_primary"], anchor="lm")

        wrapped = _wrap_text(draw, body, f_body, max_width_logical=text_w, max_lines=max_lines_per_item)
        line_y = row_y + body_offset
        slot_bottom_limit = (
            (y + pad_top + (idx + 1) * slot_h - div_offset - 8)
            if idx < count - 1
            else (y + h - 12)
        )
        for line in wrapped:
            if line_y + glyph_h > slot_bottom_limit:
                break
            draw.text((_s(text_x), _s(line_y)), line, font=f_body, fill=theme["text_secondary"], anchor="lt")
            line_y += line_step


def _draw_panic_shelter_panel(
    draw: Any,
    x: float,
    y: float,
    w: float,
    h: float,
    section_title: str,
    banner_subtitle: str,
    tips: List[Tuple[str, str]],
    theme: Dict[str, str],
) -> None:
    """繪製國喪避難模式右欄大字心理防護與避難指南面板"""
    _draw_section_header(draw, x, y, w, section_title, theme["alert"], theme)
    card_y = y + 38
    card_h = h - 38
    _draw_rounded_card(draw, x, card_y, w, card_h, radius=16, fill=theme["tile"], outline=theme["alert_border"], outline_width=1.6)

    # 頂部國喪保護狀態條
    banner_x = x + 24
    banner_y = card_y + 22
    banner_w = w - 48
    banner_h = 84
    _draw_rounded_card(draw, banner_x, banner_y, banner_w, banner_h, radius=12, fill=theme["alert_bg"], outline=theme["alert_border"], outline_width=1.2)
    _draw_pill_badge(
        draw, banner_x + 16, banner_y + 14, "已啟動國喪保護機制", _load_font(14, "bold"),
        theme["alert"], theme["bg"], theme["alert_border"], pad_x=12, height=26
    )
    draw.text(
        (_s(banner_x + 16), _s(banner_y + 60)),
        _fit_single_line(draw, banner_subtitle, _load_font(17, "medium"), banner_w - 32),
        font=_load_font(17, "medium"),
        fill=theme["text_primary"],
        anchor="lm",
    )

    # 大字條列避難指南
    list_top = banner_y + banner_h + 26
    list_bottom = card_y + card_h - 68
    slot_h = (list_bottom - list_top) / max(len(tips), 1)

    f_num = _load_font(18, "bold")
    f_t_head = _load_font(23, "bold")
    f_t_body = _load_font(19, "regular")

    for idx, (t_title, t_desc) in enumerate(tips):
        ry = list_top + idx * slot_h
        if idx > 0:
            draw.line([_s(x + 28), _s(ry - 12), _s(x + w - 28), _s(ry - 12)], fill=theme["divider"], width=_s(1.2))

        circle_r = 16
        cx = x + 44
        cy = ry + 18
        draw.ellipse([_s(cx - circle_r), _s(cy - circle_r), _s(cx + circle_r), _s(cy + circle_r)], fill=theme["alert"])
        draw.text((_s(cx), _s(cy)), str(idx + 1), font=f_num, fill=theme["bg"], anchor="mm")

        tx = x + 74
        tw_max = w - 102
        draw.text((_s(tx), _s(cy - 1)), _fit_single_line(draw, t_title, f_t_head, tw_max), font=f_t_head, fill=theme["text_primary"], anchor="lm")

        wrapped = _wrap_text(draw, t_desc, f_t_body, max_width_logical=tw_max, max_lines=3)
        ly = ry + 44
        bottom_cap = (list_top + (idx + 1) * slot_h - 18) if idx < len(tips) - 1 else (list_bottom - 6)
        for ln in wrapped:
            if ly + 20 > bottom_cap:
                break
            draw.text((_s(tx), _s(ly)), ln, font=f_t_body, fill=theme["text_secondary"], anchor="lt")
            ly += 27

    # 底部暖心結語
    draw.line([_s(x + 24), _s(card_y + card_h - 54), _s(x + w - 24), _s(card_y + card_h - 54)], fill=theme["divider"], width=_s(1))
    draw.text(
        (_s(x + w / 2), _s(card_y + card_h - 27)),
        "留得青山在，深呼吸控管風險，靜待市場量縮止穩",
        font=_load_font(16, "medium"),
        fill=theme["alert"],
        anchor="mm",
    )


def _draw_footer(draw: Any, theme: Dict[str, str], is_panic: bool = False) -> None:
    """繪製底部免責聲明與系統標記"""
    f_foot = _load_font(15, "regular")
    draw.line([_s(40), _s(1016), _s(1560), _s(1016)], fill=theme["divider"], width=_s(1.2))
    left_msg = (
        "真正的勇士，敢於直面慘淡的對帳單。本資訊僅供研究參考，不構成投資建議。"
        if is_panic
        else "本資訊僅供研究與學習參考，不構成任何形式之投資建議。"
    )
    draw.text((_s(40), _s(1038)), left_msg, font=f_foot, fill=theme["text_muted"], anchor="lm")
    draw.text((_s(1560), _s(1038)), "AI Market Digest  •  台股紅漲綠跌視覺看板", font=f_foot, fill=theme["text_muted"], anchor="rm")


def _status_colors(val: float, theme: Dict[str, str]) -> Tuple[str, str, str, Optional[str]]:
    """依數值正負回傳 (前景色, 徽章底色, 徽章框色, 箭頭方向) — 嚴格對應台灣股市紅漲綠跌"""
    if val > 0:
        return theme["up"], theme["up_bg"], theme["up_border"], "up"
    if val < 0:
        return theme["down"], theme["down_bg"], theme["down_border"], "down"
    return theme["flat"], theme["flat_bg"], theme["flat_border"], None


def _finalize_canvas(img: Any) -> bytes:
    """將 2x 超取樣畫布以高品質 LANCZOS 降採樣至 1600x1060 並編碼為 PNG 位元組"""
    from PIL import Image

    final_img = img.resize((CARD_WIDTH, CARD_HEIGHT), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    final_img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def _render_morning_card_local(digest: Dict[str, Any]) -> bytes:
    """本機 Pillow 渲染：開盤晨報 (Morning Brief) 1600x1060 橫式雙欄大字圖卡（支援正常與國喪避難模式）"""
    from PIL import Image, ImageDraw

    is_panic = digest["is_panic"]
    theme = THEME_PANIC if is_panic else THEME_NORMAL

    img = Image.new("RGB", (_s(CARD_WIDTH), _s(CARD_HEIGHT)), theme["bg"])
    draw = ImageDraw.Draw(img)

    # 1. 頂部主題狀態色帶
    top_bar_color = theme["alert"] if is_panic else (theme["up"] if digest["is_market_up"] else theme["down"])
    draw.rectangle([0, 0, _s(CARD_WIDTH), _s(8)], fill=top_bar_color)

    margin_x = 40
    content_w = CARD_WIDTH - margin_x * 2  # 1520px

    # 2. 全寬頁首標題列 (Y = 20..114)
    f_badge = _load_font(15, "bold")
    f_date = _load_font(22, "bold")
    f_title = _load_font(36, "bold")
    f_sub = _load_font(16, "regular")

    if is_panic:
        bw = _draw_pill_badge(
            draw, margin_x, 24, "PANIC SHELTER", f_badge,
            theme["alert"], theme["alert_bg"], theme["alert_border"], pad_x=14, height=30
        )
        _draw_pill_badge(
            draw, margin_x + bw + 12, 24, "全體默哀避難模式", f_badge,
            theme["text_primary"], theme["accent_bg"], theme["accent_border"], pad_x=14, height=30
        )
        draw.text((_s(margin_x), _s(82)), "隔夜美股緊急避難通報", font=f_title, fill=theme["text_primary"], anchor="lm")
        draw.text((_s(margin_x + content_w), _s(39)), digest["date_display"], font=f_date, fill=theme["text_primary"], anchor="rm")
        draw.text((_s(margin_x + content_w), _s(82)), "系統偵測隔夜美股重挫，已自動封存個股與 ETF 詳細跌幅", font=f_sub, fill=theme["text_muted"], anchor="rm")
    else:
        bw = _draw_pill_badge(
            draw, margin_x, 24, "MORNING BRIEF", f_badge,
            theme["info"], theme["info_bg"], theme["info_border"], pad_x=14, height=30
        )
        mood_txt = "美股偏多" if digest["is_market_up"] else "美股承壓"
        m_fg = theme["up"] if digest["is_market_up"] else theme["down"]
        m_bg = theme["up_bg"] if digest["is_market_up"] else theme["down_bg"]
        m_bd = theme["up_border"] if digest["is_market_up"] else theme["down_border"]
        _draw_pill_badge(
            draw, margin_x + bw + 12, 24, mood_txt, f_badge,
            m_fg, m_bg, m_bd, pad_x=14, height=30
        )
        draw.text((_s(margin_x), _s(82)), "台股開盤晨報・隔夜美股總覽", font=f_title, fill=theme["text_primary"], anchor="lm")
        draw.text((_s(margin_x + content_w), _s(39)), digest["date_display"], font=f_date, fill=theme["text_primary"], anchor="rm")
        draw.text((_s(margin_x + content_w), _s(82)), "紅漲綠跌｜隔夜四大指數、延長時段與開盤前瞻", font=f_sub, fill=theme["text_muted"], anchor="rm")

    draw.line([_s(margin_x), _s(114), _s(margin_x + content_w), _s(114)], fill=theme["divider"], width=_s(1.2))

    # ==================== 國喪避難模式（雙欄 1600x1060） ====================
    if is_panic:
        left_x = margin_x
        left_w = 860
        right_x = left_x + left_w + 24
        right_w = content_w - left_w - 24  # 636px
        gap = 14

        # 左欄 1：隔夜美股重災區指數 (2x2) + TSM ADR
        _draw_section_header(draw, left_x, 128, left_w, "隔夜美股重災區指數", theme["alert"], theme, subtitle="收盤點數與漲跌幅（紅漲綠跌）")
        grid_y = 166
        idx_w = (left_w - gap) / 2  # 423px
        idx_h = 98
        indices = digest["indices"]

        f_in = _load_font(21, "bold")
        f_is = _load_font(14, "medium")
        f_ip = _load_font(29, "bold")
        f_ipct = _load_font(22, "bold")

        for i in range(4):
            col, row = i % 2, i // 2
            cx = left_x + col * (idx_w + gap)
            cy = grid_y + row * (idx_h + gap)
            _draw_rounded_card(draw, cx, cy, idx_w, idx_h, radius=13, fill=theme["card"], outline=theme["border"], outline_width=1.2)
            if i < len(indices):
                item = indices[i]
                fg, bg, bd, trend = _status_colors(item["change_percent"], theme)
                _draw_rounded_card(draw, cx + 12, cy + 16, 5, idx_h - 32, radius=2.5, fill=fg)
                name_str = _fit_single_line(draw, item["name"], f_in, 200)
                draw.text((_s(cx + 28), _s(cy + 29)), name_str, font=f_in, fill=theme["text_primary"], anchor="lm")
                nw = draw.textlength(name_str, font=f_in) / SUPERSAMPLE_SCALE
                if item["symbol"]:
                    draw.text((_s(cx + 28 + nw + 8), _s(cy + 30)), item["symbol"], font=f_is, fill=theme["text_muted"], anchor="lm")
                draw.text((_s(cx + 28), _s(cy + 68)), _fmt_price(item["price"]), font=f_ip, fill=theme["text_primary"], anchor="lm")
                _draw_pill_badge(
                    draw, cx + idx_w - 16, cy + (idx_h - 42) / 2,
                    _fmt_pct(item["change_percent"]), f_ipct,
                    fg, bg, bd, pad_x=14, height=42, align_right=True, trend=trend
                )

        # TSM ADR 條幅
        tsm_y = grid_y + 2 * idx_h + gap + 12  # 388
        tsm_h = 84
        tsm = digest.get("tsm_adr")
        _draw_rounded_card(draw, left_x, tsm_y, left_w, tsm_h, radius=13, fill=theme["tile"], outline=theme["border"], outline_width=1.3)
        if tsm:
            t_fg, t_bg, t_bd, t_trend = _status_colors(tsm["change_percent"], theme)
            _draw_rounded_card(draw, left_x + 12, tsm_y + 14, 6, tsm_h - 28, radius=3, fill=t_fg)
            _draw_pill_badge(draw, left_x + 30, tsm_y + 12, "開盤風向球", _load_font(13, "bold"), theme["alert"], theme["alert_bg"], theme["alert_border"], pad_x=10, height=24)
            draw.text((_s(left_x + 30), _s(tsm_y + 56)), "台積電 ADR (TSM)", font=_load_font(23, "bold"), fill=theme["text_primary"], anchor="lm")
            chg_sign = "+" if tsm["change"] > 0 else ""
            pw = _draw_pill_badge(
                draw, left_x + left_w - 18, tsm_y + (tsm_h - 44) / 2,
                _fmt_pct(tsm["change_percent"]), _load_font(23, "bold"),
                t_fg, t_bg, t_bd, pad_x=14, height=44, align_right=True, trend=t_trend
            )
            px = left_x + left_w - 18 - pw - 22
            draw.text((_s(px), _s(tsm_y + 30)), _fmt_price(tsm["price"], True), font=_load_font(30, "bold"), fill=theme["text_primary"], anchor="rm")
            draw.text((_s(px), _s(tsm_y + 60)), f"漲跌 {chg_sign}{tsm['change']:.2f} USD", font=_load_font(15, "medium"), fill=theme["text_secondary"], anchor="rm")
        else:
            draw.text((_s(left_x + 28), _s(tsm_y + tsm_h / 2)), "台積電 ADR (TSM) 暫無最新報價", font=_load_font(18, "medium"), fill=theme["text_muted"], anchor="lm")

        # 左欄 2：資金與避險情緒 (3 欄精簡)
        macro_sec_y = tsm_y + tsm_h + 18  # 490
        _draw_section_header(draw, left_x, macro_sec_y, left_w, "資金流向與避險情緒", theme["accent"], theme, subtitle="紅漲綠跌｜指標走揚偏避險逆風")
        macro_y = macro_sec_y + 36  # 526
        macro_h = 92
        m_col_w = (left_w - gap * 2) / 3
        macro_list = digest["macro_sentiment"]
        for i in range(3):
            mx = left_x + i * (m_col_w + gap)
            _draw_rounded_card(draw, mx, macro_y, m_col_w, macro_h, radius=12, fill=theme["card"], outline=theme["border"], outline_width=1.1)
            if i < len(macro_list):
                m = macro_list[i]
                draw.text((_s(mx + 16), _s(macro_y + 24)), _fit_single_line(draw, m["name"], _load_font(16, "medium"), m_col_w - 32), font=_load_font(16, "medium"), fill=theme["text_secondary"], anchor="lm")
                draw.text((_s(mx + 16), _s(macro_y + 62)), f"{m['price']:.2f}{m['suffix']}", font=_load_font(27, "bold"), fill=theme["text_primary"], anchor="lm")
                m_fg, m_bg, m_bd, m_dir = _status_colors(m["change_percent"], theme)
                _draw_pill_badge(draw, mx + m_col_w - 14, macro_y + 46, _fmt_pct(m["change_percent"]), _load_font(16, "bold"), m_fg, m_bg, m_bd, pad_x=10, height=30, align_right=True, trend=m_dir)

        # 左欄 3：AI 隔夜重挫解讀
        ai_sec_y = macro_y + macro_h + 18  # 636
        _draw_section_header(draw, left_x, ai_sec_y, left_w, "AI 隔夜重挫成因解讀", theme["accent"], theme)
        ai_card_y = ai_sec_y + 36  # 672
        _draw_ai_bullets_card(draw, left_x, ai_card_y, left_w, 1002 - ai_card_y, digest["ai_bullets"], theme, is_panic=True)

        # 右欄：大字避難指南
        morning_tips = [
            ("少看少痛", "美股遭遇強烈亂流，個股與 ETF 詳細跌幅已自動封存隱藏，避免反覆盯盤影響情緒。"),
            ("嚴守紀律", "預期今日台股開盤波動劇烈，切勿急躁盲目搶反彈接飛刀或情緒化加碼槓桿。"),
            ("穩住心態", "未實現損益只是暫時浮動數字，熱咖啡泡好深呼吸，優先檢視部位風險與現金水位。"),
        ]
        _draw_panic_shelter_panel(
            draw, right_x, 128, right_w, 1002 - 128,
            "投資人心靈防護與開盤避難指南",
            "個股與 ETF 詳細跌幅已全面封存隱藏",
            morning_tips,
            theme,
        )

        _draw_footer(draw, theme, is_panic=True)
        return _finalize_canvas(img)

    # ==================== 一般正常模式（雙欄 1600x1060） ====================
    left_x = margin_x
    left_w = 824
    right_x = left_x + left_w + 24  # 888
    right_w = content_w - left_w - 24  # 672
    gap = 16

    # --- 左欄 1：美股四大核心指數 (2x2 大字格，Y = 128..524) ---
    _draw_section_header(draw, left_x, 128, left_w, "隔夜美股核心指數", theme["info"], theme, subtitle="收盤點數與漲跌幅")
    grid_y = 168
    idx_w = (left_w - gap) / 2  # 404px
    idx_h = 170
    indices = digest["indices"]

    f_idx_name = _load_font(22, "bold")
    f_idx_sym = _load_font(15, "medium")
    f_idx_price = _load_font(40, "bold")
    f_idx_chg = _load_font(18, "bold")
    f_idx_pct = _load_font(23, "bold")

    for i in range(4):
        col, row = i % 2, i // 2
        cx = left_x + col * (idx_w + gap)
        cy = grid_y + row * (idx_h + gap)
        _draw_rounded_card(draw, cx, cy, idx_w, idx_h, radius=16, fill=theme["card"], outline=theme["border"], outline_width=1.2)
        if i < len(indices):
            item = indices[i]
            fg, bg, bd, trend = _status_colors(item["change_percent"], theme)
            _draw_rounded_card(draw, cx + 14, cy + 20, 6, idx_h - 40, radius=3, fill=fg)

            # 右上放置漲跌幅膠囊，避免與下方超大字號點數及漲跌點數互相碰觸
            pill_w = _draw_pill_badge(
                draw, cx + idx_w - 16, cy + 18,
                _fmt_pct(item["change_percent"]), f_idx_pct,
                fg, bg, bd, pad_x=13, height=42, align_right=True, trend=trend
            )

            name_max_w = max(90.0, idx_w - 58 - pill_w)
            name_str = _fit_single_line(draw, item["name"], f_idx_name, name_max_w)
            draw.text((_s(cx + 32), _s(cy + 39)), name_str, font=f_idx_name, fill=theme["text_primary"], anchor="lm")
            nw = draw.textlength(name_str, font=f_idx_name) / SUPERSAMPLE_SCALE
            if item["symbol"] and (nw + 48 < name_max_w):
                draw.text((_s(cx + 32 + nw + 8), _s(cy + 40)), item["symbol"], font=f_idx_sym, fill=theme["text_muted"], anchor="lm")

            draw.text((_s(cx + 32), _s(cy + 98)), _fit_single_line(draw, _fmt_price(item["price"]), f_idx_price, idx_w - 52), font=f_idx_price, fill=theme["text_primary"], anchor="lm")

            chg_val = item.get("change", 0.0)
            chg_sign = "+" if chg_val > 0 else ""
            draw.text((_s(cx + 32), _s(cy + 142)), _fit_single_line(draw, f"漲跌 {chg_sign}{chg_val:,.2f} 點", f_idx_chg, idx_w - 52), font=f_idx_chg, fill=fg, anchor="lm")
        else:
            draw.text((_s(cx + 32), _s(cy + idx_h / 2)), "暫無指數報價", font=f_idx_sym, fill=theme["text_muted"], anchor="lm")

    # --- 左欄 2：台積電 ADR 開盤風向球大字橫幅 (Y = 548..714) ---
    tsm_y = 548
    tsm_h = 166
    tsm = digest.get("tsm_adr")
    _draw_rounded_card(draw, left_x, tsm_y, left_w, tsm_h, radius=16, fill=theme["tile"], outline=theme["accent_border"], outline_width=1.6)
    if tsm:
        t_fg, t_bg, t_bd, t_trend = _status_colors(tsm["change_percent"], theme)
        _draw_rounded_card(draw, left_x + 14, tsm_y + 22, 7, tsm_h - 44, radius=3.5, fill=theme["accent"])
        _draw_pill_badge(
            draw, left_x + 36, tsm_y + 26, "台股開盤風向球", _load_font(15, "bold"),
            theme["accent"], theme["accent_bg"], theme["accent_border"], pad_x=12, height=30
        )
        draw.text((_s(left_x + 36), _s(tsm_y + 92)), "台積電 ADR (TSM)", font=_load_font(30, "bold"), fill=theme["text_primary"], anchor="lm")
        draw.text((_s(left_x + 36), _s(tsm_y + 132)), "美股收盤領航指標・連動台積電早盤跳空力道", font=_load_font(15, "regular"), fill=theme["text_muted"], anchor="lm")

        chg_sign = "+" if tsm["change"] > 0 else ""
        pw = _draw_pill_badge(
            draw, left_x + left_w - 22, tsm_y + (tsm_h - 56) / 2,
            _fmt_pct(tsm["change_percent"]), _load_font(29, "bold"),
            t_fg, t_bg, t_bd, pad_x=16, height=56, align_right=True, trend=t_trend
        )
        px = left_x + left_w - 22 - pw - 26
        draw.text((_s(px), _s(tsm_y + 66)), _fmt_price(tsm["price"], True), font=_load_font(44, "bold"), fill=theme["text_primary"], anchor="rm")
        draw.text((_s(px), _s(tsm_y + 118)), f"漲跌 {chg_sign}{tsm['change']:.2f} USD", font=_load_font(19, "bold"), fill=t_fg, anchor="rm")
    else:
        draw.text((_s(left_x + 36), _s(tsm_y + tsm_h / 2)), "台積電 ADR (TSM) 暫無最新報價", font=_load_font(22, "medium"), fill=theme["text_muted"], anchor="lm")

    # --- 左欄 3：資金流向與避險情緒 (3 欄大型儀表卡，Y = 740..1002) ---
    _draw_section_header(draw, left_x, 740, left_w, "資金流向與避險情緒", theme["accent"], theme, subtitle="紅漲綠跌｜指標走揚偏避險逆風")
    macro_y = 780
    macro_h = 222
    m_w = (left_w - gap * 2) / 3  # 264px
    macro_list = digest["macro_sentiment"]

    f_m_name = _load_font(18, "bold")
    f_m_val = _load_font(40, "bold")
    f_m_pct = _load_font(21, "bold")
    f_m_hint = _load_font(15, "medium")

    for i in range(3):
        mx = left_x + i * (m_w + gap)
        _draw_rounded_card(draw, mx, macro_y, m_w, macro_h, radius=15, fill=theme["card"], outline=theme["border"], outline_width=1.2)
        if i < len(macro_list):
            m = macro_list[i]
            draw.text((_s(mx + 20), _s(macro_y + 30)), _fit_single_line(draw, m["name"], f_m_name, m_w - 40), font=f_m_name, fill=theme["text_secondary"], anchor="lm")
            draw.text((_s(mx + 20), _s(macro_y + 84)), f"{m['price']:.2f}{m['suffix']}", font=f_m_val, fill=theme["text_primary"], anchor="lm")

            m_fg, m_bg, m_bd, m_dir = _status_colors(m["change_percent"], theme)
            _draw_pill_badge(
                draw, mx + 20, macro_y + 122,
                _fmt_pct(m["change_percent"]), f_m_pct,
                m_fg, m_bg, m_bd, pad_x=12, height=38, trend=m_dir
            )
            draw.line([_s(mx + 20), _s(macro_y + 174), _s(mx + m_w - 20), _s(macro_y + 174)], fill=theme["divider"], width=_s(1))
            draw.text((_s(mx + 20), _s(macro_y + 197)), _fit_single_line(draw, m["hint"], f_m_hint, m_w - 40), font=f_m_hint, fill=theme["text_muted"], anchor="lm")
        else:
            draw.text((_s(mx + 20), _s(macro_y + macro_h / 2)), "暫無指標數據", font=f_m_name, fill=theme["text_muted"], anchor="lm")

    # --- 右欄 1：美股 23/5 延長時段焦點 (2x3 = 6 檔，Y = 128..524) ---
    _draw_section_header(draw, right_x, 128, right_w, digest["extended_title"], theme["up"], theme, subtitle=digest["extended_session"])
    ext_y = 168
    ext_items = digest["extended_items"]
    ext_col_w = (right_w - gap) / 2  # 328px
    ext_row_gap = 13
    ext_tile_h = 110

    f_esym = _load_font(22, "bold")
    f_ename = _load_font(16, "regular")
    f_eprice = _load_font(26, "bold")
    f_epct = _load_font(19, "bold")
    f_hot = _load_font(12, "bold")

    if ext_items:
        shown = ext_items[:6]
        for i, item in enumerate(shown):
            col, row = i % 2, i // 2
            ex = right_x + col * (ext_col_w + gap)
            ey = ext_y + row * (ext_tile_h + ext_row_gap)
            fg, bg, bd, trend = _status_colors(item["change_percent"], theme)
            is_hot = bool(item.get("is_hot"))
            _draw_rounded_card(draw, ex, ey, ext_col_w, ext_tile_h, radius=13, fill=theme["card"], outline=bd if is_hot else theme["border"], outline_width=1.4 if is_hot else 1.1)

            draw.text((_s(ex + 18), _s(ey + 29)), item["symbol"], font=f_esym, fill=theme["text_primary"], anchor="lm")
            sw = draw.textlength(item["symbol"], font=f_esym) / SUPERSAMPLE_SCALE
            n_max = ext_col_w - 36 - sw - (56 if is_hot else 6)
            if n_max > 28:
                draw.text((_s(ex + 18 + sw + 10), _s(ey + 30)), _fit_single_line(draw, item["name"], f_ename, n_max), font=f_ename, fill=theme["text_secondary"], anchor="lm")
            if is_hot:
                _draw_pill_badge(draw, ex + ext_col_w - 14, ey + 17, "HOT", f_hot, theme["accent"], theme["accent_bg"], theme["accent_border"], pad_x=8, height=24, align_right=True)

            draw.text((_s(ex + 18), _s(ey + 77)), _fmt_price(item["price"], True), font=f_eprice, fill=theme["text_primary"], anchor="lm")
            _draw_pill_badge(
                draw, ex + ext_col_w - 14, ey + 59,
                _fmt_pct(item["change_percent"]), f_epct,
                fg, bg, bd, pad_x=11, height=36, align_right=True, trend=trend
            )
        rows_used = (len(shown) + 1) // 2
        ai_sec_y = ext_y + rows_used * ext_tile_h + max(0, rows_used - 1) * ext_row_gap + 24
    else:
        _draw_rounded_card(draw, right_x, ext_y, right_w, 92, radius=14, fill=theme["card"], outline=theme["border"])
        draw.text((_s(right_x + 24), _s(ext_y + 46)), "目前尚無美股延長時段即時報價數據", font=_load_font(18, "regular"), fill=theme["text_muted"], anchor="lm")
        ai_sec_y = ext_y + 92 + 24

    # --- 右欄 2：AI 開盤前瞻重點 (3 條大字重點，Y = 548..1002) ---
    _draw_section_header(draw, right_x, ai_sec_y, right_w, "AI 開盤前瞻重點", theme["info"], theme)
    ai_card_y = ai_sec_y + 40
    _draw_ai_bullets_card(draw, right_x, ai_card_y, right_w, 1002 - ai_card_y, digest["ai_bullets"], theme, is_panic=False)

    _draw_footer(draw, theme, is_panic=False)
    return _finalize_canvas(img)


def _render_wrap_card_local(digest: Dict[str, Any]) -> bytes:
    """本機 Pillow 渲染：盤後綜述 (Market Wrap) 1600x1060 橫式雙欄大字圖卡（支援正常與國喪避難模式）"""
    from PIL import Image, ImageDraw

    is_panic = digest["is_panic"]
    theme = THEME_PANIC if is_panic else THEME_NORMAL

    img = Image.new("RGB", (_s(CARD_WIDTH), _s(CARD_HEIGHT)), theme["bg"])
    draw = ImageDraw.Draw(img)

    # 1. 頂部主題狀態色帶
    tw = digest["tw_index"]
    top_bar_color = theme["alert"] if is_panic else (theme["up"] if tw["is_up"] else theme["down"])
    draw.rectangle([0, 0, _s(CARD_WIDTH), _s(8)], fill=top_bar_color)

    margin_x = 40
    content_w = CARD_WIDTH - margin_x * 2  # 1520px

    # 2. 全寬頁首標題列 (Y = 20..114)
    f_badge = _load_font(15, "bold")
    f_date = _load_font(22, "bold")
    f_title = _load_font(36, "bold")
    f_sub = _load_font(16, "regular")

    if is_panic:
        bw = _draw_pill_badge(
            draw, margin_x, 24, "PANIC SHELTER", f_badge,
            theme["alert"], theme["alert_bg"], theme["alert_border"], pad_x=14, height=30
        )
        _draw_pill_badge(
            draw, margin_x + bw + 12, 24, "台股休市默哀避難", f_badge,
            theme["text_primary"], theme["accent_bg"], theme["accent_border"], pad_x=14, height=30
        )
        draw.text((_s(margin_x), _s(82)), "台股緊急災情避難通報", font=f_title, fill=theme["text_primary"], anchor="lm")
        draw.text((_s(margin_x + content_w), _s(39)), digest["date_display"], font=f_date, fill=theme["text_primary"], anchor="rm")
        draw.text((_s(margin_x + content_w), _s(82)), "加權指數遭遇系統性重挫，個股與族群明細已全數封存隱藏", font=f_sub, fill=theme["text_muted"], anchor="rm")
    else:
        bw = _draw_pill_badge(
            draw, margin_x, 24, "MARKET WRAP", f_badge,
            theme["accent"], theme["accent_bg"], theme["accent_border"], pad_x=14, height=30
        )
        mood_txt = "台股收漲" if tw["is_up"] else "台股收跌"
        m_fg = theme["up"] if tw["is_up"] else theme["down"]
        m_bg = theme["up_bg"] if tw["is_up"] else theme["down_bg"]
        m_bd = theme["up_border"] if tw["is_up"] else theme["down_border"]
        _draw_pill_badge(
            draw, margin_x + bw + 12, 24, mood_txt, f_badge,
            m_fg, m_bg, m_bd, pad_x=14, height=30
        )
        draw.text((_s(margin_x), _s(82)), "台股盤後綜述・籌碼與族群焦點", font=f_title, fill=theme["text_primary"], anchor="lm")
        draw.text((_s(margin_x + content_w), _s(39)), digest["date_display"], font=f_date, fill=theme["text_primary"], anchor="rm")
        draw.text((_s(margin_x + content_w), _s(82)), "紅漲綠跌｜加權收盤、三大法人、強弱族群與美股前瞻", font=f_sub, fill=theme["text_muted"], anchor="rm")

    draw.line([_s(margin_x), _s(114), _s(margin_x + content_w), _s(114)], fill=theme["divider"], width=_s(1.2))

    # ==================== 國喪避難模式（雙欄 1600x1060） ====================
    if is_panic:
        left_x = margin_x
        left_w = 860
        right_x = left_x + left_w + 24
        right_w = content_w - left_w - 24  # 636px
        gap = 14

        # 左欄 1：台灣加權指數今日災情大字卡
        hero_y = 128
        hero_h = 152
        tw_fg, tw_bg, tw_bd, tw_trend = _status_colors(tw["change_percent"], theme)
        _draw_rounded_card(draw, left_x, hero_y, left_w, hero_h, radius=16, fill=theme["tile"], outline=tw_bd, outline_width=1.6)
        _draw_rounded_card(draw, left_x + 14, hero_y + 20, 7, hero_h - 40, radius=3.5, fill=tw_fg)

        draw.text((_s(left_x + 36), _s(hero_y + 38)), "台灣加權指數 (^TWII) 今日災情", font=_load_font(21, "bold"), fill=theme["text_secondary"], anchor="lm")
        draw.text((_s(left_x + 36), _s(hero_y + 100)), _fmt_price(tw["price"]), font=_load_font(56, "bold"), fill=theme["text_primary"], anchor="lm")

        _draw_pill_badge(
            draw, left_x + left_w - 24, hero_y + 28,
            _fmt_pct(tw["change_percent"]), _load_font(32, "bold"),
            tw_fg, tw_bg, tw_bd, pad_x=18, height=54, align_right=True, trend=tw_trend
        )
        pt_sign = "+" if tw["change"] > 0 else ""
        draw.text((_s(left_x + left_w - 26), _s(hero_y + 114)), f"漲跌點數  {pt_sign}{tw['change']:,.2f} 點", font=_load_font(23, "bold"), fill=tw_fg, anchor="rm")

        # 左欄 2：三大法人買賣超動向 (4 欄精簡橫排)
        inst_sec_y = hero_y + hero_h + 20  # 300
        inst = digest.get("institutional")
        inst_sub = f"資料日期 {inst['date']}｜單位：億元" if inst else "TWSE 官方籌碼數據"
        _draw_section_header(draw, left_x, inst_sec_y, left_w, "三大法人買賣超動向", theme["accent"], theme, subtitle=inst_sub)
        inst_y = inst_sec_y + 36  # 336
        inst_h = 142

        if inst:
            col4_w = (left_w - gap * 3) / 4  # 204.5px
            inst_cards = [
                ("外資及陸資", inst["foreign"], "", False),
                ("投信", inst["trust"], "", False),
                ("自營商", inst["dealer"], f"自 {'+' if inst['dealer_self'] > 0 else ''}{inst['dealer_self']:.1f} / 避 {'+' if inst['dealer_hedge'] > 0 else ''}{inst['dealer_hedge']:.1f}", False),
                ("法人合計", inst["total"], "籌碼總計", True),
            ]
            max_abs = max([abs(c[1]) for c in inst_cards] + [1.0])
            for i, (lbl, val, sub, is_tot) in enumerate(inst_cards):
                ix = left_x + i * (col4_w + gap)
                fg, bg, bd, _ = _status_colors(val, theme)
                _draw_rounded_card(draw, ix, inst_y, col4_w, inst_h, radius=13, fill=theme["tile"] if is_tot else theme["card"], outline=bd if is_tot else theme["border"], outline_width=1.5 if is_tot else 1.1)
                draw.text((_s(ix + 14), _s(inst_y + 24)), lbl, font=_load_font(16, "bold"), fill=theme["text_primary"] if is_tot else theme["text_secondary"], anchor="lm")
                tag = "買超" if val > 0 else ("賣超" if val < 0 else "持平")
                _draw_pill_badge(draw, ix + col4_w - 10, inst_y + 13, tag, _load_font(12, "bold"), fg, bg, bd, pad_x=7, height=22, align_right=True)
                draw.text((_s(ix + 14), _s(inst_y + 68)), _fit_single_line(draw, _fmt_yi(val), _load_font(23, "bold"), col4_w - 28), font=_load_font(23, "bold"), fill=fg, anchor="lm")
                bw_max = col4_w - 28
                _draw_rounded_card(draw, ix + 14, inst_y + 98, bw_max, 7, radius=3.5, fill=theme["divider"])
                fw = max(8, bw_max * min(abs(val) / max_abs, 1.0)) if val != 0 else 8
                _draw_rounded_card(draw, ix + 14, inst_y + 98, fw, 7, radius=3.5, fill=fg)
                if sub:
                    draw.text((_s(ix + 14), _s(inst_y + 122)), _fit_single_line(draw, sub, _load_font(13, "regular"), col4_w - 28), font=_load_font(13, "regular"), fill=theme["text_muted"], anchor="lm")
        else:
            _draw_rounded_card(draw, left_x, inst_y, left_w, 84, radius=13, fill=theme["card"], outline=theme["border"])
            draw.text((_s(left_x + 24), _s(inst_y + 42)), "今日證交所三大法人買賣超數據尚未更新或擷取異常", font=_load_font(17, "regular"), fill=theme["text_muted"], anchor="lm")
            inst_h = 84

        # 左欄 3：AI 盤後重挫成因解讀
        ai_sec_y = inst_y + inst_h + 20  # 498
        _draw_section_header(draw, left_x, ai_sec_y, left_w, "AI 盤後重挫成因與籌碼解讀", theme["accent"], theme)
        ai_card_y = ai_sec_y + 38  # 536
        _draw_ai_bullets_card(draw, left_x, ai_card_y, left_w, 1002 - ai_card_y, digest["ai_bullets"], theme, is_panic=True)

        # 右欄：大字緊急避難與心理防護指南
        wrap_tips = [
            ("物理避險", "建議立即關閉券商看盤軟體，48 小時內避免在恐慌情緒下非理性砍在阿呆谷。"),
            ("少看少痛", "今日個股與產業族群詳細跌幅已全數封存，先顧好血壓與身心健康。"),
            ("出門散步", "今日各大公園長椅風大、晚間氣溫偏低，出門透氣散心請務必注意保暖。"),
            ("明日再戰", "便當還是要加蛋，太陽明日依舊升起，市場永遠都在，穩健控管部位風險。"),
        ]
        _draw_panic_shelter_panel(
            draw, right_x, 128, right_w, 1002 - 128,
            "投資人緊急避難與心理防護指南",
            "台股個股與產業族群明細已全數封存隱藏",
            wrap_tips,
            theme,
        )

        _draw_footer(draw, theme, is_panic=True)
        return _finalize_canvas(img)

    # ==================== 一般正常模式（雙欄 1600x1060） ====================
    left_x = margin_x
    left_w = 824
    right_x = left_x + left_w + 24  # 888
    right_w = content_w - left_w - 24  # 672
    gap = 16

    # --- 左欄 1：台灣加權指數超大字卡 (Y = 128..272) ---
    hero_y = 128
    hero_h = 144
    tw_fg, tw_bg, tw_bd, tw_trend = _status_colors(tw["change_percent"], theme)
    _draw_rounded_card(draw, left_x, hero_y, left_w, hero_h, radius=16, fill=theme["tile"], outline=tw_bd, outline_width=1.7)
    _draw_rounded_card(draw, left_x + 14, hero_y + 18, 8, hero_h - 36, radius=4, fill=tw_fg)

    draw.text((_s(left_x + 38), _s(hero_y + 34)), "台灣加權指數  TAIEX (^TWII)", font=_load_font(21, "bold"), fill=theme["text_secondary"], anchor="lm")
    draw.text((_s(left_x + 38), _s(hero_y + 94)), _fmt_price(tw["price"]), font=_load_font(54, "bold"), fill=theme["text_primary"], anchor="lm")

    _draw_pill_badge(
        draw, left_x + left_w - 24, hero_y + 22,
        _fmt_pct(tw["change_percent"]), _load_font(32, "bold"),
        tw_fg, tw_bg, tw_bd, pad_x=18, height=52, align_right=True, trend=tw_trend
    )
    pt_sign = "+" if tw["change"] > 0 else ""
    draw.text((_s(left_x + left_w - 26), _s(hero_y + 106)), f"漲跌點數  {pt_sign}{tw['change']:,.2f} 點", font=_load_font(22, "bold"), fill=tw_fg, anchor="rm")

    # --- 左欄 2：三大法人買賣超動向 (2x2 大字卡，Y = 290..584) ---
    inst = digest.get("institutional")
    inst_sub = f"資料日期 {inst['date']}｜單位：億元" if inst else "TWSE 官方籌碼數據"
    _draw_section_header(draw, left_x, 290, left_w, "三大法人買賣超動向", theme["accent"], theme, subtitle=inst_sub)
    inst_y = 326
    inst_card_w = (left_w - gap) / 2  # 404px
    inst_card_h = 122
    inst_row_gap = 14

    if inst:
        inst_cards = [
            ("外資及陸資", inst["foreign"], "", False),
            ("投信", inst["trust"], "", False),
            ("自營商", inst["dealer"], f"自行 {'+' if inst['dealer_self'] > 0 else ''}{inst['dealer_self']:.1f}  /  避險 {'+' if inst['dealer_hedge'] > 0 else ''}{inst['dealer_hedge']:.1f}", False),
            ("三大法人合計", inst["total"], "籌碼流向總計", True),
        ]
        max_abs_inst = max([abs(c[1]) for c in inst_cards] + [1.0])
        f_in_t = _load_font(19, "bold")
        f_in_v = _load_font(32, "bold")
        f_in_tag = _load_font(14, "bold")
        f_in_sub = _load_font(13, "regular")

        for i, (label, val, sub_txt, is_total) in enumerate(inst_cards):
            col, row = i % 2, i // 2
            ix = left_x + col * (inst_card_w + gap)
            iy = inst_y + row * (inst_card_h + inst_row_gap)
            fg, bg, bd, _ = _status_colors(val, theme)
            _draw_rounded_card(draw, ix, iy, inst_card_w, inst_card_h, radius=14, fill=theme["tile"] if is_total else theme["card"], outline=bd if is_total else theme["border"], outline_width=1.6 if is_total else 1.1)

            draw.text((_s(ix + 20), _s(iy + 24)), label, font=f_in_t, fill=theme["text_primary"] if is_total else theme["text_secondary"], anchor="lm")
            tag_txt = "買超" if val > 0 else ("賣超" if val < 0 else "持平")
            _draw_pill_badge(draw, ix + inst_card_w - 18, iy + 11, tag_txt, f_in_tag, fg, bg, bd, pad_x=10, height=26, align_right=True)

            draw.text((_s(ix + 20), _s(iy + 64)), _fit_single_line(draw, _fmt_yi(val), f_in_v, inst_card_w - 40), font=f_in_v, fill=fg, anchor="lm")

            bar_x = ix + 20
            bar_y = iy + 90
            bar_max_w = inst_card_w - 40
            _draw_rounded_card(draw, bar_x, bar_y, bar_max_w, 6, radius=3, fill=theme["divider"])
            fill_w = max(10, bar_max_w * min(abs(val) / max_abs_inst, 1.0)) if val != 0 else 10
            _draw_rounded_card(draw, bar_x, bar_y, fill_w, 6, radius=3, fill=fg)

            if sub_txt:
                draw.text((_s(ix + 20), _s(iy + 109)), _fit_single_line(draw, sub_txt, f_in_sub, inst_card_w - 40), font=f_in_sub, fill=theme["text_muted"], anchor="lm")
        sec3_y = inst_y + 2 * inst_card_h + inst_row_gap + 18  # 602
    else:
        _draw_rounded_card(draw, left_x, inst_y, left_w, 92, radius=14, fill=theme["card"], outline=theme["border"])
        draw.text((_s(left_x + 24), _s(inst_y + 46)), "今日證交所三大法人買賣超數據尚未更新或擷取異常", font=_load_font(18, "regular"), fill=theme["text_muted"], anchor="lm")
        sec3_y = inst_y + 92 + 20

    # --- 左欄 3：強弱勢產業族群 Top 3 並排對比含代表個股 Top 2 (Y = 602..1002) ---
    _draw_section_header(draw, left_x, sec3_y, left_w, "強弱勢產業族群 Top 3", theme["info"], theme, subtitle="對數市值加權 · 廣度排序 · 含代表股")
    sec_grid_y = sec3_y + 36  # 638
    sec_box_h = 1002 - sec_grid_y  # 364px
    half_w = (left_w - gap) / 2  # 404px

    strong = digest["strong_sectors"]
    weak = digest["weak_sectors"]
    max_sector_pct = max([abs(s["avg_pct"]) for s in (strong + weak)] + [1.0])

    def _draw_sector_panel(px: float, title: str, items: List[Dict[str, Any]], h_fg: str, h_bg: str, h_bd: str) -> None:
        _draw_rounded_card(draw, px, sec_grid_y, half_w, sec_box_h, radius=14, fill=theme["card"], outline=theme["border"], outline_width=1.2)
        _draw_pill_badge(draw, px + 18, sec_grid_y + 14, title, _load_font(15, "bold"), h_fg, h_bg, h_bd, pad_x=12, height=30)

        if not items:
            draw.text((_s(px + 20), _s(sec_grid_y + sec_box_h / 2 + 12)), "暫無符合條件族群", font=_load_font(17, "regular"), fill=theme["text_muted"], anchor="lm")
            return

        f_sn = _load_font(19, "bold")
        f_sp = _load_font(20, "bold")
        f_bd = _load_font(13, "bold")
        f_stk_name = _load_font(15, "medium")
        f_stk_pct = _load_font(15, "bold")
        f_stk_sep = _load_font(15, "bold")

        # 每列高度 96.7px (364px 子卡扣除頂部標題 66px 與底部餘白 8px 後均分 3 列)
        row_start = sec_grid_y + 66  # 704
        row_step = min(100.0, (sec_box_h - 74) / 3.0)  # 正常情境為 96.67px
        inner_w = half_w - 36  # 368px

        for idx, sec in enumerate(items[:3]):
            ry = row_start + idx * row_step
            s_fg, _, _, _ = _status_colors(sec["avg_pct"], theme)

            # 列間微細分隔線（置於前排個股列下方與本排膠囊上方之中點）
            if idx > 0:
                div_y = ry - 16
                draw.line([_s(px + 18), _s(div_y), _s(px + half_w - 18), _s(div_y)], fill=theme["divider"], width=_s(1))

            # 1. 最右側：對數市值加權漲跌幅（先量測實際像素寬度供左側精確扣除）
            pct_str = _fmt_pct(sec["avg_pct"])
            pct_w = draw.textlength(pct_str, font=f_sp) / SUPERSAMPLE_SCALE
            pct_right_x = px + half_w - 18
            draw.text((_s(pct_right_x), _s(ry + 6)), pct_str, font=f_sp, fill=s_fg, anchor="rm")

            # 2. 中右方：家數廣度膠囊（如 4/4紅、0/3紅），依多空家數自動上色
            breadth_label = str(sec.get("breadth_label", "")).strip()
            pill_w = 0.0
            gap_pill_pct = 10.0
            gap_name_pill = 10.0
            if breadth_label:
                up_cnt = int(sec.get("up_count", 0))
                down_cnt = int(sec.get("down_count", 0))
                if up_cnt > down_cnt:
                    b_fg, b_bg, b_bd = theme["up"], theme["up_bg"], theme["up_border"]
                elif down_cnt > up_cnt:
                    b_fg, b_bg, b_bd = theme["down"], theme["down_bg"], theme["down_border"]
                else:
                    b_fg, b_bg, b_bd = theme["flat"], theme["flat_bg"], theme["flat_border"]

                pill_right_x = pct_right_x - pct_w - gap_pill_pct
                pill_w = _draw_pill_badge(
                    draw,
                    pill_right_x,
                    ry - 6,  # 高度 24，中心精準對齊 ry + 6
                    breadth_label,
                    f_bd,
                    b_fg,
                    b_bg,
                    b_bd,
                    pad_x=8,
                    height=24,
                    align_right=True,
                )

            # 3. 最左側：族群名稱動態扣除右側「百分比＋廣度膠囊＋間距」，數學保證絕不重疊
            reserved_right = pct_w + (gap_pill_pct + pill_w + gap_name_pill if breadth_label else gap_name_pill)
            name_max_w = max(90.0, inner_w - reserved_right)
            draw.text(
                (_s(px + 18), _s(ry + 6)),
                _fit_single_line(draw, sec["name"], f_sn, name_max_w),
                font=f_sn,
                fill=theme["text_primary"],
                anchor="lm",
            )

            # 4. 中間：水平強度長條圖（高度 7px，與廣度膠囊底部保留 8px 淨空）
            bx = px + 18
            by = ry + 26
            _draw_rounded_card(draw, bx, by, inner_w, 7, radius=3.5, fill=theme["divider"])
            fw = max(10, inner_w * min(abs(sec["avg_pct"]) / max_sector_pct, 1.0)) if sec["avg_pct"] != 0 else 10
            _draw_rounded_card(draw, bx, by, fw, 7, radius=3.5, fill=s_fg)

            # 5. 下方：Top 2 代表個股列（於 368px 內動態分配雙股名稱寬度，紅漲綠跌上色、絕不溢框）
            top_stocks = list(sec.get("top_stocks") or [])[:2]
            if top_stocks:
                sy = ry + 54  # 距長條圖底部 (ry + 33) 淨空 13px，距下一列分隔線 (ry + 81) 淨空 19px
                name_pct_gap = 5.0
                sep_str = "  ·  "
                cursor_x = px + 18

                if len(top_stocks) == 1:
                    st1 = top_stocks[0]
                    p1_str = _fmt_pct_short(st1.get("change_percent", 0.0))
                    p1_w = draw.textlength(p1_str, font=f_stk_pct) / SUPERSAMPLE_SCALE
                    c1_fg, _, _, _ = _status_colors(float(st1.get("change_percent", 0.0)), theme)
                    n1_str = _fit_single_line(draw, st1.get("name", ""), f_stk_name, max(60.0, inner_w - p1_w - name_pct_gap))
                    n1_w = draw.textlength(n1_str, font=f_stk_name) / SUPERSAMPLE_SCALE
                    draw.text((_s(cursor_x), _s(sy)), n1_str, font=f_stk_name, fill=theme["text_secondary"], anchor="lm")
                    draw.text((_s(cursor_x + n1_w + name_pct_gap), _s(sy)), p1_str, font=f_stk_pct, fill=c1_fg, anchor="lm")
                else:
                    st1, st2 = top_stocks[0], top_stocks[1]
                    p1_str = _fmt_pct_short(st1.get("change_percent", 0.0))
                    p2_str = _fmt_pct_short(st2.get("change_percent", 0.0))
                    p1_w = draw.textlength(p1_str, font=f_stk_pct) / SUPERSAMPLE_SCALE
                    p2_w = draw.textlength(p2_str, font=f_stk_pct) / SUPERSAMPLE_SCALE
                    sep_w = draw.textlength(sep_str, font=f_stk_sep) / SUPERSAMPLE_SCALE

                    # 先扣除兩組漲跌幅、分隔符與固定間距，剩餘寬度動態配給兩檔個股名稱
                    avail_names_w = max(80.0, inner_w - p1_w - p2_w - sep_w - name_pct_gap * 2)
                    n1_raw = _clean_text_for_card(st1.get("name", ""))
                    n2_raw = _clean_text_for_card(st2.get("name", ""))
                    n1_nat = draw.textlength(n1_raw, font=f_stk_name) / SUPERSAMPLE_SCALE
                    n2_nat = draw.textlength(n2_raw, font=f_stk_name) / SUPERSAMPLE_SCALE

                    if n1_nat + n2_nat <= avail_names_w:
                        n1_max, n2_max = n1_nat, n2_nat
                    else:
                        # 較短者優先保留完整寬度，餘裕全數撥給較長者
                        half_budget = avail_names_w / 2.0
                        if n1_nat <= half_budget:
                            n1_max = n1_nat
                            n2_max = max(40.0, avail_names_w - n1_max)
                        elif n2_nat <= half_budget:
                            n2_max = n2_nat
                            n1_max = max(40.0, avail_names_w - n2_max)
                        else:
                            n1_max = half_budget
                            n2_max = half_budget

                    n1_str = _fit_single_line(draw, n1_raw, f_stk_name, n1_max)
                    n2_str = _fit_single_line(draw, n2_raw, f_stk_name, n2_max)
                    n1_w = draw.textlength(n1_str, font=f_stk_name) / SUPERSAMPLE_SCALE
                    n2_w = draw.textlength(n2_str, font=f_stk_name) / SUPERSAMPLE_SCALE

                    c1_fg, _, _, _ = _status_colors(float(st1.get("change_percent", 0.0)), theme)
                    c2_fg, _, _, _ = _status_colors(float(st2.get("change_percent", 0.0)), theme)

                    draw.text((_s(cursor_x), _s(sy)), n1_str, font=f_stk_name, fill=theme["text_secondary"], anchor="lm")
                    cursor_x += n1_w + name_pct_gap
                    draw.text((_s(cursor_x), _s(sy)), p1_str, font=f_stk_pct, fill=c1_fg, anchor="lm")
                    cursor_x += p1_w
                    draw.text((_s(cursor_x), _s(sy)), sep_str, font=f_stk_sep, fill=theme["text_muted"], anchor="lm")
                    cursor_x += sep_w
                    draw.text((_s(cursor_x), _s(sy)), n2_str, font=f_stk_name, fill=theme["text_secondary"], anchor="lm")
                    cursor_x += n2_w + name_pct_gap
                    draw.text((_s(cursor_x), _s(sy)), p2_str, font=f_stk_pct, fill=c2_fg, anchor="lm")

    _draw_sector_panel(left_x, "強勢領漲 Top 3", strong, theme["up"], theme["up_bg"], theme["up_border"])
    _draw_sector_panel(left_x + half_w + gap, "弱勢承壓 Top 3", weak, theme["down"], theme["down_bg"], theme["down_border"])

    # --- 右欄 1：美股盤前核心指標速覽 (2x2 大字格，Y = 128..422) ---
    _draw_section_header(draw, right_x, 128, right_w, digest["us_title"], theme["accent"], theme, subtitle=digest["us_session"])
    us_y = 166
    us_items = digest["us_premarket"]
    us_col_w = (right_w - gap) / 2  # 328px
    us_tile_h = 120

    if us_items:
        shown_us = us_items[:4]
        f_usym = _load_font(23, "bold")
        f_uname = _load_font(16, "regular")
        f_uprice = _load_font(28, "bold")
        f_upct = _load_font(20, "bold")

        for i, u in enumerate(shown_us):
            col, row = i % 2, i // 2
            ux = right_x + col * (us_col_w + gap)
            uy = us_y + row * (us_tile_h + gap)
            fg, bg, bd, trend = _status_colors(u["change_percent"], theme)
            _draw_rounded_card(draw, ux, uy, us_col_w, us_tile_h, radius=14, fill=theme["card"], outline=theme["border"], outline_width=1.2)

            draw.text((_s(ux + 18), _s(uy + 32)), u["symbol"], font=f_usym, fill=theme["text_primary"], anchor="lm")
            sw = draw.textlength(u["symbol"], font=f_usym) / SUPERSAMPLE_SCALE
            rem_w = us_col_w - 36 - sw - 10
            if rem_w > 28:
                draw.text((_s(ux + 18 + sw + 10), _s(uy + 33)), _fit_single_line(draw, u["name"], f_uname, rem_w), font=f_uname, fill=theme["text_secondary"], anchor="lm")

            up_w = _draw_pill_badge(
                draw, ux + us_col_w - 16, uy + 65,
                _fmt_pct(u["change_percent"]), f_upct,
                fg, bg, bd, pad_x=11, height=38, align_right=True, trend=trend
            )
            draw.text((_s(ux + 18), _s(uy + 84)), _fit_single_line(draw, _fmt_price(u["price"], u.get("is_usd", True)), f_uprice, max(80.0, us_col_w - 46 - up_w)), font=f_uprice, fill=theme["text_primary"], anchor="lm")

        us_rows = (len(shown_us) + 1) // 2
        ai_sec_y = us_y + us_rows * us_tile_h + max(0, us_rows - 1) * gap + 22
    else:
        _draw_rounded_card(draw, right_x, us_y, right_w, 96, radius=14, fill=theme["card"], outline=theme["border"])
        draw.text((_s(right_x + 24), _s(us_y + 48)), "目前尚無美股盤前報價數據", font=_load_font(18, "regular"), fill=theme["text_muted"], anchor="lm")
        ai_sec_y = us_y + 96 + 24

    # --- 右欄 2：AI 盤後解讀與晚間前瞻 (3 條大字重點，Y = 444..1002) ---
    _draw_section_header(draw, right_x, ai_sec_y, right_w, "AI 盤後解讀與晚間前瞻", theme["info"], theme)
    ai_card_y = ai_sec_y + 38
    _draw_ai_bullets_card(draw, right_x, ai_card_y, right_w, 1002 - ai_card_y, digest["ai_bullets"], theme, is_panic=False)

    _draw_footer(draw, theme, is_panic=False)
    return _finalize_canvas(img)


# =============================================================================
# 對外公開介面（供 main.py 呼叫）
# =============================================================================


def generate_morning_card(
    market_data: Dict[str, Any],
    ai_summary: str,
    is_panic: bool = False,
) -> Optional[bytes]:
    """
    生成「台股開盤晨報 (Morning Brief)」1600x1060 橫式寬版大字視覺圖卡。
    流程：
    1. 確認 daily_card_enabled 開關。
    2. 精煉市場數據與 AI 摘要（避免個股過長造成模糊）。
    3. 優先呼叫 Nano Banana Interactions REST API（預設 3:2 橫式、台股紅漲綠跌）。
    4. 若 API 失敗或無額度且啟用 fallback_local_render，無縫切換本機 Pillow 雙欄大字渲染保底。
    5. 全程異常保護，若皆失敗回傳 None 讓系統安全降級回文字 Embed。
    """
    if not getattr(config, "daily_card_enabled", True):
        logger.info("每日視覺圖卡功能已停用 (daily_card.enabled=false)，略過晨報圖卡生成")
        return None

    try:
        digest = _distill_morning_data(market_data or {}, ai_summary or "", is_panic=is_panic)
        prompt = _build_morning_prompt(digest)

        img_bytes = _call_nano_banana_api(prompt)
        if img_bytes:
            return img_bytes

        if getattr(config, "daily_card_fallback_local_render", True):
            logger.info("啟動本機 Pillow 寬版大字金融圖卡渲染保底（開盤晨報 1600x1060）...")
            local_bytes = _render_morning_card_local(digest)
            logger.info(f"✅ 本機 Pillow 開盤晨報圖卡渲染完成 (大小: {len(local_bytes) / 1024:.1f} KB)")
            return local_bytes

        logger.warning("Nano Banana 圖卡生成失敗且未啟用本機繪圖保底，降級回純文字模式")
        return None
    except Exception as e:
        logger.error(f"❌ 生成開盤晨報視覺圖卡發生未預期異常: {e}", exc_info=True)
        return None


def generate_wrap_card(
    market_data: Dict[str, Any],
    ai_summary: str,
    is_panic: bool = False,
) -> Optional[bytes]:
    """
    生成「台股盤後綜述 (Market Wrap)」1600x1060 橫式寬版大字視覺圖卡。
    流程：
    1. 確認 daily_card_enabled 開關。
    2. 精煉台股加權指數、三大法人買賣超、強弱勢產業族群 Top 3、美股盤前與 AI 重點。
    3. 優先呼叫 Nano Banana Interactions REST API（預設 3:2 橫式、台股紅漲綠跌）。
    4. 若 API 失敗或無額度且啟用 fallback_local_render，無縫切換本機 Pillow 雙欄大字渲染保底。
    5. 全程異常保護，若皆失敗回傳 None 讓系統安全降級回文字 Embed。
    """
    if not getattr(config, "daily_card_enabled", True):
        logger.info("每日視覺圖卡功能已停用 (daily_card.enabled=false)，略過盤後圖卡生成")
        return None

    try:
        digest = _distill_wrap_data(market_data or {}, ai_summary or "", is_panic=is_panic)
        prompt = _build_wrap_prompt(digest)

        img_bytes = _call_nano_banana_api(prompt)
        if img_bytes:
            return img_bytes

        if getattr(config, "daily_card_fallback_local_render", True):
            logger.info("啟動本機 Pillow 寬版大字金融圖卡渲染保底（盤後綜述 1600x1060）...")
            local_bytes = _render_wrap_card_local(digest)
            logger.info(f"✅ 本機 Pillow 盤後綜述圖卡渲染完成 (大小: {len(local_bytes) / 1024:.1f} KB)")
            return local_bytes

        logger.warning("Nano Banana 圖卡生成失敗且未啟用本機繪圖保底，降級回純文字模式")
        return None
    except Exception as e:
        logger.error(f"❌ 生成盤後綜述視覺圖卡發生未預期異常: {e}", exc_info=True)
        return None
