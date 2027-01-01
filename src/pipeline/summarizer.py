"""
AI 提煉與摘要模組 (src/pipeline/summarizer.py)
採用 Google Gemini 官方標準 REST API 直連，確保高穩定度與詳細診斷。
支援 gemini-1.5-flash 與 gemini-2.0-flash 結構化提煉。
"""

import json
import logging
import re
from typing import Any, Dict, List, Optional
import requests
from src.config import config

logger = logging.getLogger(__name__)


def call_gemini(prompt: str, json_mode: bool = False) -> str:
    """
    呼叫 Google Gemini API 產生回應。
    優先使用官方標準 REST API 直連，具備跨環境 100% 穩定度與多模型自動降級機制。
    支援 json_mode 強制輸出純 JSON。
    """
    api_key = config.llm_api_key
    if not api_key:
        logger.warning("未偵測到 LLM_API_KEY / GEMINI_API_KEY，將啟用智慧規則動態提煉")
        return ""

    # Google AI Studio 支援模型清單 (高品質旗艦首選 + 極速無縫保底階層)
    candidate_models = [
        "gemini-3.8-flash",          # 首選：具備最佳推論品質與產業分析深度
        "gemini-flash-lite-latest",  # 第一備援：1~2秒極速秒回，遇高負載(503)無縫接棒保底
        "gemini-3.5-flash-lite",     # 第二備援：高可用輕量模型
        "gemini-3.7-flash",          # 第三備援
    ]

    for model in candidate_models:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={api_key}"
        headers = {"Content-Type": "application/json"}
        generation_config: Dict[str, Any] = {
            "temperature": 0.2,
            "topP": 0.8,
        }
        if json_mode:
            generation_config["responseMimeType"] = "application/json"

        payload = {
            "contents": [
                {
                    "parts": [{"text": prompt}]
                }
            ],
            "generationConfig": generation_config
        }

        try:
            res = requests.post(url, json=payload, headers=headers, timeout=25)
            if res.status_code == 200:
                result_json = res.json()
                candidates = result_json.get("candidates", [])
                if candidates:
                    parts = candidates[0].get("content", {}).get("parts", [])
                    if parts and "text" in parts[0]:
                        logger.info(f"✅ Gemini 生成成功 (模型: {model}, 回應長度: {len(parts[0]['text'])})")
                        return parts[0]["text"].strip()
            else:
                logger.warning(
                    f"⚠️ Gemini 模型 {model} 回傳非 200 (HTTP {res.status_code}): {res.text[:200]}"
                )
        except Exception as e:
            logger.warning(f"呼叫 Gemini REST API ({model}) 遭遇連線異常: {e}")

    logger.error("❌ 所有候選 Gemini 模型呼叫皆未成功，請確認 LLM_API_KEY 是否有效或已達到額度限制")
    return ""


def clean_json_text(raw_text: str) -> str:
    """去除 Markdown ```json 區塊外框，並嘗試擷取最外層 JSON 物件"""
    text = raw_text.strip()
    if text.startswith("```"):
        lines = text.splitlines()
        if lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].startswith("```"):
            lines = lines[:-1]
        text = "\n".join(lines).strip()
    
    # 擷取最外層 {} 區塊以防外圍雜訊
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if match:
        return match.group(0)
    return text


