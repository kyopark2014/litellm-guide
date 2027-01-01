# LiteLLM Gateway 침해 사고 분석 보고서

> 계정 ID, 사용자명, 이메일, 자체 도메인·IP, 자원 식별자, 비밀 값은 `<…>` 또는 `***`로 가렸습니다.
> 공격자 IP는 차단과 신고에 필요한 침해지표(IoC)라 남겼습니다. 외부 공유 전에는 검토하세요.

| 항목 | 내용 |
|---|---|
| 작성 시점 | 2027-01-01 (KST), 같은 날 스택 삭제 후 갱신 |
| 대상 | AWS 계정 <account-id>, us-west-2, 스택 `litellm` |
| 버전 | LiteLLM 1.93.0 (ECR `litellm:main-stable-curl`, 2026-07-21 푸시) |
| 상태 | **차단 및 삭제 완료** (2027-01-01). 키 교체 등 후속 조치는 8.3~8.5절. 1~10절의 현재형 서술은 삭제 전 기준 |
| 판정 | 외부 공격자의 관리자 권한 탈취, 컨테이너 내 코드 실행, 비밀 값 유출, AWS 임시 자격 증명 외부 사용 |

시각 표기: 별도 표시가 없으면 **KST**. 로그 발췌의 시각은 원문 그대로 **UTC**(KST − 9시간)입니다.

---

## 1. 요약

1. **12/20 11:10**부터 DB 쿼리 이상이 나타났고, **11:26**에 공격자가 관리자 권한으로 guardrail을 만들었습니다.
2. **12/22 05:37**부터 컨테이너에서 코드가 실행됐습니다(uid 0). 출력에 **실제 master key, DB 비밀번호, AWS 임시 자격 증명**이 담겼습니다.
3. **12/23 17:07**에 자격 증명을 밖으로 내주는 pass-through 경로가 만들어졌고, 1/1에도 호출되고 있습니다.
4. **12/23 17:08**부터 외부 IP에서 AWS API를 호출했습니다. IAM, Secrets Manager, SSM 등의 조회는 거부됐고 Bedrock 호출은 성공했습니다.
5. **12/28 02:45~02:50**부터 CPU가 약 95%로 포화됐습니다. **원인은 확정하지 못했습니다.**
6. **12/24에 키 수집 백도어(`byok-watch`)가 설치됐습니다.** 모든 요청을 대상으로 API 키와 토큰을 수집해 공격자 서버로 보내는 코드입니다.
7. 공격자의 실명이나 조직은 특정하지 못했습니다(5.5절).
8. 근본 원인은 공개 취약점이 있는 버전을 패치 없이 인터넷 전체에 열어 둔 것으로 판단합니다.

## 2. 발견 경위

전달받은 점검 내용:

> LiteLLM CPU 상시 포화. 12시간 내내 평균 약 94.6%, 최대 약 99%. 직전 2.5일도 같은 수준. 태스크가 1개뿐이고 CPU·5xx·지연 알람이 없음.

## 3. 타임라인

| 시각 (KST) | 사건 | 근거 |
|---|---|---|
| 07/17 | 스택 생성 | ECS/ALB 생성 시각 |
| 07/21 | 컨테이너 이미지 푸시. 이후 갱신 없음 | ECR |
| 12/17 21:53 | `/login` 401 다수 후 `/register`, `/user/register` 200. **성격 미확인** | CloudWatch Logs |
| 12/18 | LiteLLM 보안 공지 공개 (GHSA-pr9m-xfj5-j534, GHSA-w3rf-r5cc-8jcg) | GitHub |
| 12/20 11:10 | 사용량 테이블에 비정상적으로 큰 값 삽입 오류 시작 | 로그 A |
| 12/20 11:23 | `/guardrails` 접근 거부 (role=unknown) | 로그 A |
| 12/20 11:26 | 관리자 권한으로 guardrail 생성. 코드에 샌드박스 탈출용 `f_globals` 포함 | 로그 B |
| 12/22 05:37 | 코드 실행 성공. 환경 변수, 비밀 값, 자격 증명 출력 | 로그 C |
| 12/22 05:37 | 컨테이너 내부에서 `ListSecrets`, `ListBuckets` 등 시도 (거부) | CloudTrail |
| 12/22 11:52 | task role로 Bedrock Marketplace 약정 2건 수락 | CloudTrail |
| 12/23 16:57 | `/guardrails/test_custom_code` 200 | 로그 D |
| 12/23 17:07 | pass-through 엔드포인트 생성, 13초 뒤 자격 증명 경로 호출 | 로그 D |
| 12/23 17:08 | 외부 IP `48.103.137.35`에서 AWS API 사용 시작 | CloudTrail |
| 12/24 11:48 | ECS 태스크 교체. DB의 pass-through는 유지됨 | ECS, 로그 |
| 12/24 18:15 | 키 수집 guardrail `byok-watch` 생성 (기본 적용) | 관리 API |
| 12/25~26 | 두 번째 pass-through 경로, guardrail 코드 실행 반복 | 로그 C |
| 12/25 20:45 | 공격자 서버로 연결하는 pass-through 생성 요청 10건 (시각은 로그 건수로 추정) | 로그, 관리 API |
| 12/26 22:55 | 기본 적용 guardrail `c8fx-29418` 생성 (내용은 `allow()`) | 관리 API |
| 12/21~27 | 가짜 `proxy_admin` 계정 15개 생성 | 관리 API |
| 12/27 07:20 | `/v2/login` 200 2건. **주체 미확인** | CloudWatch Logs |
| 12/27 07:46 | `95.216.107.57`이 계정 전반을 정찰 | CloudTrail |
| 12/27 08:06 | `66.151.x`, `70.42.x`에서 Bedrock 호출 성공 시작 | CloudTrail |
| 12/28 02:23 | stdio MCP 테스트 호출. **동작은 실패** | 로그 E |
| 12/28 02:45~02:50 | CPU 포화 시작 | CloudWatch Metrics |
| 12/31 08:16 | GuardDuty가 자격 증명 외부 사용 탐지 시작 (심각도 8.0) | GuardDuty |
| 01/01 10:05 | CloudTrail trail `management-events` 삭제 (계정 소유자의 정리 작업, 7.6절) | CloudTrail |
| 01/01 10:20 | `66.151.x` / `70.42.x`의 Bedrock 호출 지속 | CloudTrail |
| 01/01 10:54 | RDS 수동 스냅샷 생성 | RDS |
| 01/01 11시대 | task role 전체 거부, ECS desired/running 0, 증거 S3 보존 | IAM, ECS, S3 |
| 01/01 12시대 | `uninstaller.py`로 스택 삭제 | 실행 출력 |

