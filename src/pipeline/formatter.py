"""
Discord Embed 訊息排版模組 (src/pipeline/formatter.py)
依照 spec.md 4.3 規範建構 Discord Webhook Embed JSON 結構。
支援依產業族群 (Industry Sectors) 分類排版呈現各族群熱門股行情。
"""

from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

# 台灣標準時間時區 (UTC+8)
TW_TZ = timezone(timedelta(hours=8))

# 色碼常數定義（採用台灣股市「紅漲綠跌」視覺慣例，與視覺圖卡配色對齊）
COLOR_BULLISH = 0xFF5252   # 偏多/上漲紅 (#FF5252)
COLOR_BEARISH = 0x2ECC71   # 偏空/下跌綠 (#2ECC71)
COLOR_NEUTRAL = 0x3498DB   # 中性/總經藍 (#3498DB)
COLOR_MOURNING = 0x34495E  # 國喪避難灰黑 (#34495E)

DISCLAIMER_FOOTER = "本資訊僅供研究與學習參考，不構成任何形式之投資建議。"

# 視覺分隔線常數 (長度 38 個字元，用於 Discord Embed 區塊分隔)
DIVIDER_LINE = "─" * 38


def format_alert_embed(
    article: Dict[str, Any],
    summary_data: Dict[str, Any],
    matched_tags: List[str],
) -> Dict[str, Any]:
    """
    建構突發快訊 (Breaking Alert) Discord Embed。
    """
    sentiment = summary_data.get("sentiment", "neutral")
    if sentiment == "bullish":
        color = COLOR_BULLISH
    elif sentiment == "bearish":
        color = COLOR_BEARISH
    else:
        color = COLOR_NEUTRAL

    score = summary_data.get("significance_score", 4)
    core_event = summary_data.get("core_event", "")
    key_details = summary_data.get("key_details", [])
    industry_impact = summary_data.get("industry_impact", "")

    # 組裝細節條列
    details_str = "\n".join([f"• {item}" for item in key_details])

    description = f"""
📌 **核心事件**
{core_event}

💡 **關鍵細節**
{details_str}

📊 **市場與產業影響**
{industry_impact}
""".strip()

    tags_str = " ".join([f"`#{tag}`" for tag in matched_tags[:6]]) or "`#即時快訊`"

    embed = {
        "author": {
            "name": f"🚨 重大突發快訊 (震撼度: {'⭐' * min(score, 5)})",
            "icon_url": "https://cdn-icons-png.flaticon.com/512/1041/1041883.png",
        },
        "title": article.get("title", "重大財經快訊"),
        "url": article.get("link", ""),
        "description": description[:4000],
        "color": color,
        "fields": [
            {
                "name": "🏷️ 追蹤實體與動態標籤",
                "value": tags_str,
                "inline": True,
            },
            {
                "name": "📰 資料來源",
                "value": article.get("source", "科技/財經媒體"),
                "inline": True,
            },
        ],
        "footer": {
            "text": DISCLAIMER_FOOTER,
        },
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }

    return {"embeds": [embed]}


def compute_sector_metrics(quotes: List[Dict[str, Any]]) -> Tuple[float, str]:
    """
    計算族群對數市值加權漲跌幅、廣度一致性排序分與台灣紅漲綠跌燈號。
    內部共用 src.data_sources.market.compute_sector_strength()。
    回傳: (rank_score 排序分, 燈號與廣度字串)
    - 🔴 (+X.XX% · up/total紅): 偏多／加權上漲
    - 🟢 (-X.XX% · up/total紅): 偏空／加權下跌
    - ⚪ (+0.00% · up/total紅): 持平
    """
    from src.data_sources.market import compute_sector_strength

    strength = compute_sector_strength(quotes)
    if strength["total_count"] == 0:
        return 0.0, ""

    weighted_pct = strength["weighted_pct"]
    rank_score = strength["rank_score"]
    breadth_label = strength["breadth_label"]

    if weighted_pct > 0:
        indicator = "🔴"
    elif weighted_pct < 0:
        indicator = "🟢"
    else:
        indicator = "⚪"

    sign = "+" if weighted_pct >= 0 else ""
    label = f"{indicator} ({sign}{weighted_pct:.2f}% · {breadth_label})"
    return rank_score, label


