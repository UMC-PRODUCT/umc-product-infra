# 관측 대시보드·알림 원본 관리

이 문서는 dashboard·alert 원본과 생성물을 관리하는 담당자용이다.
로그인·상황별 dashboard 선택·로그와 trace 조회는
[Grafana·Argo CD 조회 가이드](../docs/guides/monitoring.md)를 본다.

이 디렉터리는 Grafana dashboard와 Prometheus·Loki alert rule의 **사람이 수정하는 원본**이다.
Kubernetes에 배포되는 YAML은 `scripts/gen-configmaps.py`가 생성한다. Dashboard와 Loki rule은
[`manifests/observability/`](../manifests/observability/)의 ConfigMap,
Prometheus rule은 [`manifests/observability-integrations/`](../manifests/observability-integrations/)의
`PrometheusRule`이다. Kubernetes 기본 dashboard·alert·recording rule은
`kube-prometheus-stack` chart가 소유한다.

> [!IMPORTANT]
> 두 디렉터리의 생성물을 직접 수정하지 않는다. 원본을 바꾸고 생성 스크립트를
> 다시 실행해야 다음 생성에서도 변경이 유지된다.

## 파일 구조

```text
observability/
├── dashboards/              # Grafana dashboard JSON 원본
├── load-test-diagnosis.md   # 부하 테스트 (k6) 대시보드 읽는 법
└── rules/
    ├── prometheus-alerts.yaml
    ├── loki-alerts.yaml
    └── tests/               # promtool test rules 입력

scripts/gen-configmaps.py             # 원본 → ConfigMap / PrometheusRule
manifests/observability/              # dashboard·Loki ConfigMap, NetworkPolicy
manifests/observability-integrations/ # ServiceMonitor, PodMonitor(Traefik·Preview DB exporter), 생성된 PrometheusRule
```

관측 stack의 배포 구조는
[Argo CD observability README](../argocd/applications/platform/observability/README.md), Grafana 접속과
운영 절차는 [도구 접근 운영](../docs/operations/tool-access.md)을 본다.

## 원본을 읽는 순서

Dashboard JSON은 주석을 지원하지 않으므로 `title`과 `description`으로 화면의 패널을 찾는다.
`apiVersion: dashboard.grafana.app/v2`인 원본은 다음 순서로 읽으면 된다.

1. `metadata.name`과 `spec.description`: 대시보드 식별자와 목적. 식별자를 바꾸면 기존 링크도 확인한다.
2. `spec.variables`: 상단 필터의 선택지와 기본값. Service·Instance가 어떤 label을 조회하는지 확인한다.
3. `spec.elements`의 패널: `data.spec.queries` 아래 datasource와 `expr`/`query`가 실제 조회 조건이다.
4. 패널의 `vizConfig`와 `spec.layout`: 조회 결과의 단위·표시 방식과 배치다. 숫자를 바꾸기 전에 쿼리 단위와 맞는지 확인한다.

`cache.json`, `graphql.json`, `k6-load-test.json`은 기존 형식이다. 각각 `uid`,
`templating.list`, `panels[].targets`, `panels[].gridPos`에서 같은 역할을 찾는다.

알림 YAML은 `expr`(발동 조건) → `for`(조건 유지 시간) → `labels`(분류·라우팅) →
`annotations`(담당자에게 보낼 설명) 순서로 읽는다. `for: 0m`은 대기 없이 평가 결과를 반영한다는
뜻이며 메일·Discord 도착 시간을 보장하지 않는다. `record`는 계산 결과를 새 메트릭으로 저장하는
규칙이지 알림이 아니다. 특히 `umc_product_service_fallback_info`의 고정 선택지는 앱 생존 여부와 무관하다.

Prometheus 규칙의 `api`는 요청·지연, `slo`·`slo-5m`·`slo-30d`는 운영 API SLO의 recording rule과 burn-rate 알림, `database-cache`는 HikariCP·캐시,
`observability`는 수집·전달 실패를 다룬다. 원본에 있는 규칙이 모두 배포되는 것은 아니므로 아래
변환 규칙을 함께 확인한다. Loki는 일반 문자열 로그와 JSON 구조화 로그를 구분해 조회한다.
예외 이름이 잡혔다는 것만으로 원인을 단정하지 말고 해당 로그와 trace를 함께 본다.

알림 원본은 주석도 생성물에 복사된다. 원본 주석을 수정할 때도 아래 생성·검증 절차를 따른다.

## Dashboard 배포 허용 목록

다음 UMC 원본 열두 개를 Grafana sidecar가 읽는 ConfigMap으로 생성한다. `DASHBOARD_ALLOWLIST`가
원본마다 folder를 정한다. `kubernetes-guide.json`만 `Kubernetes` folder에 두고 나머지는 `UMC Product`
folder에 둔다. Chart의 기본 dashboard는 `Kubernetes` folder로 들어온다. 그 folder의 chart 화면은
이 저장소에서 제목·설명을 바꿀 수 없으므로 안내 dashboard를 같은 folder에 넣는다.

