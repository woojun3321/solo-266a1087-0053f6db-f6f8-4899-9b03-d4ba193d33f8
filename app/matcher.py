"""地图匹配引擎:HMM + Viterbi 全局最优路径(增量流式结算)。

匹配规则(与全量批处理完全等价):
1. 候选生成:每个 GPS 点吸附到 50m 以内的有向路段(投影点)。每个点只在
   喂入时生成一次候选。
2. 连通性:候选对之间的路径距离 = 沿当前路段到终点 + 有向图最短路径 + 目标路段偏移。
3. 全局最优:发射概率用点到路段距离的高斯似然,转移概率用
   |路网路径距离 - 两点直线距离| 的指数衰减,Viterbi 求全局最优,
   从而在同一时刻存在多个候选时仍保持全局连续路径。
4. 缺口:无候选(超距 50m)或路网不连通的区间标记为 gap。

增量结算(MatchSession):
- 轨迹点按采样序号逐点喂入,读取批量大小(哪怕每批只读一个点)不影响结果:
  当前未结算连续段的完整 Viterbi 状态(dp、回溯指针、获胜转移路由)一直保留,
  不会在读取边界切断或提前定路;
- 列推进时转移只评分一次,获胜路由随列缓存;段结算时直接复用既有 dp/回溯
  指针定路(与一次性全量 Viterbi 相同,同分时保留原选择),已评分的候选
  转移不再重算;
- 段被切断(新点无候选 / 新列整体不可达)或输入结束时结算,结算后该段的
  采样点、候选与转移缓存立即释放。

NetworkIndex 是单个路网版本的不可变快照;一次匹配只使用一个版本,
不会在分析期间混用版本。
"""
from __future__ import annotations

import heapq
import math
from dataclasses import dataclass
from datetime import datetime, timedelta

from .geo import haversine_m, project_to_segment
from .util import fmt_ts

MATCH_RADIUS_M = 50.0        # 候选吸附半径
EMISSION_SIGMA_M = 15.0      # 发射概率高斯标准差
TRANSITION_BETA_M = 30.0     # 转移概率指数衰减尺度
MAX_CANDIDATES_PER_POINT = 8
NEG_INF = float("-inf")

GAP_OUT_OF_RANGE = "out_of_range"   # 距所有路段超过 50m,无候选
GAP_DISCONNECTED = "disconnected"   # 有候选但路网不连通,无法生成连续路径


def node_key(lat: float, lon: float) -> tuple[float, float]:
    """端点坐标(约 0.1m 精度)作为图节点键:坐标一致(1e-6 度内)的端点互相连通。"""
    return (round(lat, 6), round(lon, 6))


@dataclass
class Segment:
    segment_id: str
    start_lat: float
    start_lon: float
    end_lat: float
    end_lon: float
    length_m: float

    @property
    def start_node(self) -> tuple[float, float]:
        return node_key(self.start_lat, self.start_lon)

    @property
    def end_node(self) -> tuple[float, float]:
        return node_key(self.end_lat, self.end_lon)


@dataclass
class Candidate:
    seg_idx: int      # 路段下标
    offset_m: float   # 投影点距路段起点的里程(按声明长度缩放)
    dist_m: float     # GPS 点到投影点的距离
    proj_lat: float
    proj_lon: float


@dataclass
class TrackPoint:
    ts: datetime
    lat: float
    lon: float


def _emission(c: Candidate) -> float:
    """发射对数概率:点到路段距离的高斯似然。"""
    return -0.5 * (c.dist_m / EMISSION_SIGMA_M) ** 2


