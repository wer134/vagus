"""
FastAPI — ZSM/ENI 폐쇄 루프 자율 제어 서버

ZSM 관리 서비스 구현 (절 번호는 대상 논문 KNOM Review 27(2) 기준):
  - Data Collection  : _fetch_snmp()
  - Analytics        : diagnose() — 이상탐지 + 근본원인분석
  - Intelligence     : MAML adapt_and_predict() — 의사결정
  - Orchestration    : _apply_ospf() — 행동 실행
  - AI Model Eval    : ModelPerformanceTracker — 모델 성능 자가진단

ENI 폐쇄 제어 루프 (OODA):
  Observe  → _fetch_snmp()
  Orient   → diagnose() + root_cause_analysis()  (SLA 규칙 + 인접도 RCA; IsolationForest는 /anomaly 전용)
  Decide   → MAML 행동 결정
  Act      → _apply_ospf()
"""
import os
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from statistics import mean, stdev

import httpx
import numpy as np
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from recovery_lab.routes import router as recovery_router

from anomaly_detector import (
    detector, diagnose, root_cause_analysis, security_detector,
    root_cause_analysis_v2, classify_links, ANALYTICS_VERSIONS,
)
from ospf_security import (
    ospf_monitor,
    OspfLsaPacket,
    AUTH_NONE,
    AUTH_SIMPLE,
    AUTH_CRYPTO_MD5,
    AUTH_CRYPTO_SHA256,
    REQUIRED_AUTH_TYPE,
    ACTIVE_KEY_ID,
    simulate_replay_attack,
    simulate_auth_downgrade,
    simulate_key_compromise_forge,
)
from routing_model import (
    Planner, estimate_demand, next_action, model_mismatch, reestimate_demand, DEMAND_MISMATCH_TOL,
)
from agents.baseline_drl import BaselineAgent
from agents.few_shot_agent import FewShotAgent
from topology import (
    NODES, LINKS, OSPF_COSTS, MAX_BW, MAX_LAT, MAX_COST, N_LINKS, N_NODES, NODE_LINKS as _NODE_LINKS,
)

SNMP_URL = os.environ.get("SNMP_URL", "http://127.0.0.1:5001")

baseline_agent = BaselineAgent()
few_shot_agent = FewShotAgent()

# ── §3.1.1.4 지능 서비스: 배포된 AI 모델 성능 자가 추적 ───────────────────────────────
class ModelPerformanceTracker:
    """
    ZSM: 'Deployed AI Model Performance Evaluation Service'
    MAML 모델의 실시간 성능을 추적하고 재학습 필요 여부를 판단한다.
    """
    def __init__(self, window: int = 20):
        self._rewards:      deque = deque(maxlen=window)
        self._ttr_list:     deque = deque(maxlen=window)
        self._sla_viol:     deque = deque(maxlen=window)
        self._anomaly_start: int | None = None
        self._step:         int = 0
        self._retrain_threshold_ttr = 50   # avg TTR > 50 → 재학습 권고
        self._retrain_threshold_sla = 0.7  # SLA 위반율 > 70% → 재학습 권고

    def record(self, reward: float, sla_violated: bool, resolved: bool = False):
        self._rewards.append(reward)
        self._sla_viol.append(1 if sla_violated else 0)
        self._step += 1
        if sla_violated and self._anomaly_start is None:
            self._anomaly_start = self._step
        elif not sla_violated and self._anomaly_start is not None:
            ttr = self._step - self._anomaly_start
            self._ttr_list.append(ttr)
            self._anomaly_start = None

    def status(self) -> dict:
        avg_reward = mean(self._rewards) if self._rewards else 0.0
        avg_ttr    = mean(self._ttr_list) if self._ttr_list else 0.0
        sla_rate   = mean(self._sla_viol) if self._sla_viol else 0.0
        needs_retrain = avg_ttr > self._retrain_threshold_ttr or \
                        sla_rate > self._retrain_threshold_sla
        return {
            "avg_reward":    round(avg_reward, 3),
            "avg_ttr":       round(avg_ttr, 1),
            "sla_viol_rate": round(sla_rate, 3),
            "needs_retrain": needs_retrain,
            "steps":         self._step,
        }


perf_tracker = ModelPerformanceTracker()

