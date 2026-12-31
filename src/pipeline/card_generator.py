"""
每日股市視覺圖卡生成模組 (src/pipeline/card_generator.py)
採用混合架構：
1. 主路徑：直連 Google Gemini Nano Banana Interactions REST API 產出 3:4 重點資訊圖卡。
2. 保底主力：若 API 為免費層無產圖額度 (429)、權限不足 (403) 或超時，自動無縫降級至
   本機 Python / Pillow 高質感深色金融儀表板渲染器（900x1200、2x 超取樣抗鋸齒、零 Emoji 方塊）。
3. 安全降級：若停用本機保底或繪圖發生未預期異常，回傳 None 讓系統安全降級回文字 Embed，絕不中斷管線。
"""

import base64
import glob
import io
import logging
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

# 本機 Pillow 渲染畫布規格（3:4 直式，以 2x 超取樣繪製後降採樣至 900x1200 確保極致銳利）
CARD_WIDTH = 900
CARD_HEIGHT = 1200
SUPERSAMPLE_SCALE = 2

# 台灣星期中文對照
WEEKDAY_ZH = ["週一", "週二", "週三", "週四", "週五", "週六", "週日"]

# 一般深色金融儀表板配色（統一採用台灣股市「紅漲綠跌」配色語意）
THEME_NORMAL = {
    "bg": "#0D1117",
    "card": "#161B22",
    "tile": "#1C232D",
    "border": "#30363D",
    "divider": "#262D37",
    "text_primary": "#F0F6FC",
    "text_secondary": "#9BA6B2",
    "text_muted": "#6E7681",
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
    "text_secondary": "#9CA3AF",
    "text_muted": "#6B7280",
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
    """精簡產業族群名稱以利圖卡橫向排版，避免冗長括號文字"""
    cleaned = _clean_text_for_card(name)
    # 去除尾端市場標記如 (美股)
    cleaned = re.sub(r"\s*[（(]美股[)）]", "", cleaned).strip()
    if len(cleaned) <= max_chars:
        return cleaned
    # 嘗試移除括號補充說明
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


def _fmt_yi(val: Any) -> str:
    """將台股三大法人買賣超金額格式化為億元字串"""
    try:
        num = float(val)
    except (TypeError, ValueError):
        return "--"
    sign = "+" if num > 0 else ""
    return f"{sign}{num:,.2f} 億"


def _extract_ai_bullets(
    ai_summary: str,
    max_items: int = 3,
    max_body_chars: int = 62,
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
        # 移除行首條列編號如「1. 」「- 」「• 」
        cleaned = re.sub(r"^(?:[-•·▪▸▶]|(?:\d+[.)、]))\s*", "", cleaned).strip()
        if not cleaned or len(cleaned) < 4:
            continue

        # 偵測「小標題：內文」格式
        colon_match = re.match(r"^([^：:]{2,16})[：:]\s*(.+)$", cleaned)
        if colon_match:
            heading = colon_match.group(1).strip()
            body = colon_match.group(2).strip()
            if len(body) > max_body_chars:
                body = body[: max_body_chars - 1].rstrip("，、； ") + "…"
            items.append((heading, body))
            pending_heading = None
        elif len(cleaned) <= 16 and not any(p in cleaned for p in ("。", "，", "！")):
            # 獨立標題行，暫存待與下一行合併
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

    # 若原本整段為無換行長文，按句號切分保底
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

    # 1. 優先放入核心追蹤標的 (TSM, NVDA, ANT)
    by_symbol = {str(item["symbol"]).upper(): item for item in valid}
    for sym in PRIORITY_EXTENDED_SYMBOLS:
        if sym in by_symbol and sym not in seen:
            selected.append(by_symbol[sym])
            seen.add(sym)

    # 2. 其餘標的依波動幅度由大至小補齊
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
    計算各產業族群平均漲跌幅，並回傳 (強勢 Top 3, 弱勢 Top 3)。
    僅統計有效報價成分股，避免異常值失真。
    """
    ranked: List[Dict[str, Any]] = []
    for grp in sector_groups or []:
        valid_q = [q for q in grp.get("quotes", []) if q.get("status") == "ok"]
        if not valid_q:
            continue
        avg_pct = sum(float(q.get("change_percent", 0.0)) for q in valid_q) / len(valid_q)
        ranked.append({
            "name": _shorten_sector_name(grp.get("sector_name", "一般族群"), max_chars=16),
            "avg_pct": round(avg_pct, 2),
            "count": len(valid_q),
        })

    if not ranked:
        return [], []

    ranked.sort(key=lambda x: x["avg_pct"], reverse=True)
    if len(ranked) >= 6:
        top_strong = ranked[:3]
        # 弱勢族群取最末 3 名並由最弱排至次弱
        top_weak = list(reversed(ranked[-3:]))
    else:
        # 族群數量少於 6 時依正負漲跌幅分流，避免將下跌族群誤放進強勢領漲欄
        positives = [s for s in ranked if s["avg_pct"] >= 0]
        negatives = [s for s in ranked if s["avg_pct"] < 0]
        top_strong = positives[:3]
        top_weak = list(reversed(negatives))[:3]
    return top_strong, top_weak


def _distill_morning_data(
    market_data: Dict[str, Any],
    ai_summary: str,
    is_panic: bool,
) -> Dict[str, Any]:
    """濃縮開盤晨報 (Morning Brief) 關鍵數據結構"""
    date_iso, date_display = _get_tw_date_label()

    # 美股四大指數（最多取 4 筆）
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
            "change_percent": pct,
            "is_up": pct >= 0,
            "status": idx.get("status", "ok"),
        })

    # 台積電 ADR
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

    # 資金與風險情緒（VIX / 美債10Y / DXY）
    macro_list: List[Dict[str, Any]] = []
    for m in (market_data.get("macro_sentiment") or [])[:3]:
        sym = str(m.get("symbol", ""))
        m_pct = float(m.get("change_percent", 0.0))
        label_map = {
            "^VIX": "恐慌指數 VIX",
            "^TNX": "美債 10Y 殖利率",
            "DX-Y.NYB": "美元指數 DXY",
        }
        macro_list.append({
            "symbol": sym,
            "name": label_map.get(sym, _clean_text_for_card(m.get("name", sym))),
            "price": float(m.get("price", 0.0)),
            "suffix": "%" if sym == "^TNX" else "",
            "change_percent": m_pct,
            "is_up": m_pct >= 0,
        })

    # 延長時段焦點（國喪避難模式隱藏個股明細）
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
            # 延長時段無即時數據時，改顯示美股核心權值收盤亮點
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

    ai_bullets = _extract_ai_bullets(ai_summary, max_items=3, max_body_chars=120)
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

    # 台灣加權指數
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

    # 三大法人買賣超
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

    # 強弱產業族群與美股盤前（國喪避難模式隱藏族群與個股明細）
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
            # 盤前暫無報價時，改以 us_preview 美股代表指數作為晚間前瞻
            us_section_title = "美股核心指數晚間前瞻"
            us_session_tag = "前日收盤參考"
            for idx in (market_data.get("us_preview") or [])[:3]:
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

    ai_bullets = _extract_ai_bullets(ai_summary, max_items=3, max_body_chars=120)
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
    """組裝開盤晨報 Nano Banana 正體中文資訊圖卡提示詞（總字數精簡至 80~100 字內）"""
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
            "請設計一張直式 3:4 深炭黑（#111318）極簡默哀金融避難通報圖卡，風格莊嚴克制，灰白文字搭配沉重琥珀警示框，"
            "數據遵循台灣股市配色「紅漲綠跌」（大跌數據使用沉穩暗綠色、上漲使用暗紅色），"
            "所有中文嚴格使用台灣正體中文（繁體字）與現代清晰無襯線粗黑體，逐字精準渲染以下數據，絕不額外編造或顯示個股清單：\n\n"
            f"【標題】台股開盤晨報・緊急避難模式 ({digest['date_iso']})\n"
            f"【隔夜美股重災區】{' / '.join(idx_lines)}\n"
            f"【風向球】{tsm_line}\n"
            f"【避險情緒】{macro_line}\n"
            f"【AI 摘要】\n{bullets_text}\n"
            "【避難提示】已封存個股明細，少看少痛，深呼吸控管風險。\n"
            "版面留白充裕、最多四個圓角深色卡片區塊、無雜訊、字跡銳利清楚。"
        )

    ext_line = "｜".join(
        f"{e['symbol']} {_fmt_pct(e['change_percent'])}"
        for e in digest["extended_items"][:5]
    )
    return (
        "請設計一張直式 3:4 深色現代金融儀表板資訊圖卡（背景 #0D1117、圓角卡片 #161B22；"
        "嚴格採用台灣股市配色「紅漲綠跌」：上漲與偏多使用紅色 #FF5252、下跌與偏空使用綠色 #2ECC71、重點標籤金色 #F59E0B），"
        "所有中文嚴格使用台灣正體中文（繁體字）與清晰現代粗黑體（Sans-serif），逐字精準呈現以下數字與正負號，不可錯字或增添未提供之個股：\n\n"
        f"【標題】台股開盤晨報 ({digest['date_iso']})\n"
        f"【美股四大指數】{' / '.join(idx_lines)}\n"
        f"【台積電前瞻】{tsm_line}\n"
        f"【風險情緒】{macro_line}\n"
        f"【{digest['extended_title']}】{ext_line}\n"
        f"【AI 開盤重點】\n{bullets_text}\n"
        "版面層次清晰、卡片留白適中、手機與桌面皆易讀、頁尾附小字「僅供研究參考，不構成投資建議」。"
    )


def _build_wrap_prompt(digest: Dict[str, Any]) -> str:
    """組裝盤後綜述 Nano Banana 正體中文資訊圖卡提示詞（總字數精簡至 80~100 字內）"""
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
            "請設計一張直式 3:4 深炭黑（#111318）極簡默哀金融災情避難圖卡，風格沉穩莊嚴，灰白文字配沉重琥珀警示框，"
            "數據遵循台灣股市配色「紅漲綠跌」（重挫下跌與賣超使用沉穩暗綠色、逆勢買超使用暗紅色），"
            "所有中文嚴格使用台灣正體中文（繁體字）與清晰現代無襯線粗黑體，逐字精準渲染以下數據，嚴禁顯示個股或族群明細：\n\n"
            f"【標題】台股盤後綜述・休市默哀避難 ({digest['date_iso']})\n"
            f"【今日災情】{tw_line}\n"
            f"【三大法人】{inst_line}\n"
            f"【AI 盤後解讀】\n{bullets_text}\n"
            "【避難指南】已封存個股與族群明細，暫別看盤，穩住心態明日再戰。\n"
            "版面留白充裕、最多四個圓角深炭色卡片區塊、文字清晰銳利無雜訊。"
        )

    strong_line = "、".join(
        f"{s['name']}({_fmt_pct(s['avg_pct'])})" for s in digest["strong_sectors"][:3]
    )
    weak_line = "、".join(
        f"{s['name']}({_fmt_pct(s['avg_pct'])})" for s in digest["weak_sectors"][:3]
    )
    us_line = "｜".join(
        f"{u['symbol']} {_fmt_pct(u['change_percent'])}" for u in digest["us_premarket"][:3]
    )
    return (
        "請設計一張直式 3:4 深色現代金融儀表板資訊圖卡（背景 #0D1117、圓角卡片 #161B22；"
        "嚴格採用台灣股市配色「紅漲綠跌」：上漲與買超使用紅色 #FF5252、下跌與賣超使用綠色 #2ECC71、重點標籤金色 #F59E0B），"
        "所有中文嚴格使用台灣正體中文（繁體字）與清晰現代粗黑體（Sans-serif），逐字精準呈現所有數字與正負號，切勿自行擴充個股清單：\n\n"
        f"【標題】台股盤後綜述 ({digest['date_iso']})\n"
        f"【大盤收盤】{tw_line}\n"
        f"【三大法人】{inst_line}\n"
        f"【強勢族群】{strong_line}\n"
        f"【弱勢族群】{weak_line}\n"
        f"【{digest['us_title']}】{us_line}\n"
        f"【AI 盤後重點】\n{bullets_text}\n"
        "版面精煉有層次、卡片留白充裕、適合手機與桌面閱讀、頁尾附小字「僅供研究參考，不構成投資建議」。"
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

    # 備援：若回應使用頂層 outputs 結構亦一併相容
    if not image_b64:
        for item in response_json.get("outputs", []):
            if item.get("type") == "image" and item.get("data"):
                image_b64 = item["data"]

    if not image_b64:
        return None

    try:
        raw_bytes = base64.b64decode(image_b64)
        # 驗證合法圖片檔頭（PNG / JPEG / WEBP）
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
    aspect_ratio = str(getattr(config, "daily_card_aspect_ratio", "3:4")).strip()
    if aspect_ratio not in SUPPORTED_ASPECT_RATIOS:
        logger.warning(f"不支援的圖卡長寬比 '{aspect_ratio}'，自動改採預設 '3:4'")
        aspect_ratio = "3:4"

    raw_size = str(getattr(config, "daily_card_image_size", "1K")).strip().upper()
    image_size = raw_size if raw_size in {"1K", "2K", "4K", "8K"} else "1K"

    # 組裝不重複之候選模型備援鏈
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
        # 依不同模型能力動態調整合法端點與參數，避開官方地雷參數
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
        # Nano Banana 3 於 v1beta 端點指定無損 PNG 輸出以確保中文筆畫清晰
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
                # 若明確為 Free Tier 零額度或金鑰無效，提前記錄並嘗試後續備援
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
# 保底主力：本機 Python / Pillow 高質感深色金融圖卡渲染器 (900x1200)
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
        # 強烈優先正體中文 (TC / Traditional)
        if " tc" in fam_l or fam_l.endswith("tc") or "traditional" in fam_l:
            score += 100
        elif " hk" in fam_l or fam_l.endswith("hk"):
            score += 60
        elif " sc" in fam_l or fam_l.endswith("sc"):
            score += 30
        elif "cjk" in fam_l or "heiti" in fam_l or "pingfang" in fam_l or "hiragino" in fam_l:
            score += 40

        # 依需求字重評分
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

    # 動態搜尋 macOS MobileAsset 內的 PingFang.ttc（支援 macOS Sequoia / 新版系統）
    pingfang_assets = sorted(
        glob.glob("/System/Library/AssetsV2/com_apple_MobileAsset_Font*/*.asset/AssetData/PingFang.ttc")
    )

    if weight == "bold":
        candidates = [
            # Ubuntu / Debian (fonts-noto-cjk)
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
            "/usr/share/fonts/noto-cjk/NotoSansCJK-Bold.ttc",
            "/usr/share/fonts/opentype/noto/NotoSansTC-Bold.otf",
            "/usr/share/fonts/truetype/noto/NotoSansTC-Bold.ttf",
            "/usr/share/fonts/opentype/noto/NotoSansCJK-Medium.ttc",
            # macOS PingFang TC / STHeiti
            "/System/Library/Fonts/PingFang.ttc",
            *pingfang_assets,
            "/System/Library/Fonts/STHeiti Medium.ttc",
            "/System/Library/Fonts/Hiragino Sans GB.ttc",
            "/System/Library/Fonts/Supplemental/Arial Unicode.ttf",
            "/Library/Fonts/Arial Unicode.ttf",
            # Linux 備援字型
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
    """將 900x1200 邏輯座標換算為超取樣實體畫布像素座標"""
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
                # 若單一長英文 token 仍超過寬度，逐字拆分避免超框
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
                # 單一 token 本身大於整行寬度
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

    # 超出 max_lines 時，於最後一行尾端精準收斂加上省略號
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
    outline_width: float = 1.0,
) -> None:
    """繪製平滑圓角卡片"""
    draw.rounded_rectangle(
        [_s(x), _s(y), _s(x + w), _s(y + h)],
        radius=_s(radius),
        fill=fill,
        outline=outline,
        width=max(1, _s(outline_width)) if outline else 0,
    )


def _draw_pill_badge(
    draw: Any,
    x: float,
    y: float,
    text: str,
    font: Any,
    fg_color: str,
    bg_color: str,
    border_color: Optional[str] = None,
    pad_x: float = 12,
    height: float = 28,
    align_right: bool = False,
    trend: Optional[str] = None,
) -> float:
    """
    繪製圓角膠囊徽章（可選擇性附帶原生向量上/下漲跌箭頭，絕不使用 Emoji）。
    回傳實際繪製寬度（邏輯像素）。
    """
    clean = _clean_text_for_card(text)
    text_w_logical = draw.textlength(clean, font=font) / SUPERSAMPLE_SCALE
    arrow_w = 13.0 if trend in ("up", "down") else 0.0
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
        outline_width=1.0,
    )

    content_x = left_x + pad_x
    center_y = y + height / 2

    if trend in ("up", "down"):
        _draw_trend_triangle(draw, content_x + 4, center_y, size=7.5, direction=trend, color=fg_color)
        content_x += arrow_w

    draw.text(
        (_s(content_x), _s(center_y)),
        clean,
        font=font,
        fill=fg_color,
        anchor="lm",
    )
    return total_w


def _draw_trend_triangle(
    draw: Any,
    cx: float,
    cy: float,
    size: float,
    direction: str,
    color: str,
) -> None:
    """使用原生多邊形繪製銳利實心漲跌三角形"""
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
    """繪製區塊標題列（左側彩色色條＋粗體標題＋右側補充說明）"""
    # 左側 4px 垂直圓角裝飾條
    _draw_rounded_card(draw, x, y + 3, 4.5, 19, radius=2, fill=bar_color)
    f_title = _load_font(18, "bold")
    draw.text((_s(x + 13), _s(y + 12)), _clean_text_for_card(title), font=f_title, fill=theme["text_primary"], anchor="lm")

    if subtitle:
        f_sub = _load_font(13, "regular")
        draw.text(
            (_s(x + width), _s(y + 13)),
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
    """繪製 AI 核心重點條列卡片（含圓形序號徽章與精準自動換行防溢框）"""
    _draw_rounded_card(draw, x, y, w, h, radius=14, fill=theme["card"], outline=theme["border"], outline_width=1.2)

    if not bullets:
        f_empty = _load_font(16, "regular")
        draw.text((_s(x + 24), _s(y + h / 2)), "暫無 AI 重點摘要", font=f_empty, fill=theme["text_muted"], anchor="lm")
        return

    badge_colors = (
        [theme["accent"], theme["accent"], theme["accent"]]
        if is_panic
        else [theme["info"], theme["accent"], "#818CF8"]
    )
    f_num = _load_font(13, "bold")
    f_head = _load_font(16, "bold")
    f_body = _load_font(15, "regular")

    count = min(len(bullets), 3)
    pad_top = 18
    pad_bottom = 16
    usable_h = h - pad_top - pad_bottom
    slot_h = usable_h / max(count, 1)

    # 依單條可用高度精準計算最大行數，確保文字底部與下一條分隔線至少保留 6px 以上淨空
    body_offset = 27
    line_step = 19
    glyph_h = 15
    div_offset = 6
    if slot_h >= 102:
        max_lines_per_item = 3
    elif slot_h >= body_offset + line_step + glyph_h + div_offset + 6:  # >= 73（涵蓋所有 3 條版面）
        max_lines_per_item = 2
    else:
        max_lines_per_item = 1

    for idx, (heading, body) in enumerate(bullets[:count]):
        row_y = y + pad_top + idx * slot_h
        b_color = badge_colors[idx % len(badge_colors)]

        # 分隔線（第 2、3 條上方繪製細隔線）
        if idx > 0:
            div_y = row_y - div_offset
            draw.line([_s(x + 20), _s(div_y), _s(x + w - 20), _s(div_y)], fill=theme["divider"], width=_s(1))

        # 繪製序號圓形徽章
        circle_r = 11
        cx = x + 28
        cy = row_y + 13
        draw.ellipse(
            [_s(cx - circle_r), _s(cy - circle_r), _s(cx + circle_r), _s(cy + circle_r)],
            fill=b_color,
        )
        draw.text((_s(cx), _s(cy)), str(idx + 1), font=f_num, fill=theme["bg"], anchor="mm")

        # 小標題
        text_x = x + 50
        text_w = w - 70
        safe_head = _fit_single_line(draw, heading, f_head, text_w)
        draw.text((_s(text_x), _s(row_y + 12)), safe_head, font=f_head, fill=theme["text_primary"], anchor="lm")

        # 自動換行內文（逐行檢查單格底部邊界，嚴防任何情境下與下一條分隔線重疊）
        wrapped = _wrap_text(draw, body, f_body, max_width_logical=text_w, max_lines=max_lines_per_item)
        line_y = row_y + body_offset
        slot_bottom_limit = (
            (y + pad_top + (idx + 1) * slot_h - div_offset - 6)
            if idx < count - 1
            else (y + h - 10)
        )
        for line in wrapped:
            if line_y + glyph_h > slot_bottom_limit:
                break
            draw.text((_s(text_x), _s(line_y)), line, font=f_body, fill=theme["text_secondary"], anchor="lt")
            line_y += line_step


def _draw_footer(draw: Any, theme: Dict[str, str], is_panic: bool = False) -> None:
    """繪製底部免責聲明與系統標記"""
    f_foot = _load_font(12, "regular")
    draw.line([_s(36), _s(1148), _s(864), _s(1148)], fill=theme["divider"], width=_s(1))
    left_msg = (
        "真正的勇士，敢於直面慘淡的對帳單。本資訊僅供研究參考，不構成投資建議。"
        if is_panic
        else "本資訊僅供研究與學習參考，不構成任何形式之投資建議。"
    )
    draw.text((_s(36), _s(1170)), left_msg, font=f_foot, fill=theme["text_muted"], anchor="lm")
    draw.text((_s(864), _s(1170)), "AI Market Digest", font=f_foot, fill=theme["text_muted"], anchor="rm")


def _status_colors(val: float, theme: Dict[str, str]) -> Tuple[str, str, str, Optional[str]]:
    """依數值正負回傳 (前景色, 徽章底色, 徽章框色, 箭頭方向)"""
    if val > 0:
        return theme["up"], theme["up_bg"], theme["up_border"], "up"
    if val < 0:
        return theme["down"], theme["down_bg"], theme["down_border"], "down"
    return theme["flat"], theme["flat_bg"], theme["flat_border"], None


def _finalize_canvas(img: Any) -> bytes:
    """將 2x 超取樣畫布以高品質 LANCZOS 降採樣至 900x1200 並編碼為 PNG 位元組"""
    from PIL import Image

    final_img = img.resize((CARD_WIDTH, CARD_HEIGHT), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    final_img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def _render_morning_card_local(digest: Dict[str, Any]) -> bytes:
    """本機 Pillow 渲染：開盤晨報 (Morning Brief) 900x1200 視覺圖卡（支援正常與國喪避難模式）"""
    from PIL import Image, ImageDraw

    is_panic = digest["is_panic"]
    theme = THEME_PANIC if is_panic else THEME_NORMAL

    img = Image.new("RGB", (_s(CARD_WIDTH), _s(CARD_HEIGHT)), theme["bg"])
    draw = ImageDraw.Draw(img)

    # 1. 頂部主題狀態色帶
    top_bar_color = theme["alert"] if is_panic else (theme["up"] if digest["is_market_up"] else theme["down"])
    draw.rectangle([0, 0, _s(CARD_WIDTH), _s(6)], fill=top_bar_color)

    margin_x = 36
    content_w = CARD_WIDTH - margin_x * 2  # 828px

    # 2. 頁首標題區
    f_badge = _load_font(13, "bold")
    f_date = _load_font(16, "medium")
    f_title = _load_font(30, "bold")
    f_sub = _load_font(14, "regular")

    if is_panic:
        bw = _draw_pill_badge(
            draw, margin_x, 24, "PANIC SHELTER", f_badge,
            theme["alert"], theme["alert_bg"], theme["alert_border"], pad_x=12, height=26
        )
        _draw_pill_badge(
            draw, margin_x + bw + 10, 24, "全體默哀避難模式", f_badge,
            theme["text_primary"], theme["accent_bg"], theme["accent_border"], pad_x=12, height=26
        )
        draw.text((_s(margin_x + content_w), _s(37)), digest["date_display"], font=f_date, fill=theme["text_secondary"], anchor="rm")
        draw.text((_s(margin_x), _s(76)), "隔夜美股緊急避難通報", font=f_title, fill=theme["text_primary"], anchor="lm")
        draw.text((_s(margin_x), _s(106)), "偵測隔夜美股遭遇重大亂流，已自動封存個股與 ETF 詳細跌幅", font=f_sub, fill=theme["text_muted"], anchor="lm")
        header_div_y = 124
    else:
        bw = _draw_pill_badge(
            draw, margin_x, 24, "MORNING BRIEF", f_badge,
            theme["info"], theme["info_bg"], theme["info_border"], pad_x=12, height=26
        )
        mood_txt = "美股偏多" if digest["is_market_up"] else "美股承壓"
        m_fg = theme["up"] if digest["is_market_up"] else theme["down"]
        m_bg = theme["up_bg"] if digest["is_market_up"] else theme["down_bg"]
        m_bd = theme["up_border"] if digest["is_market_up"] else theme["down_border"]
        _draw_pill_badge(
            draw, margin_x + bw + 10, 24, mood_txt, f_badge,
            m_fg, m_bg, m_bd, pad_x=12, height=26
        )
        draw.text((_s(margin_x + content_w), _s(37)), digest["date_display"], font=f_date, fill=theme["text_secondary"], anchor="rm")
        draw.text((_s(margin_x), _s(78)), "台股開盤晨報・隔夜美股總覽", font=f_title, fill=theme["text_primary"], anchor="lm")
        header_div_y = 112

    draw.line([_s(margin_x), _s(header_div_y), _s(margin_x + content_w), _s(header_div_y)], fill=theme["divider"], width=_s(1))

    # 3. 美股四大核心指數 (2x2 格) + TSM ADR 專卡
    sec1_y = header_div_y + 16
    sec1_title = "隔夜美股重災區指數" if is_panic else "隔夜美股核心指數"
    _draw_section_header(draw, margin_x, sec1_y, content_w, sec1_title, theme["alert"] if is_panic else theme["info"], theme, subtitle="收盤點數與漲跌幅")

    grid_y = sec1_y + 34
    gap = 12
    card_w = (content_w - gap) / 2  # 408px
    card_h = 84

    f_idx_name = _load_font(18, "bold")
    f_idx_sym = _load_font(13, "medium")
    f_idx_price = _load_font(25, "bold")
    f_idx_pct = _load_font(18, "bold")

    indices = digest["indices"]
    for i in range(4):
        col = i % 2
        row = i // 2
        cx = margin_x + col * (card_w + gap)
        cy = grid_y + row * (card_h + gap)

        _draw_rounded_card(draw, cx, cy, card_w, card_h, radius=12, fill=theme["card"], outline=theme["border"], outline_width=1.1)

        if i < len(indices):
            item = indices[i]
            fg, bg, bd, trend = _status_colors(item["change_percent"], theme)
            # 左側狀態細色條
            _draw_rounded_card(draw, cx + 10, cy + 14, 4, card_h - 28, radius=2, fill=fg)

            name_str = _fit_single_line(draw, item["name"], f_idx_name, 195)
            draw.text((_s(cx + 24), _s(cy + 25)), name_str, font=f_idx_name, fill=theme["text_primary"], anchor="lm")
            name_w = draw.textlength(name_str, font=f_idx_name) / SUPERSAMPLE_SCALE
            if item["symbol"]:
                draw.text((_s(cx + 24 + name_w + 8), _s(cy + 26)), item["symbol"], font=f_idx_sym, fill=theme["text_muted"], anchor="lm")

            price_str = _fmt_price(item["price"])
            draw.text((_s(cx + 24), _s(cy + 58)), price_str, font=f_idx_price, fill=theme["text_primary"], anchor="lm")

            _draw_pill_badge(
                draw, cx + card_w - 14, cy + (card_h - 36) / 2,
                _fmt_pct(item["change_percent"]), f_idx_pct,
                fg, bg, bd, pad_x=12, height=36, align_right=True, trend=trend
            )
        else:
            draw.text((_s(cx + 24), _s(cy + card_h / 2)), "暫無指數報價", font=f_idx_sym, fill=theme["text_muted"], anchor="lm")

    # TSM ADR 橫幅專卡
    tsm_y = grid_y + 2 * card_h + gap + 12
    tsm_h = 80
    tsm = digest.get("tsm_adr")
    tsm_border = theme["border"] if is_panic else theme["accent_border"]
    _draw_rounded_card(draw, margin_x, tsm_y, content_w, tsm_h, radius=12, fill=theme["tile"], outline=tsm_border, outline_width=1.3)

    if tsm:
        t_fg, t_bg, t_bd, t_trend = _status_colors(tsm["change_percent"], theme)
        _draw_rounded_card(draw, margin_x + 10, tsm_y + 14, 5, tsm_h - 28, radius=2.5, fill=theme["accent"] if not is_panic else t_fg)

        _draw_pill_badge(
            draw, margin_x + 26, tsm_y + 14, "開盤風向球", _load_font(12, "bold"),
            theme["accent"], theme["accent_bg"], theme["accent_border"], pad_x=10, height=22
        )
        draw.text((_s(margin_x + 26), _s(tsm_y + 54)), "台積電 ADR (TSM)", font=_load_font(20, "bold"), fill=theme["text_primary"], anchor="lm")

        # 價格與漲跌金額
        f_tsm_price = _load_font(28, "bold")
        f_tsm_chg = _load_font(15, "medium")
        chg_sign = "+" if tsm["change"] > 0 else ""
        pct_pill_w = _draw_pill_badge(
            draw, margin_x + content_w - 16, tsm_y + (tsm_h - 40) / 2,
            _fmt_pct(tsm["change_percent"]), _load_font(21, "bold"),
            t_fg, t_bg, t_bd, pad_x=14, height=40, align_right=True, trend=t_trend
        )
        price_right_x = margin_x + content_w - 16 - pct_pill_w - 20
        draw.text((_s(price_right_x), _s(tsm_y + 30)), _fmt_price(tsm["price"], True), font=f_tsm_price, fill=theme["text_primary"], anchor="rm")
        draw.text((_s(price_right_x), _s(tsm_y + 58)), f"漲跌 {chg_sign}{tsm['change']:.2f} USD", font=f_tsm_chg, fill=theme["text_secondary"], anchor="rm")
    else:
        draw.text((_s(margin_x + 26), _s(tsm_y + tsm_h / 2)), "台積電 ADR (TSM) 暫無最新報價", font=_load_font(18, "medium"), fill=theme["text_muted"], anchor="lm")

    # 4. 資金與風險情緒區 (VIX / 10Y / DXY)
    sec2_y = tsm_y + tsm_h + 18
    _draw_section_header(draw, margin_x, sec2_y, content_w, "資金流向與避險情緒", theme["accent"], theme, subtitle="紅漲綠跌｜指標走揚偏避險逆風")
    macro_y = sec2_y + 32
    macro_h = 78
    macro_list = digest["macro_sentiment"]
    col3_w = (content_w - gap * 2) / 3  # 268px

    f_m_name = _load_font(14, "medium")
    f_m_val = _load_font(23, "bold")
    f_m_pct = _load_font(15, "bold")

    for i in range(3):
        mx = margin_x + i * (col3_w + gap)
        _draw_rounded_card(draw, mx, macro_y, col3_w, macro_h, radius=12, fill=theme["card"], outline=theme["border"], outline_width=1.0)
        if i < len(macro_list):
            m = macro_list[i]
            draw.text((_s(mx + 16), _s(macro_y + 22)), _fit_single_line(draw, m["name"], f_m_name, col3_w - 32), font=f_m_name, fill=theme["text_secondary"], anchor="lm")
            val_str = f"{m['price']:.2f}{m['suffix']}"
            draw.text((_s(mx + 16), _s(macro_y + 53)), val_str, font=f_m_val, fill=theme["text_primary"], anchor="lm")
            # 統一遵循台股「紅漲綠跌」方向色彩（指標走揚紅示警、回落綠緩和）
            m_fg, m_bg, m_bd, m_dir = _status_colors(m["change_percent"], theme)
            _draw_pill_badge(
                draw, mx + col3_w - 14, macro_y + 40,
                _fmt_pct(m["change_percent"]), f_m_pct,
                m_fg, m_bg, m_bd, pad_x=9, height=26, align_right=True, trend=m_dir
            )
        else:
            draw.text((_s(mx + 16), _s(macro_y + macro_h / 2)), "暫無指標數據", font=f_m_name, fill=theme["text_muted"], anchor="lm")

    # 5. 依模式決定下方兩區塊配置
    if is_panic:
        # 國喪模式：隱藏個股明細，呈現「AI 隔夜重挫解讀」與「心理防護避難指南」
        sec_ai_y = macro_y + macro_h + 18
        _draw_section_header(draw, margin_x, sec_ai_y, content_w, "AI 隔夜重挫成因解讀", theme["accent"], theme)
        ai_card_y = sec_ai_y + 32
        ai_card_h = 258
        _draw_ai_bullets_card(draw, margin_x, ai_card_y, content_w, ai_card_h, digest["ai_bullets"], theme, is_panic=True)

        sec_tip_y = ai_card_y + ai_card_h + 18
        _draw_section_header(draw, margin_x, sec_tip_y, content_w, "投資人心靈防護與開盤避難指南", theme["alert"], theme)
        tip_card_y = sec_tip_y + 32
        tip_card_h = 1134 - tip_card_y
        _draw_rounded_card(draw, margin_x, tip_card_y, content_w, tip_card_h, radius=14, fill=theme["tile"], outline=theme["alert_border"], outline_width=1.3)

        tips = [
            "1. 少看少痛：個股與 ETF 詳細跌幅已自動封存，避免反覆盯盤引發情緒化決策。",
            "2. 嚴守紀律：預期今日台股開盤波動劇烈，切勿急躁搶反彈接飛刀或盲目加碼。",
            "3. 穩住心態：未實現損益只是暫時數字，熱咖啡泡好，深呼吸從容面對市場波動。",
        ]
        f_tip = _load_font(15, "medium")
        ty = tip_card_y + 22
        step_y = max(36, (tip_card_h - 32) / len(tips))
        for tip in tips:
            lines = _wrap_text(draw, tip, f_tip, max_width_logical=content_w - 44, max_lines=2)
            for ln in lines:
                if ty + 16 <= tip_card_y + tip_card_h - 8:
                    draw.text((_s(margin_x + 22), _s(ty)), ln, font=f_tip, fill=theme["text_primary"], anchor="lt")
                ty += 21
            ty += max(4, step_y - 21 * len(lines))
    else:
        # 正常模式：23/5 延長時段前 6 檔焦點 (3x2) + AI 開盤前瞻重點
        sec3_y = macro_y + macro_h + 18
        _draw_section_header(draw, margin_x, sec3_y, content_w, digest["extended_title"], theme["up"], theme, subtitle=digest["extended_session"])
        ext_y = sec3_y + 32
        tile_h = 78
        ext_items = digest["extended_items"]

        f_sym = _load_font(17, "bold")
        f_sname = _load_font(13, "regular")
        f_eprice = _load_font(19, "bold")
        f_epct = _load_font(16, "bold")
        f_hot = _load_font(11, "bold")

        if ext_items:
            for i in range(min(len(ext_items), 6)):
                col = i % 3
                row = i // 3
                ex = margin_x + col * (col3_w + gap)
                ey = ext_y + row * (tile_h + gap)
                item = ext_items[i]
                fg, bg, bd, trend = _status_colors(item["change_percent"], theme)

                _draw_rounded_card(draw, ex, ey, col3_w, tile_h, radius=11, fill=theme["card"], outline=bd if item.get("is_hot") else theme["border"], outline_width=1.2 if item.get("is_hot") else 1.0)
                # 頂部橫列：代號 + 中文簡稱 + HOT 標籤
                draw.text((_s(ex + 14), _s(ey + 22)), item["symbol"], font=f_sym, fill=theme["text_primary"], anchor="lm")
                sym_w = draw.textlength(item["symbol"], font=f_sym) / SUPERSAMPLE_SCALE
                name_max_w = col3_w - 28 - sym_w - (44 if item.get("is_hot") else 4)
                if name_max_w > 24:
                    draw.text(
                        (_s(ex + 14 + sym_w + 7), _s(ey + 22)),
                        _fit_single_line(draw, item["name"], f_sname, name_max_w),
                        font=f_sname,
                        fill=theme["text_secondary"],
                        anchor="lm",
                    )
                if item.get("is_hot"):
                    _draw_pill_badge(
                        draw, ex + col3_w - 10, ey + 11, "HOT", f_hot,
                        theme["accent"], theme["accent_bg"], theme["accent_border"], pad_x=6, height=20, align_right=True
                    )

                # 底部橫列：價格 + 漲跌幅
                draw.text((_s(ex + 14), _s(ey + 54)), _fmt_price(item["price"], True), font=f_eprice, fill=theme["text_primary"], anchor="lm")
                _draw_pill_badge(
                    draw, ex + col3_w - 10, ey + 40,
                    _fmt_pct(item["change_percent"]), f_epct,
                    fg, bg, bd, pad_x=8, height=26, align_right=True, trend=trend
                )
            rows_used = 2 if len(ext_items) > 3 else 1
            sec4_y = ext_y + rows_used * tile_h + (gap if rows_used == 2 else 0) + 18
        else:
            _draw_rounded_card(draw, margin_x, ext_y, content_w, 64, radius=12, fill=theme["card"], outline=theme["border"])
            draw.text((_s(margin_x + 20), _s(ext_y + 32)), "目前尚無美股延長時段即時報價數據", font=f_sname, fill=theme["text_muted"], anchor="lm")
            sec4_y = ext_y + 64 + 18

        _draw_section_header(draw, margin_x, sec4_y, content_w, "AI 開盤前瞻重點", theme["info"], theme)
        ai_card_y = sec4_y + 32
        ai_card_h = 1134 - ai_card_y
        _draw_ai_bullets_card(draw, margin_x, ai_card_y, content_w, ai_card_h, digest["ai_bullets"], theme, is_panic=False)

    # 6. 頁尾
    _draw_footer(draw, theme, is_panic=is_panic)
    return _finalize_canvas(img)


def _render_wrap_card_local(digest: Dict[str, Any]) -> bytes:
    """本機 Pillow 渲染：盤後綜述 (Market Wrap) 900x1200 視覺圖卡（支援正常與國喪避難模式）"""
    from PIL import Image, ImageDraw

    is_panic = digest["is_panic"]
    theme = THEME_PANIC if is_panic else THEME_NORMAL

    img = Image.new("RGB", (_s(CARD_WIDTH), _s(CARD_HEIGHT)), theme["bg"])
    draw = ImageDraw.Draw(img)

    # 1. 頂部主題狀態色帶
    tw = digest["tw_index"]
    top_bar_color = theme["alert"] if is_panic else (theme["up"] if tw["is_up"] else theme["down"])
    draw.rectangle([0, 0, _s(CARD_WIDTH), _s(6)], fill=top_bar_color)

    margin_x = 36
    content_w = CARD_WIDTH - margin_x * 2  # 828px
    gap = 12

    # 2. 頁首標題區
    f_badge = _load_font(13, "bold")
    f_date = _load_font(16, "medium")
    f_title = _load_font(30, "bold")
    f_sub = _load_font(14, "regular")

    if is_panic:
        bw = _draw_pill_badge(
            draw, margin_x, 24, "PANIC SHELTER", f_badge,
            theme["alert"], theme["alert_bg"], theme["alert_border"], pad_x=12, height=26
        )
        _draw_pill_badge(
            draw, margin_x + bw + 10, 24, "台股休市默哀避難", f_badge,
            theme["text_primary"], theme["accent_bg"], theme["accent_border"], pad_x=12, height=26
        )
        draw.text((_s(margin_x + content_w), _s(37)), digest["date_display"], font=f_date, fill=theme["text_secondary"], anchor="rm")
        draw.text((_s(margin_x), _s(76)), "台股緊急災情避難通報", font=f_title, fill=theme["text_primary"], anchor="lm")
        draw.text((_s(margin_x), _s(106)), "加權指數遭遇系統性重挫，個股與族群明細已全數封存隱藏", font=f_sub, fill=theme["text_muted"], anchor="lm")
        header_div_y = 124
    else:
        bw = _draw_pill_badge(
            draw, margin_x, 24, "MARKET WRAP", f_badge,
            theme["accent"], theme["accent_bg"], theme["accent_border"], pad_x=12, height=26
        )
        mood_txt = "台股收漲" if tw["is_up"] else "台股收跌"
        m_fg = theme["up"] if tw["is_up"] else theme["down"]
        m_bg = theme["up_bg"] if tw["is_up"] else theme["down_bg"]
        m_bd = theme["up_border"] if tw["is_up"] else theme["down_border"]
        _draw_pill_badge(
            draw, margin_x + bw + 10, 24, mood_txt, f_badge,
            m_fg, m_bg, m_bd, pad_x=12, height=26
        )
        draw.text((_s(margin_x + content_w), _s(37)), digest["date_display"], font=f_date, fill=theme["text_secondary"], anchor="rm")
        draw.text((_s(margin_x), _s(78)), "台股盤後綜述・籌碼與族群焦點", font=f_title, fill=theme["text_primary"], anchor="lm")
        header_div_y = 112

    draw.line([_s(margin_x), _s(header_div_y), _s(margin_x + content_w), _s(header_div_y)], fill=theme["divider"], width=_s(1))

    # 3. 台灣加權指數大字卡 (Hero Card)
    hero_y = header_div_y + 14
    hero_h = 116 if not is_panic else 124
    tw_fg, tw_bg, tw_bd, tw_trend = _status_colors(tw["change_percent"], theme)
    _draw_rounded_card(draw, margin_x, hero_y, content_w, hero_h, radius=14, fill=theme["tile"], outline=tw_bd, outline_width=1.4)
    _draw_rounded_card(draw, margin_x + 12, hero_y + 16, 6, hero_h - 32, radius=3, fill=tw_fg)

    hero_label = "台灣加權指數 (^TWII) 今日災情" if is_panic else "台灣加權指數  TAIEX (^TWII)"
    draw.text((_s(margin_x + 32), _s(hero_y + 28)), hero_label, font=_load_font(17, "bold"), fill=theme["text_secondary"], anchor="lm")
    draw.text((_s(margin_x + 32), _s(hero_y + 76)), _fmt_price(tw["price"]), font=_load_font(42, "bold"), fill=theme["text_primary"], anchor="lm")

    # 右側漲跌幅大膠囊 + 漲跌點數
    _draw_pill_badge(
        draw, margin_x + content_w - 20, hero_y + 22,
        _fmt_pct(tw["change_percent"]), _load_font(25, "bold"),
        tw_fg, tw_bg, tw_bd, pad_x=16, height=44, align_right=True, trend=tw_trend
    )
    pt_sign = "+" if tw["change"] > 0 else ""
    draw.text(
        (_s(margin_x + content_w - 22), _s(hero_y + 88)),
        f"漲跌點數  {pt_sign}{tw['change']:,.2f} 點",
        font=_load_font(17, "bold"),
        fill=tw_fg,
        anchor="rm",
    )

    # 4. 三大法人買賣超籌碼專區 (4 欄)
    sec2_y = hero_y + hero_h + 18
    inst = digest.get("institutional")
    inst_sub = f"資料日期 {inst['date']}｜單位：億元" if inst else "TWSE 官方籌碼數據"
    _draw_section_header(draw, margin_x, sec2_y, content_w, "三大法人買賣超動向", theme["accent"], theme, subtitle=inst_sub)

    inst_y = sec2_y + 32
    inst_h = 126
    col4_w = (content_w - gap * 3) / 4  # 198px

    if inst:
        inst_cards = [
            ("外資及陸資", inst["foreign"], "", False),
            ("投信", inst["trust"], "", False),
            (
                "自營商",
                inst["dealer"],
                f"自 {'+' if inst['dealer_self'] > 0 else ''}{inst['dealer_self']:.1f} / 避 {'+' if inst['dealer_hedge'] > 0 else ''}{inst['dealer_hedge']:.1f}",
                False,
            ),
            ("三大法人合計", inst["total"], "籌碼總計", True),
        ]
        f_in_title = _load_font(14, "bold")
        f_in_val = _load_font(21, "bold")
        f_in_sub = _load_font(12, "regular")
        f_in_tag = _load_font(11, "bold")

        max_abs_inst = max([abs(c[1]) for c in inst_cards] + [1.0])

        for i, (label, val, sub_txt, is_total) in enumerate(inst_cards):
            ix = margin_x + i * (col4_w + gap)
            fg, bg, bd, _ = _status_colors(val, theme)
            card_fill = theme["tile"] if is_total else theme["card"]
            card_outline = bd if is_total else theme["border"]
            _draw_rounded_card(draw, ix, inst_y, col4_w, inst_h, radius=12, fill=card_fill, outline=card_outline, outline_width=1.4 if is_total else 1.0)

            draw.text((_s(ix + 14), _s(inst_y + 22)), label, font=f_in_title, fill=theme["text_primary"] if is_total else theme["text_secondary"], anchor="lm")
            tag_txt = "買超" if val > 0 else ("賣超" if val < 0 else "持平")
            _draw_pill_badge(draw, ix + col4_w - 10, inst_y + 12, tag_txt, f_in_tag, fg, bg, bd, pad_x=7, height=20, align_right=True)

            # 數值大字
            val_str = _fmt_yi(val)
            draw.text((_s(ix + 14), _s(inst_y + 62)), _fit_single_line(draw, val_str, f_in_val, col4_w - 28), font=f_in_val, fill=fg, anchor="lm")

            # 底部迷你籌碼比例長條圖
            bar_x = ix + 14
            bar_y = inst_y + 90
            bar_max_w = col4_w - 28
            _draw_rounded_card(draw, bar_x, bar_y, bar_max_w, 6, radius=3, fill=theme["divider"])
            fill_w = max(8, bar_max_w * min(abs(val) / max_abs_inst, 1.0)) if val != 0 else 8
            _draw_rounded_card(draw, bar_x, bar_y, fill_w, 6, radius=3, fill=fg)

            if sub_txt:
                draw.text((_s(ix + 14), _s(inst_y + 110)), _fit_single_line(draw, sub_txt, f_in_sub, col4_w - 28), font=f_in_sub, fill=theme["text_muted"], anchor="lm")
    else:
        _draw_rounded_card(draw, margin_x, inst_y, content_w, 72, radius=12, fill=theme["card"], outline=theme["border"])
        draw.text((_s(margin_x + 22), _s(inst_y + 36)), "今日證交所三大法人買賣超數據尚未更新或擷取異常", font=_load_font(15, "regular"), fill=theme["text_muted"], anchor="lm")
        inst_h = 72

    # 5. 依模式決定下方配置
    if is_panic:
        # 國喪避難模式：隱藏族群與個股明細，呈現「AI 盤後重挫解讀」與「避難心理指南」
        sec_ai_y = inst_y + inst_h + 20
        _draw_section_header(draw, margin_x, sec_ai_y, content_w, "AI 盤後重挫成因與籌碼解讀", theme["accent"], theme)
        ai_card_y = sec_ai_y + 32
        ai_card_h = 286
        _draw_ai_bullets_card(draw, margin_x, ai_card_y, content_w, ai_card_h, digest["ai_bullets"], theme, is_panic=True)

        sec_tip_y = ai_card_y + ai_card_h + 20
        _draw_section_header(draw, margin_x, sec_tip_y, content_w, "投資人緊急避難與心理防護指南", theme["alert"], theme)
        tip_card_y = sec_tip_y + 32
        tip_card_h = 1134 - tip_card_y
        _draw_rounded_card(draw, margin_x, tip_card_y, content_w, tip_card_h, radius=14, fill=theme["tile"], outline=theme["alert_border"], outline_width=1.3)

        tips = [
            "1. 物理避險：建議立即關閉券商看盤軟體，48 小時內避免非理性砍在阿呆谷。",
            "2. 少看少痛：今日個股與產業族群明細已全數封存，先顧好血壓與身心健康。",
            "3. 出門散步：今日公園長椅風大，晚間氣溫偏低，出門散心請務必注意保暖。",
            "4. 明日再戰：便當還是要加蛋，太陽明日依舊升起，市場永遠都在。",
        ]
        f_tip = _load_font(15, "medium")
        ty = tip_card_y + 20
        slot = (tip_card_h - 30) / len(tips)
        for tip in tips:
            lines = _wrap_text(draw, tip, f_tip, max_width_logical=content_w - 44, max_lines=2)
            for ln in lines:
                if ty + 16 <= tip_card_y + tip_card_h - 8:
                    draw.text((_s(margin_x + 22), _s(ty)), ln, font=f_tip, fill=theme["text_primary"], anchor="lt")
                ty += 21
            ty += max(4, slot - 21 * len(lines))
    else:
        # 正常模式：強弱勢產業族群 Top 3 + 美股盤前速覽 + AI 盤後解讀
        sec3_y = inst_y + inst_h + 18
        _draw_section_header(draw, margin_x, sec3_y, content_w, "強弱勢產業族群 Top 3", theme["info"], theme, subtitle="成分股平均漲跌幅（已精簡個股明細）")

        sec_grid_y = sec3_y + 32
        half_w = (content_w - gap) / 2  # 408px
        sec_box_h = 186

        strong = digest["strong_sectors"]
        weak = digest["weak_sectors"]
        all_pcts = [abs(s["avg_pct"]) for s in (strong + weak)] + [1.0]
        max_sector_pct = max(all_pcts)

        def _draw_sector_panel(px: float, title: str, items: List[Dict[str, Any]], header_fg: str, header_bg: str, header_bd: str) -> None:
            _draw_rounded_card(draw, px, sec_grid_y, half_w, sec_box_h, radius=12, fill=theme["card"], outline=theme["border"], outline_width=1.1)
            _draw_pill_badge(draw, px + 14, sec_grid_y + 12, title, _load_font(13, "bold"), header_fg, header_bg, header_bd, pad_x=10, height=24)

            if not items:
                draw.text((_s(px + 18), _s(sec_grid_y + 106)), "暫無族群統計數據", font=_load_font(14, "regular"), fill=theme["text_muted"], anchor="lm")
                return

            f_sec_name = _load_font(15, "medium")
            f_sec_pct = _load_font(15, "bold")
            row_start = sec_grid_y + 50
            row_step = 44

            for idx, sec in enumerate(items[:3]):
                ry = row_start + idx * row_step
                s_fg, _, _, _ = _status_colors(sec["avg_pct"], theme)

                # 族群名稱與右側漲跌幅
                draw.text((_s(px + 16), _s(ry + 8)), _fit_single_line(draw, sec["name"], f_sec_name, half_w - 115), font=f_sec_name, fill=theme["text_primary"], anchor="lm")
                draw.text((_s(px + half_w - 16), _s(ry + 8)), _fmt_pct(sec["avg_pct"]), font=f_sec_pct, fill=s_fg, anchor="rm")

                # 水平強度長條圖
                bar_x = px + 16
                bar_y = ry + 23
                bar_total_w = half_w - 32
                _draw_rounded_card(draw, bar_x, bar_y, bar_total_w, 7, radius=3.5, fill=theme["divider"])
                bar_fill_w = max(8, bar_total_w * min(abs(sec["avg_pct"]) / max_sector_pct, 1.0)) if sec["avg_pct"] != 0 else 8
                _draw_rounded_card(draw, bar_x, bar_y, bar_fill_w, 7, radius=3.5, fill=s_fg)

        _draw_sector_panel(margin_x, "強勢領漲 Top 3", strong, theme["up"], theme["up_bg"], theme["up_border"])
        _draw_sector_panel(margin_x + half_w + gap, "弱勢承壓 Top 3", weak, theme["down"], theme["down_bg"], theme["down_border"])

        # 美股盤前速覽（TSM / NVDA / ANT 優先）
        sec4_y = sec_grid_y + sec_box_h + 18
        _draw_section_header(draw, margin_x, sec4_y, content_w, digest["us_title"], theme["accent"], theme, subtitle=digest["us_session"])
        us_y = sec4_y + 32
        us_h = 84
        us_items = digest["us_premarket"]

        if us_items:
            n = min(len(us_items), 4)
            u_w = (content_w - gap * (n - 1)) / n
            f_u_sym = _load_font(16, "bold")
            f_u_name = _load_font(12, "regular")
            f_u_price = _load_font(18, "bold")
            f_u_pct = _load_font(14, "bold")

            for i, u in enumerate(us_items[:n]):
                ux = margin_x + i * (u_w + gap)
                fg, bg, bd, trend = _status_colors(u["change_percent"], theme)
                _draw_rounded_card(draw, ux, us_y, u_w, us_h, radius=11, fill=theme["card"], outline=theme["border"], outline_width=1.0)

                draw.text((_s(ux + 12), _s(us_y + 22)), u["symbol"], font=f_u_sym, fill=theme["text_primary"], anchor="lm")
                sym_w = draw.textlength(u["symbol"], font=f_u_sym) / SUPERSAMPLE_SCALE
                rem_w = u_w - 24 - sym_w - 6
                if rem_w > 22:
                    draw.text((_s(ux + 12 + sym_w + 6), _s(us_y + 22)), _fit_single_line(draw, u["name"], f_u_name, rem_w), font=f_u_name, fill=theme["text_secondary"], anchor="lm")

                draw.text((_s(ux + 12), _s(us_y + 57)), _fmt_price(u["price"], u.get("is_usd", True)), font=f_u_price, fill=theme["text_primary"], anchor="lm")
                _draw_pill_badge(
                    draw, ux + u_w - 10, us_y + 44,
                    _fmt_pct(u["change_percent"]), f_u_pct,
                    fg, bg, bd, pad_x=7, height=25, align_right=True, trend=trend
                )
        else:
            _draw_rounded_card(draw, margin_x, us_y, content_w, 64, radius=12, fill=theme["card"], outline=theme["border"])
            draw.text((_s(margin_x + 20), _s(us_y + 32)), "目前尚無美股盤前報價數據", font=_load_font(14, "regular"), fill=theme["text_muted"], anchor="lm")
            us_h = 64

        # AI 盤後重點解讀
        sec5_y = us_y + us_h + 18
        _draw_section_header(draw, margin_x, sec5_y, content_w, "AI 盤後解讀與晚間前瞻", theme["info"], theme)
        ai_card_y = sec5_y + 32
        ai_card_h = 1134 - ai_card_y
        _draw_ai_bullets_card(draw, margin_x, ai_card_y, content_w, ai_card_h, digest["ai_bullets"], theme, is_panic=False)

    # 6. 頁尾
    _draw_footer(draw, theme, is_panic=is_panic)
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
    生成「台股開盤晨報 (Morning Brief)」重點視覺圖卡。
    流程：
    1. 確認 daily_card_enabled 開關。
    2. 精煉市場數據與 AI 摘要（避免個股過長造成模糊）。
    3. 優先呼叫 Nano Banana Interactions REST API。
    4. 若 API 失敗或無額度且啟用 fallback_local_render，無縫切換本機 Pillow 渲染保底。
    5. 全程異常保護，若皆失敗回傳 None 讓系統安全降級回文字 Embed。
    """
    if not getattr(config, "daily_card_enabled", True):
        logger.info("每日視覺圖卡功能已停用 (daily_card.enabled=false)，略過晨報圖卡生成")
        return None

    try:
        digest = _distill_morning_data(market_data or {}, ai_summary or "", is_panic=is_panic)
        prompt = _build_morning_prompt(digest)

        # 主路徑：Nano Banana REST API
        img_bytes = _call_nano_banana_api(prompt)
        if img_bytes:
            return img_bytes

        # 保底路徑：本機 Pillow 高質感金融圖卡渲染
        if getattr(config, "daily_card_fallback_local_render", True):
            logger.info("啟動本機 Pillow 金融圖卡渲染保底（開盤晨報）...")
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
    生成「台股盤後綜述 (Market Wrap)」重點視覺圖卡。
    流程：
    1. 確認 daily_card_enabled 開關。
    2. 精煉台股加權指數、三大法人買賣超、強弱勢產業族群 Top 3、美股盤前與 AI 重點。
    3. 優先呼叫 Nano Banana Interactions REST API。
    4. 若 API 失敗或無額度且啟用 fallback_local_render，無縫切換本機 Pillow 渲染保底。
    5. 全程異常保護，若皆失敗回傳 None 讓系統安全降級回文字 Embed。
    """
    if not getattr(config, "daily_card_enabled", True):
        logger.info("每日視覺圖卡功能已停用 (daily_card.enabled=false)，略過盤後圖卡生成")
        return None

    try:
        digest = _distill_wrap_data(market_data or {}, ai_summary or "", is_panic=is_panic)
        prompt = _build_wrap_prompt(digest)

        # 主路徑：Nano Banana REST API
        img_bytes = _call_nano_banana_api(prompt)
        if img_bytes:
            return img_bytes

        # 保底路徑：本機 Pillow 高質感金融圖卡渲染
        if getattr(config, "daily_card_fallback_local_render", True):
            logger.info("啟動本機 Pillow 金融圖卡渲染保底（盤後綜述）...")
            local_bytes = _render_wrap_card_local(digest)
            logger.info(f"✅ 本機 Pillow 盤後綜述圖卡渲染完成 (大小: {len(local_bytes) / 1024:.1f} KB)")
            return local_bytes

        logger.warning("Nano Banana 圖卡生成失敗且未啟用本機繪圖保底，降級回純文字模式")
        return None
    except Exception as e:
        logger.error(f"❌ 生成盤後綜述視覺圖卡發生未預期異常: {e}", exc_info=True)
        return None