Application Detail과 API 호환성의 Service 변수는 Loki label 목록이 아닌 Prometheus의
`application` label을 사용한다. recording rule `umc_product_service_fallback_info`가 앱 signal이
잠시 비어도 prod/dev/local 선택지를 유지하고, `process_uptime_milliseconds`가 지금 떠 있는
`preview-umc-product-prN`을 더한다. 변수 regex는 이 네 형태만 남겨 `x-umc-product` 같은 기본값 이름을
숨긴다. Application Detail의 `All`은 prod/dev/local만 묶고 Preview PR은 직접 골라야 보인다.
Overview는 prod/dev만 비교하고, Traefik edge 행만 모든 host 합계다. 원본 변경 시 이 변수와 dashboard 간 링크를 함께 확인한다.

- `api-flow.json`
- `api-lifecycle.json` — API·클라이언트 버전별 호출과 계측 누락 현황
- `cache.json`
- `host-journal.json` — Alloy가 보낸 호스트 journal(SSH 인증·커널 OOM·디스크 오류·k3s 재시작)과 호스트 자원 요약,
  디스크 SMART(Ansible `smartmon` 역할이 쓰는 textfile)와 failed systemd unit
- `k6-load-test.json` — dev·preview 부하 테스트 중 앱·DB 컨테이너 중 먼저 차는 자원 비교와 운영 영향 감시
- `kubernetes-guide.json` — Kubernetes folder의 chart 화면 묶음과 링크. 제목을 `0.`으로 시작해 이름순
  목록 맨 위에 둔다. `kubernetes-mixin` tag로 chart 화면의 Kubernetes 링크 목록에도 보인다
- `node-exporter-host.json`
- `postgresql-detail.json` — production PostgreSQL exporter·Kubernetes 선언 자원
- `server-default.json` — 애플리케이션/JVM/HikariCP/로그 상세
- `server-logs.json`
- `slo.json` — 운영 API 가용성·지연 SLO의 30일 달성률, 남은 error budget, burn rate와 budget을 쓴 API
- `system-overview.json` — prod/dev 앱 비교, Traefik edge 차단과 production 인프라 요약 landing

`api-lifecycle.json`은 native OTLP structured metadata를 직접 조회한다. `clientVersion`은
인덱스 label이나 Prometheus label로 추가하지 않는다. 기본 7일로 시작하며 14/30일과 점검용
1시간·6시간·1일 선택지를 제공하고 자동 새로고침을 끈다. Loki 호출 집계는 No data를 0으로 대체하거나 미관측 API를 삭제 가능으로
표시하지 않는다. Collector 실패 counter만 예외로, Collector가 수집되는 동안에는 0으로 보인다.
그 counter는 첫 실패 전까지 생기지 않기 때문이다. 조회·제거 검토 절차는 [API 호환성 사용 가이드](../docs/guides/api-lifecycle.md)를 본다.

`k6-load-test.json`은 `env`(dev·preview) 하나로 앱 Service, 앱·DB namespace를 함께 고른다. ⑤ 운영 영향 행을 뺀 쿼리마다
dev·preview namespace와 앱 이름을 고정 조건으로 함께 걸어, 주소에 다른 변수 값을 넣어도 운영 값을 그리지 않는다. 앱 컨테이너 패널은
`$service`의 PR 번호와 Pod 이름의 PR 번호를 맞춰, 다른 PR 앱이 같은 preview namespace에 떠 있어도 섞지 않는다. ④ 행은 `$env`
namespace의 컨테이너 메모리·PSI·재시작이다. 기본으로 접혀 있는 ⑤ 운영 영향 행만 같은 서버 전체 값과 운영 앱(`prod-umc-product`)
값을 일부러 그린다. ① k6 행은 k6 Prometheus remote-write로 보낸 실행 중에만 채워지고, k6가 붙인
`env`·`testid` label로 환경과 실행을 거른다. ③ DB 내부 행은 preview에서만 채워지고, dev는 postgres-exporter가 없어 비어 있다.
③ 행은 숨긴 변수 `pr_db`로 PR database를 고른다. 패널 읽는 법은 [부하 테스트 진단 가이드](load-test-diagnosis.md)에 있다. 패널 제목이나 행 번호를 바꾸면 이 가이드도 같은 PR에서 고친다.

다음 원본은 저장소에 보관하지만 초기 배포에서는 제외한다.

- `github.json`

전용 plugin, token 또는 현재 K3s에 없는 datasource 의존성을 제거하고 검증한 뒤에만
[`DASHBOARD_ALLOWLIST`](../scripts/gen-configmaps.py)에 추가한다.

