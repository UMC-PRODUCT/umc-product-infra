# 운영 DB 쿼리별 통계(pg_stat_statements) 켜기

운영 PostgreSQL에 `pg_stat_statements`를 preload하고, `postgres-exporter`가 쿼리별 통계를
Prometheus로 보내 `PostgreSQL Detail — Production Only` 대시보드의 Query Statistics 행에서 보게 하는
절차다. **이 변경은 운영 DB Pod를 한 번 재시작한다.** 데이터는 PVC에 남지만 재시작하는 동안 앱의
DB 요청은 실패한다.

## 무엇이 바뀌나

| 파일 | 변경 | DB 재시작 |
|---|---|---|
| `manifests/postgres/prod/statefulset.yaml` | `shared_preload_libraries=pg_stat_statements`, `pg_stat_statements.max=5000`, `pg_stat_statements.track=top` | **예** |
| `manifests/postgres/prod/postgres-exporter-role-job.yaml` | 관리자 계정으로 `CREATE EXTENSION IF NOT EXISTS pg_stat_statements` | 아니오 |
| `manifests/postgres/prod/postgres-exporter.yaml` | `--collector.stat_statements`, 상위 50개 제한, exporter 자신 제외 | 아니오 |
| `observability/dashboards/postgresql-detail.json` | 총 실행 시간·호출 수·평균 실행 시간 상위 10개 패널 | 아니오 |

- `shared_preload_libraries`는 서버 시작 때만 읽는다. 그래서 StatefulSet Pod template이 바뀌고,
  `RollingUpdate`가 `postgres-0`을 지우고 다시 만든다. 복제가 없으므로 그 사이 DB는 없다.
- exporter는 SQL 원문을 읽지 않는다(`include_query` 기본값 false). 지표 라벨은 `user`, `datname`,
  `queryid`뿐이고, 누적 실행 시간 상위 50개 쿼리만 내보낸다. 지표 5종이므로 series는 최대 250개다.
- exporter 계정 `umc_product_exporter`는 이미 `pg_monitor`에 속한다. `pg_monitor`가
  `pg_read_all_stats`를 포함하므로 다른 role의 통계를 읽기 위한 권한 추가는 없다.
- `postgis/postgis:18-3.6` 이미지와 기존 manifest는 `shared_preload_libraries`를 정하지 않는다.
  `-c` 인자는 `postgresql.conf`와 `ALTER SYSTEM` 값을 덮어쓰므로 아래 2단계에서 live 값을 먼저 확인한다.

## 언제 하나

- **PR merge 시각이 곧 재시작 시각이다.** `postgres` Application은 자동 sync(selfHeal·prune)라
  Argo CD가 main 변경을 감지하면 바로 적용한다. merge를 반영 시각으로 다룬다.
- 사용자 활동이 거의 없는 **03~08시 KST**에 한다. 03:00 KST에 `pg-backup` CronJob이 돌므로 그날
  백업 Job이 끝난 것을 확인한 뒤, **04:00~07:00 KST** 사이에 merge하는 것을 권장한다.
- 다른 DB 작업, 앱 배포, 백업 Job과 겹치지 않게 한다.
- 재시작 동안 `PostgreSQLDown`(critical, `for: 1m`)이 Discord로 갈 수 있다. 팀 채널에 미리 알린다.

## 중단 조건

- 1단계에서 그날 `pg-backup` Job이 성공하지 않았으면 멈춘다. 재시작 전에 복구선을 먼저 확보한다.
- 2단계에서 `shared_preload_libraries`가 비어 있지 않으면 멈춘다. 그 값을 StatefulSet 인자에 쉼표로
  이어 붙인 PR로 바꾼 뒤 다시 시작한다. 그대로 merge하면 기존 라이브러리가 빠진다.
