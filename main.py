#!/usr/bin/env python3
"""
Discord 市場與產業資訊自動推播系統主入口 (main.py)
支援 CLI 模式切換與本機 --dry-run 偵錯。
"""

import argparse
import json
import logging
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from src.config import config
from src.data_sources.extractor import extract_article_content
from src.data_sources.insider import fetch_insider_transactions
from src.data_sources.market import (
    get_morning_market_data,
    get_wrap_market_data,
    is_tw_market_holiday,
)
from src.data_sources.rss import fetch_all_rss_articles
from src.db import (
    get_recent_articles,
    get_url_hash,
    is_article_processed,
    prune_old_records,
    record_article,
)
from src.delivery.webhook import dispatch_webhook
from src.pipeline.filter import deduplicate_batch_articles, stage_one_filter
from src.pipeline.formatter import (
    format_alert_embed,
    format_insider_embed,
    format_morning_embed,
    format_weekly_embed,
    format_wrap_embed,
    is_morning_panic,
    is_wrap_panic,
)
from src.pipeline.summarizer import (
    summarize_alert,
    summarize_insider,
    summarize_morning,
    summarize_weekly,
    summarize_wrap,
)

# 設定日誌格式
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("main")


def _detect_image_ext(image_bytes: bytes) -> str:
    """依圖片檔頭判斷正確副檔名，確保 Discord attachment 名稱與圖片格式一致"""
    if image_bytes[:2] == b"\xff\xd8":
        return "jpg"
    if len(image_bytes) >= 12 and image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP":
        return "webp"
    return "png"


def handle_alert_mode(dry_run: bool = False):
    """處理突發快訊模式 (Breaking Alert)"""
    logger.info(">>> 啟動模式: 突發快訊掃描 (alert) <<<")

    # 1. 抓取 RSS 來源最新文章
    raw_articles = fetch_all_rss_articles(max_per_feed=10)
    if not raw_articles:
        logger.info("未抓取到任何 RSS 新聞，結束流程")
        return

    # 2. 第一階段規則過濾（零 Token 消耗）
    matched_candidates: List[Dict[str, Any]] = []
    for art in raw_articles:
        passed, tags = stage_one_filter(art)
        if passed:
            art["matched_tags"] = tags
            matched_candidates.append(art)

    logger.info(f"第一階段過濾完成，共有 {len(matched_candidates)} 篇候選文章命中規則")
    if not matched_candidates:
        logger.info("無任何文章命中重大實體與事件關鍵字，略過後續處理")
        return

    # 3. 批次內標題去重
    deduped_candidates = deduplicate_batch_articles(matched_candidates)

    # 4. 逐篇比對 Supabase 資料庫 URL 去重，並進行 AI 提煉
    alerts_dispatched = 0
    for article in deduped_candidates:
        url = article["link"]
        url_hash = get_url_hash(url)

        # 比對資料庫去重
        if not dry_run and is_article_processed(url_hash):
            logger.info(f"文章已推播過，略過: {article['title'][:30]}")
            continue

        # 5. 抓取正文內文（具備降級機制）
        full_content = extract_article_content(article)

        # 6. Gemini Flash 提煉與評分
        summary_result = summarize_alert(article["title"], full_content)
        score = summary_result.get("significance_score", 0)
        logger.info(f"文章評估完成: [{article['title'][:25]}] -> 震撼度: {score}/5")

        # 7. 門檻過濾 (>= alert_min_score)
        if score < config.alert_min_score:
            logger.info(f"震撼度評分未達門檻 ({score} < {config.alert_min_score})，不予推播")
            continue

        # 8. 卡片排版
        payload = format_alert_embed(article, summary_result, article.get("matched_tags", []))

        if dry_run:
            print("\n" + "=" * 30 + " [DRY-RUN ALERT EMBED PAYLOAD] " + "=" * 30)
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            print("=" * 80 + "\n")
        else:
            # 9. 發送 Webhook
            success = dispatch_webhook(payload, mode="alert")
            if success:
                article_record = {
                    "url_hash": url_hash,
                    "title": article["title"],
                    "source": article["source"],
                    "published_at": article.get("published_at"),
                    "category": article.get("category", "alert"),
                    "summary_markdown": summary_result.get("core_event", ""),
                }
                record_article(article_record)
                alerts_dispatched += 1

    logger.info(f"突發快訊處理完成，共發送/產出 {alerts_dispatched} 則快訊")


