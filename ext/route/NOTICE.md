# ext/route 第三方来源与许可

`ext/route` 的代码是 LAser 项目自己的实现，随 LAser 以 MIT 提供。下面的外部数据与公共服务
**不属于 MIT**，各有自己的署名或使用条款。

## 1. OpenFlights 航线库

- 用途：判断两个机场之间是否有直飞航线；
- 来源：https://github.com/jpatokal/openflights
- 许可：ODbL 1.0 + 数据库内容条款；
- 要求署名：`Airport/route data from OpenFlights.org, licensed under ODbL`。

仓库不附带 `routes.dat` 或派生的 `route_pairs.json`；程序运行时从上游获取并在本地缓存。

## 2. Photon / OpenStreetMap

- 用途：机场/城市地理编码；
- 来源：https://photon.komoot.io
- 数据：OpenStreetMap，ODbL 1.0；
- 要求署名：`© OpenStreetMap contributors`。

## 3. OSRM demo

- 用途：道路驾车距离；
- 来源：https://router.project-osrm.org
- 软件许可：BSD-2-Clause；地图数据为 OSM/ODbL；
- 该 demo 服务器仅供演示，不保证可用性和限流。

## 4. 火车票网

- 用途：车次、经停、站站时刻；
- 来源：`search.huochepiao.com` / `www.huochepiao.com`
- 非开放接口、无授权，靠页面解析获得；版权归站点；
- 仅限个人研究/学习使用，**不得再分发抓取结果**，也不要批量遍历。

## 5. 12306

- 用途：余票、经停、车站电报码；
- 来源：`kyfw.12306.cn` 的公开查询接口/页面；
- 未登录的公开查询接口，非官方开放 API；
- 仅按车次少量查询，结果只用于本机展示；请遵守铁路客户服务中心的使用条款。

## 6. 飞常准

- 用途：机场列表（名称/城市/经纬度）；
- 来源：`aeroview.variflight.com`
- 页面数据，版权归原站；
- 仅用于本机查询，不再分发抓取结果。

## 数据文件

为了遵守上述条款，公开仓库**不包含**：

- `cache/api/` 下的 12306 / 火车票网抓取缓存；
- `cache/web/station_name.js` 车站字典；
- `data/schedule/` 下的机场、航线、地图派生数据。

这些内容由程序在用户本机按需获取，不应提交到 Git 或随仓库分发。

## 联系

如果任何权利人认为这些内容侵犯了其权益，请联系 **alan_olav@qq.com**，说明具体文件与
权利依据；核实后会尽快删除。
