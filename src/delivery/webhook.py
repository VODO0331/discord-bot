"""
Discord Webhook 派發模組 (src/delivery/webhook.py)
負責將生成的 Embed 字典（可選附帶視覺圖卡附件）分流發送至指定頻道，
並實作指數退避重試機制與 HTTP 200/204 狀態碼驗證。
"""

import json
import logging
import time
from typing import Any, Dict, Optional
import requests
from src.config import config

logger = logging.getLogger(__name__)


def _detect_image_mime(image_bytes: bytes, filename: str) -> str:
    """
    優先透過圖片檔案魔數 (magic bytes) 判斷實際 MIME 類型，
    若無法辨識則依副檔名推斷，確保 Discord 附件標頭正確無誤。
    """
    if image_bytes[:2] == b"\xff\xd8":
        return "image/jpeg"
    if image_bytes[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if len(image_bytes) >= 12 and image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP":
        return "image/webp"

    lower = filename.lower()
    if lower.endswith((".jpg", ".jpeg")):
        return "image/jpeg"
    if lower.endswith(".webp"):
        return "image/webp"
    return "image/png"


def get_webhook_url_for_mode(mode: str) -> str:
    """根據模式決定發送的頻道 Webhook URL"""
    if mode == "insider":
        return config.discord_webhook_insider_url or config.discord_webhook_alert_url
    elif mode == "alert":
        return config.discord_webhook_alert_url
    else:
        # morning, wrap, weekly 皆派發至每日頻道 (Daily Channel)
        return config.discord_webhook_daily_url


def dispatch_webhook(
    payload: Dict[str, Any],
    mode: str,
    max_retries: int = 3,
    image_bytes: Optional[bytes] = None,
    image_filename: str = "daily_card.png",
) -> bool:
    """
    發送 Webhook 請求至 Discord。
    - 當 image_bytes 為 None 時，使用原本純 JSON POST（完全相容 alert / weekly / insider）。
    - 當提供 image_bytes 時，使用 Discord 標準 multipart/form-data 夾帶 payload_json 與 files[0] 圖片；
      當 Embed 內不引用 attachment:// 時，Discord 會原生將 files[0] 以完整寬度獨立大圖附檔呈現於 Embed 正下方，
      避免被壓縮在 Embed 窄框內。
    若回傳狀態碼為 200 或 204 視為成功；遇到連線異常或 5xx / 429 錯誤時進行指數退避重試。
    """
    webhook_url = get_webhook_url_for_mode(mode)
    if not webhook_url:
        env_var_name = "DISCORD_WEBHOOK_ALERT_URL" if mode in ("alert", "insider") else "DISCORD_WEBHOOK_DAILY_URL"
        logger.error(
            f"❌ 模式 [{mode}] 缺少對應的 Discord Webhook URL！\n"
            f"請確認 GitHub Repository Settings -> Secrets 中是否已正確設定 '{env_var_name}'。"
        )
        return False

    # 遮蔽部分字串，僅用於確認 URL 是否正確載入
    masked_url = webhook_url[:35] + "..." if len(webhook_url) > 35 else webhook_url
    has_image = bool(image_bytes)
    if has_image:
        logger.info(
            f"準備發送圖卡 Webhook 至: {masked_url} (模式: {mode}, 附件: {image_filename}, 大小: {len(image_bytes) / 1024:.1f} KB)"
        )
    else:
        logger.info(f"準備發送 Webhook 至: {masked_url} (模式: {mode})")

    backoff_delay = 1.0
    mime_type = _detect_image_mime(image_bytes, image_filename) if has_image and image_bytes else "image/png"

    for attempt in range(1, max_retries + 1):
        try:
            logger.info(f"正在發送 Webhook (模式: {mode}, 第 {attempt}/{max_retries} 次嘗試)...")
            if has_image:
                # Discord Webhook 標準 multipart/form-data 上傳（不可手動指定 Content-Type，交由 requests 自動帶 boundary）
                # 每次重試直接傳遞 bytes，避免 stream 指標耗盡導致重試上傳空檔
                files = {
                    "payload_json": (None, json.dumps(payload, ensure_ascii=False), "application/json"),
                    "files[0]": (image_filename, image_bytes, mime_type),
                }
                response = requests.post(
                    webhook_url,
                    files=files,
                    timeout=30,
                )
            else:
                response = requests.post(
                    webhook_url,
                    data=json.dumps(payload),
                    headers={"Content-Type": "application/json"},
                    timeout=15,
                )

            # Discord Webhook 成功建立通常回傳 204 No Content (夾帶附件時常回傳 200 OK)
            if response.status_code in [200, 204]:
                logger.info(f"✅ Webhook 訊息派發成功！(HTTP {response.status_code})")
                return True
            elif response.status_code == 429:
                # 觸發 Discord 速率限制，讀取建議等待秒數
                try:
                    retry_after = response.json().get("retry_after", backoff_delay)
                except Exception:
                    retry_after = backoff_delay
                logger.warning(f"遭遇 Discord Rate Limit (429)，等待 {retry_after} 秒後重試...")
                time.sleep(float(retry_after))
            else:
                logger.error(f"❌ Webhook 發送失敗！HTTP 狀態碼: {response.status_code}, Discord 回應: {response.text}")
                time.sleep(backoff_delay)
                backoff_delay *= 2.0
        except Exception as e:
            logger.warning(f"發送 Webhook 遭遇異常: {e}，等待 {backoff_delay} 秒後重試...")
            time.sleep(backoff_delay)
            backoff_delay *= 2.0

    logger.error(f"達到最大重試次數 ({max_retries})，Webhook 派發失敗")
    return False