def handle_morning_mode(dry_run: bool = False, force: bool = False):
    """處理開盤晨報模式 (Morning Brief)"""
    logger.info(">>> 啟動模式: 開盤晨報 (morning) <<<")

    import datetime
    tw_tz = datetime.timezone(datetime.timedelta(hours=8))
    tw_now = datetime.datetime.now(tw_tz)
    today_str = tw_now.strftime("%Y-%m-%d")

    # 檢查台股休市日（週末與國定假日／春節連假自動略過，不呼叫行情、不消耗 AI Token、不推播）
    if not force and not dry_run and getattr(config, "skip_tw_holidays", True):
        is_holiday, reason = is_tw_market_holiday(tw_now.date())
        if is_holiday:
            logger.info(
                f"📅 今日 ({today_str}，{reason}) 為台股休市日，自動略過發送。(手動觸發可加 --force)"
            )
            return

    # 建立一個虛擬的 url_hash 作為當日晨報的發送紀錄
    daily_hash = get_url_hash(f"MORNING_BRIEF_{today_str}")

    if not dry_run and not force and is_article_processed(daily_hash):
        logger.info(f"✅ 今日 ({today_str}) 的開盤晨報已發送過，跳過備援執行。")
        return

    # 檢查時效：若非強制執行且非 dry-run，檢查是否已嚴重逾時（超過台灣時間 09:30）
    if not force and not dry_run and (tw_now.hour > 9 or (tw_now.hour == 9 and tw_now.minute > 30)):
        logger.warning(
            f"⚠️ 開盤晨報執行時間已逾期 (當前台灣時間: {tw_now.strftime('%H:%M:%S')})，"
            f"判定為 GitHub 排程排隊過久，自動略過發送以避免盤中干擾。(手動觸發可加 --force)"
        )
        return

    # 1. 抓取行情數據
    market_data = get_morning_market_data()

    # 2. 抓取最新精選焦點新聞
    raw_articles = fetch_all_rss_articles(max_per_feed=5)
    # 取前 5 則去重後的焦點新聞
    top_articles = deduplicate_batch_articles(raw_articles)[:5]

    # 3. AI 晨報重點提煉
    ai_summary = summarize_morning(market_data, top_articles)

    # 4. 判斷是否進入國喪避難模式，並依設定生成 Nano Banana 視覺圖卡
    is_panic = is_morning_panic(market_data)
    card_bytes: Optional[bytes] = None
    image_filename: Optional[str] = None
    if config.daily_card_enabled:
        try:
            from src.pipeline.card_generator import generate_morning_card

            logger.info(f"正在生成開盤晨報視覺圖卡 (panic_mode={is_panic})...")
            card_bytes = generate_morning_card(market_data, ai_summary, is_panic=is_panic)
            if card_bytes:
                ext = _detect_image_ext(card_bytes)
                image_filename = f"morning_card.{ext}"
                logger.info(f"✅ 開盤晨報視覺圖卡生成成功 (檔名: {image_filename}, 大小: {len(card_bytes) / 1024:.1f} KB)")
            else:
                logger.warning("⚠️ 開盤晨報視覺圖卡生成未回傳影像，將自動降級為完整文字模式")
        except Exception as e:
            logger.warning(f"⚠️ 開盤晨報視覺圖卡生成發生異常 ({e})，將自動降級為完整文字模式")
            card_bytes = None
            image_filename = None

    # 5. 卡片排版（若成功產出圖卡且啟用極簡模式，僅保留精簡重點並由下方獨立大圖附檔呈現行情）
    payload = format_morning_embed(market_data, ai_summary, image_filename=image_filename)

    if dry_run:
        if card_bytes:
            ext = _detect_image_ext(card_bytes)
            dry_run_img_path = Path(f"/tmp/dry_run_morning_card.{ext}")
            dry_run_img_path.write_bytes(card_bytes)
            logger.info(f"🖼️ [DRY-RUN] 開盤晨報視覺圖卡已輸出至: {dry_run_img_path} ({len(card_bytes) / 1024:.1f} KB)")
            print(f"\n[DRY-RUN MORNING CARD SAVED] {dry_run_img_path} ({len(card_bytes)} bytes)")
        elif config.daily_card_enabled:
            print("\n[DRY-RUN MORNING CARD] 未產出圖卡，已自動降級為完整文字 Embed")
        print("\n" + "=" * 30 + " [DRY-RUN MORNING EMBED PAYLOAD] " + "=" * 30)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        print("=" * 80 + "\n")
    else:
        success = dispatch_webhook(
            payload,
            mode="morning",
            image_bytes=card_bytes,
            image_filename=image_filename or "morning_card.png",
        )
        if not success:
            logger.error("開盤晨報派發失敗！請檢查 Webhook 設定。")
            sys.exit(1)
        else:
            record_article({
                "url_hash": daily_hash,
                "title": f"開盤晨報 {today_str}",
                "source": "system",
                "category": "morning"
            })

    logger.info("開盤晨報處理完成")