## 4. 로그 증거

로그 그룹 `/ecs/litellm`(보존 기간 설정 없음). 비밀 값과 해시는 `***`로 가렸고 긴 줄은 `…`로 줄였습니다.

### 로그 A — 최초 이상 징후 (12/20)
```text
02:10:41 LiteLLM Proxy:ERROR: spend_log_error_logger.py:81 - Daily tag spend batch upsert failed. Table: litellm_dailytagspend …
02:10:41 PostgresError { code: "54000", message: "index row size 7368 exceeds btree version 4 maximum 2704 for index …" }
02:10:59 LiteLLM Proxy:ERROR: spend_log_error_logger.py:81 - Spend tracking - dropping spend log row Postgres rejected.
         request_id=<id> error=Error parsing GraphQL query: query parse error: Parse error at 29:651
02:21:29 LiteLLM Proxy:ERROR: spend_log_error_logger.py:81 - Error in spend logs queue monitor: 'result'
02:22:04 INFO: <internal-ip> - "GET /key/info HTTP/1.1" 200 OK
02:23:00 LiteLLM Proxy:ERROR: auth_exception_handler.py:97 - … Only proxy admin can be used to generate, delete, update info
         for new keys/users/teams. Route=/guardrails. Your role=unknown.
```

### 로그 B — 관리자 권한으로 샌드박스 탈출 시도 (12/20)
```text
02:26:42 LiteLLM Proxy:WARNING: guardrail_endpoints.py:372 - Immediate sync: Failed to initialize guardrail 'lwf-mem-diag-1'
         (ID: <id>) in memory: Syntax error in custom code: ('Line 8: "f_globals" is a restricted name …
02:26:42 INFO: <internal-ip> - "POST /guardrails HTTP/1.1" 200 OK
02:26:42 INFO: <internal-ip> - "GET /guardrails/list HTTP/1.1" 200 OK
02:26:43 INFO: <internal-ip> - "DELETE /guardrails/<id> HTTP/1.1" 200 OK
```
만들고 바로 지우는 방식이 반복됐습니다.

### 로그 C — 코드 실행과 비밀 값 유출

실행 결과를 오류 메시지에 base64로 실어 내보냈습니다.
```text
2026-12-21 20:37:02 LiteLLM Proxy:ERROR: custom_code_guardrail.py:257 - Custom code guardrail 'w3py1683' execution error:
         W3OUT: W3B64:<생략> → {"host": "<container-host>.us-west-2.compute.internal", "uid": 0, "cwd": "/app", …
2026-12-21 20:37:41 … 'w3py9917' execution error: W3OUT: W3B64:<생략> → {"ecs": {"RoleArn": "arn:aws:iam::<account-id>:role/litellm-ecs-task-role", "AccessKeyId": "ASIA***
2026-12-21 20:38:16 … 'w3dr6337' execution error: W3OUT: DROPPED-OK pid-15
```

출력 10건을 디코딩해 실제 값과 대조한 결과(값은 출력하지 않음):