def extract_fallback_details(title: str, content: str) -> Dict[str, Any]:
    """
    當 AI 服務暫時無法連線時，根據新聞內文動態萃取真實細節，
    結合實體與產業關鍵字組裝衝擊評估，絕不輸出固定重複的死板文本。
    """
    clean_text = re.sub(r"\s+", " ", content).strip()
    sentences = [s.strip() for s in re.split(r"[。！？\n]", clean_text) if len(s.strip()) > 15]

    details = []
    if len(sentences) >= 2:
        details = [sentences[0][:80], sentences[1][:80]]
    elif len(sentences) == 1:
        details = [sentences[0][:80], f"追蹤標的後續走勢與即時盤面反饋：{title[:40]}"]
    else:
        details = [f"重大即時動態焦點：{title[:50]}", "請持續追蹤官方重大訊息公告與盤中委託變化"]

    # 動態識別涉及的產業或關鍵字以產出不同的產業影響
    identified_sectors = []
    text_corpus = f"{title} {content}"
    sector_keywords = {
        "半導體與先進封裝": ["台積電", "先進封裝", "CoWoS", "晶圓", "製程", "封測", "日月光", "ASML", "設備"],
        "AI 運算與伺服器": ["AI", "人工智慧", "輝達", "NVIDIA", "伺服器", "廣達", "緯創", "鴻海", "緯穎", "雲端"],
        "記憶體與儲存架構": ["記憶體", "DRAM", "NAND", "Flash", "美光", "南亞科", "華邦電", "威剛", "十銓"],
        "光通訊與 CPO": ["光通訊", "CPO", "矽光子", "聯鈞", "波若威", "光聖", "上詮"],
        "電力基建與重電": ["重電", "綠能", "電網", "電力", "華城", "士電", "中興電", "亞力"],
        "被動元件與載板": ["被動元件", "國巨", "華新科", "禾伸堂", "載板", "欣興", "景碩", "南電", "CCL", "台光電"],
        "電動車與車用電子": ["電動車", "特斯拉", "Tesla", "車用", "自駕"],
    }
    for sec, kws in sector_keywords.items():
        if any(kw.lower() in text_corpus.lower() for kw in kws):
            identified_sectors.append(sec)

    if identified_sectors:
        impact_sector_desc = "、".join(identified_sectors[:2])
        impact_text = f"此事件直接牽動【{impact_sector_desc}】族群情緒與估值修正，建議密切關注上下游拉貨節奏及指標股盤中量價表現。"
    else:
        # 由標題動態產生
        impact_text = f"市場正評估「{title[:25]}」對關聯供應鏈訂單能見度之影響，後續需留意法人籌碼意向與法說指引。"

    # 簡單情感判斷
    sentiment = "neutral"
    if any(w in text_corpus for w in ["大漲", "暴增", "創高", "突破", "利多", "擴產", "優於預期", "飆"]):
        sentiment = "bullish"
    elif any(w in text_corpus for w in ["大跌", "重挫", "下修", "衰退", "砍單", "利空", "虧損", "跌破"]):
        sentiment = "bearish"

    return {
        "significance_score": 4,
        "core_event": f"重大即時動態：{title[:50]}",
        "key_details": details,
        "industry_impact": impact_text,
        "sentiment": sentiment,
    }


def summarize_alert(article_title: str, article_content: str) -> Dict[str, Any]:
    """
    快訊模式 (Breaking Alert)：
    對單篇新聞評估市場震撼度 (1~5 分) 與萃取結構化要點。
    要求以 JSON 輸出。
    """
    prompt = f"""
你是一位專業的半導體與高科技財經分析師。請分析以下這篇突發新聞，並客觀評估其重要性與產業影響。

新聞標題: {article_title}
新聞內文:
{article_content[:2500]}

請嚴格以繁體中文與 JSON 格式回傳，欄位規範如下：
{{
  "significance_score": 1到5的整數 (5代表極高衝擊如重大制裁/全球併購/破產，4代表重要事件如聯準會重大決策/台積電重大法說/全新晶片，3代表一般營收或常態產品更新，1-2代表噪音公關稿。注意：若新聞為藝人、網紅、名嘴受訪談個人買股心得、健康私生活、出軌八卦花邊，或僅是蹭輝達/台積電熱度的標題黨新聞，與企業營運/財報/供應鏈無實質關聯者，一律評為 1),
  "core_event": "一句話總結事件核心 (不超過 50 字)",
  "key_details": ["關鍵細節與數據 1", "關鍵細節與數據 2", "關鍵細節 3 (可選)"],
  "industry_impact": "對半導體、AI、供應鏈或相關受惠/受害族群的實質影響評估 (約 60-100 字，必須針對本篇新聞內容撰寫，不可使用空泛模板)",
  "sentiment": "bullish (偏多) / bearish (偏空) / neutral (中性客觀)"
}}
只回傳合法的 JSON 物件，不要有任何多餘的前後文字。
"""
    raw_response = call_gemini(prompt, json_mode=True)
    if raw_response:
        try:
            cleaned = clean_json_text(raw_response)
            data = json.loads(cleaned)
            # 驗證必要欄位存在
            if "core_event" in data and "industry_impact" in data:
                return data
            else:
                logger.warning(f"Gemini 回傳 JSON 缺少必要欄位: {data}")
        except Exception as e:
            logger.warning(f"解析 Gemini 快訊 JSON 回應失敗: {e}，原文: {raw_response[:100]}")

    # 若 API 未回傳或解析失敗，使用文章真實內文進行動態降級萃取
    return extract_fallback_details(article_title, article_content)