def handle_wrap_mode(dry_run: bool = False, force: bool = False):
    """處理盤後綜述模式 (Market Wrap)"""
    logger.info(">>> 啟動模式: 盤後綜述 (wrap) <<<")

    import datetime
    tw_tz = datetime.timezone(datetime.timedelta(hours=8))
    tw_now = datetime.datetime.now(tw_tz)
    today_str = tw_now.strftime("%Y-%m-%d")

    # 檢查台股休市日（週末與國定假日／春節連假自動略過，不呼叫行情、不消耗 AI Token、不推播）
    if not force and not dry_run and getattr(config, "skip_tw_holidays", True):
        is_holiday, reason = is_tw_market_holiday(tw_now.date())
        if is_holiday:
            logger.info(
                f"📅 今日 ({today_str}，{reason}) 為台股休市日，自動略過發送。(手動觸發可加 --force)"
            )
            return

    daily_hash = get_url_hash(f"MARKET_WRAP_{today_str}")

    # 檢查時效：若非強制執行且非 dry-run，檢查是否在合理的盤後時段內 (台灣時間 14:30 ~ 21:30)
    # 避免因 GitHub Actions 嚴重排隊延遲至深夜或隔日凌晨，造成日期誤判並搶先占用隔日額度
    current_time_minutes = tw_now.hour * 60 + tw_now.minute
    start_allowed = 14 * 60 + 30  # 14:30
    end_allowed = 21 * 60 + 30    # 21:30
    if not force and not dry_run and not (start_allowed <= current_time_minutes <= end_allowed):
        logger.warning(
            f"⚠️ 盤後綜述執行時間非允許時段 (當前台灣時間: {tw_now.strftime('%H:%M:%S')})，"
            f"允許發送時段為 14:30 ~ 21:30。判定為排隊延遲過久或跨日，自動略過發送以防干擾與污染隔日額度。(手動觸發可加 --force)"
        )
        return

    if not dry_run and not force and is_article_processed(daily_hash):
        logger.info(f"✅ 今日 ({today_str}) 的盤後綜述已發送過，跳過備援執行。")
        return

    # 1. 抓取台股行情與焦點股票
    market_data = get_wrap_market_data()

    # 2. 抓取今日焦點新聞
    raw_articles = fetch_all_rss_articles(max_per_feed=5)
    top_articles = deduplicate_batch_articles(raw_articles)[:5]

    # 3. AI 盤後與晚間前瞻提煉
    ai_summary = summarize_wrap(market_data, top_articles)

    # 4. 判斷是否進入國喪避難模式，並依設定生成 Nano Banana 視覺圖卡
    is_panic = is_wrap_panic(market_data)
    card_bytes: Optional[bytes] = None
    image_filename: Optional[str] = None
    if config.daily_card_enabled:
        try:
            from src.pipeline.card_generator import generate_wrap_card

            logger.info(f"正在生成盤後綜述視覺圖卡 (panic_mode={is_panic})...")
            card_bytes = generate_wrap_card(market_data, ai_summary, is_panic=is_panic)
            if card_bytes:
                ext = _detect_image_ext(card_bytes)
                image_filename = f"wrap_card.{ext}"
                logger.info(f"✅ 盤後綜述視覺圖卡生成成功 (檔名: {image_filename}, 大小: {len(card_bytes) / 1024:.1f} KB)")
            else:
                logger.warning("⚠️ 盤後綜述視覺圖卡生成未回傳影像，將自動降級為完整文字模式")
        except Exception as e:
            logger.warning(f"⚠️ 盤後綜述視覺圖卡生成發生異常 ({e})，將自動降級為完整文字模式")
            card_bytes = None
            image_filename = None

    # 5. 卡片排版（若成功產出圖卡且啟用極簡模式，僅保留精簡重點並由下方獨立大圖附檔呈現行情）
    payload = format_wrap_embed(market_data, ai_summary, image_filename=image_filename)

    if dry_run:
        if card_bytes:
            ext = _detect_image_ext(card_bytes)
            dry_run_img_path = Path(f"/tmp/dry_run_wrap_card.{ext}")
            dry_run_img_path.write_bytes(card_bytes)
            logger.info(f"🖼️ [DRY-RUN] 盤後綜述視覺圖卡已輸出至: {dry_run_img_path} ({len(card_bytes) / 1024:.1f} KB)")
            print(f"\n[DRY-RUN WRAP CARD SAVED] {dry_run_img_path} ({len(card_bytes)} bytes)")
        elif config.daily_card_enabled:
            print("\n[DRY-RUN WRAP CARD] 未產出圖卡，已自動降級為完整文字 Embed")
        print("\n" + "=" * 30 + " [DRY-RUN WRAP EMBED PAYLOAD] " + "=" * 30)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        print("=" * 80 + "\n")
    else:
        success = dispatch_webhook(
            payload,
            mode="wrap",
            image_bytes=card_bytes,
            image_filename=image_filename or "wrap_card.png",
        )
        if not success:
            logger.error("盤後綜述派發失敗！請檢查 Webhook 設定。")
            sys.exit(1)
        else:
            record_article({
                "url_hash": daily_hash,
                "title": f"盤後綜述 {today_str}",
                "source": "system",
                "category": "wrap"
            })

    logger.info("盤後綜述處理完成")


