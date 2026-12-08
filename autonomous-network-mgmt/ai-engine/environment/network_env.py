"""NetworkEnv — gymnasium.Env 구현.

State  : obs_version=1 (기본) [bw×N_NODES, lat×N_NODES, ospf_cost×N_LINKS]  (정규화 float32, 14차원)
         obs_version=2 위 14차원 + [link_util×N_LINKS, link_loss×N_LINKS] = 26차원
           (cowork/ROADMAP.md A-1 — 링크 단위 관측. util/2, loss/0.05, clip 0~1)
Action : Discrete — (link_idx × cost_idx) 단일 정수 인코딩
           action = link_idx * len(OSPF_COSTS) + cost_idx

local_mode=True (학습 기본값):
  HTTP 없이 metric_generator 모듈을 직접 호출 → 매우 빠름 (WSL HTTP 지연 회피)
local_mode=False (평가/실서비스):
  Mock SNMP REST API 호출 (외부 서버 연동 시 이 모드 사용)

시뮬레이션 시간: step()이 행동 적용 후 tick()을 정확히 1회 호출한다. 관측
(_fetch_raw_metrics)은 순수 조회라 평가 스크립트가 로깅용으로 메트릭을 다시 읽어도
시간이 흐르지 않는다 (cowork/AUDIT_2026-09-09.md P1).
"""
import importlib
import sys
import os
import time
from typing import Any

import numpy as np
import gymnasium as gym
from gymnasium import spaces

# ── 상수 (단일 출처: ai-engine/topology.py) ──────────────────────────────────
_AI_ENGINE_DIR = os.path.join(os.path.dirname(__file__), "..")
if _AI_ENGINE_DIR not in sys.path:
    sys.path.insert(0, _AI_ENGINE_DIR)
from topology import (  # noqa: E402
    NODES, LINKS, OSPF_COSTS, N_NODES, N_LINKS, MAX_BW, MAX_LAT, MAX_COST,
)

# 관측 v2 정규화 상한 (링크 이용률·손실)
MAX_LINK_UTIL = 2.0
MAX_LINK_LOSS = 0.05

ANOMALY_PROB        = 0.03
ANOMALY_CLEAR_STEPS = 120

# metric_generator 모듈 경로
_MG_PATH = os.path.join(os.path.dirname(__file__), "..", "..", "simulation")


def _load_mg():
    """metric_generator 모듈 로드 (local_mode 전용)."""
    if _MG_PATH not in sys.path:
        sys.path.insert(0, _MG_PATH)
    return importlib.import_module("metric_generator")