def _evaluate_morning_panic(market_data: Dict[str, Any]) -> Tuple[bool, List[str]]:
    """
    評估開盤晨報是否觸發美股暴跌國喪避難模式。
    回傳: (是否觸發避難模式, 觸發門檻之指數說明清單)
    """
    from src.config import config

    if not config.panic_enabled:
        return False, []

    panic_reasons: List[str] = []
    for idx in market_data.get("indices", []):
        if idx.get("status") not in (None, "ok"):
            continue
        pct = float(idx.get("change_percent", 0.0))
        if pct <= -config.panic_us_pct_drop:
            sign = "+" if pct >= 0 else ""
            name = idx.get("name") or idx.get("symbol", "指數")
            panic_reasons.append(f"{name} ({sign}{pct}%)")

    return (len(panic_reasons) > 0), panic_reasons


def is_morning_panic(market_data: Dict[str, Any]) -> bool:
    """判斷開盤晨報市場數據是否觸發國喪避難模式 (供 main.py 與圖卡模組共用)"""
    is_panic, _ = _evaluate_morning_panic(market_data)
    return is_panic


def _evaluate_wrap_panic(market_data: Dict[str, Any]) -> Tuple[bool, str]:
    """
    評估盤後綜述是否觸發台股重挫國喪避難模式。
    回傳: (是否觸發避難模式, 觸發門檻之文字說明)
    """
    from src.config import config

    tw_index = market_data.get("tw_index", {})
    if not config.panic_enabled or not tw_index:
        return False, ""
    if tw_index.get("status") not in (None, "ok"):
        return False, ""

    pct = float(tw_index.get("change_percent", 0.0))
    change_point = float(tw_index.get("change", 0.0))

    if change_point <= -config.panic_tw_point_drop:
        return True, f"單日重挫 {abs(change_point):.1f} 點 (達 {config.panic_tw_point_drop:.0f} 點避難門檻)"
    if pct <= -config.panic_tw_pct_drop:
        return True, f"單日重摔 {pct:.2f}% (達 {config.panic_tw_pct_drop:.1f}% 避難門檻)"
    return False, ""


def is_wrap_panic(market_data: Dict[str, Any]) -> bool:
    """判斷盤後綜述市場數據是否觸發國喪避難模式 (供 main.py 與圖卡模組共用)"""
    is_panic, _ = _evaluate_wrap_panic(market_data)
    return is_panic