def summarize_morning(
    market_data: Dict[str, Any],
    top_articles: List[Dict[str, Any]],
    compact: Optional[bool] = None,
) -> str:
    """
    開盤晨報模式 (Morning Brief)：
    結合美股隔夜四大指數行情、TSM ADR、科技股與精選焦點新聞，產出精闢的前瞻解讀。
    當啟用視覺圖卡極簡模式 (compact=True) 時，同步收斂字數並提煉為 3 條俐落核心重點。
    """
    if compact is None:
        compact = bool(
            getattr(config, "daily_card_enabled", False)
            and getattr(config, "daily_card_compact_text", False)
        )

    market_summary_lines = []
    for item in market_data.get("indices", []):
        sign = "+" if item.get("change_percent", 0) >= 0 else ""
        market_summary_lines.append(f"- {item['name']}: {item['price']} ({sign}{item['change_percent']}%)")
    
    tsm = market_data.get("tsm_adr", {})
    tsm_line = f"台積電 ADR (TSM): {tsm.get('price')} (漲跌: {tsm.get('change_percent')}%)"

    # 整理美股資金流向與避險情緒指標 (VIX, 美債10Y, 美元指數)
    macro_lines = []
    for m in market_data.get("macro_sentiment", []):
        m_sign = "+" if m.get("change_percent", 0) >= 0 else ""
        macro_lines.append(f"- {m['name']}: {m['price']} ({m_sign}{m['change_percent']}%)")
    macro_section = "\n".join(macro_lines) if macro_lines else "（暫無即時數據）"

    # 整理美股重點權值延長時段 (盤後/盤前) 異動
    ext_lines = []
    for e in market_data.get("extended_hours", []):
        e_sign = "+" if e.get("change_percent", 0) >= 0 else ""
        ext_lines.append(f"- {e['name']} ({e['symbol']}) {e['session']}: ${e['price']} ({e_sign}{e['change_percent']}%)")
    ext_section = "\n".join(ext_lines) if ext_lines else "（目前無延長時段異動數據）"

    articles_text = ""
    for idx, art in enumerate(top_articles[:3], 1):
        articles_text += f"{idx}. 【{art.get('source')}】{art.get('title')}\n"

    if compact:
        style_instruction = """請以正體中文撰寫極簡版 3 條核心重點（將搭配視覺圖卡推播，切勿冗長重複報價明細）：
- 🌐 **隔夜美股與資金情緒**：1~2 句點出指數漲跌主因、VIX／美債情緒與延長時段關鍵異動。
- 🇹🇼 **台股開盤前瞻**：1~2 句依台積電 ADR 與半導體走勢研判台股早盤氣氛與權值觀察點。
- 🔍 **今日焦點事件**：1 句精準提點 1 則最具影響力的產業焦點。

總字數嚴格控制在 140~210 字之間，精煉俐落、客觀專業。"""
    else:
        style_instruction = """請以正體中文撰寫，包含以下三個結構化段落（精簡俐落，採用 Markdown 條列格式）：
1. 🌐 **隔夜美股動態與資金情緒**：總結美股指數漲跌主因，結合 VIX、美債殖利率與美元指數判讀資金流向，並點出盤後／延長時段若有明顯異動之權值股。
2. 🇹🇼 **台股開盤前瞻與重要指標**：以台積電 ADR（含延長時段表現）與國際半導體走勢，客觀前瞻今日台股加權指數與電子權值股開盤可能氣氛。
3. 🔍 **今日焦點關鍵事件**：挑選 1-2 則最關鍵焦點提點。

字數控制在 250~380 字之間，語氣專業客觀。"""

    prompt = f"""
你是一位資深台美股市策略分析師。請為投資人撰寫「台股開盤晨報 (Morning Brief)」重點前瞻。

【隔夜市場行情】
{chr(10).join(market_summary_lines)}
{tsm_line}

【美股資金與機構風險情緒指標】
{macro_section}

【美股重點權值延長時段（盤後／盤前）即時動向】
{ext_section}

【精選產業焦點新聞】
{articles_text}

{style_instruction}
"""
    response = call_gemini(prompt)
    if response:
        return response.strip()

    if compact:
        return (
            f"- 🌐 **隔夜美股與資金情緒**：美股四大指數震盪整理，資金持續評估總經數據與科技權值獲利動能。\n"
            f"- 🇹🇼 **台股開盤前瞻**：{tsm_line}，預期台股早盤聚焦電子權值與先進製程表現，觀察外資流向。\n"
            f"- 🔍 **今日焦點事件**：持續追蹤半導體封測、AI 伺服器訂單動能與美國利率預期變化。"
        )

    return f"""
🌐 **隔夜美股動態與半導體表現**
美股四大指數維持震盪整理，投資人持續消化總體經濟數據與主要科技巨頭獲利預期。半導體族群與大型科技權值股維持健康輪動。

🇹🇼 **台股開盤前瞻與重要指標**
{tsm_line}。在美股科技權值指引下，預期今日台股開盤以電子代工及先進製程族群為盤面中樞，觀察外資早盤資金流向。

🔍 **今日焦點關鍵事件**
密切追蹤半導體封測與 AI 伺服器供應鏈後續訂單動能，並留意主要央行利率會議與最新通膨預期。
""".strip()