# 자율 루프 support buffer (MAML inner-loop)
# 전이 (obs, action, reward)는 "obs에서 action을 실제로 실행한 결과 reward를 받았다"일 때만
# 넣는다. 행동을 실행하지 않은 스텝(이상 없음/MAML 미학습/회복 대기)은 _prev_action=None으로
# 표시해 다음 스텝에서 버퍼에 넣지 않는다 — 이전에는 마지막 행동 인덱스(초기값 0=r1-r2@10)가
# 그대로 붙어 실행하지 않은 행동에 보상이 귀속됐다 (cowork/AUDIT_2026-09-09.md P6).
_support_buffer: list[tuple] = []
_MAX_SUPPORT    = 32
_prev_obs: np.ndarray | None = None
_prev_action: int | None = None
_buffer_skipped: int = 0   # 행동이 없어 버퍼에 넣지 않은 전이 수 (진단용)

# Analytics v3(계획기) 에피소드 상태 — /reset-buffer가 함께 초기화한다
_fault_memory: set[str] = set()      # 고장으로 판정된 적 있는 링크 (격리 후 손실이 빠져도 기억)
_planner: Planner | None = None      # 이번 에피소드의 수요 추정치로 만든 계획기
_planner_cache: dict[tuple, Planner] = {}

# FastAPI는 동기 핸들러를 스레드풀에서 돌린다 — 위 전역 상태와 detector 버퍼를 동시 /auto-step
# 호출로부터 보호한다 (cowork/AUDIT_2026-09-09.md C3). 폐쇄 루프는 본질적으로 순차다.
_loop_lock = threading.Lock()


@asynccontextmanager
async def lifespan(app: FastAPI):
    import sys
    out = lambda s: print(s, file=sys.stdout, flush=True)
    out("=" * 55)
    out("  ANM AI Engine - ZSM/ENI Closed-Loop Server")
    out("=" * 55)
    out(f"  Baseline PPO : {'ready' if baseline_agent.is_ready() else 'NOT READY — ' + (baseline_agent.load_error or 'checkpoint missing')}")
    out(f"  MAML Few-shot: {'ready' if few_shot_agent.is_ready() else 'NOT READY — ' + (few_shot_agent.load_error or 'checkpoint missing')}")
    out(f"  SNMP target  : {SNMP_URL}")
    out("=" * 55)
    yield


app = FastAPI(title="ANM AI Engine — ZSM/ENI", lifespan=lifespan)
app.include_router(recovery_router)
app.add_middleware(
    CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"],
)


# ── 스키마 ─────────────────────────────────────────────────────────────────────

class MetricPayload(BaseModel):
    nodeId:     str
    bandwidth:  float
    latency:    float
    packetLoss: float

class StatePayload(BaseModel):
    bandwidths: list[float]
    latencies:  list[float]
    ospfCosts:  list[float]  # 6개: r1-r2,r1-r3,r2-r3,r2-r4,r3-r4,r1-r4
    useFewShot: bool = False

class ActionResponse(BaseModel):
    targetLink:  str
    newOspfCost: int
    agentType:   str

class DiagnosisResponse(BaseModel):
    anomaly_detected: bool
    violated_nodes:   list[str]
    suspected_links:  list[str]
    unhandled_links:  list[str]
    root_cause_link:  str | None   # ZSM: Root Cause Analysis
    severity:         str
    reasoning:        str

class LsaCheckPayload(BaseModel):
    router_id: str
    seq_no:    int

class LsaCheckAuthPayload(BaseModel):
    router_id:  str
    seq_no:     int
    auth_type:  int = AUTH_NONE
    key_id:     int | None = None
    crypto_seq: int | None = None
    digest:     str | None = None

class SecurityMetricPayload(BaseModel):
    nodeId:           str
    bandwidth:        float
    latency:          float
    packetLoss:       float
    syn_ratio:        float = 0.0
    unique_src_count: float = 0.0
    pkt_rate:         float = 0.0

class OODAStepResponse(BaseModel):
    """ENI 폐쇄 루프 1 사이클 전체 응답 (OODA 라벨 포함)."""
    # Observe
    observe: dict
    # Orient
    orient:  DiagnosisResponse
    # Decide
    decide:  dict
    # Act
    act:     dict
    # 모델 자가진단 (ZSM AI Model Eval)
    model_status: dict
    # 전체 판단 근거
    reasoning_chain: str


# ── 헬퍼 ───────────────────────────────────────────────────────────────────────

def _obs_from_payload(bws, lats, costs) -> np.ndarray:
    """/action 페이로드(원시값) → 14차원 정규화 관측 벡터.

    _metrics_to_obs / NetworkEnv._obs_from_metrics와 동일 규약(bw/1000, lat/200,
    cost/200, clip 0~1). 과거에는 정규화 없이 원시값을 그대로 이어붙여 에이전트가
    학습 분포 밖 입력을 받았다.
    """
    arr = (
        [b / MAX_BW   for b in bws]
        + [l / MAX_LAT  for l in lats]
        + [c / MAX_COST for c in costs]
    )
    return np.clip(np.array(arr, dtype=np.float32), 0.0, 1.0)

