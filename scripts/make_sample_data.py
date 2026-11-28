"""生成演示用样例数据（可重复执行，固定随机种子保证结果一致）。

写到**当前读区**（默认 workspace/data）：用户在设置里把读区指到别处之后，
样例数据也该跟着落在那边，否则"生成好了却说读不到"。
"""
from __future__ import annotations

import random
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.config import CONFIG  # noqa: E402

DATA = CONFIG.read_dir
DATA.mkdir(parents=True, exist_ok=True)


def build_sales() -> None:
    random.seed(20261019)
    regions = ["华东", "华北", "华南", "西南", "华中"]
    cats = {"手机": (3200, 5200), "笔记本": (4800, 9800), "平板": (2100, 4200),
            "耳机": (199, 1299), "配件": (29, 399)}
    region_weight = {"华东": 1.35, "华北": 1.05, "华南": 1.25, "西南": 0.8, "华中": 0.95}
    cat_weight = {"手机": 1.5, "笔记本": 0.6, "平板": 0.7, "耳机": 1.2, "配件": 1.8}

    rows = []
    for day in range(1, 31):
        date = f"2026-09-{day:02d}"
        for region in regions:
            for cat, (lo, hi) in cats.items():
                if random.random() < 0.22:
                    continue
                base = 18 * region_weight[region] * cat_weight[cat]
                qty = max(1, int(random.gauss(base, base * 0.35)))
                price = round(random.uniform(lo, hi), 2)
                cost = round(price * random.uniform(0.55, 0.78), 2)
                rows.append(
                    {"日期": date, "区域": region, "品类": cat,
                     "销量": qty, "单价": price, "成本": cost}
                )
    df = pd.DataFrame(rows)
    df["销售额"] = (df["销量"] * df["单价"]).round(2)
    out = DATA / "sales.csv"
    if out.exists():
        print(f"{out.name} 已存在，跳过（避免覆盖用户数据；要重造就先删它）")
        return
    df.to_csv(out, index=False, encoding="utf-8-sig")
    print(f"sales.csv     {len(df)} 行")


def build_members() -> None:
    """故意做一份“脏”数据：有缺失、有重复、有异常值，用来验证鲁棒性与重规划。"""
    random.seed(7)
    levels = ["青铜", "白银", "黄金", "铂金"]
    rows = []
    for i in range(180):
        level = random.choices(levels, weights=[5, 4, 2, 1])[0]
        spend = round(random.gauss({"青铜": 600, "白银": 2400, "黄金": 8000, "铂金": 26000}[level], 900), 2)
        rows.append({
            "会员号": f"M{i:04d}",
            "等级": level,
            "城市": random.choice(["上海", "北京", "深圳", "成都", "武汉", "杭州"]),
            "近一年消费": max(spend, 0) if random.random() > 0.18 else None,
            "注册月数": random.randint(1, 48),
        })
    df = pd.DataFrame(rows)
    df = pd.concat([df, df.head(6)], ignore_index=True)  # 故意制造重复行
    df.loc[3, "近一年消费"] = 990000.0                    # 故意制造异常值
    out = DATA / "会员明细.csv"
    if out.exists():
        print(f"{out.name} 已存在，跳过（避免覆盖用户数据；要重造就先删它）")
        return
    df.to_csv(out, index=False, encoding="utf-8-sig")
    print(f"会员明细.csv  {len(df)} 行（含缺失/重复/异常）")


if __name__ == "__main__":
    build_sales()
    build_members()
    print("样例数据已生成 ->", DATA)