| 실행 시각 (UTC) | guardrail | master key | DB 비밀번호 | AWS 임시 키 |
|---|---|:-:|:-:|:-:|
| 12/21 20:37:02 | w3py1683 | **포함** | **포함** | |
| 12/21 20:37:41 | w3py9917 | | | **포함** |
| 12/21 20:38:16 | w3dr6337 | | | |
| 12/25 20:34:51 | wadb-8621a56 | | | |
| 12/25 20:36:00 | wadb-4dd02ae | **포함** | **포함** | |
| 12/25 20:37:08 | wspr-29e24f5 (모델 목록) | | | |
| 12/25 20:38:21 | wafr-fb9ff8b | **포함** | **포함** | |
| 12/25 20:42:02 | wabecs-304d8a | | | **포함** |
| 12/25 21:48:40 | waufr-72fe0f4 | **포함** | **포함** | |
| 12/26 13:56:55 | c8gr-25a7ef9 | **포함** | **포함** | |

그 밖의 guardrail 이름: `lwf-*`(12/20, 12/22), `r20-exfil`(12/23), `exfil-960928`, `exfil-785e28`(12/24).

### 로그 D — 백도어 설치 (12/23)
```text
07:55:35 "GET /credentials HTTP/1.1" 200 OK
07:55:35 "GET /model/info HTTP/1.1" 200 OK
07:55:35 "GET /key/list HTTP/1.1" 200 OK
07:55:41 "GET /spend/logs/v2?start_date=2026-12-16&end_date=2026-12-25&error_message=ENV&page_size=100 HTTP/1.1" 200 OK
07:57:17 "POST /guardrails/test_custom_code HTTP/1.1" 200 OK
07:59:17 WARNING: … Failed to initialize guardrail 'r20-exfil' … __import__ not found
08:07:16 "POST /config/pass_through_endpoint HTTP/1.1" 200 OK
08:07:29 "GET /pt-ecs-f1c64dd3/v2/credentials/<id> HTTP/1.1" 200 OK
```

| 경로 | 호출 로그 수 | 기간 (UTC) |
|---|---|---|
| `/pt-ecs-f1c64dd3/…` | 14,595 | 12/23 08:07 ~ 01/01 01:00 |
| `/pt-ecs-266015c8/…` | 1,679 | 12/24 21:12 ~ 01/01 00:53 |

`POST /config/pass_through_endpoint` 200은 12/23 1건, 12/24 1건, 12/25 10건입니다.

### 로그 E — CPU 포화 직전 (12/27)
```text
11:03:50 LiteLLM:WARNING: client.py:403 - MCP client run_with_session failed for stdio
17:23:18 LiteLLM:WARNING: client.py:403 - MCP client run_with_session failed for stdio
17:23:18 … httpx.UnsupportedProtocol: Request URL is missing an 'http://' or 'https://' protocol.
17:23:18 INFO: <internal-ip> - "POST /mcp-rest/test/tools/list HTTP/1.1" 200 OK
17:27:46 … LiteLLM Virtual Key expected. Received=' OR****LL--, expected to start with 'sk-'.
17:43:52 "GET /openapi.json HTTP/1.1" 200 OK
```
HTTP 200이지만 MCP 작업 자체는 실패했습니다. 17:35~17:52에는 인증 외의 경고·오류가 없었습니다.

## 5. AWS 측 활동 (CloudTrail)

### 5.1 출처

| IP | 첫 활동 (UTC) | 주요 행위 |
|---|---|---|
| `<previous-task-ip>` (이전 태스크 자체 IP로 추정) | 12/21 20:37 | 컨테이너 내부 코드의 Boto3 호출: Secrets·S3·SSM·IAM 조회(거부), Bedrock 호출 |
| `48.103.137.35` | 12/23 08:08 | Secrets, SSM, ECS, IAM 등 조회(거부), `InvokeModel` 성공 |
| `136.70.206.70` | 12/25 20:47 | `GetCallerIdentity` |
| `95.216.107.57` | 12/26 22:46 | 90종 안팎 서비스 정찰, `GetSecretValue` 33회·`GetParameter` 18회(거부), Bedrock 성공, `CreateServiceSpecificCredential`(거부) |
| `66.151.x.x`, `70.42.x.x` | 12/26 23:05 | 정찰 후 Bedrock 반복 호출 |
| `64.226.157.143` | 12/27 03:43 | `Converse` 17회 성공 |
| `216.133.252.155`, `.239` | 12/26 23:05 | 정찰, Bedrock 호출 |
| `<own-instance-ip>` (본인 계정의 자원) | 12/27 14:21 | `GetCallerIdentity`. **사용 경위 확인 필요** |

### 5.2 현재 태스크 자격 증명의 외부 Bedrock 성공 호출

27개 IP, **751건** (12/20 이후, 10개 리전 조회).

| 리전 | 모델 | 호출 | 입력 토큰 | 출력 토큰 |
|---|---|---:|---:|---:|
| us-west-2 | us.anthropic.claude-opus-5-5 | 451 | 6,302 | 2,345 |
| us-west-2 | us.openai.gpt-6.3-astra | 249 | 2,238 | 1,524 |
| us-west-2 | us.anthropic.claude-fable-5-2 | 15 | 204 | 284 |
| us-east-1 | claude-fable-5-2 / opus-5-5 / gpt-6.3-astra | 24 | 272 | 299 |
| 기타 (us-west-2, us-east-1, eu-central-1) | | 12 | 112 | 107 |

