"""多通道交易信号通知器（Telegram / Discord / 企业微信 / 通用 Webhook）。

飞书 Webhook 继续由 web.live 保持向后兼容，此处负责扩展通知渠道、事件级别过滤与持久化。
凭据仅保存在本地 web/.notify_cfg.json（已在 .gitignore），绝不回显明文。
"""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import re
import threading
import httpx

ROOT = Path(__file__).resolve().parent.parent
NOTIFY_FILE = ROOT / "web" / ".notify_cfg.json"

_LOG = logging.getLogger(__name__)
_lock = threading.RLock()

_DISCORD_URL = re.compile(r"https://(?:discord(?:app)?\.com)/api/webhooks/[A-Za-z0-9_/-]{10,240}")
_WECOM_URL = re.compile(r"https://qyapi\.weixin\.qq\.com/cgi-bin/webhook/send\?key=[A-Za-z0-9_-]{8,128}")
_HTTPS_URL = re.compile(r"https://[^\s]{8,512}")
_TG_TOKEN = re.compile(r"[0-9]{6,16}:[A-Za-z0-9_-]{20,80}")

EVENT_LEVELS = ("all", "fills_and_exits", "exits_only")


def _default_cfg() -> dict:
    return {
        "level": "all",  # all | fills_and_exits | exits_only
        "telegram_bot_token": os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
        "telegram_chat_id": os.environ.get("TELEGRAM_CHAT_ID", "").strip(),
        "discord_webhook_url": os.environ.get("DISCORD_WEBHOOK_URL", "").strip(),
        "wecom_webhook_url": os.environ.get("WECOM_WEBHOOK_URL", "").strip(),
        "custom_webhook_url": os.environ.get("CUSTOM_WEBHOOK_URL", "").strip(),
    }


def _load(path: Path | None = None) -> dict:
    p = path or NOTIFY_FILE
    cfg = _default_cfg()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for k in cfg:
                if k in raw and isinstance(raw[k], str):
                    cfg[k] = raw[k].strip()
    except (FileNotFoundError, OSError, json.JSONDecodeError):
        pass
    if cfg["level"] not in EVENT_LEVELS:
        cfg["level"] = "all"
    return cfg


def _save(cfg: dict, path: Path | None = None) -> None:
    p = path or NOTIFY_FILE
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)


def _mask(val: str) -> str:
    if not val:
        return ""
    if len(val) <= 10:
        return "****"
    return val[:4] + "****" + val[-4:]


def get_config(path: Path | None = None) -> dict:
    """返回脱敏后的通知配置，供前端设置页展示。"""
    with _lock:
        c = _load(path)
    return {
        "level": c["level"],
        "telegram_configured": bool(c["telegram_bot_token"] and c["telegram_chat_id"]),
        "telegram_chat_id": c["telegram_chat_id"],
        "telegram_token_mask": _mask(c["telegram_bot_token"]),
        "discord_configured": bool(c["discord_webhook_url"]),
        "wecom_configured": bool(c["wecom_webhook_url"]),
        "custom_configured": bool(c["custom_webhook_url"]),
    }