`graphql.json`은 운영 GraphQL 요청이 거의 없어 원본만 보관한다. 복원할 때는 허용 목록에 다시 넣고 `gen-configmaps.py`를 실행한 뒤, `validate_dashboards.py`가 알려 주는 이름을 `prometheus-metric-names.txt`에 이유와 함께 넣고, `monitoring.md` 표와 System Overview `어떤 화면을 열까` 표의 행도 되살린다.

`postgresql-detail.json`은 AWS RDS/CloudWatch가 아니라 K3s 내부
`postgres_exporter`와 `kube-state-metrics`를 사용한다. CPU·memory request/limit와 PVC 요청
용량은 실제 사용량이 아닌 Kubernetes 선언값이며, 실제 호스트 사용량은 `node-exporter-host.json`에서
따로 확인한다. 이 dashboard와 Linux host exporter는 production 전용이다. 공유 Preview DB에도
`postgres-preview-exporter`가 있지만 job 이름이 달라 이 dashboard와 prod DB 알림에는 들어오지 않고,
부하 테스트 dashboard의 ③ DB 내부 행에만 쓰인다. dev DB에는 exporter가 없다.
Query Statistics 행은 prod exporter의 `stat_statements` collector가 내는 queryid별 지표만 쓴다. 누적 실행 시간 상위 50개만 수집하고 SQL 원문은 라벨로 내보내지 않는다. 켜는 절차와 DB 재시작은 [runbook](../docs/runbooks/postgres-query-stats.md)을 따른다.

## Alert rule 변환

- `rules/prometheus-alerts.yaml`: K3s에 없는 target과 chart 기본 알림의 중복을 제외하고, 앱·DB·
  Collector·backup·인증서·OOMKilled 상태용 rule을 `PrometheusRule`로 만든다. 배포되는 규칙은
  모두 이 원본에 있고 생성 스크립트는 `K3S_DROPPED_ALERTS`의 규칙을 빼기만 한다. `monitoring`
  namespace와 `release: prometheus` label이 Prometheus의 rule selector와 일치해야 한다.
- `rules/tests/*.test.yaml`: `promtool test rules` 입력이다. 알림 조건을 바꾸면 발화·비발화 사례를
  함께 고친다. `scripts/tests/test_prometheus_rule_units.py`가 promtool이 있으면 실행한다.
- `rules/loki-alerts.yaml`: UMC log group 계약을 검사한 뒤 ConfigMap으로 만든다.

원본의 필수 group이나 변환 대상 alert 이름이 사라지면 생성 스크립트가 실패한다. 원본을
바꿀 때는 생성 결과뿐 아니라 제외·추가되는 rule도 함께 검토한다.

## Dashboard 쿼리 검사

운영에 없는 메트릭을 그리는 패널은 항상 비어 있고, 잘못된 PromQL은 Grafana를 열어야 드러난다.
`scripts/validate_dashboards.py`가 배포 허용 목록의 Prometheus 패널 쿼리를 두 가지로 검사한다.

- 메트릭 존재. 쿼리가 참조하는 이름이 [`prometheus-metric-names.txt`](prometheus-metric-names.txt)에
  있어야 한다. 이 파일은 운영 Prometheus에서 확인한 이름의 기록이다. 새 메트릭을 그리면 운영
  Prometheus에 port-forward한 뒤 `--refresh-metric-names http://127.0.0.1:9090`으로 갱신한다.
  첫 사건 뒤에야 생기는 counter는 운영에 없어도 되므로 파일에 `이름  # 이유`로 직접 남긴다.
- PromQL 문법. promtool이 있으면 dashboard 변수를 자리값으로 바꾼 뒤 `promtool check rules`로 파싱한다.

Loki·Tempo 쿼리와 변수 정의 쿼리는 검사하지 않는다.

## 변경 순서

모든 명령은 저장소 루트에서 실행한다.

1. `observability/dashboards/` 또는 `observability/rules/`의 원본을 수정한다.
2. ConfigMap과 PrometheusRule을 다시 생성한다.
3. 원본과 생성물 diff를 함께 검토한다.
4. dashboard 쿼리 검사, drift 검사와 전체 저장소 검증을 실행한다.

```bash
python3 scripts/gen-configmaps.py

git diff -- observability manifests/observability manifests/observability-integrations

python3 scripts/validate_dashboards.py
python3 scripts/validate_dashboards.py --promql
python3 scripts/gen-configmaps.py --check
./scripts/validate.sh
```

## PR 확인 항목

- [ ] 원본과 생성된 ConfigMap·PrometheusRule을 같은 PR에 포함
- [ ] dashboard datasource UID와 service 변수 유지
- [ ] alert expression이 현재 scrape·OTLP label과 일치
- [ ] secret, token, 실제 사용자 정보가 JSON·annotation·panel text에 없음
- [ ] 새 메트릭을 그리면 `prometheus-metric-names.txt`를 운영 Prometheus 기준으로 갱신
- [ ] `python3 scripts/gen-configmaps.py --check` 성공
- [ ] `./scripts/validate.sh` 성공하며 필요한 검사 도구가 skip되지 않음