def _metrics_to_obs(metrics: list[dict], ospf_map: dict) -> np.ndarray:
    mm = {m["nodeId"]: m for m in metrics}
    bws   = [mm.get(n, {}).get("bandwidth",  500.0) / MAX_BW  for n in NODES]
    lats  = [mm.get(n, {}).get("latency",     10.0) / MAX_LAT for n in NODES]
    costs = [ospf_map.get(lk, 10) / MAX_COST for lk in LINKS]
    return np.clip(np.array(bws + lats + costs, dtype=np.float32), 0.0, 1.0)

def _decode_action(action_idx: int):
    link_idx, cost_idx = divmod(action_idx, len(OSPF_COSTS))
    return LINKS[link_idx], OSPF_COSTS[cost_idx]

def _tick_snmp() -> int | None:
    """시뮬레이션 시간을 1스텝 진행 (lockstep 시계). OODA 1사이클 = 1틱.

    관측(GET /metrics)은 순수 조회이므로 시간은 여기서만 흐른다 — 외부 관측자(대시보드,
    collector, 실험 스크립트의 검증 조회)가 시뮬레이션을 가속하지 않는다.
    실장비 연동 시에는 no-op (시계가 물리 세계에 있음).
    """
    try:
        with httpx.Client(timeout=2.0) as c:
            r = c.post(f"{SNMP_URL}/debug/tick")
            return r.json().get("tick") if r.status_code == 200 else None
    except Exception:
        return None

class ObservationUnavailable(Exception):
    """장비/에이전트에서 관측을 얻지 못했다 — 절대 '정상'으로 대체하지 않는다."""


def _fetch_snmp() -> tuple[list[dict], dict]:
    """관측 수집. 실패하면 ObservationUnavailable을 던진다.

    이전에는 실패 시 '정상' 기본값(bw 500, lat 10, loss 0)을 돌려줘 장비 다운·네트워크 단절이
    "SLA 정상, 조치 불필요"로 보고됐다 — 자율 관리 시스템에서 가장 위험한 실패 모드다
    (cowork/AUDIT_2026-09-09.md C1). 호출측은 503으로 응답한다.
    """
    try:
        with httpx.Client(timeout=2.0) as c:
            r1 = c.get(f"{SNMP_URL}/metrics");    r1.raise_for_status()
            r2 = c.get(f"{SNMP_URL}/ospf/costs"); r2.raise_for_status()
            metrics  = r1.json()
            ospf_map = {k: int(v) for k, v in r2.json().items()}
    except Exception as e:
        raise ObservationUnavailable(f"SNMP agent {SNMP_URL} unreachable: {type(e).__name__}: {e}") from e
    if not isinstance(metrics, list) or len(metrics) != N_NODES or len(ospf_map) != N_LINKS:
        raise ObservationUnavailable(
            f"관측 형식 오류: metrics={len(metrics) if isinstance(metrics, list) else type(metrics)} "
            f"(기대 {N_NODES}), ospf={len(ospf_map)} (기대 {N_LINKS})"
        )
    return metrics, ospf_map


def _fetch_link_metrics() -> list[dict]:
    """링크(인터페이스) 단위 관측 — Analytics v2 전용. 실패하면 ObservationUnavailable."""
    try:
        with httpx.Client(timeout=2.0) as c:
            r = c.get(f"{SNMP_URL}/metrics/links"); r.raise_for_status()
            links = r.json()
    except Exception as e:
        raise ObservationUnavailable(f"링크 관측 실패: {type(e).__name__}: {e}") from e
    if not isinstance(links, list) or {m.get("linkId") for m in links} != set(LINKS):
        raise ObservationUnavailable(f"링크 관측 형식 오류: {links!r:.200}")
    return links


def _get_planner(demand: dict) -> Planner:
    key = tuple(round(v, 3) for v in demand.values())
    if key not in _planner_cache:
        if len(_planner_cache) >= 64:
            _planner_cache.clear()
        _planner_cache[key] = Planner(demand)
    return _planner_cache[key]