def format_morning_embed(
    market_data: Dict[str, Any],
    ai_summary: str,
    image_filename: Optional[str] = None,
) -> Dict[str, Any]:
    """
    建構開盤晨報 (Morning Brief) Discord Embed。
    - 當 image_filename 有值且啟用 daily_card_compact_text 時，改採「極簡重點 Embed ＋ 獨立大圖附檔」呈現，
      刻意不寫入 embed["image"] (attachment://)，讓 Discord 以完整寬度於 Embed 正下方直接渲染大圖，
      避免圖片被壓縮在 Embed 窄框（約 400x300px）內，同時不再展開數十個 ETF 與個股欄位。
    - 當 image_filename 為 None（圖卡關閉或生成失敗降級）時，維持完整文字排版作為安全備援。
    - 若偵測到美股主要指數重挫暴跌，自動切換為國喪避難模式。
    """
    from src.config import config

    tw_date_str = datetime.now(TW_TZ).strftime("%Y-%m-%d")
    now_utc_iso = datetime.now(timezone.utc).isoformat()
    is_panic, panic_reasons = _evaluate_morning_panic(market_data)
    use_compact = bool(image_filename) and getattr(config, "daily_card_compact_text", True)

    indices = market_data.get("indices", [])
    total_change = sum(float(idx.get("change_percent", 0.0)) for idx in indices)

    # ------------------ 極簡視覺圖卡模式 (已產出圖卡且啟用精簡文字；不寫 embed.image 改走獨立大圖附檔) ------------------
    if use_compact:
        if is_panic:
            embed = {
                "author": {
                    "name": "🌑 隔夜美股市場緊急避難通報 (Morning Brief)",
                    "icon_url": "https://cdn-icons-png.flaticon.com/512/869/869869.png",
                },
                "title": f"【全體默哀】隔夜美股遭遇重大亂流重挫 — {tw_date_str}",
                "description": (
                    f"**⚠️ 系統偵測到隔夜美股主要指數重摔（{', '.join(panic_reasons)}）。**\n"
                    "**已啟動視覺避難保護模式，隱藏個股與 ETF 跌幅明細；重點情勢請見下方獨立大圖卡。**\n\n"
                    + ai_summary[:1800]
                ),
                "color": COLOR_MOURNING,
                "fields": [],
                "footer": {
                    "text": "真正的勇士，敢於直面慘淡的對帳單。 " + DISCLAIMER_FOOTER,
                },
                "timestamp": now_utc_iso,
            }
            return {"embeds": [embed]}

        embed_color = COLOR_BULLISH if total_change >= 0 else COLOR_BEARISH
        embed = {
            "author": {
                "name": "🌅 台股開盤晨報 (Morning Brief)",
                "icon_url": "https://cdn-icons-png.flaticon.com/512/869/869869.png",
            },
            "title": f"【開盤前瞻】美股收盤與產業焦點 — {tw_date_str}",
            "description": ai_summary[:2000],
            "color": embed_color,
            "fields": [],
            "footer": {
                "text": f"重點行情與盤後焦點已濃縮於下方視覺大圖卡｜{DISCLAIMER_FOOTER}",
            },
            "timestamp": now_utc_iso,
        }
        return {"embeds": [embed]}

    # ------------------ 完整文字模式 (圖卡關閉 / 生成失敗優雅降級 / 未啟用極簡模式) ------------------
    fields = []

    # 1. 隔夜美股四大核心指數（採用台灣紅漲綠跌燈號）
    indices_lines = []
    for idx in indices:
        pct = idx.get("change_percent", 0.0)
        sign = "+" if pct >= 0 else ""
        icon = "🔴" if idx.get("is_up") else "🟢"
        indices_lines.append(f"{icon} **{idx['name']}**: {idx['price']} ({sign}{pct}%)")

    # 美股資金與避險情緒指標 (VIX / 美債10Y / 美元指數)
    macro_lines = []
    for m in market_data.get("macro_sentiment", []):
        m_pct = m.get("change_percent", 0.0)
        m_sign = "+" if m_pct >= 0 else ""
        # VIX / 美債殖利率 / 美元上漲通常對科技股偏逆風，以箭頭直觀顯示
        m_arrow = "▲" if m.get("is_up") else "▼"
        macro_lines.append(f"{m_arrow} **{m['name']}**: `{m['price']}` ({m_sign}{m_pct}%)")
    macro_field = (
        {
            "name": "🧭 美股資金流向與機構風險情緒",
            "value": "\n".join(macro_lines),
            "inline": False,
        }
        if macro_lines
        else None
    )

    # ------------------ 避難模式 (國喪日) ------------------
    if is_panic:
        fields.append({
            "name": "🕯️ 隔夜美股重災區指數",
            "value": "\n".join(indices_lines),
            "inline": False,
        })
        if macro_field:
            fields.append(macro_field)

        tsm = market_data.get("tsm_adr")
        if tsm and tsm.get("status") == "ok":
            t_sign = "+" if tsm.get("change_percent", 0) >= 0 else ""
            t_icon = "🚀" if tsm.get("is_up") else "📉"
            fields.append({
                "name": f"{t_icon} 台積電 ADR (TSM) 開盤前瞻",
                "value": f"最新價格: **\${tsm['price']}** | 漲跌: **{t_sign}{tsm['change_percent']}%** ({t_sign}{tsm['change']})",
                "inline": False,
            })

        fields.append({
            "name": "☕ 投資人心靈防護與開盤指南",
            "value": (
                "1. **少看少痛**：美股遭遇強烈亂流，個股血流成河畫面已被系統自動過濾封存。\n"
                "2. **防護措施**：預期今日台股開盤壓力沉重，切勿急躁盲目搶反彈接飛刀。\n"
                "3. **生活依舊**：未實現損益只是暫時浮動的數字，熱咖啡泡好，深呼吸迎接挑戰。"
            ),
            "inline": False,
        })

        embed = {
            "author": {
                "name": "🌑 隔夜美股市場緊急避難通報 (Morning Brief)",
                "icon_url": "https://cdn-icons-png.flaticon.com/512/869/869869.png",
            },
            "title": f"【全體默哀】隔夜美股遭遇重大亂流重挫 — {tw_date_str}",
            "description": (
                f"**⚠️ 系統偵測到隔夜美股主要指數重摔（{', '.join(panic_reasons)}）。**\n"
                "**為維護各位投資人身心靈健康與血壓穩定，今日個股及 ETF 詳細跌幅已啟動保護機制暫停展開。**\n\n"
                + ai_summary[:3500]
            ),
            "color": COLOR_MOURNING,
            "fields": fields,
            "footer": {
                "text": "真正的勇士，敢於直面慘淡的對帳單。 " + DISCLAIMER_FOOTER,
            },
            "timestamp": now_utc_iso,
        }
        # 若夾帶圖卡則交由 Discord 以獨立附檔大圖顯示於 Embed 下方，不寫入 embed["image"] 窄框
        return {"embeds": [embed]}

    # ------------------ 一般正常模式 ------------------
    if indices_lines:
        fields.append({
            "name": "📈 隔夜美股核心指數",
            "value": "\n".join(indices_lines),
            "inline": False,
        })
    if macro_field:
        fields.append(macro_field)

    # 2. TSM ADR 專區
    tsm = market_data.get("tsm_adr")
    if tsm and tsm.get("status") == "ok":
        t_sign = "+" if tsm.get("change_percent", 0) >= 0 else ""
        t_icon = "🚀" if tsm.get("is_up") else "📉"
        fields.append({
            "name": f"{t_icon} 台積電 ADR (TSM) 開盤前瞻",
            "value": f"最新價格: **\${tsm['price']}** | 漲跌: **{t_sign}{tsm['change_percent']}%** ({t_sign}{tsm['change']})",
            "inline": False,
        })

    # 2.5 美股重點權值延長時段 (盤後/盤前) 異動專區 (對應 23/5 全天候交易)
    ext_items = market_data.get("extended_hours", [])
    if ext_items:
        ext_lines = []
        session_label = ext_items[0].get("session", "延長時段")
        for item in ext_items:
            e_pct = item.get("change_percent", 0.0)
            e_sign = "+" if e_pct >= 0 else ""
            e_icon = "🔴" if item.get("is_up") else "🟢"
            hot_tag = " 🔥" if abs(e_pct) >= 2.0 else ""
            ext_lines.append(
                f"{e_icon} **{item['name']} ({item['symbol']})**: `${item['price']}` ({e_sign}{e_pct}%){hot_tag}"
            )
        fields.append({
            "name": f"🌙 美股核心權值{session_label}即時動向 (23/5 延長交易)",
            "value": "\n".join(ext_lines)[:1024],
            "inline": False,
        })

    # 3. 專屬獨立美股 ETF 專區 (置頂於個股族群之前，旗艦大盤與主題策略分組並列)
    etf_groups = market_data.get("etf_groups", [])
    if etf_groups:
        fields.append({
            "name": DIVIDER_LINE,
            "value": "📊 **美股重點 ETF 專屬監控專區**",
            "inline": False,
        })
        for group in etf_groups:
            avg_pct, strength_label = compute_sector_metrics(group.get("quotes", []))
            sector_name = group.get("sector_name", "")
            icon = group.get("icon", "📈")
            stk_items = []
            for stk in group.get("quotes", []):
                s_sign = "+" if stk.get("change_percent", 0) >= 0 else ""
                s_icon = "▲" if stk.get("is_up") else "▼"
                stk_items.append(f"{s_icon} **{stk['name']}**: {stk['price']} ({s_sign}{stk['change_percent']}%)")

            if stk_items:
                fields.append({
                    "name": f"{strength_label} {icon} {sector_name}",
                    "value": "\n".join(stk_items)[:1024],
                    "inline": True,
                })

    # 4. 美股依產業族群呈現焦點行情 (依對數市值加權與廣度排序並標示台灣紅漲綠跌燈號)
    sector_groups = market_data.get("sector_groups", [])
    ranked_groups = []
    for group in sector_groups:
        rank_score, strength_label = compute_sector_metrics(group.get("quotes", []))
        ranked_groups.append((rank_score, strength_label, group))

    # 依廣度一致性加權排序分由強至弱排序
    ranked_groups.sort(key=lambda x: x[0], reverse=True)

    if ranked_groups:
        fields.append({
            "name": DIVIDER_LINE,
            "value": "🏢 **美股重點產業族群與龍頭個股**",
            "inline": False,
        })

    for avg_pct, strength_label, group in ranked_groups:
        sector_name = group.get("sector_name", "")
        icon = group.get("icon", "📌")
        stk_items = []
        for stk in group.get("quotes", []):
            s_sign = "+" if stk.get("change_percent", 0) >= 0 else ""
            s_icon = "▲" if stk.get("is_up") else "▼"
            stk_items.append(f"{s_icon} {stk['name']}: {stk['price']} ({s_sign}{stk['change_percent']}%)")

        if stk_items:
            fields.append({
                "name": f"{strength_label} {icon} {sector_name}",
                "value": "\n".join(stk_items)[:1024],
                "inline": True,
            })

    embed_color = COLOR_BULLISH if total_change >= 0 else COLOR_BEARISH

    embed = {
        "author": {
            "name": "🌅 台股開盤晨報 (Morning Brief)",
            "icon_url": "https://cdn-icons-png.flaticon.com/512/869/869869.png",
        },
        "title": f"【開盤前瞻】美股收盤與產業焦點 — {tw_date_str}",
        "description": ai_summary[:4000],
        "color": embed_color,
        "fields": fields,
        "footer": {
            "text": DISCLAIMER_FOOTER,
        },
        "timestamp": now_utc_iso,
    }
    # 若夾帶圖卡則交由 Discord 以獨立附檔大圖顯示於 Embed 下方，不寫入 embed["image"] 窄框
    return {"embeds": [embed]}


