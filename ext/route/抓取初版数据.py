# -*- coding: utf-8 -*-
"""抓取初版路线数据写入程序缓存（cache\\api\\legs_*.json / stops_*.json + 学习索引）

用法:
  python -X utf8 抓取初版数据.py                    按批次顺序抓全部 99 条干线
  python -X utf8 抓取初版数据.py --batch 1          只抓第 1 批（每批独立接口预算, 避免限流）
  python -X utf8 抓取初版数据.py --stops 12         每线抓 12 趟经停（默认 10）
  python -X utf8 抓取初版数据.py --legs-only        只抓区间车次(不抓经停)
  python -X utf8 抓取初版数据.py --interval 0.8     放慢接口节流(遇限流时用)
  python -X utf8 抓取初版数据.py --no-dist          不同步到 dist 打包目录
  python -X utf8 抓取初版数据.py --rebuild-index    只从已有缓存重建学习索引(不联网)

写入位置:
  源码目录\\cache\\api\\      程序运行时直接读取
  dist\\路线程序\\cache\\api\\  打包版 exe 旁边(装了打包版才有)
数据说明:
  legs 缓存 1 天有效、stops 缓存 7 天有效; 过期后程序会自动联网续期。
  抓取过程即时落盘, 中途中断/触发限流也不丢已抓到的部分。
  重复运行会命中缓存(不耗接口); 想扩量请改 ROUTES 或直接跑其他批次。
"""
import argparse, json, shutil, sys, time, pathlib

import planner

# 第 1 批：核心干线（京沪/京广/京哈/沪昆/陇海-兰新/成渝-贵昆/东南沿海/胶济）
B1 = [
    ("北京南", "上海虹桥"), ("北京南", "杭州东"), ("北京南", "南京南"),
    ("北京南", "广州南"), ("北京西", "西安北"), ("北京西", "郑州东"),
    ("北京南", "天津"), ("北京南", "济南西"),
    ("上海虹桥", "杭州东"), ("上海虹桥", "南京南"), ("上海虹桥", "合肥南"),
    ("上海虹桥", "广州南"), ("上海虹桥", "武汉"),
    ("广州南", "深圳北"), ("广州南", "长沙南"), ("广州南", "南宁东"),
    ("深圳北", "厦门北"), ("厦门北", "福州"),
    ("成都东", "重庆北"), ("成都东", "西安北"), ("重庆北", "贵阳北"),
    ("武汉", "长沙南"), ("武汉", "郑州东"), ("郑州东", "西安北"),
    ("南京南", "合肥南"), ("杭州东", "南京南"),
    ("沈阳北", "大连北"), ("哈尔滨西", "沈阳北"), ("济南西", "青岛北"),
    ("兰州西", "西安北"), ("昆明南", "贵阳北"), ("南昌西", "长沙南"),
    ("太原南", "石家庄"),
]

# 第 2 批：华北 / 东北 / 华东加密（省会互连 + 长三角城际）
B2 = [
    ("北京西", "太原南"), ("北京朝阳", "沈阳北"), ("北京南", "青岛北"),
    ("天津西", "济南西"), ("石家庄", "太原南"), ("呼和浩特东", "北京北"),
    ("沈阳北", "长春西"), ("长春西", "哈尔滨西"), ("大连北", "沈阳北"),
    ("太原南", "西安北"), ("郑州东", "济南西"), ("济南西", "南京南"),
    ("上海虹桥", "苏州"), ("上海虹桥", "无锡东"), ("上海虹桥", "宁波"),
    ("上海虹桥", "温州南"), ("上海虹桥", "徐州东"), ("上海虹桥", "南昌西"),
    ("上海虹桥", "福州"), ("上海虹桥", "厦门北"),
    ("杭州东", "宁波"), ("杭州东", "温州南"), ("杭州东", "黄山北"),
    ("南京南", "徐州东"), ("南京南", "苏州"), ("南京南", "武汉"),
    ("合肥南", "武汉"), ("合肥南", "南昌西"),
    ("南昌西", "武汉"), ("南昌西", "福州"), ("福州", "厦门北"),
    ("徐州东", "郑州东"), ("青岛北", "上海虹桥"),
]

# 第 3 批：华南 / 华中 / 西南 / 西北（跨区通道 + 边远省会）
B3 = [
    ("广州南", "珠海"), ("广州南", "湛江西"), ("南宁东", "昆明南"),
    ("海口", "广州南"), ("长沙南", "南昌西"), ("长沙南", "贵阳北"),
    ("厦门北", "杭州东"), ("厦门北", "广州南"),
    ("武汉", "重庆北"), ("武汉", "成都东"), ("武汉", "西安北"),
    ("郑州东", "成都东"), ("成都东", "昆明南"), ("成都东", "贵阳北"),
    ("重庆北", "西安北"), ("贵阳北", "昆明南"), ("长沙南", "昆明南"),
    ("南宁东", "贵阳北"),
    ("西安北", "兰州西"), ("兰州西", "西宁"), ("西宁", "拉萨"),
    ("西安北", "银川"), ("兰州西", "乌鲁木齐"), ("乌鲁木齐", "兰州西"),
    ("海口东", "三亚"), ("广州南", "惠州北"), ("东莞", "深圳北"),
    ("珠海", "广州南"), ("青岛北", "济南西"), ("北京南", "郑州东"),
    ("福州", "杭州东"), ("南昌西", "杭州东"), ("合肥南", "杭州东"),
]
BATCHES = [B1, B2, B3]
ROUTES = B1 + B2 + B3