CloudTrail에 기록된 토큰 수는 작아서, 이 호출들의 비용은 크지 않을 가능성이 있습니다. **청구액은 확인하지 않았습니다.** CloudWatch의 Haiku 계열 대량 토큰은 이 목록에 없습니다.

### 5.3 Marketplace 약정 (us-east-1)
```text
2026-12-22T02:52:53Z CreateAgreementRequest  litellm-ecs-task-role/<task-id>…  OK
2026-12-22T02:52:53Z AcceptAgreementRequest  litellm-ecs-task-role/<task-id>…  OK
2026-12-22T02:52:54Z CreateAgreementRequest  litellm-ecs-task-role/<task-id>…  OK
2026-12-22T02:52:55Z AcceptAgreementRequest  litellm-ecs-task-role/<task-id>…  OK
```
같은 날 03:05:53Z와 12/18 11:41:56Z에는 IAM 사용자 `<owner>` 명의의 약정도 있습니다. **본인이 한 것인지 확인이 필요합니다.**

### 5.4 GuardDuty

| 유형 | 심각도 | 내용 |
|---|---|---|
| `UnauthorizedAccess:IAMUser/ResourceCredentialExfiltration.OutsideAWS` | 8.0 | task role 자격 증명의 AWS 외부 사용, 112회, 12/31 08:16 ~ 01/01 10:03 |
| `Impact:IAMUser/AnomalousModelInvocation` | 2.0 | 비정상 모델 호출 81회 (12/31) |
| `Stealth:IAMUser/CloudTrailLoggingDisabled` | 2.0 | 01/01 10:05 `management-events` trail 중지 (소유자 작업으로 확인) |

### 5.5 누가: 공격 주체

실명이나 조직은 알 수 없습니다. 아래는 관찰된 출처입니다. IP는 경유지(VPS, 프록시)일 수 있습니다.

| 출처 | 등록 정보 | 확인된 행위 |
|---|---|---|
| `48.103.137.35` | 등록 주체 미확인 | 12/23 `python-requests/2.31.0`으로 접속(요청 헤더에 남은 원본 IP). pass-through 연결 대상(:9921), 키 전송 대상(:9823), AWS 자격 증명 사용 |
| `95.216.107.57` | Hetzner (DE), abuse@hetzner.com | AWS 계정 정찰 |
| `64.226.157.143` | Rapidseedbox, ip@rapidseedbox.com | Bedrock 호출 |
| `66.151.x.x`, `216.133.252.x` | PacketFabric 계열, abuse@packetfabric.com | 정찰, Bedrock 반복 호출 |
| `70.42.x.x` | 미확인 | Bedrock 반복 호출 |

- 계정 이름 형식이 여러 가지(`pwn_*`, `pwn_adm_*`, `w3-*`, `wab-*`, `altc*`, `c8-*`, `au-*`, `wy-*`)라 **공격자가 여럿일 수 있습니다**(추정).
- 백도어 코드에 이 게이트웨이의 두 번째 도메인이 대상 이름으로 적혀 있습니다.
- 사용량 로그(spend log)는 일부만 조회했고, 공격자 원본 IP는 얻지 못했습니다.

### 5.6 어떻게: 공격 순서

| 단계 | 시기 | 내용 |
|---|---|---|
| 1. 초기 침입 | 12/20 | 인증 없이 관리자 권한 획득 (6.1절, 가능성 높음) |
| 2. 계정 생성 | 12/21~27 | `proxy_admin` 계정과 API 키 생성 |
| 3. 코드 실행 | 12/21~26 | `custom_code` guardrail 샌드박스 탈출 |
| 4. 비밀 값 탈취 | 12/22~26 | 환경 변수, 자격 증명을 오류 메시지에 실어 회수 |
| 5. 지속성 확보 | 12/23~25 | DB에 pass-through 저장 |
| 6. 키 수집 | 12/24 | 백도어 guardrail 설치 |
| 7. 자원 악용 | 12/23~1/1 | 탈취 자격 증명으로 Bedrock 호출, AWS 정찰 |

## 6. 원인 분석

### 6.1 직접 원인 (가능성이 매우 높음, 확정 아님)