def handle_weekly_mode(dry_run: bool = False):
    """處理週末產業週報模式 (Weekly Deep-dive)"""
    logger.info(">>> 啟動模式: 週末產業週報 (weekly) <<<")

    # 1. 自 Supabase 撈取過去 7 天記錄
    recent_articles = get_recent_articles(days=7)
    
    # 若資料庫無記錄或記錄少於 3 篇，補充即時 RSS 產業焦點新聞確保素材充分
    if len(recent_articles) < 3:
        logger.info(f"資料庫近 7 天紀錄不足 ({len(recent_articles)} 篇)，補充即時焦點 RSS 文章作為素材")
        rss_articles = fetch_all_rss_articles(max_per_feed=5)
        for a in rss_articles:
            if not any(r.get("title") == a.get("title") for r in recent_articles):
                recent_articles.append({
                    "title": a["title"],
                    "source": a["source"],
                    "summary_markdown": a["summary"][:120],
                    "link": a["link"],
                })

    # 2. AI 跨事件宏觀歸納提煉
    ai_summary = summarize_weekly(recent_articles)

    # 3. 卡片排版
    payload = format_weekly_embed(ai_summary, recent_articles)

    if dry_run:
        print("\n" + "=" * 30 + " [DRY-RUN WEEKLY EMBED PAYLOAD] " + "=" * 30)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        print("=" * 80 + "\n")
    else:
        success = dispatch_webhook(payload, mode="weekly")
        if not success:
            logger.error("週末產業週報派發失敗！請檢查 Webhook 設定。")
            sys.exit(1)
        # 清理 30 天以前的過期記錄
        prune_old_records(days=30)

    logger.info("週末產業週報處理完成")