def _plan_v3(link_metrics: list[dict], ospf_map: dict, root_cause: str | None, adaptive: bool = False):
    """Analytics v3: 라우팅 모델로 cost 배치를 탐색해 이번 사이클의 조치를 고른다.

    반환 (조치 | None, 설명). 수요를 추정하지 못했거나 풀이가 없으면 v2 규칙(고장 링크 격리)으로
    물러난다 — 계획기가 답을 못 낸다고 고장 링크를 방치하지는 않는다.
    """
    global _planner
    _fault_memory.update(lk for lk, s in classify_links(link_metrics).items() if s == "fault")
    fallback = (root_cause, 100) if root_cause else None

    if _planner is None:
        demand = estimate_demand(link_metrics, ospf_map)
        if demand is None:
            return fallback, "v3: 수요 추정 불가(cost 비균일) → v2 규칙"
        _planner = _get_planner(demand)
    elif adaptive:
        # v4: 관측 부하가 모델 예측과 어긋나면 수요 추정이 낡은 것이다 → 다시 추정하고 다시 계획한다
        gap = model_mismatch(_planner.demand, ospf_map, link_metrics)
        if gap > DEMAND_MISMATCH_TOL:
            _planner = _get_planner(reestimate_demand(_planner.demand, ospf_map, link_metrics))

    capacity = {m["linkId"]: m["capacity"] for m in link_metrics}
    # v4는 추정 수요로 풀이가 없다고 나와도 가장 덜 나쁜 배치로 움직인다 — 움직여야 추정이 고쳐진다
    changes = _planner.plan(ospf_map, capacity, set(_fault_memory), best_effort=adaptive)
    if changes is None:
        return fallback, f"v3: 풀이 없음(고장={sorted(_fault_memory)}) → v2 규칙"
    act = next_action(changes, _fault_memory)
    if act is None:
        return None, "v3: 현재 배치가 계획을 만족 — 회복 대기"
    return act, f"v3: 계획 {changes} 중 {act[0]}@{act[1]}"


def _apply_ospf(link: str, cost: int) -> tuple[bool, str | None]:
    """OSPF cost 적용. (성공 여부, 오류 메시지) — 실패를 삼키지 않고 응답의 act에 반영한다."""
    try:
        with httpx.Client(timeout=2.0) as c:
            r = c.put(f"{SNMP_URL}/ospf/costs/{link}", json={"cost": cost})
            if r.status_code != 200:
                return False, f"HTTP {r.status_code}: {r.text[:200]}"
            return True, None
    except Exception as e:
        return False, f"{type(e).__name__}: {e}"

# ── 엔드포인트 ─────────────────────────────────────────────────────────────────

@app.get("/health")
def health():
    return {
        "status":         "ok",
        "baseline_ready": baseline_agent.is_ready(),
        "maml_ready":     few_shot_agent.is_ready(),
        "baseline_load_error": baseline_agent.load_error,
        "maml_load_error":     few_shot_agent.load_error,
        "model_status":   perf_tracker.status(),
    }

@app.post("/anomaly")
def analyze_anomaly(metric: MetricPayload):
    detector.update(metric.bandwidth, metric.latency, metric.packetLoss)
    is_anom = detector.is_anomaly(metric.bandwidth, metric.latency, metric.packetLoss)
    return {"isAnomaly": is_anom, "nodeId": metric.nodeId}

@app.post("/action", response_model=ActionResponse)
def decide_action(state: StatePayload):
    """수동 행동 결정 (대시보드 버튼·orchestrator-service용)."""
    # 차원 검증 — 잘못된 길이(예: cost를 노드 수 4개로 보내는 클라이언트)는
    # 조용한 오작동 대신 명확한 400으로 거부한다.
    if (len(state.bandwidths) != N_NODES
            or len(state.latencies) != N_NODES
            or len(state.ospfCosts) != N_LINKS):
        raise HTTPException(
            400,
            f"관측 차원 불일치: bandwidths={len(state.bandwidths)} (기대 {N_NODES}), "
            f"latencies={len(state.latencies)} (기대 {N_NODES}), "
            f"ospfCosts={len(state.ospfCosts)} (기대 {N_LINKS}, 링크 순서 {LINKS})",
        )
    obs = _obs_from_payload(state.bandwidths, state.latencies, state.ospfCosts)
    if state.useFewShot:
        if not few_shot_agent.is_ready():
            raise HTTPException(503, "Few-shot agent not trained")
        with _loop_lock:
            support = list(_support_buffer[-32:])
        if len(support) >= 4:
            action_idx = few_shot_agent.adapt_and_predict(support, obs, adapt_steps=2)
        else:
            action_idx = few_shot_agent.predict(obs)
        agent_type = "maml"
    else:
        if not baseline_agent.is_ready():
            raise HTTPException(503, "Baseline agent not trained")
        action_idx = baseline_agent.predict(obs)
        agent_type = "ppo"
    link, cost = _decode_action(action_idx)
    return ActionResponse(targetLink=link, newOspfCost=cost, agentType=agent_type)