def format_wrap_embed(
    market_data: Dict[str, Any],
    ai_summary: str,
    image_filename: Optional[str] = None,
) -> Dict[str, Any]:
    """
    建構盤後綜述 (Market Wrap) Discord Embed。
    - 當 image_filename 有值且啟用 daily_card_compact_text 時，改採「極簡重點 Embed ＋ 獨立大圖附檔」呈現，
      刻意不寫入 embed["image"] (attachment://)，讓 Discord 以完整寬度於 Embed 正下方直接渲染大圖，
      避免圖片被壓縮在 Embed 窄框內，同時不再展開密密麻麻的台股 ETF 與個股族群清單。
    - 當 image_filename 為 None（圖卡關閉或生成失敗降級）時，維持完整文字排版作為安全備援。
    - 若偵測到台股加權指數大跌（單日重挫 >= 900 點 或 跌幅 >= 3.5%），自動切換為國喪避難模式。
    """
    from src.config import config

    tw_date_str = datetime.now(TW_TZ).strftime("%Y-%m-%d")
    now_utc_iso = datetime.now(timezone.utc).isoformat()
    is_panic, panic_msg = _evaluate_wrap_panic(market_data)
    use_compact = bool(image_filename) and getattr(config, "daily_card_compact_text", True)

    tw_index = market_data.get("tw_index", {})

    # ------------------ 極簡視覺圖卡模式 (已產出圖卡且啟用精簡文字；不寫 embed.image 改走獨立大圖附檔) ------------------
    if use_compact:
        if is_panic:
            embed = {
                "author": {
                    "name": "🕯️ 國家級市場緊急災情通報：今日全體默哀",
                    "icon_url": "https://cdn-icons-png.flaticon.com/512/3222/3222800.png",
                },
                "title": f"【休市默哀】台股遭遇系統性崩跌 — {tw_date_str}",
                "description": (
                    f"**🚨 市場通報：加權指數今日已被空頭全數接管（{panic_msg}）。**\n"
                    "**已啟動視覺避難保護模式，封存個股與 ETF 跌幅明細；重點災情與法人籌碼請見下方獨立大圖卡。**\n\n"
                    + ai_summary[:1800]
                ),
                "color": COLOR_MOURNING,
                "fields": [],
                "footer": {
                    "text": "真正的勇士，敢於直面慘淡的對帳單。 " + DISCLAIMER_FOOTER,
                },
                "timestamp": now_utc_iso,
            }
            return {"embeds": [embed]}

        embed_color = COLOR_BULLISH if tw_index.get("is_up", True) else COLOR_BEARISH
        embed = {
            "author": {
                "name": "🌆 台股盤後綜述 (Market Wrap)",
                "icon_url": "https://cdn-icons-png.flaticon.com/512/3222/3222800.png",
            },
            "title": f"【盤後復盤】今日收盤總結與產業族群動態 — {tw_date_str}",
            "description": ai_summary[:2000],
            "color": embed_color,
            "fields": [],
            "footer": {
                "text": f"重點指數、法人籌碼與強弱族群已濃縮於下方視覺大圖卡｜{DISCLAIMER_FOOTER}",
            },
            "timestamp": now_utc_iso,
        }
        return {"embeds": [embed]}

    # ------------------ 完整文字模式 (圖卡關閉 / 生成失敗優雅降級 / 未啟用極簡模式) ------------------
    fields = []

    # 1. 加權指數總結（採用台灣紅漲綠跌燈號）
    pct = tw_index.get("change_percent", 0.0)
    change_point = tw_index.get("change", 0.0)
    sign = "+" if pct >= 0 else ""
    icon = "🔴" if tw_index.get("is_up") else "🟢"

    # 整理台股三大法人買賣超欄位 (正常模式與避難模式皆保留，紅買超／綠賣超)
    inst = market_data.get("institutional", {})
    inst_field = None
    if inst and inst.get("status") == "ok":
        def _fmt_inst(val: float) -> str:
            ic = "🔴" if val >= 0 else "🟢"
            sg = "+" if val >= 0 else ""
            return f"{ic} **{sg}{val:.2f} 億**"

        inst_lines = [
            f"• 外資及陸資：{_fmt_inst(inst['foreign'])}",
            f"• 投信：{_fmt_inst(inst['trust'])}",
            f"• 自營商：{_fmt_inst(inst['dealer'])}（自行 {'+' if inst['dealer_self'] >= 0 else ''}{inst['dealer_self']:.2f} / 避險 {'+' if inst['dealer_hedge'] >= 0 else ''}{inst['dealer_hedge']:.2f}）",
            f"• **三大法人合計**：{_fmt_inst(inst['total'])}",
        ]
        inst_date = f" ({inst['date']})" if inst.get("date") else ""
        inst_field = {
            "name": f"🏦 台股三大法人買賣超動向{inst_date}",
            "value": "\n".join(inst_lines),
            "inline": False,
        }

    # ------------------ 避難模式 (國喪日) ------------------
    if is_panic:
        fields.append({
            "name": "🕯️ 台灣加權指數 (^TWII) 今日災情",
            "value": f"📉 收盤點數: **{tw_index.get('price')}** | 跌點: **{change_point} 點** ({pct}%)",
            "inline": False,
        })
        if inst_field:
            fields.append(inst_field)

        # 幽默且莊嚴的避難指引
        fields.append({
            "name": "🛡️ 投資人緊急避難與心理防護指南",
            "value": (
                "1. **物理避險**：建議立即關閉券商看盤軟體，48 小時內避免非理性砍在阿呆谷。\n"
                "2. **少看少痛**：螢幕上的未實現損益只是浮雲，只要不賣就...（咳，請嚴格遵守紀律）。\n"
                "3. **出門散步**：今日各大公園長椅風大，晚間氣溫偏低，前往散心請務必注意保暖。\n"
                "4. **明天再來**：便當還是要加蛋，太陽明日依舊升起，市場永遠都在。"
            ),
            "inline": False,
        })

        embed = {
            "author": {
                "name": "🕯️ 國家級市場緊急災情通報：今日全體默哀",
                "icon_url": "https://cdn-icons-png.flaticon.com/512/3222/3222800.png",
            },
            "title": f"【休市默哀】台股遭遇系統性崩跌 — {tw_date_str}",
            "description": (
                f"**🚨 市場通報：加權指數今日已被空頭全數接管（{panic_msg}）。**\n"
                "**為維護各位投資人身心靈健康與血壓穩定，今日個股及 ETF 詳細跌幅已全數封存隱藏。**\n\n"
                + ai_summary[:3500]
            ),
            "color": COLOR_MOURNING,
            "fields": fields,
            "footer": {
                "text": "真正的勇士，敢於直面慘淡的對帳單。 " + DISCLAIMER_FOOTER,
            },
            "timestamp": now_utc_iso,
        }
        # 若夾帶圖卡則交由 Discord 以獨立附檔大圖顯示於 Embed 下方，不寫入 embed["image"] 窄框
        return {"embeds": [embed]}

    # ------------------ 一般正常模式 ------------------
    fields.append({
        "name": "🇹🇼 台灣加權指數 (^TWII)",
        "value": f"{icon} 收盤點數: **{tw_index.get('price')}** | 漲跌幅: **{sign}{tw_index.get('change_percent')}%**",
        "inline": False,
    })
    if inst_field:
        fields.append(inst_field)

    # 美股核心權值盤前／延長時段即時動向 (對應 23/5 交易機制，提供晚間美股開盤前瞻)
    ext_items = market_data.get("extended_hours", [])
    if ext_items:
        ext_lines = []
        session_label = ext_items[0].get("session", "延長時段")
        for item in ext_items:
            e_pct = item.get("change_percent", 0.0)
            e_sign = "+" if e_pct >= 0 else ""
            e_icon = "🔴" if item.get("is_up") else "🟢"
            hot_tag = " 🔥" if abs(e_pct) >= 2.0 else ""
            ext_lines.append(
                f"{e_icon} **{item['name']} ({item['symbol']})**: `${item['price']}` ({e_sign}{e_pct}%){hot_tag}"
            )
        fields.append({
            "name": f"🌙 美股核心指標{session_label}即時前瞻 (23/5 延長交易)",
            "value": "\n".join(ext_lines)[:1024],
            "inline": False,
        })

    # 2. 專屬獨立 ETF 監控專區 (置頂於個股族群之前，主動與被動獨立並列)
    etf_groups = market_data.get("etf_groups", [])
    if etf_groups:
        fields.append({
            "name": DIVIDER_LINE,
            "value": "📊 **台股重點 ETF 專屬監控專區 (主被動分開)**",
            "inline": False,
        })
        for group in etf_groups:
            avg_pct, strength_label = compute_sector_metrics(group.get("quotes", []))
            sector_name = group.get("sector_name", "")
            icon = group.get("icon", "📊")
            stk_items = []
            for stk in group.get("quotes", []):
                s_sign = "+" if stk.get("change_percent", 0) >= 0 else ""
                s_icon = "▲" if stk.get("is_up") else "▼"
                stk_items.append(f"{s_icon} **{stk['name']}**: {stk['price']} ({s_sign}{stk['change_percent']}%)")

            if stk_items:
                fields.append({
                    "name": f"{strength_label} {icon} {sector_name}",
                    "value": "\n".join(stk_items)[:1024],
                    "inline": True,
                })

    # 3. 依照產業族群分類呈現 (依對數市值加權與廣度排序並標示台灣紅漲綠跌燈號)
    sector_groups = market_data.get("sector_groups", [])
    ranked_groups = []
    for group in sector_groups:
        rank_score, strength_label = compute_sector_metrics(group.get("quotes", []))
        ranked_groups.append((rank_score, strength_label, group))

    # 依廣度一致性加權排序分由強至弱排序 (主流強勢族群排在最前面)
    ranked_groups.sort(key=lambda x: x[0], reverse=True)

    if ranked_groups:
        fields.append({
            "name": DIVIDER_LINE,
            "value": "🏢 **台股關鍵產業供應鏈族群**",
            "inline": False,
        })

    for avg_pct, strength_label, group in ranked_groups:
        sector_name = group.get("sector_name", "")
        icon = group.get("icon", "📌")
        stk_items = []
        for stk in group.get("quotes", []):
            s_sign = "+" if stk.get("change_percent", 0) >= 0 else ""
            s_icon = "▲" if stk.get("is_up") else "▼"
            stk_items.append(f"{s_icon} **{stk['name']}**: {stk['price']} ({s_sign}{stk['change_percent']}%)")

        if stk_items:
            fields.append({
                "name": f"{strength_label} {icon} {sector_name}",
                "value": "\n".join(stk_items)[:1024],
                "inline": True,
            })

    embed_color = COLOR_BULLISH if tw_index.get("is_up", True) else COLOR_BEARISH

    embed = {
        "author": {
            "name": "🌆 台股盤後綜述 (Market Wrap)",
            "icon_url": "https://cdn-icons-png.flaticon.com/512/3222/3222800.png",
        },
        "title": f"【盤後復盤】今日收盤總結與產業族群動態 — {tw_date_str}",
        "description": ai_summary[:4000],
        "color": embed_color,
        "fields": fields,
        "footer": {
            "text": DISCLAIMER_FOOTER,
        },
        "timestamp": now_utc_iso,
    }
    # 若夾帶圖卡則交由 Discord 以獨立附檔大圖顯示於 Embed 下方，不寫入 embed["image"] 窄框
    return {"embeds": [embed]}


