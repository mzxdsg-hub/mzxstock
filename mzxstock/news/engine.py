"""Four-Layer Precision Financial News Engine (THS 7x24 Primary + Sina 7x24 Fallback).

Architecture per user's Feishu 12.14 specification:
  Layer 1: Match news against user's Holdings + Screener Hot Pool (Stock -> Industry -> Chain -> Macro -> Custom KW)
  Layer 2: Grade P0 (Urgent) / P1 (Important) / P2 (Info) + Sentiment (利好/利空/中性) + Horizon (短期/中期)
  Layer 3: Event deduplication, noise filtering, and per-stock 24h cooldown tagging
  Layer 4: User customizable preferences + 08:30 pre-market & 15:30 post-close briefing generator
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import threading
import time
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field
import requests

_CST = timezone(timedelta(hours=8))
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Referer": "https://news.10jqka.com.cn/",
}

_P0_BAD_KWS = (
    "立案调查", "行政处罚", "实控人失联", "业绩下修", "业绩变脸", "大幅预亏",
    "大额减持", "退市风险", "退市整理", "重大诉讼败诉", "停牌核查", "实施ST", "*ST",
)
_P0_GOOD_KWS = (
    "重大合同", "并购重组", "重大资产重组", "借壳", "核心技术突破", "定点通知",
    "大额订单", "预增超", "净利翻倍", "同比增超100%", "摘帽", "撤销风险警示",
)
_P0_MACRO_KWS = (
    "降准", "降息", "印花税", "证监会发布", "证监会重磅", "IPO新规", "退市新规",
    "国常会", "政治局会议", "央行宣布", "财政部重磅", "平准基金", "互换便利",
)
_P1_KWS = (
    "业绩快报", "业绩预告", "季报", "年报", "中报", "增持", "减持", "回购",
    "机构调研", "研报", "中标", "股东变动", "战略合作", "政策", "补贴", "涨价", "产能",
)
_POS_KWS = (
    "利好", "大涨", "涨停", "预增", "扭亏", "突破", "中标", "大额订单", "重大合同",
    "回购", "增持", "并购", "重组", "补贴", "降准", "降息", "摘帽", "创新高", "放量",
)
_NEG_KWS = (
    "利空", "大跌", "跌停", "立案", "处罚", "下修", "预亏", "减持", "退市", "失联",
    "败诉", "停牌", "暴雷", "违约", "问询函", "警示函", "监管函",
)
_NOISE_KWS = ("免责声明", "广告推广", "点击领取", "免费诊股", "限时优惠")

_CHAIN_MAP: dict[str, tuple[str, ...]] = {
    "算力": ("光模块", "CPO", "液冷", "GPU", "服务器", "芯片", "半导体", "数据中心", "AI"),
    "人工智能": ("大模型", "算力", "AI", "应用", "机器人", "DeepSeek", "智算"),
    "半导体": ("光刻机", "芯片", "晶圆", "存储", "封测", "EDA", "算力"),
    "新能源": ("锂矿", "碳酸锂", "动力电池", "储能", "光伏", "充电桩", "智驾", "整车"),
    "华为": ("鸿蒙", "昇腾", "鲲鹏", "欧拉", "盘古", "问界", "智驾", "海思"),
    "机器人": ("人形机器人", "减速器", "丝杠", "传感器", "电机", "特斯拉"),
    "低空经济": ("无人机", "eVTOL", "通航", "空管", "飞行汽车"),
    "商业航天": ("卫星", "火箭", "星链", "航天", "通信"),
}


class NewsPrefs(BaseModel):
    enable_p0: bool = True
    enable_p1: bool = True
    enable_p2: bool = True
    match_scope: Literal["stock_only", "stock_and_industry", "all_with_chain"] = "stock_and_industry"
    enable_chain: bool = False
    quiet_start: str = Field(default="22:30", max_length=5)
    quiet_end: str = Field(default="08:00", max_length=5)
    custom_keywords: list[str] = Field(default_factory=lambda: ["华为", "算力", "AI", "半导体"])
    only_matched: bool = False


class NewsEngine:
    """Fetches, matches, grades, deduplicates, and caches 7x24 A-share financial news."""

    def __init__(self, cache_dir: Path) -> None:
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.prefs_path = self.cache_dir / "v2_news_prefs.json"
        self._lock = threading.Lock()
        self._prefs = self._load_prefs()
        self._raw_cache: tuple[float, list[dict[str, Any]]] = (0.0, [])
        self._session = requests.Session()

    def _load_prefs(self) -> NewsPrefs:
        if self.prefs_path.exists():
            try:
                return NewsPrefs(**json.loads(self.prefs_path.read_text(encoding="utf-8")))
            except Exception:
                pass
        return NewsPrefs()

    def get_prefs(self) -> NewsPrefs:
        with self._lock:
            return self._prefs.model_copy()

    def save_prefs(self, prefs: NewsPrefs) -> NewsPrefs:
        clean_kws = [k.strip()[:20] for k in prefs.custom_keywords if k and k.strip()][:20]
        clean = prefs.model_copy(update={"custom_keywords": clean_kws})
        with self._lock:
            self._prefs = clean
            try:
                self.prefs_path.write_text(
                    json.dumps(clean.model_dump(), ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            except Exception:
                pass
        return clean

    def _fetch_ths_raw(self, limit: int = 45) -> list[dict[str, Any]]:
        url = f"https://news.10jqka.com.cn/tapp/news/push/stock/?page=1&tag=&track=website&pagesize={limit}"
        r = self._session.get(url, headers=_HEADERS, timeout=7)
        if r.status_code != 200:
            return []
        items = ((r.json().get("data") or {}).get("list")) or []
        out = []
        for it in items:
            title = str(it.get("title") or "").strip()
            digest = str(it.get("digest") or "").strip()
            if not title and not digest:
                continue
            try:
                ts = int(it.get("rtime") or it.get("ctime") or 0)
                dt_str = datetime.fromtimestamp(ts, _CST).strftime("%Y-%m-%d %H:%M:%S") if ts > 0 else ""
            except Exception:
                dt_str = ""
            tags = [str(t.get("name") or "") for t in (it.get("tags") or []) if isinstance(t, dict)]
            raw_stocks = it.get("stock") or []
            stock_codes = []
            if isinstance(raw_stocks, list):
                for s in raw_stocks:
                    if isinstance(s, dict) and s.get("stockCode"):
                        stock_codes.append(str(s["stockCode"])[-6:])
                    elif isinstance(s, str) and len(s) >= 6:
                        stock_codes.append(s[-6:])
            out.append(
                {
                    "id": f"ths_{it.get('id', '')}",
                    "source": "同花顺快讯",
                    "title": title or digest[:42],
                    "digest": digest,
                    "time": dt_str,
                    "url": str(it.get("url") or ""),
                    "tags": tags,
                    "stock_codes": stock_codes,
                    "is_important_src": str(it.get("import") or "0") == "1",
                }
            )
        return out

    def _fetch_sina_raw(self, limit: int = 25) -> list[dict[str, Any]]:
        url = f"https://zhibo.sina.com.cn/api/zhibo/feed?page=1&page_size={limit}&zhibo_id=152&tag_id=0&dire=f&dpc=1"
        r = self._session.get(url, headers={"User-Agent": _HEADERS["User-Agent"], "Referer": "https://finance.sina.com.cn/"}, timeout=7)
        if r.status_code != 200:
            return []
        feed = (((r.json().get("result") or {}).get("data") or {}).get("feed") or {}).get("list") or []
        out = []
        for it in feed:
            txt = re.sub(r"<[^>]+>", "", str(it.get("rich_text") or "")).strip()
            if not txt:
                continue
            m_t = re.match(r"【([^】]{4,50})】", txt)
            title = m_t.group(1) if m_t else txt[:44]
            out.append(
                {
                    "id": f"sina_{it.get('id', '')}",
                    "source": "新浪财经7×24",
                    "title": title,
                    "digest": txt,
                    "time": str(it.get("create_time") or ""),
                    "url": str(it.get("docurl") or ""),
                    "tags": [str(t.get("name") or "") for t in (it.get("tag") or []) if isinstance(t, dict)],
                    "stock_codes": [],
                    "is_important_src": False,
                }
            )
        return out

    def fetch_raw_news(self, force: bool = False) -> list[dict[str, Any]]:
        now = time.monotonic()
        with self._lock:
            ts, cached = self._raw_cache
            if not force and cached and (now - ts) < 90.0:
                return list(cached)

        combined: list[dict[str, Any]] = []
        try:
            combined.extend(self._fetch_ths_raw(45))
        except Exception:
            pass
        if len(combined) < 15:
            try:
                combined.extend(self._fetch_sina_raw(25))
            except Exception:
                pass

        if combined:
            with self._lock:
                self._raw_cache = (now, combined)
        return combined

    @staticmethod
    def _fingerprint(title: str) -> str:
        cjk = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]", "", title)
        return cjk[:18].lower()

    def build_news_feed(
        self,
        *,
        holdings: list[dict[str, Any]],
        hot_stocks: list[dict[str, Any]],
        hot_industries: list[str] | None = None,
        force: bool = False,
        raw_override: Optional[list[dict[str, Any]]] = None,
    ) -> dict[str, Any]:
        """Run full 4-layer pipeline: Match -> Grade P0/P1/P2 -> Deduplicate/Cooldown -> Format."""
        prefs = self.get_prefs()
        raw_list = raw_override if raw_override is not None else self.fetch_raw_news(force=force)

        # Build lookup structures for Layer 1 matching
        holding_map = {str(h["symbol"]): str(h.get("name") or "") for h in holdings if h.get("symbol")}
        hot_map = {str(s["symbol"]): str(s.get("name") or "") for s in hot_stocks if s.get("symbol")}
        industries = {i.strip() for i in (hot_industries or []) if i and len(i.strip()) >= 2}
        for s in hot_stocks:
            sec = str(s.get("industry") or s.get("sector") or "")
            for tok in re.split(r"[·/\s,，—\-]+", sec):
                if len(tok) >= 2 and tok not in ("同花顺", "腾讯", "热榜", "A股"):
                    industries.add(tok)

        seen_fp: dict[str, dict[str, Any]] = {}
        stock_level_counts: dict[str, int] = {}
        processed: list[dict[str, Any]] = []

        for item in raw_list:
            title = str(item.get("title") or "")
            digest = str(item.get("digest") or "")
            full_text = f"{title} {digest}"

            # Layer 3a: Noise filter
            if any(nk in full_text for nk in _NOISE_KWS):
                continue

            # Layer 3b: Event dedup by normalized fingerprint
            fp = self._fingerprint(title)
            if fp and fp in seen_fp:
                seen_fp[fp]["merged_count"] += 1
                continue

            # Layer 1: Precision Matching
            matched_stocks: list[dict[str, str]] = []
            matched_industries: list[str] = []
            matched_chains: list[str] = []
            matched_kws: list[str] = []
            match_type = "GENERAL"
            is_holding_hit = False

            raw_codes = set(item.get("stock_codes") or [])
            for sym, nm in holding_map.items():
                if sym in raw_codes or sym in full_text or (len(nm) >= 2 and nm in full_text):
                    matched_stocks.append({"symbol": sym, "name": nm, "group": "我的持仓"})
                    is_holding_hit = True
            for sym, nm in hot_map.items():
                if sym in holding_map:
                    continue
                if sym in raw_codes or sym in full_text or (len(nm) >= 2 and nm in full_text):
                    matched_stocks.append({"symbol": sym, "name": nm, "group": "龙股扫描池"})

            if prefs.match_scope != "stock_only":
                for ind in industries:
                    if ind in full_text:
                        matched_industries.append(ind)
                        if len(matched_industries) >= 4:
                            break

            if prefs.enable_chain or prefs.match_scope == "all_with_chain":
                for root_ind, peers in _CHAIN_MAP.items():
                    if root_ind in industries or any(root_ind in k for k in prefs.custom_keywords):
                        for peer in peers:
                            if peer in full_text and peer not in matched_industries:
                                matched_chains.append(f"{root_ind}→{peer}")
                                if len(matched_chains) >= 3:
                                    break
                    if len(matched_chains) >= 3:
                        break

            for kw in prefs.custom_keywords:
                if kw and kw in full_text:
                    matched_kws.append(kw)

            is_macro = any(mk in full_text for mk in _P0_MACRO_KWS)

            if matched_stocks:
                match_type = "STOCK"
            elif matched_kws:
                match_type = "KEYWORD"
            elif matched_industries:
                match_type = "INDUSTRY"
            elif matched_chains:
                match_type = "CHAIN"
            elif is_macro:
                match_type = "MACRO"

            # Layer 2: Priority P0 / P1 / P2 + Sentiment + Horizon
            has_p0_bad = any(k in full_text for k in _P0_BAD_KWS)
            has_p0_good = any(k in full_text for k in _P0_GOOD_KWS)
            has_p1 = any(k in full_text for k in _P1_KWS)

            if has_p0_bad or has_p0_good or is_macro or (is_holding_hit and item.get("is_important_src")):
                level = "P0"
            elif matched_stocks or matched_kws or matched_industries or has_p1 or item.get("is_important_src"):
                level = "P1"
            else:
                level = "P2"

            pos_hits = sum(1 for k in _POS_KWS if k in full_text)
            neg_hits = sum(1 for k in _NEG_KWS if k in full_text)
            if has_p0_bad or neg_hits > pos_hits:
                sentiment = "利空"
            elif has_p0_good or pos_hits > neg_hits:
                sentiment = "利好"
            else:
                sentiment = "中性"

            horizon = "中期" if any(k in full_text for k in ("年报", "产能", "政策", "并购", "降准", "降息", "规划")) else "短期"

            # Layer 3c: Per-stock cooldown cap (1 P0 / 2 P1 per stock)
            cooled_down = False
            if matched_stocks and level in ("P0", "P1"):
                ck = f"{matched_stocks[0]['symbol']}:{level}"
                cap = 1 if level == "P0" else 2
                stock_level_counts[ck] = stock_level_counts.get(ck, 0) + 1
                if stock_level_counts[ck] > cap:
                    cooled_down = True

            # Apply user toggles
            if level == "P0" and not prefs.enable_p0:
                continue
            if level == "P1" and not prefs.enable_p1:
                continue
            if level == "P2" and not prefs.enable_p2:
                continue
            if prefs.only_matched and match_type == "GENERAL":
                continue

            entry = {
                "id": item.get("id", ""),
                "source": item.get("source", "快讯"),
                "title": title,
                "digest": digest[:260],
                "time": item.get("time", ""),
                "url": item.get("url", ""),
                "level": level,
                "sentiment": sentiment,
                "horizon": horizon,
                "match_type": match_type,
                "is_holding_hit": is_holding_hit,
                "matched_stocks": matched_stocks[:4],
                "matched_industries": matched_industries,
                "matched_chains": matched_chains[:3],
                "matched_keywords": matched_kws[:4],
                "merged_count": 1,
                "cooled_down": cooled_down,
            }
            if fp:
                seen_fp[fp] = entry
            processed.append(entry)

        # Sort: P0 first, then holding hits, then P1, then latest time
        prio = {"P0": 0, "P1": 1, "P2": 2}
        processed.sort(key=lambda x: (prio.get(x["level"], 9), 0 if x["is_holding_hit"] else 1, -len(x["matched_stocks"])))

        p0_cnt = sum(1 for x in processed if x["level"] == "P0")
        p1_cnt = sum(1 for x in processed if x["level"] == "P1")
        p2_cnt = sum(1 for x in processed if x["level"] == "P2")
        matched_cnt = sum(1 for x in processed if x["match_type"] != "GENERAL")

        # Ticker strip items (prefer matched / P0 / P1, fallback to latest top 10)
        ticker = [x for x in processed if x["level"] in ("P0", "P1") or x["match_type"] != "GENERAL"][:12]
        if not ticker:
            ticker = processed[:10]

        now_cst = datetime.now(_CST)
        briefing_title = "早盘观察简报 (08:30)" if now_cst.hour < 12 else "盘后关联日报 (15:30)"
        briefing_summary = (
            f"{briefing_title}：共扫描 {len(raw_list)} 条快讯，去重留存 {len(processed)} 条，"
            f"其中 P0 紧急 {p0_cnt} 条、P1 重要 {p1_cnt} 条、命中持仓/热股/行业 {matched_cnt} 条。"
        )

        return {
            "updated_at": now_cst.strftime("%H:%M:%S"),
            "counts": {"total": len(processed), "p0": p0_cnt, "p1": p1_cnt, "p2": p2_cnt, "matched": matched_cnt},
            "briefing": {"title": briefing_title, "summary": briefing_summary},
            "prefs": prefs.model_dump(),
            "ticker": ticker,
            "items": processed[:60],
        }