def rebuild_index():
    """从已抓的 legs/stops 缓存补建学习索引。
    缓存命中不会触发 idx_note（它只在真实接口请求时记录），所以离线重建要单独走一遍。"""
    n_st, n_leg = 0, 0
    for f in planner.API_CACHE.glob("stops_*.json"):
        try:
            rows = json.loads(f.read_text("utf-8"))
        except Exception:
            continue
        if not rows or not isinstance(rows[0], list):
            continue
        out = [tuple(x) for x in rows]
        if len(out) < 2:
            continue
        c_head, c_tail = planner.city_of(out[0][0]), planner.city_of(out[-1][0])
        for x in out:
            planner.idx_note(x[0], c_head)
            planner.idx_note(x[0], c_tail)
        planner.idx_note(out[0][0], c_tail)
        planner.idx_note(out[-1][0], c_head)
        n_st += 1
    for f in planner.API_CACHE.glob("legs_*.json"):
        try:
            d = json.loads(f.read_text("utf-8"))
        except Exception:
            continue
        legs = d.get("legs") if isinstance(d, dict) else d
        if not isinstance(legs, list) or not legs:
            continue
        a, b = legs[0].get("frm"), legs[0].get("to")
        if a and b:
            planner.idx_note(a, planner.city_of(b))
            planner.idx_note(b, planner.city_of(a))
            n_leg += 1
    planner._IDX_DIRTY[0] = True
    planner.idx_save()
    return n_leg, n_st

def sync_dist(dst_cache: pathlib.Path):
    """把缓存(仅 json, 不含冷却票/临时文件)同步到打包目录, 让 exe 版也带初版数据"""
    src = planner.API_CACHE
    if not dst_cache.parent.exists():
        return None
    dst_cache.mkdir(parents=True, exist_ok=True)
    n = 0
    for f in src.glob("*.json"):
        shutil.copy2(f, dst_cache / f.name)
        n += 1
    return n

def write_meta(stats):
    """元信息（下划线开头，不会被当作缓存读取）：按缓存真实总量统计，多批累积不重复计"""
    planner.API_CACHE.mkdir(parents=True, exist_ok=True)
    legs_total = 0
    for f in planner.API_CACHE.glob("legs_*.json"):
        try:
            d = json.loads(f.read_text("utf-8"))
            lg = d.get("legs") if isinstance(d, dict) else d
            legs_total += len(lg or [])
        except Exception:
            pass
    st = json.loads(planner.IDX_F.read_text("utf-8")).get("st", []) if planner.IDX_F.exists() else []
    meta = {
        "v": 1, "built": time.strftime("%Y-%m-%d %H:%M:%S"),
        "routes": [list(r) for r in ROUTES],
        "legs": legs_total,
        "stops": stats.get("stops", 0),
        "legs_files": len(list(planner.API_CACHE.glob("legs_*.json"))),
        "stops_files": len(list(planner.API_CACHE.glob("stops_*.json"))),
        "index_stations": len({x.split("|")[0] for x in st}),
    }
    (planner.API_CACHE / "_initial.json").write_text(
        json.dumps(meta, ensure_ascii=False, indent=1), "utf-8")
    return meta