def format_weekly_embed(ai_summary: str, top_articles: List[Dict[str, Any]]) -> Dict[str, Any]:
    """
    建構週末產業週報 (Weekly Deep-dive) Discord Embed。
    嚴格校驗超連結，避免無效 URL 導致 Discord 回傳 HTTP 400。
    """
    fields = []

    ref_lines = []
    for idx, art in enumerate(top_articles[:5], 1):
        title = art.get("title", "").strip() or "焦點事件"
        # 尋找合法 URL (必須為 http:// 或 https://)
        link = art.get("link") or art.get("url") or ""
        if isinstance(link, str) and (link.startswith("http://") or link.startswith("https://")):
            ref_lines.append(f"{idx}. [{title}]({link})")
        else:
            source = art.get("source", "")
            source_tag = f"【{source}】" if source else ""
            ref_lines.append(f"{idx}. {source_tag}{title}")

    if ref_lines:
        fields.append({
            "name": "📚 本週代表性焦點研報與新聞",
            "value": "\n".join(ref_lines)[:1024],
            "inline": False,
        })

    embed = {
        "author": {
            "name": "🔬 週末產業週報 (Weekly Deep-dive)",
            "icon_url": "https://cdn-icons-png.flaticon.com/512/2910/2910795.png",
        },
        "title": f"【深度綜述】全球科技與半導體供應鏈週回顧 — {datetime.now(timezone.utc).strftime('%Y-%m-%d')}",
        "description": ai_summary[:4000],
        "color": COLOR_NEUTRAL,
        "fields": fields,
        "footer": {
            "text": DISCLAIMER_FOOTER,
        },
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }

    return {"embeds": [embed]}