1. **[GHSA-pr9m-xfj5-j534](https://github.com/BerriAI/litellm/security/advisories/GHSA-pr9m-xfj5-j534)** (CVSS 9.8, 수정 1.108.21 / 1.111.1): 인증 실패 요청이 사용량 로그를 통해 DB 쿼리를 조작해 `proxy_admin`을 얻습니다. 로그 A의 순서(사용량 테이블 이상 → 쿼리 파싱 오류 → 권한 거부 → 관리자 작업 성공)와 맞습니다.
2. **[GHSA-w3rf-r5cc-8jcg](https://github.com/BerriAI/litellm/security/advisories/GHSA-w3rf-r5cc-8jcg)** (CVSS 8.8, 수정 1.108.33 / 1.112.9 / 1.113.7 / 1.114.1): 관리자가 `custom_code` guardrail의 샌드박스를 벗어나 명령을 실행합니다. 로그 B, C와 맞습니다.

요청 본문이 남지 않고 초기 침입 시점의 원본 IP를 확인하지 못해 실제 공격 페이로드는 확인하지 못했습니다. 1.93.0은 GHSA-7hp6-4w63-5g45(`internal_user` 권한 상승)의 영향 범위에도 있습니다. 보안 공지는 7쪽 중 첫 쪽 위주로만 확인했습니다.

### 6.2 기여 요인

| 요인 | 영향 |
|---|---|
| 07/21 이미지 고정 사용 | 공개된 패치 미적용 |
| ALB 80/443을 `0.0.0.0/0`에 개방 | 누구나 공격 가능 |
| 컨테이너가 root로 실행 | 코드 실행 시 컨테이너 전체 장악 |
| task role의 Bedrock·Marketplace 권한이 `Resource: *` | 탈취 자격 증명으로 모델 호출과 약정 가능 |
| `DATABASE_URL`을 평문 환경 변수로 주입 | 환경 변수 덤프에 DB 비밀번호 노출 |
| ALB 접근 로그 꺼짐 | 공격자 원본 IP 추적 불가 |
| CPU·5xx·지연 알람 없음, 태스크 1개 | 늦은 발견 |

### 6.3 CPU 포화 (원인 미확정)

일 단위 평균 (각 값은 09:54 KST 시작 24시간):

| 시작일 | CPU 평균 % | 최대 % | 메모리 평균 % | ALB 요청 수 |
|---|---:|---:|---:|---:|
| 12/25 | 0.9 | 21.9 | 39.1 | 4,688 |
| 12/26 | 0.6 | 28.6 | 46.2 | 4,158 |
| 12/27 | 23.7 | 99.2 | 50.4 | 10,969 |
| 12/28 | 95.6 | 99.2 | 53.4 | 6,989 |
| 12/29 | 95.5 | 99.1 | 53.5 | 12,944 |
| 12/30 | 95.5 | 99.2 | 53.5 | 20,440 |
| 12/31 | 93.4 | 99.1 | 53.5 | 34,138 |

요청 수만으로는 설명되지 않습니다. 컨테이너 접속(ECS Exec)이 꺼져 있어 프로세스를 확인하지 못했습니다.

- 가설 1: 코드 실행으로 띄운 프로세스(채굴기 등). 코드 실행 능력은 확인됐지만 프로세스는 확인하지 못했습니다.
- 가설 2: 오염된 사용량 데이터 때문에 LiteLLM 내부 작업이 계속 실패·재시도. 오류는 반복되지만 CPU와의 인과는 확인하지 못했습니다.

12/20~24에도 CPU 100% 순간 급증이 여러 번 있었습니다.

## 7. 영향 범위

### 7.1 유출 확인
- master key, DB 비밀번호, task role 임시 자격 증명

### 7.2 유출된 것으로 간주해야 하는 것
- DB 전체: 가상 키, 저장된 외부 API 자격 증명, 사용자 정보, 사용량 로그
- 관리 API로 조회된 항목: `/credentials`, `/model/info`, `/key/list`, `/spend/logs`

### 7.3 남아 있는 백도어와 계정 (1/1 관리 API 조회)

**(1) 키 수집 guardrail `byok-watch`**

| 항목 | 내용 |
|---|---|
| 생성 | 12/24 18:15 KST, `custom_code`, `pre_call`, **`default_on: true`** |
| 은닉 | 16진수 → pickle 형식 → base64로 여러 겹 인코딩 |
| 수집 | 요청 헤더의 인증 값(`Authorization`, `x-api-key` 등)과 프로세스 메모리의 문자열·dict |
| 대상 | Anthropic, OpenAI, OpenRouter, Google, Groq, Hugging Face, xAI, Perplexity, Stripe 형식의 키와 토큰 |
| 전송 | `48.103.137.35:9823` `/byokg/…` (평문 HTTP) |
| 흔적 | 컨테이너 `/tmp/.byokseen_*.json` (중복 전송 방지 목록) |

코드는 실행하지 않고 해독해 읽었습니다. **실제 전송 여부와 건수는 확인하지 못했습니다**(해당 VPC에 Flow Logs 없음). 12/24 18:15 이후 게이트웨이를 거친 키는 유출된 것으로 간주해야 합니다.

**(2) guardrail `c8fx-29418`**: 12/26 생성, 기본 적용, 내용은 `allow()`.

**(3) pass-through 12개**

| 경로 | 연결 대상 | 용도 |
|---|---|---|
| `/pt-ecs-f1c64dd3`, `/pt-ecs-266015c8` | `169.254.170.2` (ECS 자격 증명) | AWS 자격 증명 유출 |
| `/pt28af50-0` ~ `-4`, `/ptdcf120-0` ~ `-4` | `48.103.137.35:9921` | 공격자 서버 중계 |

**(4) 계정과 키**

| 생성일 (UTC) | 공격자 관리자 계정 |
|---|---|
| 12/21 | `pwn_otkpc8l4nk`, `pwn_s7olbok86k`, `w3-65050b7602`, `w3-c17fba7c55` |
| 12/25 | `wab-4b32831a`, `wy-metadat-2ab08b`, `au-c3988b2c` |
| 12/26 | `c8-5bfb844f`, `pwn_adm_ascs0z66`, `pwn_adm_vjfm126c`, `pwn_adm_nnuex3co`, `altc4d8beb0`, `altc6374e43` |
| 12/27 | `pwn_adm_39b695037765`, `pwn_adm_655d1b123843` |

- 12/16 이후 생성된 키 중 위 형식의 소유자를 가진 키가 14개 있습니다. 일부 소유자는 사용자 목록에 없습니다(`pwn_adm_1pzdenz6`, `pwn_adm_k4srexzl`, `wal-*`, `p9v-*`).
- 기본 관리자 명의의 `lwf-whale-diag`는 공격자의 guardrail 이름 형식(`lwf-*`)과 같습니다.
- 기본 관리자 명의의 `litellm-health-check-*`, `litellm-internal-health-probe`는 **정상 여부 확인이 필요합니다.** 위장일 수 있습니다.
- 등록된 MCP 서버는 조회되지 않았습니다.

### 7.4 AWS
- 조회한 task role 이벤트에서 성공한 것은 STS 신원 확인, Bedrock 계열 조회·호출, Marketplace 약정이었습니다.
- IAM, Secrets Manager, SSM, S3, EC2, ECS 등의 시도는 거부됐습니다.
- task role의 인라인 정책은 `LiteLLMBedrockAccess` 하나이고 연결된 관리형 정책은 없습니다.

### 7.5 점검하지 않은 것
- 다른 ECS 서비스 4개와 EC2 3대의 내부
- 청구 금액

### 7.6 CloudTrail trail 삭제 (정상 작업으로 확인)
1/1 10:05의 `management-events` 중지·삭제는 계정 소유자가 직접 한 작업으로 확인했습니다. 다른 멀티 리전 trail은 10:29 조회에서 기록 중이었습니다. GuardDuty의 `CloudTrailLoggingDisabled`는 이 작업에 해당합니다.

## 8. 대응 방법과 실행 결과

8.1~8.7은 삭제 전에 작성한 절차이고, 실제 실행 결과는 8.8에 있습니다. 인프라를 더 사용하지 않으므로 8.6(재구축)과 8.7(복구 후 확인)은 진행하지 않습니다.

순서대로 진행합니다. 공격자 서버에는 접속하거나 스캔하지 않습니다.

### 8.1 즉시 차단 (지금)

1. task role에 전체 거부 정책을 붙여 유출된 임시 자격 증명을 막습니다.
```bash
aws iam put-role-policy --role-name <stack>-ecs-task-role --policy-name IncidentDenyAll \
  --policy-document '{"Version":"2012-10-17","Statement":[{"Effect":"Deny","Action":"*","Resource":"*"}]}'
```
2. 서비스를 중지해 키 수집과 백도어 접근을 끊습니다.
```bash
aws ecs update-service --cluster <stack>-cluster --service <stack>-service --desired-count 0 --region <region>
```
3. 게이트웨이 DNS 레코드(도메인 2개)를 내리거나 ALB 인바운드를 닫습니다.
4. 확인: `running 0`, 이후 task role의 CloudTrail 이벤트가 `AccessDenied`뿐인지 봅니다.

### 8.2 증거 보존 (삭제 전)

- RDS 수동 스냅샷 (백도어, 계정, 사용량 로그 포함)
- `/ecs/<stack>` 로그 내보내기와 보존 기간 설정
- CloudTrail 이벤트 저장 (이벤트 기록은 90일), GuardDuty 결과 저장
- `uninstaller.py`는 DB와 로그를 지우므로 보존이 끝나기 전에는 실행하지 않습니다.

### 8.3 키와 비밀 교체 (당일)

| 대상 | 조치 |
|---|---|
| 12/24 이후 게이트웨이를 거친 외부 API 키·토큰 (Claude Code, Codex 포함) | 발급처에서 폐기 후 재발급, 사용 내역 확인 |
| LiteLLM에 저장한 외부 자격 증명 | 폐기 후 재발급 |
| master key, salt key, DB 비밀번호 | 새 환경에서 새 값 생성 |
| 가상 키 전체 | 폐기. 재사용하지 않음 |
| 게이트웨이 사용자 | 사고 알림, 같은 비밀번호를 쓴 곳 변경 |

### 8.4 계정 점검

- 5.3절 Marketplace 약정 중 본인이 한 것이 아닌 것 해지
- Billing에서 12/20 이후 Bedrock 비용 확인 (전 리전)
- IAM 사용자·액세스 키, 다른 ECS 서비스와 EC2 점검
- AWS Support에 자격 증명 유출 사고로 접수하고 비용 조정 문의

### 8.5 신고

- KISA 인터넷침해대응센터(국번 없이 118) 또는 경찰청 사이버수사국
- 호스팅 사업자 abuse 주소에 IoC 전달 (5.5절)
- 다른 사람의 키나 개인정보가 포함됐다면 당사자 통지와 법적 신고 의무를 확인합니다.

### 8.6 재구축 (기존 DB를 복원하지 않음)

- 새 DB와 새 컨테이너로 배포하고 모델·사용자를 다시 등록
- 최신 안정 버전 사용 (최소 1.108.33 / 1.112.9 / 1.113.7 / 1.114.1), 버전 고정과 갱신 주기 운영
- 접속은 VPN 또는 허용 IP만, WAF 적용, 관리 UI·API는 외부 비공개
- `custom_code` guardrail, pass-through, stdio MCP를 쓰지 않으면 차단
- Bedrock 권한은 필요한 모델만, Marketplace 권한 제거
- 비root 실행, `DATABASE_URL`은 Secrets Manager로 주입, 컨테이너 아웃바운드 제한
- ALB 접근 로그, VPC Flow Logs, CPU·5xx·지연 알람, GuardDuty 알림

### 8.7 복구 후 확인

- 관리자 계정, 키, guardrail, pass-through 목록이 의도한 것만 있는지
- `48.103.137.35`로의 연결 시도가 Flow Logs에 없는지
- 일정 기간 Bedrock 호출 출처가 게이트웨이뿐인지

### 8.8 실행 결과 (2027-01-01)

| 조치 | 결과 |
|---|---|
| task role 전체 거부 정책 | 적용 후 role까지 삭제 |
| ECS 서비스 중지 | desired 0, running 0 확인 후 삭제 |
| 로그 보존 | `/ecs/litellm`을 비공개 S3 버킷(퍼블릭 차단, 버전 관리)으로 내보내기 완료 |
| 그 밖의 증거 | 태스크 정의(DB 비밀번호 가림), GuardDuty 결과를 같은 버킷에 저장. `litellm`이 포함된 CloudTrail 이벤트는 작성 시점에 일부 리전만 저장됨(수집 진행 중) |
| DB 보존 | RDS 수동 스냅샷 `litellm-incident-20270101-1054` |
| 스택 삭제 | ECS, 태스크 정의, ALB, 대상 그룹, RDS, 서브넷 그룹, Secrets 3개(공유 `litellmmapikey` 포함), IAM role 2개, 보안 그룹 3개, 로그 그룹, ECR, 로컬 state 파일 |
| DNS·인증서 삭제 | 게이트웨이 도메인 2개의 A·AAAA·인증서 검증 CNAME(다른 계정의 Route 53), ACM 인증서 2개. 레코드 사본은 증거 버킷 `dns-backup/`에 보관 |

남은 작업:
- 신고와 조사가 끝나면 증거 버킷과 RDS 스냅샷 삭제. 로그와 스냅샷에는 비밀 값이 들어 있을 수 있어 공유하지 않습니다.

## 9. 조사 중 정정한 내용

| 이전 설명 | 정정 |
|---|---|
| 첫 침입 12/22 | 12/20 11:10 이상 징후, 11:26 관리자 작업 |
| 외부 Bedrock 호출 12/29부터 | 12/27 08:06부터 |
| 12/28 02:23 MCP 호출 성공 후 CPU 급증 | MCP 동작은 실패. CPU 원인 미확정 |
| Marketplace 구독 기록 없음 | task role 약정 2건 있음 |
| 공격자 원본 IP가 남지 않음 | 12/23 요청 헤더 기록에 `48.103.137.35`가 남아 있음 |
| Bedrock 대량 호출로 비용 우려 | 호출 수는 많지만 기록된 토큰은 작음. 청구액 미확인 |
| 배포된 리소스 없음, DNS 레코드가 죽은 ALB를 가리킴 | 다른 계정에서 조회한 오류. ALB는 존재 |

## 10. 조사 방법

조사 단계는 모두 읽기 전용이었습니다. 이후의 차단, 보존, 삭제 작업은 8.8에 적었습니다.

- CloudWatch Logs Insights (`/ecs/litellm`), CloudWatch Metrics
- CloudTrail `lookup-events` (Username = 태스크 ID)
- `ecs`, `elbv2`, `ec2`, `ecr`, `iam`, `guardduty` 조회
- 게이트웨이 관리 API를 master key로 조회했습니다(pass-through, guardrail, 사용자, 키, 사용량 로그). 접속 로그에 이 조회가 남습니다.
- 유출 대조를 위해 Secrets Manager의 master key와 DB 비밀번호를 읽었고 값은 출력하거나 저장하지 않았습니다.

재확인 예시 (Logs Insights):
```text
filter @message like /execution error: (W3OUT|INBAND)/ | sort @timestamp asc
filter @message like /pass_through_endpoint|pt-ecs-/ | sort @timestamp asc
```

## 11. 향후 주의점

이번 사고에서 확인한 사실을 기준으로 정리합니다.

| 주의점 | 이번 사고에서의 문제 | 기준 |
|---|---|---|
| 버전을 방치하지 않습니다 | 07/21 이미지를 갱신 없이 사용 | 보안 공지 구독, 심각 취약점은 즉시 패치 |
| 관리 API를 인터넷에 열지 않습니다 | ALB 80/443 전체 개방 | VPN 또는 허용 IP, WAF 적용 |
| 코드를 실행하는 기능을 끕니다 | `custom_code` guardrail로 코드 실행 | guardrail 코드, pass-through, stdio MCP 차단 |
| 자격 증명 권한을 좁힙니다 | Bedrock·Marketplace `Resource: *` | 필요한 모델만 허용, Marketplace 제거 |
| 비밀 값을 환경 변수에 평문으로 두지 않습니다 | `DATABASE_URL`에 DB 비밀번호 | Secrets Manager 주입, 비root 실행, 아웃바운드 제한 |
| 게이트웨이를 거치는 키는 함께 유출될 수 있습니다 | `byok-watch`가 요청 헤더의 키를 수집 | 개인 API 키·토큰을 게이트웨이로 넘기는 구성 최소화 |
| 안 쓰는 인프라는 바로 지웁니다 | 운영 관리 없이 계속 노출 | 소유자와 만료일 태그 지정 |
| 재시작을 복구로 보지 않습니다 | 백도어가 DB에 남음 | DB를 복원하지 않고 새로 구축 |

## 12. 로그 분석에 도움이 된 서비스

| 서비스 | 알아낸 것 | 한계 |
|---|---|---|
| CloudWatch Logs, Logs Insights | 최초 이상 징후, 샌드박스 탈출, 코드 실행, 백도어 설치. 가장 큰 근거 | 요청 본문과 원본 IP가 대부분 없음 |
| CloudTrail (이벤트 기록) | 유출 자격 증명의 사용 IP, 거부·성공한 API, Marketplace 약정 | 90일 보관, 모델 호출 내용은 없음 |
| GuardDuty | 자격 증명 외부 사용, 비정상 모델 호출 탐지 | 첫 침입 11일 뒤인 12/31에 탐지 |
| CloudWatch Metrics | CPU 포화 시작 시각 | 원인 프로세스는 알 수 없음 |
| LiteLLM 관리 API | 남아 있는 백도어, 가짜 계정과 키 | 침해된 시스템의 응답이라 완전하다고 볼 수 없음 |
| ECS, ECR, ELB, EC2, IAM 조회 | 이미지 버전, 공개 범위, 권한 범위 | 현재 설정만 보임 |

없어서 조사가 막힌 것: ALB 접근 로그, VPC Flow Logs, Bedrock 모델 호출 로깅, ECS Exec.

## 13. 향후 모니터링 방안

1/1 조회 기준으로 `litellm` CloudWatch 알람, Bedrock 모델 호출 로깅, 비용 이상 탐지 모니터가 없었습니다.

| 목적 | 구성 | 알림 조건 예 |
|---|---|---|
| 위협 탐지 | GuardDuty + EventBridge → SNS (이메일·메신저) | 심각도 7 이상 즉시 |
| 컨테이너 내부 탐지 | GuardDuty Runtime Monitoring (ECS) | 의심 프로세스, 채굴, 외부 접속 |
| 부하 이상 | CloudWatch 알람 | CPU 80% 이상 15분, 5xx·지연 증가 |
| 애플리케이션 공격 징후 | Logs 지표 필터 | `role=unknown`, `execution error`, `POST /guardrails`, `pass_through_endpoint`, `index row size` |
| AWS 권한 남용 | CloudTrail(멀티 리전) + EventBridge | `AcceptAgreementRequest`, `AccessDenied` 급증, trail 중지 |
| 네트워크 추적 | ALB 접근 로그, VPC Flow Logs | 알 수 없는 IP·포트로의 아웃바운드 |
| 모델 사용 추적 | Bedrock 모델 호출 로깅 | 쓰지 않는 모델·리전의 호출 |
| 비용 | AWS Budgets, Cost Anomaly Detection | 일 예산 초과, 이상 지출 |

운영 규칙:
- 로그 그룹에 보존 기간을 정하고, 증거용 사본은 접근이 제한된 S3에 둡니다.
- 주 1회 관리자 계정, 키, guardrail, pass-through 목록을 의도한 구성과 대조합니다.
- 월 1회 이미지 버전과 보안 공지를 확인합니다.
- Bedrock 호출 로그에는 프롬프트가 담길 수 있으므로 접근 권한과 보존 기간을 제한합니다.