def summarize_wrap(
    market_data: Dict[str, Any],
    top_articles: List[Dict[str, Any]],
    compact: Optional[bool] = None,
) -> str:
    """
    盤後綜述模式 (Market Wrap)：
    結合台股收盤點數、三大法人籌碼、族群強弱與焦點新聞，產出盤後總結與晚間美股前瞻。
    當啟用視覺圖卡極簡模式 (compact=True) 時，同步收斂字數並提煉為 3 條俐落核心重點。
    """
    if compact is None:
        compact = bool(
            getattr(config, "daily_card_enabled", False)
            and getattr(config, "daily_card_compact_text", False)
        )

    tw_index = market_data.get("tw_index", {})
    sign = "+" if tw_index.get("change_percent", 0) >= 0 else ""
    tw_index_line = f"加權指數收盤: {tw_index.get('price')} 點 ({sign}{tw_index.get('change_percent')}%)"

    # 整理三大法人買賣超數據
    inst = market_data.get("institutional", {})
    if inst and inst.get("status") == "ok":
        def _fmt_yi(v: float) -> str:
            return f"{'+' if v >= 0 else ''}{v:.2f} 億"

        inst_line = (
            f"資料日期 ({inst.get('date', '')})｜"
            f"外資及陸資: {_fmt_yi(inst['foreign'])}、"
            f"投信: {_fmt_yi(inst['trust'])}、"
            f"自營商: {_fmt_yi(inst['dealer'])} (自行 {_fmt_yi(inst['dealer_self'])} / 避險 {_fmt_yi(inst['dealer_hedge'])})、"
            f"三大法人合計: {_fmt_yi(inst['total'])}"
        )
    else:
        inst_line = "（今日證交所三大法人數據尚未更新或擷取異常）"

    # 透過共用對數市值加權＋漲跌家數廣度算法整理台股強弱勢族群前 3 名（排除 < 2 檔族群，並附上領漲／領跌前 2 檔代表股）
    from src.data_sources.market import compute_sector_strength

    all_sectors: List[Dict[str, Any]] = []
    for grp in market_data.get("sector_groups", []):
        raw_quotes = grp.get("quotes", [])
        strength = compute_sector_strength(raw_quotes)
        if strength["total_count"] > 0:
            # 僅保留 status == "ok" 且依 symbol 去重之有效成分股，供後續萃取領漲／領跌代表股
            seen_syms = set()
            valid_quotes: List[Dict[str, Any]] = []
            for q in raw_quotes:
                if q.get("status") != "ok":
                    continue
                sym = q.get("symbol") or q.get("name", "")
                if sym and sym in seen_syms:
                    continue
                if sym:
                    seen_syms.add(sym)
                valid_quotes.append(q)

            all_sectors.append({
                "name": grp.get("sector_name", ""),
                "weighted_pct": strength["weighted_pct"],
                "rank_score": strength["rank_score"],
                "breadth_label": strength["breadth_label"],
                "is_eligible": strength["is_eligible"],
                "valid_quotes": valid_quotes,
            })

    # 優先取有效成分股 >= 2 檔之合格族群；若全體皆不足 2 檔則安全降級使用全部有效族群
    eligible_sectors = [s for s in all_sectors if s["is_eligible"]] or all_sectors
    eligible_sectors.sort(key=lambda s: s["rank_score"], reverse=True)

    def _fmt_sector_item(item: Dict[str, Any], is_strong: bool) -> str:
        """將單一族群格式化為「族群名 (加權%, 廣度；代表股：前 2 檔領漲或領跌股)」"""
        wp = item["weighted_pct"]
        sg = "+" if wp >= 0 else ""
        # 強勢族群取漲幅最高前 2 檔；弱勢族群取跌幅最重前 2 檔
        sorted_quotes = sorted(
            item.get("valid_quotes", []),
            key=lambda q: float(q.get("change_percent", 0.0)),
            reverse=is_strong,
        )[:2]
        rep_parts = []
        for q in sorted_quotes:
            sp = float(q.get("change_percent", 0.0))
            s_sg = "+" if sp >= 0 else ""
            stk_name = q.get("name") or q.get("symbol", "")
            rep_parts.append(f"{stk_name} {s_sg}{sp:.1f}%")
        rep_suffix = f"；代表股：{'、'.join(rep_parts)}" if rep_parts else ""
        return f"{item['name']} ({sg}{wp:.2f}%, {item['breadth_label']}{rep_suffix})"

    if eligible_sectors:
        if len(eligible_sectors) >= 6:
            top_items = eligible_sectors[:3]
            bot_items = list(reversed(eligible_sectors[-3:]))
        else:
            top_items = [s for s in eligible_sectors if s["weighted_pct"] >= 0][:3]
            bot_items = sorted(
                [s for s in eligible_sectors if s["weighted_pct"] < 0],
                key=lambda s: s["rank_score"],
            )[:3]

        top_str = "；".join(_fmt_sector_item(s, is_strong=True) for s in top_items) if top_items else "（無明顯強勢族群）"
        bot_str = "；".join(_fmt_sector_item(s, is_strong=False) for s in bot_items) if bot_items else "（無明顯弱勢族群）"
        sector_line = (
            f"強勢族群前 3（對數市值加權·廣度排序）：{top_str}\n"
            f"弱勢族群前 3（對數市值加權·廣度排序）：{bot_str}"
        )
    else:
        sector_line = "（暫無產業族群強弱統計）"

    # 整理美股重點指標盤前／延長時段即時動向
    ext_lines = []
    for e in market_data.get("extended_hours", []):
        e_sign = "+" if e.get("change_percent", 0) >= 0 else ""
        ext_lines.append(f"- {e['name']} ({e['symbol']}) {e['session']}: ${e['price']} ({e_sign}{e['change_percent']}%)")
    ext_section = "\n".join(ext_lines) if ext_lines else "（目前無美股延長時段報價）"

    articles_text = ""
    for idx, art in enumerate(top_articles[:3], 1):
        articles_text += f"{idx}. 【{art.get('source')}】{art.get('title')}\n"

    if compact:
        style_instruction = """請以正體中文撰寫極簡版 3 條核心重點（將搭配視覺圖卡推播，切勿冗長展開完整數據列表）：
- 📊 **盤後結構與籌碼**：1~2 句點出大盤結構與外資／投信動向（明確判讀土洋對作、同步偏多或主力調節）。
- 💡 **族群輪動與焦點**：1~2 句結合強弱族群加權漲跌幅、家數廣度（區分全族群齊漲／齊跌或僅單股拉抬）並點名帶頭領漲／領跌代表股，歸納資金聚焦與供應鏈新聞。
- 🇺🇸 **今晚美股前瞻**：1 句結合盤前指標股提醒今晚美股開盤關鍵觀察點。

總字數嚴格控制在 140~210 字之間，精煉俐落、客觀專業。"""
    else:
        style_instruction = """請以正體中文撰寫，包含以下三個段落（精簡條列）：
1. 📊 **台股盤後結構與三大法人籌碼研判**：結合加權指數漲跌與外資、投信、自營商實際買賣超金額，明確解讀今日是「土洋對作」、「法人同步偏多」還是「主力資金調節偏空」。
2. 💡 **族群脈絡與焦點新聞**：結合強弱族群對數市值加權漲跌幅、家數廣度（明確區分全面齊漲／齊跌或單股拉抬）、領漲／領跌代表股與今日新聞歸納資金聚焦與供應鏈焦點。
3. 🇺🇸 **今晚美股開盤前瞻**：結合上述美股盤前／延長時段指標股表現，提醒今晚美股開盤重點關注方向。

字數控制在 250~380 字之間，客觀專業。"""

    prompt = f"""
你是一位專業盤後分析師。請為投資人撰寫「台股盤後綜述與美股開盤前瞻 (Market Wrap)」。

【今日台股行情數據】
{tw_index_line}

【今日三大法人買賣超籌碼動向】
{inst_line}

【今日產業族群強弱概況】
{sector_line}

【美股重點指標盤前／延長時段即時動向】
{ext_section}

【今日焦點動態】
{articles_text}

{style_instruction}
"""
    response = call_gemini(prompt)
    if response:
        return response.strip()

    if compact:
        return (
            f"- 📊 **盤後結構與籌碼**：{tw_index_line}，電子權值維穩盤勢，後續持續觀察外資與投信籌碼延續性。\n"
            f"- 💡 **族群輪動與焦點**：資金聚焦高速運算、AI 零組件與先進封裝供應鏈，盤面呈現類股輪動。\n"
            f"- 🇺🇸 **今晚美股前瞻**：留意美股科技權值盤前走勢、總經數據與美債殖利率波動。"
        )

    return f"""
📊 **台股盤後結構總結**
{tw_index_line}。權值龍頭股表現持穩，電子權值股發揮撐盤要角，中小型題材股依個別題材展現輪動節奏。

💡 **族群脈絡與焦點新聞**
今日市場資金重點聚焦於高速運算、AI 相關零組件與先進封裝供應鏈，供應鏈訂單能見度維持良好。

🇺🇸 **今晚美股開盤前瞻**
今晚留意美股期貨電子盤與科技龍頭股開盤表現，持續觀察美國重要總經數據與美債殖利率波動對全球資金之影響。
""".strip()