def format_insider_embed(transactions: List[Dict[str, Any]], ai_summary: str = "") -> Dict[str, Any]:
    """
    建構美股內部人交易監控 (SEC Form 4) Discord Embed。
    自動區分「公開市場買進 (重點訊號)」與「公開市場賣出」，並整合 AI 市場動態研判。
    """
    buy_count = sum(1 for t in transactions if t.get("action") == "buy")
    sell_count = sum(1 for t in transactions if t.get("action") == "sell")

    if buy_count > 0:
        embed_color = COLOR_BULLISH
    else:
        embed_color = COLOR_BEARISH

    summary_header = (
        f"本次掃描美股觀察名單共偵測 **{len(transactions)} 筆** 達標申報"
        f"（🟢 公開市場買進 **{buy_count} 筆**｜🔴 公開市場賣出 **{sell_count} 筆**）。\n"
        "已自動過濾 `$0` 員工股票獎勵與贈與，僅列實質公開市場交易。"
    )

    if ai_summary:
        description = f"{summary_header}\n\n{DIVIDER_LINE}\n🧠 **AI 籌碼與市場動態研判**\n{ai_summary}"
    else:
        description = summary_header

    fields = []

    # 依企業 (symbol) 分組聚合內部人交易紀錄
    grouped: Dict[str, Dict[str, Any]] = {}
    for tx in transactions:
        symbol = tx.get("symbol", "UNKNOWN")
        if symbol not in grouped:
            grouped[symbol] = {
                "symbol": symbol,
                "company_name": tx.get("company_name", symbol),
                "txs": [],
                "buy_total": 0.0,
                "sell_total": 0.0,
                "buy_cnt": 0,
                "sell_cnt": 0,
            }
        grouped[symbol]["txs"].append(tx)
        val = tx.get("value_usd", 0.0)
        if tx.get("action") == "buy":
            grouped[symbol]["buy_total"] += val
            grouped[symbol]["buy_cnt"] += 1
        else:
            grouped[symbol]["sell_total"] += val
            grouped[symbol]["sell_cnt"] += 1

    # 排序：有買進紀錄的企業優先，其次依該企業總交易金額由大到小排序
    sorted_companies = sorted(
        grouped.values(),
        key=lambda g: (0 if g["buy_cnt"] > 0 else 1, -(g["buy_total"] + g["sell_total"])),
    )

    for comp in sorted_companies[:20]:
        symbol = comp["symbol"]
        company_name = comp["company_name"]
        b_cnt, s_cnt = comp["buy_cnt"], comp["sell_cnt"]
        b_tot, s_tot = comp["buy_total"], comp["sell_total"]

        if b_cnt > 0 and s_cnt > 0:
            badge = "🟡 【買賣並存】"
            stats = f"買進 {b_cnt} 筆 (${b_tot:,.0f})｜賣出 {s_cnt} 筆 (${s_tot:,.0f})"
        elif b_cnt > 0:
            badge = "🟢 【重點買進】"
            stats = f"買進 {b_cnt} 筆｜合計 ${b_tot:,.0f} USD"
        else:
            badge = "🔴 【申報賣出】"
            stats = f"賣出 {s_cnt} 筆｜合計 ${s_tot:,.0f} USD"

        lines = []
        for tx in comp["txs"]:
            is_buy = tx.get("action") == "buy"
            act_icon = "🟢 買進" if is_buy else "🔴 賣出"
            insider = tx.get("insider", "未知")
            position = tx.get("position", "內部人")
            date_str = tx.get("date", "")
            shares = tx.get("shares", 0)
            value_usd = tx.get("value_usd", 0.0)
            price_hint = tx.get("price_hint", "未揭露")
            lines.append(
                f"• `{date_str}` {act_icon}｜**{insider}**（{position}）\n"
                f"  {shares:,} 股 @ {price_hint}（**${value_usd:,.0f} USD**）"
            )

        fields.append({
            "name": f"{badge} {symbol} {company_name}（{stats}）",
            "value": "\n".join(lines)[:1024],
            "inline": False,
        })

    if len(sorted_companies) > 20:
        fields.append({
            "name": "📌 補充說明",
            "value": f"其餘尚有 {len(sorted_companies) - 20} 家企業之申報已省略。",
            "inline": False,
        })

    embed = {
        "author": {
            "name": "🕵️ 美股內部人交易監控 (SEC Form 4)",
            "icon_url": "https://cdn-icons-png.flaticon.com/512/2910/2910795.png",
        },
        "title": f"【內部人動向】美股觀察名單高管大額買賣申報 — {datetime.now(timezone.utc).strftime('%Y-%m-%d')}",
        "description": description[:4000],
        "color": embed_color,
        "fields": fields,
        "footer": {
            "text": DISCLAIMER_FOOTER,
        },
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }

    return {"embeds": [embed]}