def set_config(body: dict, path: Path | None = None) -> dict:
    """校验并保存通知配置。空字符串表示清空对应渠道；未传的字段保持不变。"""
    if not isinstance(body, dict):
        return {"ok": False, "error": "通知配置格式错误"}
    with _lock:
        c = _load(path)
        if "level" in body:
            lvl = str(body["level"] or "").strip()
            if lvl not in EVENT_LEVELS:
                return {"ok": False, "error": "无效的通知级别"}
            c["level"] = lvl
        if "telegram_bot_token" in body:
            tok = str(body["telegram_bot_token"] or "").strip()
            if tok and not _TG_TOKEN.fullmatch(tok):
                return {"ok": False, "error": "Telegram Bot Token 格式无效"}
            c["telegram_bot_token"] = tok
        if "telegram_chat_id" in body:
            c["telegram_chat_id"] = str(body["telegram_chat_id"] or "").strip()
        if "discord_webhook_url" in body:
            url = str(body["discord_webhook_url"] or "").strip()
            if url and not _DISCORD_URL.fullmatch(url):
                return {"ok": False, "error": "请填写有效的 Discord HTTPS Webhook URL"}
            c["discord_webhook_url"] = url
        if "wecom_webhook_url" in body:
            url = str(body["wecom_webhook_url"] or "").strip()
            if url and not _WECOM_URL.fullmatch(url):
                return {"ok": False, "error": "请填写有效的企业微信机器人 Webhook URL"}
            c["wecom_webhook_url"] = url
        if "custom_webhook_url" in body:
            url = str(body["custom_webhook_url"] or "").strip()
            if url and not _HTTPS_URL.fullmatch(url):
                return {"ok": False, "error": "通用 Webhook 必须为 HTTPS URL"}
            c["custom_webhook_url"] = url
        _save(c, path)
    return {"ok": True, "notify": get_config(path)}


def should_send(event_kind: str, path: Path | None = None) -> bool:
    """按事件级别过滤通知：order / modify / fill / half_exit / exit。"""
    with _lock:
        level = _load(path)["level"]
    if level == "all":
        return True
    if level == "fills_and_exits":
        return event_kind in ("fill", "half_exit", "exit")
    if level == "exits_only":
        return event_kind in ("half_exit", "exit")
    return True


def _post_json(url: str, payload: dict) -> tuple[bool, str]:
    try:
        r = httpx.post(url, json=payload, timeout=8, follow_redirects=False)
        if 200 <= r.status_code < 300:
            return True, "ok"
        return False, f"HTTP {r.status_code}"
    except httpx.HTTPError as exc:
        return False, type(exc).__name__


def dispatch(text: str, *, event_kind: str = "order",
             path: Path | None = None, ignore_level: bool = False) -> dict[str, dict]:
    """向所有已配置的扩展通道广播消息，返回各通道发送结果。"""
    if not text:
        return {}
    if not ignore_level and not should_send(event_kind, path):
        return {}
    with _lock:
        c = _load(path)
    results: dict[str, dict] = {}
    if c["telegram_bot_token"] and c["telegram_chat_id"]:
        url = f"https://api.telegram.org/bot{c['telegram_bot_token']}/sendMessage"
        ok, detail = _post_json(url, {
            "chat_id": c["telegram_chat_id"],
            "text": text,
            "disable_web_page_preview": True,
        })
        results["telegram"] = {"ok": ok, "detail": detail}
    if c["discord_webhook_url"]:
        ok, detail = _post_json(c["discord_webhook_url"], {"content": text[:1950]})
        results["discord"] = {"ok": ok, "detail": detail}
    if c["wecom_webhook_url"]:
        ok, detail = _post_json(c["wecom_webhook_url"], {
            "msgtype": "text",
            "text": {"content": text[:2000]},
        })
        results["wecom"] = {"ok": ok, "detail": detail}
    if c["custom_webhook_url"]:
        ok, detail = _post_json(c["custom_webhook_url"], {
            "source": "Self-Evolving_Trader",
            "event": event_kind,
            "text": text,
        })
        results["custom"] = {"ok": ok, "detail": detail}
    for ch, res in results.items():
        if not res["ok"]:
            _LOG.warning("通知通道 %s 发送失败：%s", ch, res["detail"])
    return results


def test_all(path: Path | None = None) -> dict:
    """向所有已配置的扩展通知渠道发送测试消息。"""
    msg = "【通知测试】Self-Evolving Trader 多通道测试消息。此消息不是交易信号。"
    res = dispatch(msg, event_kind="test", path=path, ignore_level=True)
    if not res:
        return {"ok": False, "error": "尚未配置任何扩展通知渠道（Telegram / Discord / 企业微信 / 通用 Webhook）", "channels": {}}
    all_ok = all(v["ok"] for v in res.values())
    return {"ok": all_ok, "channels": res}