class NetworkIndex:
    """单个路网版本的不可变快照:路段表 + 有向图 + 最短路缓存。"""

    def __init__(self, segments: list[Segment]):
        self.segments = segments
        # 有向图邻接表:node -> [(to_node, length_m, seg_idx)]
        self.adj: dict[tuple[float, float], list[tuple[tuple[float, float], float, int]]] = {}
        for i, s in enumerate(segments):
            self.adj.setdefault(s.start_node, []).append((s.end_node, s.length_m, i))
        self._sp_cache: dict[tuple[float, float], tuple[dict, dict]] = {}
        # 候选预过滤包围盒
        self._bbox = [
            (min(s.start_lat, s.end_lat), min(s.start_lon, s.end_lon),
             max(s.start_lat, s.end_lat), max(s.start_lon, s.end_lon))
            for s in segments
        ]

    # ------------------------------------------------------------------ 候选
    def candidates(self, lat: float, lon: float, radius: float = MATCH_RADIUS_M) -> list[Candidate]:
        dlat = radius / 111320.0
        dlon = radius / max(1e-6, 111320.0 * math.cos(math.radians(lat)))
        out: list[Candidate] = []
        for i, s in enumerate(self.segments):
            min_la, min_lo, max_la, max_lo = self._bbox[i]
            if lat < min_la - dlat or lat > max_la + dlat or lon < min_lo - dlon or lon > max_lo + dlon:
                continue
            dist, frac, plat, plon = project_to_segment(
                lat, lon, s.start_lat, s.start_lon, s.end_lat, s.end_lon
            )
            if dist <= radius:
                out.append(Candidate(i, frac * s.length_m, dist, plat, plon))
        out.sort(key=lambda c: c.dist_m)
        return out[:MAX_CANDIDATES_PER_POINT]

    # --------------------------------------------------------------- 有向图
    def shortest_from(self, src: tuple[float, float]) -> tuple[dict, dict]:
        """Dijkstra:返回 (dist, prev)。prev[node] = (前驱 node, 经过的 seg_idx)。按源点缓存。"""
        cached = self._sp_cache.get(src)
        if cached is not None:
            return cached
        dist: dict[tuple[float, float], float] = {src: 0.0}
        prev: dict[tuple[float, float], tuple[tuple[float, float], int]] = {}
        pq: list[tuple[float, tuple[float, float]]] = [(0.0, src)]
        while pq:
            d, u = heapq.heappop(pq)
            if d > dist.get(u, math.inf):
                continue
            for v, w, si in self.adj.get(u, ()):
                nd = d + w
                if nd < dist.get(v, math.inf):
                    dist[v] = nd
                    prev[v] = (u, si)
                    heapq.heappush(pq, (nd, v))
        self._sp_cache[src] = (dist, prev)
        return dist, prev

    def connector(self, a: Candidate, b: Candidate) -> tuple[float, list[tuple[int, float, float]]] | None:
        """候选 a -> b 沿有向路网的最短连续路径。

        返回 (总里程, [(seg_idx, from_offset, to_offset), ...]);不连通返回 None。
        """
        sa = self.segments[a.seg_idx]
        sb = self.segments[b.seg_idx]
        if a.seg_idx == b.seg_idx and b.offset_m >= a.offset_m - 1e-9:
            # 同一条有向路段且顺向
            return b.offset_m - a.offset_m, [(a.seg_idx, a.offset_m, b.offset_m)]
        dist, prev = self.shortest_from(sa.end_node)
        if sb.start_node not in dist:
            return None
        total = (sa.length_m - a.offset_m) + dist[sb.start_node] + b.offset_m
        pieces: list[tuple[int, float, float]] = [(a.seg_idx, a.offset_m, sa.length_m)]
        # 重建最短路经过的完整路段
        node = sb.start_node
        middle: list[int] = []
        while node != sa.end_node:
            pnode, si = prev[node]
            middle.append(si)
            node = pnode
        middle.reverse()
        for si in middle:
            pieces.append((si, 0.0, self.segments[si].length_m))
        pieces.append((b.seg_idx, 0.0, b.offset_m))
        return total, pieces

    # --------------------------------------------------------------- 匹配
    def create_session(self) -> "MatchSession":
        """新建一个增量匹配会话(单条轨迹)。"""
        return MatchSession(self)

    def match(self, points: list[TrackPoint]) -> dict:
        """便捷入口:一次性喂入全部点。与分批喂入结果完全一致。"""
        session = self.create_session()
        for p in points:
            session.add_point(p)
        return session.finish()