def main():
    ap = argparse.ArgumentParser(add_help=True)
    ap.add_argument("--batch", default="all", choices=["1", "2", "3", "all"],
                    help="只抓某一批（每批独立接口预算；默认全部）")
    ap.add_argument("--stops", type=int, default=10, help="每条路线抓取经停的车次数(默认10)")
    ap.add_argument("--interval", type=float, default=0.5, help="接口间隔秒(0.2~2.0, 默认0.5)")
    ap.add_argument("--legs-only", action="store_true", help="只抓区间车次, 不抓经停")
    ap.add_argument("--no-dist", action="store_true", help="不同步到 dist")
    ap.add_argument("--rebuild-index", action="store_true",
                    help="只从已有缓存重建学习索引（不联网）")
    a = ap.parse_args()

    if a.rebuild_index:
        print("从缓存重建学习索引 ...", flush=True)
        nl, ns = rebuild_index()
        print(f"已重建: 区间 {nl} 对, 经停 {ns} 趟, 索引 {len(planner._idx()['st'])} 站", flush=True)
        if not a.no_dist:
            dst = planner.HERE / "dist" / "路线程序" / "cache" / "api"
            n = sync_dist(dst)
            print(f"已同步 {n} 个缓存文件到 {dst}" if n else "未发现 dist 打包目录, 跳过同步", flush=True)
        return 0

    routes = ROUTES if a.batch == "all" else BATCHES[int(a.batch) - 1]
    planner.set_api_interval(a.interval)
    print(f"初版数据抓取: 第 {a.batch} 批, {len(routes)} 条干线, "
          f"每线经停 {0 if a.legs_only else a.stops} 趟, 间隔 {a.interval}s", flush=True)
    cd = planner.api_cooldown_remain()
    if cd:
        print(f"[中止] 接口冷却中, 还剩 {cd} 秒, 稍后再跑", flush=True)
        return 2

    # 与计划任务 / GUI 自动抓取互斥: 两个进程同时请求会叠加频率, 更容易触限流
    if not planner.fetch_lock_acquire("initial:" + a.batch):
        print("[跳过] 另一实例正在抓取(计划任务/GUI/其它批次), 稍后再试", flush=True)
        return 3
    try:
        t0 = time.perf_counter()
        got_legs = got_stops = failed = 0
        bad = []
        stops_seen = set()
        # 每个批次独立接口预算：--batch all 时 B1/B2/B3 边界各重置一次，
        # 否则默认 all 跑到约第 55 条干线就会因「本进程累计 600 次」静默失败。
        batch_starts = {1}
        acc = 0
        for _b in BATCHES[:-1]:
            acc += len(_b)
            batch_starts.add(acc + 1)
        planner.api_begin_query()
        for i, (O, D) in enumerate(routes, 1):
            if a.batch == "all" and i in batch_starts and i > 1:
                used_before = planner.api_state()["used"]
                planner.api_begin_query()
                print(f"    └ 进入下一批, 上一批接口 {used_before} 次, 预算已重置", flush=True)
            if planner.api_state()["used"] >= 560:   # 留 40 次余量给收尾
                print("[中止] 本批接口预算即将用尽, 已抓数据已保存; 请用 --batch 分批重跑剩余干线", flush=True)
                break
            if not (planner.tel(O) and planner.tel(D)):
                bad.append(f"{O}→{D}(站名无效)")
                print(f"[{i:02d}/{len(routes)}] {O}→{D}  ✗ 站名无效, 跳过", flush=True)
                continue
            legs = planner.api_sts_query(O, D)
            if legs is None:
                cd = planner.api_cooldown_remain()
                if cd:
                    print(f"[{i:02d}/{len(routes)}] {O}→{D}  ✗ 触发限流, 冷却 {cd}s, 中止(已抓数据已保存)", flush=True)
                    failed += 1
                    break
                bad.append(f"{O}→{D}(接口失败)")
                print(f"[{i:02d}/{len(routes)}] {O}→{D}  ✗ 接口失败", flush=True)
                failed += 1
                continue
            got_legs += len(legs)
            n_st = 0
            if not a.legs_only:
                for leg in legs[:a.stops]:
                    T = leg["train"]
                    if T in stops_seen:
                        continue
                    stops = planner.api_train_stops(T)
                    if stops:
                        stops_seen.add(T)
                        got_stops += 1
                        n_st += 1
                    elif planner.api_cooldown_remain():
                        print(f"    └ 抓经停时触发限流, 中止", flush=True)
                        break
            print(f"[{i:02d}/{len(routes)}] {O}→{D}  ✓ 车次 {len(legs):3d} 趟, 经停新增 {n_st}",
                  flush=True)
            if i % 5 == 0:
                planner.idx_save()      # 定期落盘, 中断也不丢学习索引
            if planner.api_cooldown_remain():
                print("    └ 冷却生效, 提前结束", flush=True)
                break

        dt = time.perf_counter() - t0
        planner.idx_save()
        print(f"\n完成: 区间车次 {got_legs} 条, 经停 {got_stops} 趟, 失败 {failed} 条, 用时 {dt:.1f}s", flush=True)
        st = planner.api_state()
        print(f"接口调用 {st['used']} 次; 学习索引 {len(planner._idx()['st'])} 站; "
              f"今日累计 {st['daily']}/{st['daily_max']}", flush=True)
        if bad:
            print("未抓到: " + "; ".join(bad), flush=True)

        meta = write_meta({"stops": got_stops})
        print(f"缓存总量: 车次 {meta['legs']} 条 / {meta['legs_files']} 个区间文件, "
              f"经停 {meta['stops_files']} 趟, 索引 {meta['index_stations']} 站", flush=True)

        if not a.no_dist:
            dst = planner.HERE / "dist" / "路线程序" / "cache" / "api"
            n = sync_dist(dst)
            print(f"已同步 {n} 个缓存文件到 {dst}" if n else "未发现 dist 打包目录, 跳过同步", flush=True)
        return 0
    finally:
        planner.fetch_lock_release()

if __name__ == "__main__":
    sys.exit(main())