@app.get("/diagnose", response_model=DiagnosisResponse)
def diagnose_now():
    try:
        metrics, ospf_map = _fetch_snmp()
    except ObservationUnavailable as e:
        raise HTTPException(503, str(e))
    for m in metrics: detector.update(m["bandwidth"], m["latency"], m["packetLoss"])
    result = diagnose(metrics, ospf_map)
    result["root_cause_link"] = root_cause_analysis(result, ospf_map)
    return DiagnosisResponse(**result)

@app.get("/model-status")
def model_status():
    """§3.1.1.4 지능 서비스: Deployed AI Model Performance Evaluation."""
    return perf_tracker.status()

@app.post("/auto-step", response_model=OODAStepResponse)
def auto_step(disable_analytics: bool = False, disable_maml: bool = False,
              analytics_version: int = 1):
    """
    analytics_version=2: 근본 원인 분석에 링크 단위 관측(GET /metrics/links)을 쓴다
    (cowork/ROADMAP.md A-1). analytics_version=3: 2의 진단에 더해 라우팅 모델 계획기가 조치를
    고른다 (routing_model.py — disable_maml=true에서만). analytics_version=4: 3에 더해 관측 부하가
    모델과 어긋나면 수요를 다시 추정한다. 기본값 1은 노드 지표만 쓰는 기존 동작이며, 링크 관측을 아예
    읽지 않으므로 이전 결과와 같다.

    ENI 폐쇄 루프 1 사이클 — OODA 패러다임 완전 구현.

    Observe : SNMP 메트릭 수집 (실패 시 503 — 정상값으로 대체하지 않음)
    Orient  : 이상 감지(SLA 규칙) + 근본 원인 분석 (ZSM Analytics)
    Decide  : MAML inner-loop 적응 → 행동 결정 (ZSM Intelligence)
    Act     : OSPF 변경 실행 (ZSM Orchestration) — 실패는 act.applied=False, act.error
    + ZSM AI Model Eval: 모델 성능 자가진단
    """
    if analytics_version not in ANALYTICS_VERSIONS:
        raise HTTPException(400, f"analytics_version must be one of {list(ANALYTICS_VERSIONS)}")
    if analytics_version >= 3 and not disable_maml:
        raise HTTPException(400, "analytics_version>=3 (planner) is defined only with disable_maml=true")
    with _loop_lock:
        return _auto_step_locked(disable_analytics, disable_maml, analytics_version)


