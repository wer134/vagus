# ZSM/ENI 분산 실험 환경

모든 명령은 `autonomous-network-mgmt/`에서 실행한다. 실험기는 호스트에서 HTTP로 상위 관리자와 두 자원에 연결한다. 두 도메인 관리자는 같은 Java 모듈을 별도 프로세스로 기동하고, 등록·제어·관측·이벤트를 실제 Kafka에 발행한다.

## Linux와 WSL에서 실행

JDK 17 이상, Python 3.10 이상, Bash, curl, tar, sha512sum, flock과 Linux의 `/proc` 및 pidfd 지원이 필요하다. 첫 기동 때 Apache Kafka 3.6.1과 Maven 3.9.9를 내려받고 배포판의 SHA-512를 검증한다. Kafka 배포판에 포함된 ZooKeeper 3.8.3도 별도 JVM으로 기동한다. Maven은 두 모듈에서 `-Ppaper package`를 실행한다. Python 서비스는 표준 라이브러리를 사용한다. [Kafka 3.6 시작 안내](https://kafka.apache.org/36/getting-started/quickstart/) · [Kafka 원본 배포판](https://archive.apache.org/dist/kafka/3.6.1/) · [Maven 원본 배포판](https://repo.maven.apache.org/maven2/org/apache/maven/apache-maven/3.9.9/)

```bash
./deploy/paper/stack.sh up
curl -fsS http://127.0.0.1:18082/paper/capabilities
PAPER_USE_RUNNING=1 ./experiments/reproduce_paper.sh --scenario normal --mode coordinated --seed 42
./deploy/paper/stack.sh stop
```

`up`은 브로커의 Kafka API 응답과 토픽 구성을 검증하고 각 HTTP 서비스의 `/health`가 준비된 뒤 반환한다. 상위 관리자는 마지막에 시작하여 두 도메인의 등록 상태를 복원한다. `./deploy/paper/stack.sh broker`는 ZooKeeper·Kafka·토픽을, `./deploy/paper/stack.sh build`는 Java 빌드를 독립적으로 실행한다. Maven은 현재 소스와 계약을 각 환경의 작업 디렉터리에 복사하여 빌드하고 JAR을 `artifacts/`에 보관한다. `up`을 다시 실행하면 설정이나 배포 코드가 달라진 서비스가 새 프로세스로 시작하므로 배치 사이에 실행한다.

`./deploy/paper/stack.sh config`는 이 체크아웃의 상태 디렉터리와 포트를 출력한다. 기본 상태 경로는 `~/.local/state/anm-paper/<체크아웃 경로의 해시>/`다. `logs/<서비스>.log`, PID 파일, 두 자원의 SQLite DB, 브로커 로그 세그먼트를 이 경로에 보관한다. `status`는 프로세스별 PID를 표시한다. `stop`은 같은 상태 경로로 시작한 프로세스의 소유 표식을 확인한 뒤 해당 PID의 Linux pidfd로 신호를 보낸다. 상태와 영수증은 다음 기동에도 유지된다.

| 서비스 | 기본 루프백 포트 | 호스트 포트 변경 변수 |
|---|---:|---|
| ZooKeeper | 12181 | `PAPER_ZK_PORT` (네이티브 전용) |
| Kafka | 19092 | `PAPER_KAFKA_PORT` |
| 전송 자원 | 15011 | `PAPER_TRANSPORT_PORT` |
| 엣지 자원 | 15012 | `PAPER_EDGE_PORT` |
| ENI | 18000 | `PAPER_ENI_PORT` |
| 상위 관리자 | 18082 | `PAPER_COORDINATOR_PORT` |
| 전송 관리자 | 18083 | `PAPER_TRANSPORT_MANAGER_PORT` |
| 엣지 관리자 | 18084 | `PAPER_EDGE_MANAGER_PORT` |

`PAPER_RUN_DIR`와 위 포트 변수를 함께 설정하면 같은 체크아웃에서 독립 환경을 띄울 수 있다. `PAPER_CACHE_DIR`로 배포판 캐시 경로를, `PAPER_MVN`으로 Maven 실행 파일을 변경할 수 있다. 서비스별 재기동에는 `stop eni`와 `start eni` 같은 인수를 사용한다. 진행 중인 에피소드의 Java 상태는 해당 프로세스 메모리에 있으므로 서비스 변경 시험은 별도 실행 환경에서 한다.

## Docker Compose에서 실행

```bash
docker compose -f docker-compose.paper.yml up --build -d --wait
curl -fsS http://127.0.0.1:18082/paper/capabilities
PAPER_USE_RUNNING=1 ./experiments/reproduce_paper.sh --scenario normal --mode coordinated --seed 42
docker compose -f docker-compose.paper.yml down
```

Compose는 프로젝트 `anm-paper`의 브리지 네트워크와 이름 있는 볼륨을 만든다. Kafka·ZooKeeper는 기존 프로젝트가 쓰는 Confluent Platform 7.6.1 이미지를 사용한다. 이 계열은 Apache Kafka 3.6.x에 대응한다. 두 환경 모두 ZooKeeper를 사용하며 토픽 네 개의 파티션 수와 복제 수는 각각 1이다. `paper.capabilities.v1`은 `cleanup.policy=compact`다. 내부 클라이언트는 `kafka:29092`, 호스트 클라이언트는 기본 `127.0.0.1:19092`에 연결한다. [Confluent 버전 대응표](https://docs.confluent.io/platform/7.6/installation/versions-interoperability.html) · [이미지 설정](https://docs.confluent.io/platform/7.6/installation/docker/config-reference.html)

Java 이미지는 JDK 17과 Maven 3.9.9로 소스와 계약 시험을 빌드한다. Python 이미지는 CPython 3.12.10을 사용한다. 베이스 이미지와 Confluent 이미지는 매니페스트 다이제스트로 고정했다. 새 Java·Python 컨테이너의 UID는 10001이고 호스트에 공개되는 포트는 루프백에 바인딩한다. `topics`는 브로커가 준비되면 토픽 구성을 확인하고 종료하는 초기화 컨테이너다. `docker compose -f docker-compose.paper.yml logs`로 구성 요소의 로그를 볼 수 있다. [Compose 준비 상태와 시작 순서](https://docs.docker.com/compose/how-tos/startup-order/)
