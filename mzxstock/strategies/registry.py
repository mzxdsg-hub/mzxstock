"""Registry of all 9 planned X1 strategy slots (Sprint 1 launches ① 龙头首阴; ②~⑨ pluggable in Sprint 4)."""

from __future__ import annotations

from mzxstock.strategies.base import BaseStrategyPlugin, StrategySlotInfo
from mzxstock.strategies.s01_first_yin import FirstYinPlugin

STRATEGY_SLOTS: list[StrategySlotInfo] = [
    StrategySlotInfo(
        slot_num=1,
        strategy_id="01_first_yin",
        strategy_name="① 龙头首阴",
        batch="Sprint 1 (首期主干)",
        enabled=True,
        status_label="运行中",
        brief="30日温和放量首板 -> 2周期≥2连板 -> 启动第4-7日首阴断板低吸",
    ),
    StrategySlotInfo(
        slot_num=2,
        strategy_id="02_dragon_pullback",
        strategy_name="② 龙回头",
        batch="Sprint 4 · 第1批",
        enabled=False,
        status_label="待补齐",
        brief="主升龙头回调至关键均线/支撑位缩量企稳二波",
    ),
    StrategySlotInfo(
        slot_num=3,
        strategy_id="03_counter_pack",
        strategy_name="③ 反包战法",
        batch="Sprint 4 · 第1批",
        enabled=False,
        status_label="待补齐",
        brief="强势股首阴/大阴洗盘后次日放量反包前高",
    ),
    StrategySlotInfo(
        slot_num=4,
        strategy_id="04_div_to_cons",
        strategy_name="④ 分歧转一致",
        batch="Sprint 4 · 第1批",
        enabled=False,
        status_label="待补齐",
        brief="烂板/高换手分歧后次日竞价弱转强或快速拉升转一致",
    ),
    StrategySlotInfo(
        slot_num=5,
        strategy_id="05_first_board",
        strategy_name="⑤ 首板战法",
        batch="Sprint 4 · 第2批",
        enabled=False,
        status_label="待补齐",
        brief="题材催化叠加底部放量首板突破",
    ),
    StrategySlotInfo(
        slot_num=6,
        strategy_id="06_relay_2_3",
        strategy_name="⑥ 一进二 / 二进三",
        batch="Sprint 4 · 第2批",
        enabled=False,
        status_label="待补齐",
        brief="核心人气换手接力板，聚焦梯队晋级",
    ),
    StrategySlotInfo(
        slot_num=7,
        strategy_id="07_card_position",
        strategy_name="⑦ 卡位战法",
        batch="Sprint 4 · 第2批",
        enabled=False,
        status_label="待补齐",
        brief="同题材原高标分歧掉队时，次高标率先上板卡位夺权",
    ),
    StrategySlotInfo(
        slot_num=8,
        strategy_id="08_high_to_low",
        strategy_name="⑧ 高低切",
        batch="Sprint 4 · 第3批",
        enabled=False,
        status_label="待补齐",
        brief="高位主线退潮时资金向低位补涨/新题材切换",
    ),
    StrategySlotInfo(
        slot_num=9,
        strategy_id="09_box_breakout",
        strategy_name="⑨ 箱体突破",
        batch="Sprint 4 · 第3批",
        enabled=False,
        status_label="待补齐",
        brief="横盘震荡箱体末端放量有效突破上沿",
    ),
]

_ACTIVE_PLUGINS: list[BaseStrategyPlugin] = [FirstYinPlugin()]


def get_active_plugins() -> list[BaseStrategyPlugin]:
    """Return currently enabled X1 strategy plugin instances."""
    return [p for p in _ACTIVE_PLUGINS if p.enabled]


def list_strategy_slots() -> list[dict]:
    """Return serializable metadata for all 9 strategy slots."""
    return [s.model_dump() for s in STRATEGY_SLOTS]