def _auto_step_locked(disable_analytics: bool, disable_maml: bool,
                      analytics_version: int = 1) -> "OODAStepResponse":
    global _support_buffer, _prev_obs, _prev_action, _buffer_skipped

    # ══ Observe ══════════════════════════════════════════════════════
    t0 = time.time()
    sim_tick = _tick_snmp()          # 사이클당 정확히 1틱
    try:
        metrics, ospf_map = _fetch_snmp()
        link_metrics = _fetch_link_metrics() if analytics_version >= 2 else None
    except ObservationUnavailable as e:
        raise HTTPException(503, str(e))
    obs = _metrics_to_obs(metrics, ospf_map)
    for m in metrics: detector.update(m["bandwidth"], m["latency"], m["packetLoss"])

    observe_out = {
        "nodes": {m["nodeId"]: {
            "latency_ms":   round(m["latency"],    2),
            "bandwidth_mb": round(m["bandwidth"],  1),
            "packet_loss":  round(m["packetLoss"], 4),
        } for m in metrics},
        "ospf": ospf_map,
        "sim_tick": sim_tick,
        "elapsed_ms": round((time.time() - t0) * 1000, 1),
    }

    # ══ Orient — 이상 감지 + 근본 원인 분석 ══════════════════════════
    diag = diagnose(metrics, ospf_map)
    if link_metrics is not None:
        root_cause = root_cause_analysis_v2(link_metrics, ospf_map) if diag["anomaly_detected"] else None
        link_state = classify_links(link_metrics)
        observe_out["links"] = {m["linkId"]: {
            "utilization": m["utilization"], "packet_loss": m["packetLoss"],
            "state": link_state[m["linkId"]],
        } for m in link_metrics}
        diag["reasoning"] += f"  →  [v2] 링크 상태={ {k: v for k, v in link_state.items() if v != 'normal'} }"
    else:
        root_cause = root_cause_analysis(diag, ospf_map)
    diag["root_cause_link"] = root_cause
    orient_out = DiagnosisResponse(**diag)

    # reward 계산 + support buffer 갱신
    from reward import compute_reward
    reward = compute_reward(
        latencies     = [m["latency"]    for m in metrics],
        bandwidths    = [m["bandwidth"]  for m in metrics],
        packet_losses = [m["packetLoss"] for m in metrics],
    )
    sla_violated = diag["anomaly_detected"]
    perf_tracker.record(reward, sla_violated)

    if _prev_obs is not None:
        if _prev_action is not None:
            _support_buffer.append((_prev_obs, _prev_action, float(reward)))
            if len(_support_buffer) > _MAX_SUPPORT:
                _support_buffer.pop(0)
        else:
            _buffer_skipped += 1
    _prev_obs = obs.copy()
    _prev_action = None   # 이 스텝에서 행동을 실행하면 아래에서 다시 설정된다

    # ══ 이상 없으면 조치 없이 반환 ═══════════════════════════════════
    if not diag["anomaly_detected"]:
        chain = (
            f"[Observe] 전 노드 정상  →  "
            f"[Orient] SLA 위반 없음  →  "
            f"[Decide] 조치 불필요  →  "
            f"[Act] OSPF 유지"
        )
        return OODAStepResponse(
            observe=observe_out, orient=orient_out,
            decide={"action": None, "reason": "no anomaly"},
            act={"applied": False},
            model_status=perf_tracker.status(),
            reasoning_chain=chain,
        )

    # ══ Decide — MAML 행동 결정 ══════════════════════════════════════
    if disable_maml:
        # Analytics-only: root cause에 cost=100 직접 적용.
        # root cause가 None이면 "이미 조치됨 — 회복 대기"이므로 아무것도 하지 않는다.
        # (개정 전에는 unhandled[0]에 cost=100을 걸어 정상 링크를 망가뜨렸다 — AUDIT P2)
        if analytics_version >= 3:
            planned, plan_note = _plan_v3(link_metrics, ospf_map, root_cause,
                                          adaptive=(analytics_version == 4))
        else:
            planned, plan_note = ((root_cause, 100) if root_cause else None), ""
        if not planned:
            chain = (
                f"[Observe] 위반노드={diag['violated_nodes']}  →  "
                f"[Orient] 근본원인={root_cause} (조치할 것 없음 — 이미 대응됐거나 회복 중) {plan_note}  →  "
                f"[Decide/Analytics-only] 회복 대기  →  [Act] OSPF 유지"
            )
            return OODAStepResponse(
                observe=observe_out, orient=orient_out,
                decide={"action": None, "reason": "recovering — root cause already handled",
                        "adapt_note": "Analytics-only (MAML disabled)"},
                act={"applied": False},
                model_status=perf_tracker.status(),
                reasoning_chain=chain,
            )
        link, cost = planned
        action_idx = LINKS.index(link) * len(OSPF_COSTS) + OSPF_COSTS.index(cost)
        adapt_note = "Analytics-only (MAML disabled)" + (f" — {plan_note}" if plan_note else "")
        applied, act_err = _apply_ospf(link, cost)
        _prev_action = action_idx if applied else None
        chain = (
            f"[Observe] 위반노드={diag['violated_nodes']}  →  "
            f"[Orient] 근본원인={root_cause}  →  "
            f"[Decide/Analytics-only] {link} cost={cost}  →  "
            f"[Act] {'OSPF 적용 완료' if applied else 'OSPF 적용 실패: ' + str(act_err)}"
        )
        return OODAStepResponse(
            observe=observe_out, orient=orient_out,
            decide={"action": {"link": link, "cost": cost}, "adapt_note": adapt_note},
            act={"applied": applied, "link": link, "cost": cost,
                 "prev_cost": ospf_map.get(link), "changed": applied and ospf_map.get(link) != cost,
                 "error": act_err},
            model_status=perf_tracker.status(),
            reasoning_chain=chain,
        )

    if not few_shot_agent.is_ready():
        return OODAStepResponse(
            observe=observe_out, orient=orient_out,
            decide={"action": None, "reason": "MAML not trained"},
            act={"applied": False},
            model_status=perf_tracker.status(),
            reasoning_chain=diag["reasoning"] + "  →  [Decide] MAML 미학습",
        )

    if len(_support_buffer) >= 4:
        action_idx = few_shot_agent.adapt_and_predict(
            _support_buffer[-32:], obs, adapt_steps=3
        )
        adapt_note = f"inner-loop 적응 ({len(_support_buffer)} samples, skipped={_buffer_skipped})"
    else:
        action_idx = few_shot_agent.predict(obs)
        adapt_note = "meta-init 직접 사용"

    link, cost = _decode_action(action_idx)

    # ZSM Analytics → Intelligence 가이드:
    # root cause가 고신뢰(위반 노드 양쪽 인접)이고 MAML 결정이 다른 링크이면 보정.
    alignment = ""
    if not disable_analytics and root_cause and root_cause != link and root_cause in LINKS:
        violated_set = set(diag.get("violated_nodes", []))
        nodes_sharing_root = sum(1 for n in violated_set if root_cause in _NODE_LINKS.get(n, []))
        if nodes_sharing_root >= 2:
            rc_idx   = LINKS.index(root_cause)
            cost_idx = OSPF_COSTS.index(100) if 100 in OSPF_COSTS else len(OSPF_COSTS) - 2
            action_idx = rc_idx * len(OSPF_COSTS) + cost_idx
            link, cost = LINKS[rc_idx], OSPF_COSTS[cost_idx]
            alignment = f" [Analytics override: root_cause={root_cause}]"
            adapt_note += " + Analytics-guided"
        else:
            alignment = f" (근본원인={root_cause} vs MAML={link})"

    # ══ Act — OSPF 변경 ══════════════════════════════════════════════
    applied, act_err = _apply_ospf(link, cost)
    _prev_action = action_idx if applied else None   # 실제로 실행된 행동만 버퍼에 기록

    chain = (
        f"[Observe] 위반노드={diag['violated_nodes']}  →  "
        f"[Orient] 의심링크={diag['suspected_links']} 근본원인={root_cause}  →  "
        f"[Decide/{adapt_note}] {link} cost={cost}{alignment}  →  "
        f"[Act] {'OSPF 적용 완료' if applied else 'OSPF 적용 실패: ' + str(act_err)}"
    )

    model_st = perf_tracker.status()
    if model_st["needs_retrain"]:
        chain += "  ⚠ 모델 성능 저하 감지 — 재학습 권고"

    return OODAStepResponse(
        observe=observe_out,
        orient=orient_out,
        decide={"action": {"link": link, "cost": cost}, "adapt_note": adapt_note},
        act={"applied": applied, "link": link, "cost": cost,
             "prev_cost": ospf_map.get(link), "changed": applied and ospf_map.get(link) != cost,
             "error": act_err},
        model_status=model_st,
        reasoning_chain=chain,
    )

