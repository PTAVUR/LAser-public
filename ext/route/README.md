# ext/route — 路线规划引擎

这是 LAser「路线规划 / 旅行计划」技能使用的路线引擎。`skills/travel/tools/route.py`
会从这里加载 `planner.py`，再调用 `search_routes()` / `check_route()`。

## 文件

| 文件 | 作用 |
|---|---|
| `planner.py` | 路线枚举、换乘校验、余票查询核心（技能只依赖这个文件） |
| `app.py` | 独立 Tk 界面，可单独运行 |
| `scrape.py` | 车站/机场/线路数据抓取与更新 |
| `NOTICE.md` | 第三方数据来源、署名与许可说明 |

## 数据不随仓库分发

为了遵守数据源条款，这个目录**只放代码**，不包含：

- `cache/api/`：12306 / 火车票网的抓取缓存；
- `cache/web/station_name.js`：车站电报码表；
- `data/schedule/`：机场、航线、地图等派生数据。

第一次查询时程序会按需联网获取车站字典、机场数据和 OpenFlights 航线数据，并在
`cache/`、`data/` 下生成自己的缓存。没有网络时，首次查询会失败；已有缓存时可以离线使用。

## 在 LAser 里使用

默认路径就是 `ext/route`，不需要额外配置。也可以在 `.env` 里指定：

```text
ROUTE_HOME=F:\path\to\route
```

如果目录里没有 `planner.py`，路线/旅行技能会显示「不可用：没找到路线程序」。

## 单独运行

```powershell
python -X utf8 planner.py --search 北京南 上海虹桥 0 2
python -X utf8 planner.py --check 北京南 上海虹桥 2026-10-21
python -X utf8 app.py
```

## 数据源与许可

代码随 LAser 以 MIT 提供；**第三方数据不适用 MIT**。使用和再分发前请阅读
[`NOTICE.md`](NOTICE.md)：

- OpenFlights 航线数据：ODbL 1.0，需署名；
- OpenStreetMap / Photon / OSRM：ODbL 1.0，需署名；
- 12306、火车票网、飞常准：页面/接口数据，版权归原站，仅限个人查询，不要批量抓取或再分发抓取结果。

如权利人认为某些内容侵权，请联系 **alan_olav@qq.com**，核实后会删除。