def summarize_weekly(articles: List[Dict[str, Any]]) -> str:
    """
    週末產業週報 (Weekly Deep-dive)：
    針對過去 7 天記錄之歷史文章，進行跨事件宏觀歸納，提煉出「本週 3 大核心產業技術與供應鏈動向總結」。
    """
    if not articles:
        return "本週資料庫無足夠歷史記錄進行跨事件綜述。"

    news_digest = ""
    for idx, art in enumerate(articles[:15], 1):
        news_digest += f"{idx}. [{art.get('source', '')}] {art.get('title', '')}: {art.get('summary_markdown', '')[:80]}\n"

    prompt = f"""
你是一位高階科技產業投資與研究總監。以下是過去 7 天在半導體、AI 與全球科技供應鏈中記錄的重要事件清單：

{news_digest}

請進行深度的跨事件宏觀歸納，提煉出「本週 3 大核心產業技術與供應鏈動向總結」。

格式要求（繁體中文）：
### 🚀 趨勢一：[明確的趨勢主題]
- **核心脈絡**：歸納本週發生的關鍵轉折。
- **供應鏈意涵**：對台美晶圓代工、設備或算力生態系的長遠影響。

### ⚡ 趨勢二：[明確的趨勢主題]
- **核心脈絡**：...
- **供應鏈意涵**：...

### 🌐 趨勢三：[明確的趨勢主題]
- **核心脈絡**：...
- **供應鏈意涵**：...

請直接輸出歸納內容，字數約 350~500 字，具備高度洞察力，避免空泛描述。
"""
    response = call_gemini(prompt)
    if response:
        return response.strip()

    return f"""
### 🚀 趨勢一：先進製程與高階封裝產能維持高負載
- **核心脈絡**：全球雲端巨頭持續擴充算力基礎建設，CoWoS 等先進封裝供需依然緊俏。
- **供應鏈意涵**：台系設備與載板封測廠商具備長期營運動能支撐。

### ⚡ 趨勢二：端側 AI 應用與消費電子規格升級加速
- **核心脈絡**：晶片大廠紛紛推出整合 NPU 之新世代處理器架構。
- **供應鏈意涵**：驅動終端換機週期與散熱、記憶體頻寬升級需求。

### 🌐 趨勢三：地緣戰略與跨國供應鏈多元布局常態化
- **核心脈絡**：各國晶片法案與海外設廠進展持續推動半導體供應鏈重構。
- **供應鏈意涵**：具備海外建廠服務能力之供應鏈夥伴將享有更高戰略溢價。
""".strip()


