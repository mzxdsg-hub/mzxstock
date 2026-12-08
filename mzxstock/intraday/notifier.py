"""Pluggable Webhook alert notifier (Feishu / DingTalk / WeCom / Generic JSON)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import threading
from typing import Literal, Optional

from pydantic import BaseModel, Field
import requests


class WebhookConfig(BaseModel):
    enabled: bool = False
    provider: Literal["feishu", "dingtalk", "wecom", "generic"] = "feishu"
    url: str = Field(default="", max_length=512)
    min_color: Literal["RED", "YELLOW", "GREEN"] = "YELLOW"


_COLOR_PRIORITY = {"RED": 3, "YELLOW": 2, "GREEN": 1}
_COLOR_LABEL = {
    "RED": "🔴 红色最佳买点 (0轴)",
    "YELLOW": "🟡 黄色次佳买点 (1-3%)",
    "GREEN": "🟢 绿色基准买点 (3-5%)",
}


class WebhookNotifier:
    """Persists Webhook config and dispatches non-blocking alert notifications."""

    def __init__(self, config_path: Path) -> None:
        self.config_path = config_path
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._config = self._load_config()

    def _load_config(self) -> WebhookConfig:
        if self.config_path.exists():
            try:
                raw = json.loads(self.config_path.read_text(encoding="utf-8"))
                return WebhookConfig(**raw)
            except Exception:
                pass
        env_url = os.getenv("MZXSTOCK_WEBHOOK_URL", "").strip()
        if env_url:
            return WebhookConfig(enabled=True, url=env_url)
        return WebhookConfig()

    def get_config(self) -> WebhookConfig:
        with self._lock:
            return self._config.model_copy()

    def save_config(self, cfg: WebhookConfig) -> WebhookConfig:
        url = cfg.url.strip()
        if url and not url.startswith(("https://", "http://")):
            raise ValueError("Webhook URL 必须以 https:// 或 http:// 开头")
        clean = cfg.model_copy(update={"url": url})
        with self._lock:
            self._config = clean
            try:
                self.config_path.write_text(
                    json.dumps(clean.model_dump(), ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            except Exception:
                pass
        return clean

    @staticmethod
    def _build_payload(provider: str, title: str, text: str, raw_data: dict) -> dict:
        if provider == "feishu":
            return {
                "msg_type": "text",
                "content": {"text": f"{title}\n{text}"},
            }
        if provider == "dingtalk":
            return {
                "msgtype": "markdown",
                "markdown": {"title": title, "text": f"### {title}\n{text}"},
            }
        if provider == "wecom":
            return {
                "msgtype": "markdown",
                "markdown": {"content": f"**{title}**\n{text}"},
            }
        return {"title": title, "text": text, "data": raw_data}

    def send_signal_async(self, signal: dict) -> None:
        cfg = self.get_config()
        if not cfg.enabled or not cfg.url:
            return
        sig_color = str(signal.get("color") or "GREEN")
        if _COLOR_PRIORITY.get(sig_color, 1) < _COLOR_PRIORITY.get(cfg.min_color, 2):
            return

        title = f"[mzxstock] {_COLOR_LABEL.get(sig_color, sig_color)} · {signal.get('name')}({signal.get('symbol')})"
        surge_txt = "⚡ 伴随资金猛拉" if signal.get("has_surge") else "常规触发"
        risk_labels = [f.get("label", "") for f in (signal.get("risk_flags") or []) if f.get("label")]
        risk_txt = " / ".join(risk_labels) if risk_labels else "风控通过"
        text = (
            f"时间：{signal.get('trigger_time', '')} | 现价：{signal.get('trigger_price', 0):.2f} "
            f"({signal.get('pct_chg', 0):+.2f}%)\n"
            f"战法：{signal.get('strategy_name', '① 龙头首阴')} ({signal.get('tier_label', '')}) | {surge_txt}\n"
            f"股/金象限：{signal.get('quadrant', '--')} | X3风控：{risk_txt}"
        )
        payload = self._build_payload(cfg.provider, title, text, signal)

        def _post() -> None:
            try:
                requests.post(cfg.url, json=payload, timeout=5)
            except Exception:
                pass

        threading.Thread(target=_post, name="mzxstock-webhook", daemon=True).start()

    def send_test(self, cfg_override: Optional[WebhookConfig] = None) -> dict:
        cfg = cfg_override or self.get_config()
        if not cfg.url.strip():
            return {"ok": False, "detail": "请先填写 Webhook 地址"}
        if not cfg.url.strip().startswith(("https://", "http://")):
            return {"ok": False, "detail": "Webhook URL 必须以 https:// 或 http:// 开头"}
        title = "[mzxstock] Webhook 推送连通性测试"
        text = "策略中枢 (v2) 三色买点推送通道已就绪（红/黄/绿分级提醒 + 资金猛拉标注）。"
        payload = self._build_payload(cfg.provider, title, text, {"test": True})
        try:
            r = requests.post(cfg.url.strip(), json=payload, timeout=6)
            return {
                "ok": 200 <= r.status_code < 300,
                "status_code": r.status_code,
                "detail": "测试推送已发送成功" if 200 <= r.status_code < 300 else f"远端返回 HTTP {r.status_code}",
            }
        except Exception as exc:
            return {"ok": False, "detail": f"推送失败：{exc}"}