# ── OSPF 보안 ──────────────────────────────────────────────────────────────────

@app.post("/ospf/lsa-check")
def lsa_check(payload: LsaCheckPayload):
    """
    LSA 수신 시 위조 여부 검사.

    탐지 규칙: 미등록 라우터 ID / 시퀀스 번호 점프 / LSA flooding
    """
    return ospf_monitor.check_lsa(payload.router_id, payload.seq_no)


@app.get("/ospf/security-status")
def ospf_security_status():
    """최근 OSPF 보안 알림 목록 반환."""
    return {"recent_alerts": ospf_monitor.recent_alerts(20)}


@app.post("/debug/fake-lsa")
def inject_fake_lsa(router_id: str = "r99", seq_no: int = 99999):
    """데모용: 위조 LSA 주입 시뮬레이션."""
    return ospf_monitor.inject_fake_lsa(router_id, seq_no)


@app.post("/ospf/lsa-check-auth")
def lsa_check_auth(payload: LsaCheckAuthPayload):
    """
    인증(MD5/SHA256) 포함 LSA 검증 — RFC 2328 Appendix D / RFC 5709.

    인증 실패(미인증/다운그레이드/다이제스트 불일치/재생/약한 알고리즘) 시 즉시 의심 처리.
    인증을 통과한 LSA에는 기존 콘텐츠 이상 탐지(seq_jump 등)도 추가 적용한다.
    """
    packet = OspfLsaPacket(
        router_id=payload.router_id,
        seq_no=payload.seq_no,
        auth_type=payload.auth_type,
        key_id=payload.key_id,
        crypto_seq=payload.crypto_seq,
        digest=payload.digest,
    )
    return ospf_monitor.check_lsa_authenticated(packet)


@app.get("/ospf/auth-config")
def ospf_auth_config():
    """현재 OSPF 인증 정책 조회 (요구 알고리즘, 활성 key_id)."""
    return {
        "required_auth_type": REQUIRED_AUTH_TYPE,
        "active_key_id":      ACTIVE_KEY_ID,
        "auth_types": {
            "none":         AUTH_NONE,
            "simple":       AUTH_SIMPLE,
            "crypto_md5":   AUTH_CRYPTO_MD5,
            "crypto_sha256": AUTH_CRYPTO_SHA256,
        },
    }