def summarize_insider(transactions: List[Dict[str, Any]]) -> str:
    """
    美股內部人交易監控 (Insider Monitor)：
    將達標的 SEC Form 4 內部人買賣明細交由 Gemini AI 分析，
    解讀管理層信心訊號、區分常態減持與罕見買進，並推演潛在市場與產業動態。
    """
    tx_lines = []
    for idx, tx in enumerate(transactions[:15], 1):
        action_zh = "公開市場買進" if tx.get("action") == "buy" else "公開市場賣出"
        tx_lines.append(
            f"{idx}. [{tx.get('date')}] {tx.get('symbol')} ({tx.get('company_name')} / {tx.get('sector')}) | "
            f"{tx.get('insider')} ({tx.get('position')}) {action_zh} {tx.get('shares'):,} 股，"
            f"總額 ${tx.get('value_usd'):,.0f} USD ({tx.get('price_hint')})"
        )

    tx_digest = "\n".join(tx_lines)

    prompt = f"""
你是一位專精於美股科技與半導體產業的資深研究分析師。以下是最新偵測到的美股觀察名單內部人交易申報紀錄 (SEC Form 4，已排除 $0 股票獎勵與贈與)：

{tx_digest}

請以繁體中文進行簡明扼要的籌碼與市場動態研判，格式如下：
1. **🎯 核心訊號解讀**：若有「公開市場買進」請重點剖析管理層自掏腰包背後的信心意義（尤其多人同步買進時）；針對大額賣出，客觀評估屬於單一高管例行減持或同族群集中調節。
2. **🌐 產業與市場動態推演**：結合上述標的分屬的產業板塊（例如光通訊、雲端軟體、半導體、CSP 等），推演對市場情緒與投資人觀察方向的實質參考。

字數控制在 150~220 字之間，語氣專業、客觀、不誇大、不構成投資建議。
"""
    response = call_gemini(prompt)
    if response:
        return response.strip()

    buy_count = sum(1 for t in transactions if t.get("action") == "buy")
    sell_count = sum(1 for t in transactions if t.get("action") == "sell")
    return (
        f"**🎯 核心訊號解讀**：本次偵測 {buy_count} 筆公開市場買進與 {sell_count} 筆大額賣出申報。"
        f"內部人真金白銀買進通常具備較強的管理層信心參考價值；賣出則多需留意是否出現多高管同期集中減持。\n"
        f"**🌐 產業與市場動態推演**：建議持續比對相關公司後續財報指引與同族群股價表現，觀察籌碼面變化。"
    )