class NetworkEnv(gym.Env):
    """네트워크 관리 환경.

    local_mode=True : metric_generator 직접 호출 (학습용, 빠름)
    local_mode=False: HTTP REST 호출 (평가/실서비스용)
    """

    metadata = {"render_modes": []}

    def __init__(
        self,
        snmp_base_url: str = "http://localhost:5001",
        max_steps: int = 200,
        fast_mode: bool = False,
        inject_anomalies: bool = True,
        local_mode: bool = True,
        train_links: list[str] | None = None,  # None=전체, 지정 시 해당 링크만 이상 주입
        sim_seed: int | None = None,           # 시뮬레이터 노이즈 스트림 시드 (재현성)
        obs_version: int = 1,                  # 2 = 링크 이용률·손실 12차원 추가 (ROADMAP A-1)
        inject_on_reset: bool = False,         # reset마다 train_links 중 하나에 장애 주입
    ):
        super().__init__()
        self.snmp_url        = snmp_base_url
        self.max_steps       = max_steps
        self._fast_mode      = fast_mode
        self._inject_anomalies = inject_anomalies
        # 에피소드마다 반드시 "고칠 것"이 있게 한다 (태스크 프로토콜 v2).
        # 기존 학습은 스텝마다 확률 0.03으로 주입해 에피소드의 41%에 장애가 아예 없었고,
        # 평가(run_experiment._run_episode)가 step 0에 지정 링크로 주입하는 것과 어긋났다
        # (experiments/training_design_audit.py D-B/D-C). 관측·행동·보상 계약은 그대로다.
        self._inject_on_reset = inject_on_reset
        # 링크를 무작위로 뽑으면 커버리지가 균등하지 않다. MAML은 반복마다 TRAIN 링크를
        # 1회씩 순회하므로, 같은 커리큘럼이 되려면 이쪽도 순회여야 한다
        # (experiments/v2_design_check.py V-3).
        self._reset_link_idx = 0
        self._local_mode     = local_mode
        self._train_links    = train_links or LINKS
        self._step           = 0
        self._anomaly_timers: dict[str, int] = {}
        self._ospf_costs     = {lk: 10 for lk in LINKS}

        if obs_version not in (1, 2):
            raise ValueError(f"obs_version은 1 또는 2여야 합니다: {obs_version!r}")
        self.obs_version = obs_version
        obs_dim = 2 * N_NODES + N_LINKS  # 14
        if obs_version == 2:
            obs_dim += 2 * N_LINKS       # 26
        self.observation_space = spaces.Box(0.0, 1.0, shape=(obs_dim,), dtype=np.float32)
        self.action_space      = spaces.Discrete(N_LINKS * len(OSPF_COSTS))

        # local_mode: 모듈 직접 로드
        if local_mode:
            self._mg = _load_mg()
            self._client = None
        else:
            import httpx
            self._client = httpx.Client(timeout=5.0)
            self._mg     = None

        # 시뮬레이터 노이즈 스트림을 한 번만 시드한다. torch/numpy/random을 시드해도
        # metric_generator의 `_rng`는 별도 스트림이라, 이걸 빼먹으면 같은 seed로 학습해도
        # 결과가 달라진다 (2026-09-13 발견). 이후 reset()은 seed 없이 부르므로 스트림이
        # 이어지고, 에피소드마다 다르되 전체 시퀀스는 재현된다.
        if sim_seed is not None:
            self._seed_backend(sim_seed)

    # ── gymnasium API ────────────────────────────────────────────────────────

    def reset(self, *, seed=None, options=None):
        super().reset(seed=seed)
        self._step = 0
        self._anomaly_timers = {}
        self._ospf_costs = {lk: 10 for lk in LINKS}
        self._reset_backend()
        if self._inject_on_reset:
            link = self._train_links[self._reset_link_idx % len(self._train_links)]
            self._reset_link_idx += 1
            self.inject_anomaly(link)
        return self._get_obs(), {}

    def step(self, action: int):
        link_idx, cost_idx = divmod(action, len(OSPF_COSTS))
        link = LINKS[link_idx]
        cost = OSPF_COSTS[cost_idx]

        self._set_ospf_cost(link, cost)
        self._ospf_costs[link] = cost

        if self._inject_anomalies:
            self._maybe_inject_anomaly()
            self._tick_anomaly_timers()

        if not self._fast_mode:
            time.sleep(0.05)

        self._tick()                      # 행동 → 1틱 → 관측
        metrics = self._fetch_raw_metrics()
        obs     = self._obs_from_metrics(metrics)   # v2면 링크 관측도 여기서 읽는다

        from reward import compute_reward
        reward = compute_reward(
            latencies     = [m["latency"]    for m in metrics],
            bandwidths    = [m["bandwidth"]  for m in metrics],
            packet_losses = [m["packetLoss"] for m in metrics],
        )

        self._step += 1
        truncated = self._step >= self.max_steps
        info = {
            "step": self._step, "link": link, "cost": cost,
            "anomalies": list(self._anomaly_timers.keys()),
        }
        return obs, reward, False, truncated, info

    def close(self):
        if self._client:
            self._client.close()

    def inject_anomaly(self, link: str | None = None) -> str:
        import random as _r
        target = link if link else _r.choice(LINKS)
        self._inject_congestion(target)
        self._anomaly_timers[target] = ANOMALY_CLEAR_STEPS
        return target

    # ── 내부 헬퍼 ─────────────────────────────────────────────────────────────

    def _seed_backend(self, sim_seed: int):
        if self._local_mode:
            self._mg.reset_state(seed=sim_seed)
        else:
            try:
                self._client.post(f"{self.snmp_url}/debug/reset", json={"seed": sim_seed})
            except Exception:
                pass

    def _reset_backend(self):
        if self._local_mode:
            self._mg.reset_state()
            for lk in LINKS:
                self._mg.set_ospf_cost(lk, 10)
        else:
            try:
                self._client.post(f"{self.snmp_url}/debug/reset")
                for lk in LINKS:
                    self._client.put(f"{self.snmp_url}/ospf/costs/{lk}", json={"cost": 10})
            except Exception:
                pass

    def _maybe_inject_anomaly(self):
        import random as _r
        if _r.random() < ANOMALY_PROB and len(self._anomaly_timers) < 2:
            lk = _r.choice(self._train_links)
            self._inject_congestion(lk)
            self._anomaly_timers[lk] = ANOMALY_CLEAR_STEPS

    def _tick_anomaly_timers(self):
        expired = [lk for lk, t in self._anomaly_timers.items() if t <= 1]
        for lk in expired:
            self._clear_congestion(lk)
            del self._anomaly_timers[lk]
        for lk in list(self._anomaly_timers):
            if lk not in expired:
                self._anomaly_timers[lk] -= 1

    def _inject_congestion(self, link: str):
        if self._local_mode:
            self._mg.inject_congestion(link)
        else:
            try:
                self._client.post(f"{self.snmp_url}/debug/congestion/{link}")
            except Exception:
                pass

    def _clear_congestion(self, link: str):
        if self._local_mode:
            self._mg.clear_congestion(link)
        else:
            try:
                self._client.delete(f"{self.snmp_url}/debug/congestion/{link}")
            except Exception:
                pass

    def _tick(self):
        if self._local_mode:
            self._mg.tick()
        else:
            try:
                self._client.post(f"{self.snmp_url}/debug/tick")
            except Exception:
                pass

    def _set_ospf_cost(self, link: str, cost: int):
        if self._local_mode:
            self._mg.set_ospf_cost(link, cost)
        else:
            try:
                self._client.put(f"{self.snmp_url}/ospf/costs/{link}", json={"cost": cost})
            except Exception:
                pass

    def _fetch_raw_metrics(self) -> list[dict]:
        if self._local_mode:
            return self._mg.get_all_metrics()
        # HTTP 모드에서 관측 실패는 예외다 — 가짜 '정상' 관측으로 대체하면 에이전트가
        # 장애를 정상으로 학습/판단한다 (cowork/AUDIT_2026-09-09.md C1).
        resp = self._client.get(f"{self.snmp_url}/metrics")
        resp.raise_for_status()
        return resp.json()

    def _get_obs(self) -> np.ndarray:
        return self._obs_from_metrics(self._fetch_raw_metrics())

    def _obs_from_metrics(self, metrics: list[dict]) -> np.ndarray:
        mm = {m["nodeId"]: m for m in metrics}
        bw   = np.array([mm.get(n, {}).get("bandwidth", 500.0) / MAX_BW  for n in NODES], dtype=np.float32)
        lat  = np.array([mm.get(n, {}).get("latency",   10.0)  / MAX_LAT for n in NODES], dtype=np.float32)
        cost = np.array([self._ospf_costs.get(lk, 10) / MAX_COST for lk in LINKS], dtype=np.float32)
        parts = [bw, lat, cost]
        if self.obs_version == 2:
            lm = {m["linkId"]: m for m in self._fetch_link_metrics()}
            parts.append(np.array([lm[lk]["utilization"] / MAX_LINK_UTIL for lk in LINKS], dtype=np.float32))
            parts.append(np.array([lm[lk]["packetLoss"] / MAX_LINK_LOSS for lk in LINKS], dtype=np.float32))
        return np.clip(np.concatenate(parts), 0.0, 1.0)

    def _fetch_link_metrics(self) -> list[dict]:
        if self._local_mode:
            return self._mg.get_link_metrics()
        resp = self._client.get(f"{self.snmp_url}/metrics/links")
        resp.raise_for_status()
        return resp.json()