def handle_insider_mode(dry_run: bool = False, force: bool = False):
    """處理美股內部人交易監控模式 (Insider Monitor)"""
    logger.info(">>> 啟動模式: 美股內部人交易監控 (insider) <<<")

    if not config.insider_enabled and not force:
        logger.info("內部人交易監控已停用，結束流程")
        return

    # 1. 抓取近 N 天內達標的公開市場買賣交易
    transactions = fetch_insider_transactions()
    if not transactions:
        logger.info("近期無符合金額門檻之美股內部人交易申報，結束流程")
        return

    # 2. 透過 Supabase 去重，僅保留尚未推播過的新申報紀錄
    new_transactions: List[Dict[str, Any]] = []
    for tx in transactions:
        tx_key = f"INSIDER_{tx['symbol']}_{tx['date']}_{tx['insider']}_{tx['shares']}_{tx['action']}"
        tx_hash = get_url_hash(tx_key)
        if not dry_run and not force and is_article_processed(tx_hash):
            continue
        tx["_hash"] = tx_hash
        new_transactions.append(tx)

    if not new_transactions:
        logger.info("所有達標之內部人交易皆已推播過，無新申報紀錄")
        return

    # 3. AI 籌碼與市場動態分析
    ai_summary = summarize_insider(new_transactions)

    # 4. 卡片排版
    payload = format_insider_embed(new_transactions, ai_summary)

    if dry_run:
        print("\n" + "=" * 30 + " [DRY-RUN INSIDER EMBED PAYLOAD] " + "=" * 30)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        print("=" * 80 + "\n")
    else:
        success = dispatch_webhook(payload, mode="insider")
        if not success:
            logger.error("美股內部人交易監控派發失敗！請檢查 Webhook 設定。")
            sys.exit(1)
        for tx in new_transactions:
            record_article({
                "url_hash": tx["_hash"],
                "title": f"{tx['symbol']} {tx['insider']} {tx['action']} {tx['shares']}股",
                "source": "sec_form4",
                "category": "insider",
            })

    logger.info(f"美股內部人交易監控處理完成，共推播 {len(new_transactions)} 筆新申報")


def main():
    parser = argparse.ArgumentParser(
        description="Discord 市場與產業資訊自動推播系統",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--mode",
        type=str,
        required=True,
        choices=["alert", "morning", "wrap", "weekly", "insider"],
        help="執行模式: alert (突發快訊), morning (開盤晨報), wrap (盤後綜述), weekly (週末週報), insider (美股內部人交易監控)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="偵錯旗標: 執行完整流程，但跳過 Webhook 發送與 Supabase 寫入，直接將 Embed JSON 印出於終端機",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="強制執行旗標: 跳過時間或時段防呆限制，立即強制發送",
    )

    args = parser.parse_args()

    if args.dry_run:
        logger.info("【注意】已啟用 --dry-run 模式：將跳過 Discord POST 與 Supabase 寫入")

    if args.mode == "alert":
        handle_alert_mode(dry_run=args.dry_run)
    elif args.mode == "morning":
        handle_morning_mode(dry_run=args.dry_run, force=args.force)
    elif args.mode == "wrap":
        handle_wrap_mode(dry_run=args.dry_run, force=args.force)
    elif args.mode == "weekly":
        handle_weekly_mode(dry_run=args.dry_run)
    elif args.mode == "insider":
        handle_insider_mode(dry_run=args.dry_run, force=args.force)
    else:
        logger.error(f"未知模式: {args.mode}")
        sys.exit(1)


if __name__ == "__main__":
    main()