- 2단계에서 `postgres` Application이 `Synced`·`Healthy`가 아니면 멈춘다. 다른 drift가 같이 적용된다.
- 4단계에서 10분 안에 `postgres-0`이 Ready가 되지 않으면 [되돌리기](#되돌리기)로 간다.

## 절차

명령은 서버에 SSH 접속한 운영자가 실행한다. cluster 조회는 `sudo k3s kubectl`을 쓴다.
아래 SQL은 모두 조회 전용이다.

### 1. 백업 확인

```bash
sudo k3s kubectl -n db get cronjob pg-backup
sudo k3s kubectl -n db get jobs --sort-by=.metadata.creationTimestamp | tail -n 3
```

오늘 03:00 KST에 만든 `pg-backup-*` Job이 `Complete`인지 본다.

### 2. 재시작 전 상태 기록

```bash
sudo k3s kubectl -n argocd get application postgres
sudo k3s kubectl -n db get pods -o wide
sudo k3s kubectl -n db exec -i postgres-0 -- sh -c 'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d umc_product' <<'SQL'
SELECT name, setting, source FROM pg_settings
 WHERE name IN ('shared_preload_libraries', 'max_connections', 'shared_buffers');
SELECT sourcefile, name, setting, applied FROM pg_file_settings
 WHERE name = 'shared_preload_libraries' OR name LIKE 'pg_stat_statements.%';
SELECT extname, extversion FROM pg_extension ORDER BY extname;
SELECT now(), pg_postmaster_start_time();
SQL
```

기대값:

- Application이 `Synced`, `Healthy`다.
- `shared_preload_libraries`의 `setting`이 빈 문자열이다.
- `pg_file_settings`에 `shared_preload_libraries` 줄이 없거나 주석 처리된 기본값뿐이다.
- `pg_postmaster_start_time()`을 기록해 둔다. 재시작 확인에 쓴다.

### 3. PR merge

1~2단계가 모두 기대값이면 권장 시간대에 PR을 merge한다. 즉시 반영을 원하면 Argo CD UI에서
`postgres` Application을 Refresh한다. 수동 `kubectl apply`나 `kubectl edit`로 반영하지 않는다.

### 4. 재시작 관찰

```bash
sudo k3s kubectl -n db get pods -w
```

`postgres-0`이 `Terminating` → `Running` → `READY 1/1`이 되면 Ctrl-C로 끝낸다. 그다음:

```bash
sudo k3s kubectl -n db rollout status statefulset/postgres --timeout=10m
sudo k3s kubectl -n db logs postgres-0 --since=15m | tail -n 30
```

로그에 `FATAL`이나 `could not access file "pg_stat_statements"`가 없어야 한다.
재시작이 걸린 시간(Terminating부터 Ready까지)을 기록한다.

### 5. 재시작 후 DB 확인

`postgres-exporter-role` Job은 sync wave 3이라 DB가 Ready가 된 뒤 다시 실행되어 extension을 만든다.

```bash
sudo k3s kubectl -n db get job postgres-exporter-role
sudo k3s kubectl -n db exec -i postgres-0 -- sh -c 'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d umc_product' <<'SQL'
SELECT pg_postmaster_start_time();
SHOW shared_preload_libraries;
SHOW pg_stat_statements.max;
SHOW pg_stat_statements.track;
SELECT extname, extversion FROM pg_extension WHERE extname = 'pg_stat_statements';
SELECT count(*) AS tracked_statements FROM pg_stat_statements;
SQL
```

기대값:

- `pg_postmaster_start_time()`이 2단계 값보다 뒤다.
- `shared_preload_libraries`가 `pg_stat_statements`, `max`가 `5000`, `track`이 `top`이다.
- Job이 `Complete`이고 `pg_extension`에 `pg_stat_statements`가 한 줄 있다.
- `tracked_statements`가 0보다 크다. 앱 트래픽이 거의 없는 시간이면 처음에는 작을 수 있다.

### 6. 수집과 앱 확인

```bash
sudo k3s kubectl -n db logs deploy/postgres-exporter --since=10m | grep -i stat_statements || true
sudo k3s kubectl -n app get pods
```

exporter 로그에 `collector failed ... stat_statements`가 계속 나오면 안 된다. Grafana Explore에서:

```promql
pg_scrape_collector_success{job="postgres-exporter", collector="stat_statements"}
count(pg_stat_statements_calls_total{job="postgres-exporter"})
```

첫 값은 1, 둘째 값은 50 이하다. 그다음 `PostgreSQL Detail — Production Only`의
Query Statistics 행에 막대가 나오는지 보고, API 5xx·응답 시간 대시보드에서 재시작 뒤 오류가
멈췄는지 확인한다. `PostgreSQLDown`이 울렸다면 resolved 알림이 오는지 본다.

### 7. 마무리

- 재시작에 걸린 시간과 확인 결과를 PR이나 Issue에 남긴다.
- 운영 Prometheus에 새 지표가 생겼으므로 `observability/prometheus-metric-names.txt`의
  `pg_stat_statements_*` 줄에서 `# 이유`를 지우는 후속 PR을 낸다.
  `python3 scripts/validate_dashboards.py --refresh-metric-names <prometheus-url>`로 확인할 수 있다.

## queryid로 SQL 원문 보기

대시보드는 queryid만 보여준다. 원문은 DB에서 관리자 계정으로 본다. 원문에는 상수가 `$1` 같은
자리표시자로 정규화되어 있지만, 조회 결과를 Git·Issue·채팅에 그대로 붙이지 않는다.

```bash
sudo k3s kubectl -n db exec -i postgres-0 -- sh -c 'psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d umc_product' <<'SQL'
SELECT queryid, calls, round(total_exec_time::numeric, 1) AS total_ms,
       round(mean_exec_time::numeric, 2) AS mean_ms, rows, left(query, 300) AS query
  FROM pg_stat_statements
 WHERE queryid = 1234567890123456789;  -- 대시보드 막대 이름 앞의 숫자로 바꾼다
SQL
```

느린 쿼리를 찾았으면 실행 계획은 dev나 Preview DB에서 `EXPLAIN (ANALYZE, BUFFERS)`로 본다.
운영 DB에서 `ANALYZE`는 쿼리를 실제로 실행하므로 쓰기 쿼리에 쓰지 않는다.

## 읽는 법과 한계

- 패널 값은 대시보드 시간 범위 동안 늘어난 양이다. DB 재시작이나 `pg_stat_statements_reset()`은
  counter reset으로 처리된다.
- exporter는 누적 실행 시간 상위 50개만 내보낸다. 호출 수·평균 순위도 그 50개 안에서 매긴 것이다.
  시간 범위 중간에 상위 50개에 들어온 쿼리는 실제보다 작게 보인다.
- `block_read_seconds_total`·`block_write_seconds_total`은 `track_io_timing`이 꺼져 있어 0이다.
  이 PR은 그 값을 켜지 않았다.

## 되돌리기

어떤 문제인지에 따라 재시작 여부가 다르다.

### exporter만 문제일 때 (DB 재시작 없음)

collector 오류가 계속되거나 scrape가 8초 timeout에 걸리면 `postgres-exporter.yaml`에서
`--collector.stat_statements*` 세 줄을 지운 PR을 merge한다. exporter Deployment만 rollout된다.
대시보드 패널은 비지만 다른 DB 지표는 그대로다.

### DB 설정까지 되돌릴 때 (DB 재시작 1회 더)

1. 이 PR을 `git revert`한 PR을 만들고 권장 시간대에 merge한다. preload 인자, extension 생성 SQL,
   collector 플래그가 함께 빠진다.
2. 4~5단계처럼 재시작을 관찰하고 `SHOW shared_preload_libraries;`가 빈 값인지 확인한다.
3. 남은 extension은 preload 없이 조회만 실패하고 다른 동작에는 영향이 없다. 지우려면 관리자 계정으로
   `DROP EXTENSION IF EXISTS pg_stat_statements;`를 실행한다. 이 저장소에서 이 extension에 기대는 객체는 없다.

### 새 Pod가 시작하지 못할 때

`postgres-0`이 CrashLoop이거나 Ready가 되지 않으면 StatefulSet `RollingUpdate`는 revert된 template으로
그 Pod를 자동 교체하지 않을 수 있다. 위 revert PR이 Argo CD에서 `Synced`가 된 것을 확인한 뒤
Pod만 지운다. PVC는 `Retain`이라 데이터 볼륨은 남는다.

```bash
sudo k3s kubectl -n argocd get application postgres
sudo k3s kubectl -n db get statefulset postgres -o jsonpath='{.status.updateRevision}{"\n"}'
sudo k3s kubectl -n db delete pod postgres-0
sudo k3s kubectl -n db rollout status statefulset/postgres --timeout=10m
```

그래도 시작하지 못하면 이 runbook 범위를 넘는다. 로그를 보존하고
[서버 이전·DB 복원](cafe24-migration.md)과 [backup 복원](backup-activation.md) 절차의 중단 조건을 따른다.