@app.post("/debug/ospf-attack/replay")
def ospf_attack_replay(router_id: str = "r1"):
    """데모용: 정상 서명된 LSA를 그대로 재전송하는 재생 공격 시뮬레이션."""
    return simulate_replay_attack(ospf_monitor, router_id)


@app.post("/debug/ospf-attack/downgrade")
def ospf_attack_downgrade(router_id: str = "r1"):
    """데모용: 인증 없는 LSA로 다운그레이드를 시도하는 공격 시뮬레이션."""
    return simulate_auth_downgrade(ospf_monitor, router_id)


@app.post("/debug/ospf-attack/key-compromise")
def ospf_attack_key_compromise(router_id: str = "r1"):
    """데모용: 유출된 키로 유효 서명을 위조해 비정상 시퀀스를 주입하는 공격 시뮬레이션."""
    return simulate_key_compromise_forge(ospf_monitor, router_id)


# ── 트래픽 기반 보안 탐지 ───────────────────────────────────────────────────────

@app.post("/security/detect")
def security_detect(metric: SecurityMetricPayload):
    """
    보안 피처 기반 공격 탐지.

    IsolationForest + 임계치 규칙으로 DDoS / 포트스캔을 탐지하고
    공격 확인 시 시뮬레이션 OpenFlow 차단 룰을 반환한다.
    """
    # 판정 → 학습 순서. 이전에는 update() 후 detect()라 판정 대상 샘플이 이미 학습셋에
    # 포함된 채 판정됐다 (cowork/AUDIT_2026-09-09.md P4). 레이블 없이 모든 샘플로 학습하므로
    # 공격이 지속되면 공격이 '정상'으로 학습되는 문제는 남아 있다 — cowork/SECURITY.md §5 참고.
    result = security_detector.detect(
        metric.bandwidth, metric.latency, metric.packetLoss,
        metric.syn_ratio, metric.unique_src_count, metric.pkt_rate,
    )
    security_detector.update(
        metric.bandwidth, metric.latency, metric.packetLoss,
        metric.syn_ratio, metric.unique_src_count, metric.pkt_rate,
    )
    response_action = None
    if result["is_threat"]:
        response_action = {
            "type":   "openflow_block",
            "match":  {"node": metric.nodeId, "attack_type": result["attack_type"]},
            "action": "DROP",
            "note":   "시뮬레이션 OpenFlow 차단 룰 (데모)",
        }
    return {**result, "nodeId": metric.nodeId, "response_action": response_action}


@app.get("/security/status")
def security_status():
    """통합 보안 상태: OSPF 알림 + 트래픽 탐지 모델 상태."""
    return {
        "ospf_alerts":      ospf_monitor.recent_alerts(10),
        "traffic_trained":  security_detector._trained,
    }


@app.post("/reset-buffer")
def reset_buffer():
    global _support_buffer, _prev_obs, _prev_action, _buffer_skipped, _planner
    with _loop_lock:
        _support_buffer, _prev_obs, _prev_action, _buffer_skipped = [], None, None, 0
        _fault_memory.clear()
        _planner = None
    return {"result": "buffer reset"}

@app.get("/live-results")
def live_results():
    """ZSM 실시간 결과 — summary.json 기반 + perf_tracker 실시간 MAML 성능 반영."""
    import json
    from pathlib import Path

    summary_path = Path(__file__).parent.parent / "experiments" / "results" / "summary.json"
    base: dict = {}
    if summary_path.exists():
        with open(summary_path, encoding="utf-8") as f:
            base = json.load(f)

    ms = perf_tracker.status()
    live_ttr = list(perf_tracker._ttr_list)
    if live_ttr:
        fewshot = dict(base.get("fewshot", {}))
        fewshot.update({
            "avg_ttr":    round(ms["avg_ttr"], 2),
            "ttr_list":   live_ttr,
            "avg_reward": ms["avg_reward"],
            "success_rate": round(
                sum(1 for t in live_ttr if t < 30) / len(live_ttr) * 100, 1
            ),
            "note": f"[실시간] steps={ms['steps']} sla_rate={ms['sla_viol_rate']:.2f}",
        })
        base["fewshot"] = fewshot

    base["_live"] = True
    base["_perf"] = ms
    return base


if __name__ == "__main__":
    import uvicorn
    port = int(os.environ.get("AI_ENGINE_PORT", 8000))
    uvicorn.run("api_server:app", host="0.0.0.0", port=port, reload=False)