class MatchSession:
    """单条轨迹的增量匹配会话:按采样序号逐点喂入,流式结算连续段。

    状态只保留"当前未结算连续段"的 Viterbi 现场:
      _run_pts/_run_cands  段内采样点及其候选(每点只在喂入时生成一次)
      _dp                  当前末列的 Viterbi 累计对数概率
      _backs/_routes       每列的回溯指针与获胜转移路由(列推进时评分一次并缓存)
    段结算(_settle)用既有 _dp/_backs 定路,结果与对整段做一次全量
    Viterbi 完全一致(同分时同样保留先出现的候选);结算后立即释放该段状态。
    """

    def __init__(self, index: NetworkIndex):
        self.index = index
        self.n = 0                     # 已喂入采样点总数
        self.matched = 0               # 其中有候选(被匹配)的点数
        self.visits: list[tuple[int, datetime, datetime, float]] = []  # 已结算路径片段
        # 已结算段:(首点下标, 末点下标, 首点时刻, 末点时刻)
        self.ranges: list[tuple[int, int, datetime, datetime]] = []
        self.first_ts: datetime | None = None
        self.last_ts: datetime | None = None
        self._reset_run()

    def _reset_run(self) -> None:
        self._run_pts: list[TrackPoint] = []
        self._run_cands: list[list[Candidate]] = []
        self._run_start = 0            # 当前段首点的全局采样序号
        self._dp: list[float] = []
        self._backs: list[list[int]] = []
        self._routes: list[list[tuple[float, list[tuple[int, float, float]]] | None]] = []

    # --------------------------------------------------------------- 喂入
    def add_point(self, p: TrackPoint) -> None:
        """喂入一个采样点(必须按采样序号升序)。每点只在此生成一次候选。"""
        if self.first_ts is None:
            self.first_ts = p.ts
        self.last_ts = p.ts
        idx = self.n
        self.n += 1
        cands = self.index.candidates(p.lat, p.lon)
        if not cands:
            # 超距点:当前连续段到此为止,立即结算并释放
            if self._run_pts:
                self._settle()
            return
        self.matched += 1
        if not self._run_pts:
            self._start_run(idx, p, cands)
            return
        # 扩展一列:对上一列每个候选 -> 本列每个候选的转移评分一次
        prev = self._run_pts[-1]
        linear = haversine_m(prev.lat, prev.lon, p.lat, p.lon)
        emits = [_emission(c) for c in cands]
        new = [NEG_INF] * len(cands)
        back = [-1] * len(cands)
        routes: list[tuple[float, list[tuple[int, float, float]]] | None] = [None] * len(cands)
        for j, cb in enumerate(cands):
            best_lp, best_i, best_route = NEG_INF, -1, None
            for i, ca in enumerate(self._run_cands[-1]):
                if self._dp[i] == NEG_INF:
                    continue
                route = self.index.connector(ca, cb)
                if route is None:
                    continue
                lp = self._dp[i] - abs(route[0] - linear) / TRANSITION_BETA_M
                if lp > best_lp:  # 严格大于:同分时保留先出现的候选(与原规则一致)
                    best_lp, best_i, best_route = lp, i, route
            if best_i >= 0:
                new[j] = best_lp + emits[j]
                back[j] = best_i
                routes[j] = best_route
        if all(v == NEG_INF for v in new):
            # 新列整体不可达:在上一列之后结算旧段,新点另起一段(断开处记为缺口)
            self._settle()
            self._start_run(idx, p, cands)
            return
        self._run_pts.append(p)
        self._run_cands.append(cands)
        self._backs.append(back)
        self._routes.append(routes)
        self._dp = new

    def _start_run(self, idx: int, p: TrackPoint, cands: list[Candidate]) -> None:
        self._run_start = idx
        self._run_pts = [p]
        self._run_cands = [cands]
        self._dp = [_emission(c) for c in cands]
        self._backs = []
        self._routes = []

    # --------------------------------------------------------------- 结算
    def _settle(self) -> None:
        """结算当前连续段:回溯最优路径并展开为连续路段序列,随后释放该段状态。"""
        pts, cl = self._run_pts, self._run_cands
        # 末列取最大(同分取靠前者,与原 Viterbi 一致)
        j = max(range(len(self._dp)), key=lambda x: self._dp[x])
        path = [j]
        for back in reversed(self._backs):
            j = back[j]
            path.append(j)
        path.reverse()

        # 展开为连续路段序列,并按里程比例插值进入/离开时刻;
        # 转移路由直接复用列推进时缓存的获胜路由,不重算。
        raw: list[tuple[int, datetime, datetime, float]] = []
        if len(path) == 1:
            c = cl[0][path[0]]
            raw.append((c.seg_idx, pts[0].ts, pts[0].ts, 0.0))
        for k in range(len(path) - 1):
            route = self._routes[k][path[k + 1]]
            if route is None:  # 理论上不会发生(Viterbi 已保证连通),防御性跳过
                continue
            _, parts = route
            t0, t1 = pts[k].ts, pts[k + 1].ts
            span = (t1 - t0).total_seconds()
            dists = [max(0.0, to - frm) for _, frm, to in parts]
            total = sum(dists)
            acc, tcur = 0.0, t0
            for (si, frm, to), dd in zip(parts, dists):
                frac = (acc + dd) / total if total > 0 else 0.0
                tn = t0 + timedelta(seconds=span * frac)
                raw.append((si, tcur, tn, dd))
                tcur, acc = tn, acc + dd
        # 丢弃零长度片段(整段都为零时保留一条),再合并相邻同路段
        nonzero = [r for r in raw if r[3] > 1e-6]
        if nonzero:
            raw = nonzero
        if raw:
            merged: list[list] = []
            for si, te, tl, dd in raw:
                if merged and merged[-1][0] == si:
                    merged[-1][2] = tl
                    merged[-1][3] += dd
                else:
                    merged.append([si, te, tl, dd])
            self.visits.extend(tuple(m) for m in merged)
            self.ranges.append((self._run_start, self._run_start + len(pts) - 1,
                                pts[0].ts, pts[-1].ts))
        # 已结算段的采样点、候选与转移缓存立即释放
        self._reset_run()

    # --------------------------------------------------------------- 收尾
    def finish(self) -> dict:
        """结算末尾未结的连续段,汇总路径、缺口与统计。"""
        if self._run_pts:
            self._settle()
        n = self.n
        ranges = self.ranges
        gaps: list[dict] = []
        if n > 0:
            if not ranges:
                gaps.append({"start_time": fmt_ts(self.first_ts),
                             "end_time": fmt_ts(self.last_ts),
                             "reason": GAP_OUT_OF_RANGE})
            else:
                if ranges[0][0] > 0:
                    gaps.append({"start_time": fmt_ts(self.first_ts),
                                 "end_time": fmt_ts(ranges[0][2]),
                                 "reason": GAP_OUT_OF_RANGE})
                for g in range(len(ranges) - 1):
                    p_end, q_start = ranges[g][1], ranges[g + 1][0]
                    reason = GAP_DISCONNECTED if q_start == p_end + 1 else GAP_OUT_OF_RANGE
                    gaps.append({"start_time": fmt_ts(ranges[g][3]),
                                 "end_time": fmt_ts(ranges[g + 1][2]),
                                 "reason": reason})
                if ranges[-1][1] < n - 1:
                    gaps.append({"start_time": fmt_ts(ranges[-1][3]),
                                 "end_time": fmt_ts(self.last_ts),
                                 "reason": GAP_OUT_OF_RANGE})

        path_json = [
            {"seq": k,
             "segment_id": self.index.segments[si].segment_id,
             "enter_time": fmt_ts(te),
             "leave_time": fmt_ts(tl),
             "distance_m": round(dd, 3)}
            for k, (si, te, tl, dd) in enumerate(self.visits)
        ]
        for k, g in enumerate(gaps):
            g["seq"] = k

        return {
            "total_points": n,
            "matched_points": self.matched,
            "total_distance_m": round(sum(v[3] for v in self.visits), 3),
            "path": path_json,
            "gaps": gaps,
        }
