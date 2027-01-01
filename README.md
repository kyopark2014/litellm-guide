# LiteLLM 활용 가이드 (AWS)

LiteLLM Proxy를 AWS ECS Fargate에 배포하고 Claude Code, Codex에서 활용하는 가이드입니다.

## 목차

1. [LiteLLM이란?](#litellm이란)
2. [운영 아키텍처](#운영-아키텍처) — [트래픽](#1-트래픽-경계-클라이언트--alb--ecs) · [컴퓨트](#2-ecs-워크로드) · [데이터·AI](#3-데이터-플레인--ai-백엔드)
3. [사전 요구사항](#사전-요구사항)
4. [설치 · 배포](#설치--배포)
5. [접속 정보 (URL · Admin UI · Master key)](#접속-정보-url--admin-ui--master-key) ← 배포 후 가장 먼저
6. [모델 등록](#모델-등록)
7. [Multi-Account Load Balancing](#multi-account-load-balancing) ← Bedrock 쿼터 한도
8. [API 호출](#api-호출)
9. [사용자/조직별 한도 설정](#사용자조직별-한도-설정)
10. [Claude Code 연동](#claude-code-연동) — [Codex 적용](#codex-적용) · [Codex 이슈](#codex-이슈-알려진-제약)
11. [테스트](#테스트)
12. [삭제](#삭제)
13. [비용 검토](#비용-검토)
14. [프로덕션 체크리스트](#프로덕션-체크리스트)
15. [트러블슈팅](#트러블슈팅)

---

## LiteLLM이란?

**LiteLLM**은 AWS Bedrock 등 100개 이상 LLM을 **단일 OpenAI 호환 API**로 묶어 주는 게이트웨이입니다.

| 기능 | 설명 |
|------|------|
| 통합 API | `/v1/chat/completions`, `/v1/messages` 등으로 모든 제공자 호출 |
| 로드 밸런싱 · 폴백 | 모델/제공자 장애 시 자동 라우팅 |
| 비용 · 예산 · Rate limit | 키/팀 단위 사용량 추적 |
| Virtual key | 프로바이더 키를 앱에 넣지 않고 게이트웨이 키만 배포 |
| Admin UI | 모델·키·사용량 웹 대시보드 (`/ui`, Proxy와 **같은 ALB**) |

이 레포의 `install/installer.py`가 올리는 형태는 아래와 같습니다. 상세는 [운영 아키텍처](#운영-아키텍처).

```
[클라이언트] → [ALB] → [LiteLLM Proxy (ECS)] → [Bedrock / Anthropic / …]
                              ↓
                        [RDS + Secrets]
```

---

## 운영 아키텍처

**트래픽 / 컴퓨트 / 데이터·AI** 의 구조를 설명합니다.

### 1) 트래픽 경계 (클라이언트 → ALB → ECS)

```mermaid
flowchart LR
  CC[Claude Code]
  App[OpenAI SDK / curl]
  Browser[Admin UI 브라우저]
  Test[litellm-test / load]

  ALB[ALB litellm-alb]
  Proxy[LiteLLM Proxy ECS]

  CC -->|ANTHROPIC_BASE_URL| ALB
  App -->|LITELLM_URL| ALB
  Browser -->|/ui| ALB
  Test -->|LITELLM_URL| ALB
  ALB -->|HTTP :80 → :4000| Proxy
```

| 경로 | 진입점 | 비고 |
|------|--------|------|
| 추론 (`/v1/messages`, `/v1/chat/completions`) | **ALB → Proxy** | `LITELLM_URL` / `ANTHROPIC_BASE_URL` |
| Admin UI | **같은 ALB** `/ui` | Username `admin`, Password = Master key |
| Health | ALB `/health/liveliness` | Target Group health check와 동일 |
| Master key | Secrets Manager `{stack}/master-key` | API Bearer + UI 비밀번호 |

> llm-gateway처럼 gateway / admin-ui / admin-api ALB를 나누지 **않습니다**. Proxy·UI·API가 **하나의 ALB + 하나의 ECS 서비스**입니다.

### 2) ECS 워크로드

```mermaid
flowchart TB
  subgraph edge ["엣지"]
    ALB[ALB :80]
  end

  subgraph ecs ["ECS Fargate cluster"]
    SVC[litellm-service]
    TASK[Task: litellm container :4000]
    SVC --> TASK
  end

  subgraph aws ["AWS 관리형"]
    RDS[(RDS PostgreSQL)]
    SM[Secrets Manager]
    CW[CloudWatch Logs]
  end

  ALB --> SVC
  TASK -->|DATABASE_URL| RDS
  TASK -->|LITELLM_MASTER_KEY| SM
  TASK --> CW
```

| 리소스 | 이름 패턴 | 역할 |
|--------|-----------|------|
| Cluster | `{stack}-cluster` | Fargate |
| Service | `{stack}-service` | desired count (기본 1) |
| Task | `{stack}-task` | 이미지: ECR `{account}.dkr.ecr.{region}.amazonaws.com/{stack}:main-stable-curl` (우선) · 없으면 `ghcr.io/berriai/litellm:main-stable` |
| ALB / TG | `{stack}-alb` / `{stack}-tg` | HTTP 80 → 4000, health `/health/liveliness` |
| Exec / Task Role | `{stack}-ecs-exec-role` / `-ecs-task-role` | 시크릿 주입 · (Bedrock 시) InvokeModel · ECR pull |

upstream `main-stable`은 **Wolfi** 기반이라 `curl`이 없습니다. ECS **컨테이너** health check가 `curl -f http://localhost:4000/health/liveliness` 이므로, `install/Dockerfile`로 curl을 넣어 ECR에 올린 이미지를 쓰는 것을 권장합니다.

```dockerfile
# install/Dockerfile
FROM ghcr.io/berriai/litellm:main-stable
USER root
RUN apk add --no-cache curl
```

```bash
# 예: us-west-2 / 스택 litellm
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
REGION=us-west-2
REPO=litellm
TAG=main-stable-curl
IMAGE="$ACCOUNT.dkr.ecr.$REGION.amazonaws.com/$REPO:$TAG"

aws ecr describe-repositories --repository-names "$REPO" --region "$REGION" \
  || aws ecr create-repository --repository-name "$REPO" --region "$REGION"

aws ecr get-login-password --region "$REGION" \
  | docker login --username AWS --password-stdin "$ACCOUNT.dkr.ecr.$REGION.amazonaws.com"

docker build --platform linux/amd64 -t "$IMAGE" -f install/Dockerfile install/
docker push "$IMAGE"
# 이후 task definition 이미지·force-new-deployment (또는 installer redeploy)
```

`installer.py`의 `resolve_litellm_image()`는 ECR에 `{stack}:main-stable-curl` 태그가 있으면 그걸 쓰고, 없으면 upstream ghcr 이미지로 폴백합니다.

### 3) 데이터 플레인 · AI 백엔드

```mermaid
flowchart LR
  Proxy[LiteLLM Proxy]

  RDS[(RDS PostgreSQL 16)]
  SM[Secrets Manager]
  CW[CloudWatch /ecs/stack]

  Bedrock[AWS Bedrock]
  Anthropic[Anthropic API]
  OpenAI[OpenAI / 기타]

  Proxy --> RDS
  Proxy --> SM
  Proxy --> CW
  Proxy -->|등록 모델| Bedrock
  Proxy -->|등록 모델| Anthropic
  Proxy -->|등록 모델| OpenAI
```

| 구성 | 용도 |
|------|------|
| RDS | virtual key, 사용량, Admin UI에 등록한 모델 설정 (`STORE_MODEL_IN_DB=True`) |
| Secrets | `{stack}/master-key`, `{stack}/db-password` |
| Bedrock 등 | Admin UI / `/model/new` / `litellm-test.py --register-bedrock` 으로 등록한 뒤에만 호출 |

Security Groups:

```
인터넷 ──:80──► ALB SG ──:4000──► Task SG ──:5432──► RDS SG
```

배포 계층:

```
install/installer.py → SG / Secrets / RDS / IAM / ALB / Task Def / ECS Service
                     → install/.state-<stack>.json  (URL·Admin UI·key, gitignored)
                     → register_models.py (Claude Bedrock + GPT if key)
```

접속 URL·키는 배포 후 [접속 정보](#접속-정보-url--admin-ui--master-key)에서 조회합니다.

---

## 사전 요구사항

- AWS CLI 자격증명 (`aws configure` 또는 환경변수)
- 대상 리전에 **default VPC** + public subnet 2개 이상
- Python 3.10+
- 권한: ECS, EC2, RDS, ELBv2, IAM, Secrets Manager, CloudWatch Logs

이 문서 예시는 검증된 리전 **`us-west-2`**, 스택명 **`litellm`** 을 사용합니다.  
다른 리전/이름을 쓰려면 명령의 `--region` / `--stack-name` 만 바꾸면 됩니다.

```bash
export AWS_REGION=us-west-2
export STACK=litellm
```

---

## 배포하기

### 1. 소스 복사 및 배포 준비

```bash
git clone https://github.com/kyopark2014/litellm-guide.git
cd litellm-guide
pip install -r install/requirements.txt
aws sts get-caller-identity   # 계정 확인
```

### 2. 배포

```bash
python install/installer.py deploy --region us-west-2 --stack-name litellm
```

이미 같은 리전·스택이 있으면 **재생성하지 않고** 상태 파일만 갱신한 뒤 종료합니다.

옵션 예:

```bash
python install/installer.py deploy \
  --region us-west-2 \
  --stack-name litellm-prod \
  --cpu 2048 \
  --memory 4096 \
  --desired-count 2 \
  --db-instance-class db.t3.small
```

약 **8–12분** 소요 (RDS 생성 구간이 가장 김).  
완료 시 터미널에 URL·Admin UI·Master key가 출력되고, 동일 내용이 **`install/.state-<stack>.json`** 에 저장됩니다 (`.gitignore` — git에 올리지 않음).

같은 값은 언제든 [접속 정보](#접속-정보-url--admin-ui--master-key)에서 다시 조회할 수 있습니다.


---

## 접속 정보 (URL · Admin UI · Master key)

배포 직후·운영 중 접속에 필요한 값은 **전부 여기서** 확인합니다.

Admin UI 로그인 화면의 *Password is your set LiteLLM Proxy MASTER_KEY* 에서 말하는 **MASTER_KEY**도 아래와 같은 값입니다 (`sk-…`).  
Username `admin`의 비밀번호이자 API `Authorization: Bearer` 토큰으로 씁니다.

### 조회 방법

**1. `status` (권장)** — URL · Admin UI · Master key · Client env를 한 번에 출력하고 `install/.state-<stack>.json` 도 갱신합니다.

```bash
python install/installer.py status --region us-west-2 --stack-name litellm
```

| 출력 줄 | 어디에 쓰나 |
|---------|-------------|
| `URL` | API base (`LITELLM_URL`, Claude Code `ANTHROPIC_BASE_URL`) |
| `Admin UI` | 브라우저 대시보드 (`/ui`) |
| `Master key` | Admin UI **Password** + API Bearer |
| `Running` | **1 이상**이어야 API/UI가 정상 |

출력의 `Client env`를 셸에 붙여 넣으면 `$LITELLM_URL` / `$LITELLM_MASTER_KEY` 를 이후 절에서 그대로 쓸 수 있습니다.

**2. 로컬 state 파일** (gitignore — 커밋 금지)

```bash
STATE=install/.state-litellm.json
jq -r .master_key "$STATE"          # MASTER_KEY만
export LITELLM_URL=$(jq -r .url "$STATE")
export LITELLM_MASTER_KEY=$(jq -r .master_key "$STATE")
export ANTHROPIC_BASE_URL="$LITELLM_URL"
export ANTHROPIC_AUTH_TOKEN="$LITELLM_MASTER_KEY"
```

**3. AWS CLI** (`installer.py` 없이)

```bash
REGION=us-west-2
STACK=litellm

ALB_DNS=$(aws elbv2 describe-load-balancers \
  --names "${STACK}-alb" --region "$REGION" \
  --query 'LoadBalancers[0].DNSName' --output text)
echo "URL:      http://${ALB_DNS}"
echo "Admin UI: http://${ALB_DNS}/ui"

aws secretsmanager get-secret-value \
  --secret-id "${STACK}/master-key" --region "$REGION" \
  --query SecretString --output text
```

### Admin UI 로그인

| 항목 | 값 |
|------|-----|
| 주소 | 위 조회의 **Admin UI** (`https://gateway.domain/ui` 또는 `http://<alb-dns>/ui`) |
| Username | `admin` |
| Password | 위 조회의 **Master key** (`sk-…`) |

> **커스텀 도메인 (HTTPS):** `https://gateway.domain` — DNS는 `stock` 계정 Route 53, ACM·ALB는 LiteLLM(`default`) 계정. HTTP :80은 HTTPS로 301됩니다.  
> Claude Code Desktop / Codex는 이 HTTPS URL을 쓰면 됩니다. installer 기본은 HTTP ALB만 생성합니다.  
> Admin UI에서 master key를 바꿔도 Secrets Manager / `.state`와 자동 동기화되지 않을 수 있으니, 운영 시에는 한쪽을 기준으로 맞추세요.

### Health 확인

ECS task가 healthy가 되기까지 **1–3분** 걸릴 수 있습니다.

```bash
curl -s "$LITELLM_URL/health/liveliness"    # → I'm alive!
curl -s "$LITELLM_URL/health/readiness"     # → status healthy, db connected
```

---

## 모델 등록

API·Claude Code·테스트 전에 **모델이 하나 이상** 있어야 합니다.  
`deploy` 직후(또는 이미 배포된 스택에 `deploy`를 다시 칠 때) installer가 **기본 모델 카탈로그**를 자동 등록합니다.

### 기본 등록 모델

| LiteLLM `model_name` | 백엔드 | 비고 |
|----------------------|--------|------|
| `claude-sonnet-4-6` | Bedrock `us.anthropic.claude-sonnet-4-6` | Sonnet 4.6 |
| `claude-sonnet-4-5` | Bedrock Sonnet 4.5 inference profile | Sonnet 4.5 |
| `claude-opus-4-8` | Bedrock `us.anthropic.claude-opus-4-8` | Opus 4.8 |
| `claude-opus-4-7` | Bedrock `us.anthropic.claude-opus-4-7` | Opus 4.7 |
| `claude-opus-4-6` | Bedrock `us.anthropic.claude-opus-4-6-v1` | Opus 4.6 |
| `claude-opus-4-5` | Bedrock Opus 4.5 inference profile | Opus 4.5 |
| `claude-sonnet-5` | Bedrock `us.anthropic.claude-sonnet-5` | Sonnet 5 |
| `claude-sonnet-5-5` | Bedrock `global.anthropic.claude-sonnet-5-5` | Sonnet 5.5 · Global inference profile |
| `claude-opus-5` | Bedrock `us.anthropic.claude-opus-5` | Opus 5.0 |
| `claude-opus-5-5` | Bedrock `us.anthropic.claude-opus-5-5` | Opus 5.5 |
| `claude-fable-5` | Bedrock `us.anthropic.claude-fable-5` | Fable 5 |
| `claude-fable-5-1` | Bedrock `us.anthropic.claude-fable-5-1` | Fable 5.1 |
| `claude-haiku-4-5` | Bedrock Haiku 4.5 inference profile | 저비용 테스트용 |
| `gpt-6-astra` | **Bedrock Converse** `us.openai.gpt-6-astra` | 최상위 성능 · **`us-west-2`** |
| `gpt-6.1-sol` | **Bedrock Converse** `us.openai.gpt-6.1-sol` | near-Astra · Converse **`us-west-2`** |
| `gpt-6-sol` | **Bedrock Converse** `us.openai.gpt-6-sol` | Converse **`us-west-2`** |
| `gpt-6-luna` | **Bedrock Converse** `us.openai.gpt-6-luna` | Converse **`us-west-2`** |
| `gpt-5.5` | **Bedrock Mantle** `openai.gpt-5.5` | **기본** · Mantle **`us-east-1`** |
| `gpt-5.4` | **Bedrock Mantle** `openai.gpt-5.4` | Mantle **`us-east-1`** |
| `gpt-5.6-sol` | **Bedrock Converse** `us.openai.gpt-5.6-sol` | Converse **`us-west-2`** |
| `gpt-5.6-terra` | **Bedrock Converse** `us.openai.gpt-5.6-terra` | Converse **`us-west-2`** |
| `gpt-5.6-luna` | **Bedrock Converse** `us.openai.gpt-5.6-luna` | Converse **`us-west-2`** |
| `titan-embed-v2` | Bedrock `amazon.titan-embed-text-v2:0` | **Embeddings** · Graphiti 기본 · dim 1024 |
| `titan-embed-v1` | Bedrock `amazon.titan-embed-text-v1` | Embeddings (legacy) |
| `cohere-embed-multilingual-v3` | Bedrock `cohere.embed-multilingual-v3` | Embeddings · 다국어/한국어 |

정의 파일: `install/models.py` · 등록 스크립트: `install/register_models.py`

```bash
# 수동 재등록 (이미 있으면 skip)
python install/register_models.py --region us-west-2 --stack-name litellm

# Embedding 모델만 등록
python install/register_models.py --embeddings-only

# GPT를 Mantle 경로로 강제 재등록
python install/register_models.py --force
```

> Claude·GPT·Embeddings 모두 **AWS 계정 / ECS task role**로 호출합니다 (`bedrock:InvokeModel`). OpenAI `sk-` 키는 필요 없습니다.  
> Claude·Embeddings·GPT-5.6/Astra는 Gateway 리전(`us-west-2`) Bedrock Converse를 쓰고, **Mantle GPT(5.4/5.5)는 `us-east-1`** (`https://bedrock-mantle.us-east-1.api.aws/openai/v1`)로 라우팅합니다. Bedrock 콘솔에서 해당 모델 액세스가 필요할 수 있습니다.  
> Embedding은 `/v1/embeddings`로 호출합니다 (`model`: `titan-embed-v2` 등).  
> Bedrock 쿼터(429)를 여러 AWS 계정으로 나누려면 → [Multi-Account Load Balancing](#multi-account-load-balancing).

### 방법 A — 테스트 스크립트 (단일 Bedrock 모델)

```bash
python3 litellm-test.py \
  --region us-west-2 \
  --stack-name litellm \
  --model claude-haiku-4-5 \
  --register-bedrock
```

### 방법 B — Admin UI

1. [접속 정보](#접속-정보-url--admin-ui--master-key)의 Admin UI로 로그인  
2. Models → Add Model  
3. 저장 후 `model_name`을 API/`--model`에 사용

### 방법 C — API

```bash
# $LITELLM_URL, $LITELLM_MASTER_KEY 는 status Client env 기준
curl -X POST "$LITELLM_URL/model/new" \
  -H "Authorization: Bearer $LITELLM_MASTER_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model_name": "claude-haiku-4-5",
    "litellm_params": {
      "model": "bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0",
      "aws_region_name": "us-west-2"
    }
  }'
```

Anthropic 직접 키를 쓸 때:

```bash
curl -X POST "$LITELLM_URL/model/new" \
  -H "Authorization: Bearer $LITELLM_MASTER_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model_name": "claude-sonnet-4",
    "litellm_params": {
      "model": "anthropic/claude-sonnet-4-20250514",
      "api_key": "sk-ant-..."
    }
  }'
```

---

## Multi-Account Load Balancing

Bedrock On-Demand 쿼터(RPM/TPM)는 **계정 · 리전 · 모델** 단위로 잡힙니다. 단일 AWS 계정만 쓰면 동시 호출이 늘 때 `ThrottlingException` / HTTP 429가 납니다.

LiteLLM Router는 **같은 `model_name`에 deployment를 여러 개** 두면 이들을 model group으로 묶어 요청을 분산하고, 한 deployment가 실패(429 등)하면 다른 deployment로 재시도합니다. 보조 계정마다 Bedrock 쿼터가 있으므로, 계정 N개 ≈ 유효 한도 약 N배입니다.

> 기본 배포는 [모델 등록](#모델-등록)처럼 **primary 계정 ECS task role 하나**로 호출합니다. 멀티 계정 LB는 아래 IAM + 동일 `model_name` 다중 등록이 필요합니다.  
> 참고: [LiteLLM Router](https://docs.litellm.ai/docs/routing) · [Bedrock Invoke LB](https://docs.litellm.ai/docs/bedrock_invoke) · [Fargate 멀티 계정 사례](https://sofian-hamiti.medium.com/stop-429-errors-scale-genai-apps-with-litellm-on-aws-fargate-e623304b7c17)

### 아키텍처

```
클라이언트
    │  model=claude-sonnet-4-6  (논리 이름 하나)
    ▼
LiteLLM Proxy (ECS · primary 계정)
    │  Router: simple-shuffle / least-busy
    ├─ deployment A  →  primary task role          → Bedrock (계정 A 쿼터)
    ├─ deployment B  →  STS AssumeRole → role B    → Bedrock (계정 B 쿼터)
    └─ deployment C  →  STS AssumeRole → role C    → Bedrock (계정 C 쿼터)
```

클라이언트·Claude Code·Codex는 **등록된 `model_name`만** 보면 됩니다. 어느 계정으로 갔는지는 Gateway가 결정합니다.

| 구성 요소 | 역할 |
|-----------|------|
| Primary 계정 | LiteLLM(ECS) 실행. Task role이 자기 계정 Bedrock + 보조 계정 `sts:AssumeRole` |
| 보조 계정 | Bedrock 모델 액세스 + `bedrock-caller`(이름 자유) 역할. Trust에 primary task role ARN |
| 동일 `model_name` | `/model/new`를 계정 수만큼 호출. `aws_role_name`만 다르게 |
| Router | 분산·재시도·(선택) deployment별 `rpm`/`tpm` 가중치 |

### 1) 보조 계정 — Bedrock 호출 역할

각 보조 계정에서 역할을 만듭니다 (예: `bedrock-caller`).

**Trust policy** — primary의 ECS task role만 AssumeRole 허용:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Principal": {
        "AWS": "arn:aws:iam::PRIMARY_ACCOUNT_ID:role/litellm-ecs-task-role"
      },
      "Action": "sts:AssumeRole"
    }
  ]
}
```

`PRIMARY_ACCOUNT_ID` · `litellm-ecs-task-role`은 실제 스택 이름에 맞게 바꿉니다 (`{stack}-ecs-task-role`).

**Permissions** — Bedrock 추론:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": [
        "bedrock:InvokeModel",
        "bedrock:InvokeModelWithResponseStream"
      ],
      "Resource": "*"
    }
  ]
}
```

Mantle GPT까지 보조 계정으로 돌릴 경우 primary의 `LiteLLMBedrockAccess`와 같이 `bedrock-mantle:*` 등을 보조 역할에도 추가하세요.

**모델 액세스:** 보조 계정 Bedrock 콘솔에서 사용할 Claude / Mantle 모델 액세스를 켭니다. 역할만 있고 모델 미허용이면 해당 deployment는 계속 실패합니다.

### 2) Primary 계정 — Task role에 AssumeRole

`register_models.py` / `litellm-test.py --register-bedrock`가 붙이는 `LiteLLMBedrockAccess`는 **자기 계정** Invoke용입니다. 크로스 계정용으로 task role에 정책을 추가합니다.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "AssumeCrossAccountBedrock",
      "Effect": "Allow",
      "Action": "sts:AssumeRole",
      "Resource": [
        "arn:aws:iam::ACCOUNT_B:role/bedrock-caller",
        "arn:aws:iam::ACCOUNT_C:role/bedrock-caller"
      ]
    }
  ]
}
```

예: 인라인 정책 이름 `LiteLLMCrossAccountAssume`.

```bash
aws iam put-role-policy \
  --role-name litellm-ecs-task-role \
  --policy-name LiteLLMCrossAccountAssume \
  --policy-document file://cross-account-assume.json
```

### 3) 동일 `model_name`으로 deployment 다중 등록

이 스택은 `STORE_MODEL_IN_DB=True`이므로 **Admin UI 또는 `/model/new` API**로 등록합니다.  
`install/models.py` + `register_models.py`는 모델당 **1회**(primary)만 등록하므로, 보조 계정 deployment는 아래처럼 **같은 `model_name`으로 추가**합니다.

사전: [접속 정보](#접속-정보-url--admin-ui--master-key)에서 `$LITELLM_URL` / `$LITELLM_MASTER_KEY` export.

#### Account A — primary (task role, `aws_role_name` 없음)

이미 `register_models.py`로 있으면 skip. 없을 때만:

```bash
curl -X POST "$LITELLM_URL/model/new" \
  -H "Authorization: Bearer $LITELLM_MASTER_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model_name": "claude-sonnet-4-6",
    "litellm_params": {
      "model": "bedrock/us.anthropic.claude-sonnet-4-6",
      "aws_region_name": "us-west-2",
      "rpm": 5,
      "tpm": 20000
    },
    "model_info": {"description": "Sonnet 4.6 · account A (task role)"}
  }'
```

#### Account B — AssumeRole

```bash
curl -X POST "$LITELLM_URL/model/new" \
  -H "Authorization: Bearer $LITELLM_MASTER_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model_name": "claude-sonnet-4-6",
    "litellm_params": {
      "model": "bedrock/us.anthropic.claude-sonnet-4-6",
      "aws_region_name": "us-west-2",
      "aws_role_name": "arn:aws:iam::ACCOUNT_B:role/bedrock-caller",
      "aws_session_name": "litellm-bedrock-b",
      "rpm": 5,
      "tpm": 20000
    },
    "model_info": {"description": "Sonnet 4.6 · account B"}
  }'
```

#### Account C — 동일 패턴

`aws_role_name` / `aws_session_name` / `model_info`만 계정 C로 바꿉니다.

| 파라미터 | 설명 |
|----------|------|
| `model_name` | **모든 deployment에서 동일**해야 LB 대상이 됨 |
| `model` | Bedrock model id (`bedrock/us.anthropic.…`) |
| `aws_region_name` | 추론 리전 (Claude 기본 `us-west-2`) |
| `aws_role_name` | 보조 계정 role ARN. 없으면 ECS task role(primary) |
| `aws_session_name` | AssumeRole 세션 이름 (로그·CloudTrail 구분용) |
| `rpm` / `tpm` | deployment 용량 힌트. 계정별 Bedrock 한도에 맞춰 설정 (가중·용량 라우팅) |

Admin UI: **Models → Add Model**을 계정 수만큼 반복하고, 보조 계정에는 `aws_role_name` / `aws_session_name`을 채웁니다.

### 4) Router 설정

Admin UI **Router Settings** 또는 proxy `router_settings`에서:

| 항목 | 권장 | 설명 |
|------|------|------|
| `routing_strategy` | `simple-shuffle`(기본) 또는 `least-busy` | 아래 [Routing strategies](#routing-strategies--not-round-robin) 참고 |
| `num_retries` | `2`–`3` | 429·일시 실패 시 다른 deployment로 |
| `timeout` | `45` 등 | 호출 타임아웃(초) |
| cooldown / allowed fails | 환경에 맞게 | 실패 deployment 잠시 제외 |

#### Routing strategies — not round-robin

멀티 계정으로 deployment를 여러 개 등록해도 **자동으로 round-robin이 되지는 않습니다.**  
같은 `model_name`의 deployment들은 model group이 되고, **어느 계정으로 보낼지**는 `routing_strategy`가 결정합니다.

공식 Proxy Router의 기본·권장 값은 **`simple-shuffle`**(가중 랜덤)입니다. `round-robin`은 공식 전략 목록에 없습니다.  
문서: [Router - Load Balancing](https://docs.litellm.ai/docs/routing) · [Proxy Load Balancing](https://docs.litellm.ai/docs/proxy/load_balancing)

| `routing_strategy` | 동작 | 언제 쓰면 좋은지 |
|--------------------|------|------------------|
| `simple-shuffle` (**기본·권장**) | **가중 랜덤**. `rpm`/`tpm`/`weight`가 있으면 비례 선택, 없으면 균등 랜덤 | 일반 프로덕션, 오버헤드 최소 |
| `least-busy` | 지금 in-flight 요청이 가장 적은 deployment | 동시성 높을 때 계정 부하 균등화 |
| `usage-based-routing` / `usage-based-routing-v2` | 현재 RPM·TPM 사용량 기준 | 쿼터를 계정별로 더 엄격히 맞출 때 |
| `latency-based-routing` | 최근 응답 지연이 낮은 쪽 | 지연 SLA가 중요할 때 |
| `cost-based-routing` | 비용이 낮은 deployment | 비용 최적화 (멀티 계정 쿼터 목적과는 별개) |

정리:

- **멀티 계정** = 여러 deployment를 하나의 논리 모델로 묶는 것 (용량·쿼터 풀)
- **분산 방식** = `router_settings.routing_strategy` (기본은 **랜덤/가중 shuffle**, 순번 round-robin 아님)
- 계정 쿼터를 고르게 쓰려면 deployment마다 Bedrock 한도에 맞는 `rpm`/`tpm`을 넣고 `simple-shuffle`을 쓰거나, 동시성이 크면 `least-busy`를 권장합니다.

config.yaml을 쓰는 배포의 예 ([litellm-aws-fargate](https://github.com/sofianhamiti/litellm-aws-fargate/blob/main/modules/container/image/litellm_config_load_balance.yaml) 패턴):

```yaml
model_list:
  - model_name: claude-sonnet-4-6
    litellm_params:
      model: bedrock/us.anthropic.claude-sonnet-4-6
      aws_region_name: us-west-2
      rpm: 5
      tpm: 20000
  - model_name: claude-sonnet-4-6
    litellm_params:
      model: bedrock/us.anthropic.claude-sonnet-4-6
      aws_region_name: us-west-2
      aws_role_name: arn:aws:iam::ACCOUNT_B:role/bedrock-caller
      aws_session_name: litellm-bedrock-b
      rpm: 5
      tpm: 20000

router_settings:
  routing_strategy: simple-shuffle   # 기본값. 동시성 높으면 least-busy
  num_retries: 3
  timeout: 45
```

이 가이드의 ECS 스택은 DB 등록이 주 경로이므로, 보통은 **3절 API/UI 등록 + Admin UI Router**면 충분합니다.

### 5) 검증

```bash
# 모델 목록에 동일 이름이 여러 deployment로 잡혔는지 Admin UI Models에서 확인

# 부하 — 429가 다른 계정으로 넘어가는지
python3 litellm-load.py --model claude-sonnet-4-6 --concurrency 20

# 단일 호출 스모크
curl -s "$LITELLM_URL/v1/chat/completions" \
  -H "Authorization: Bearer $LITELLM_MASTER_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "claude-sonnet-4-6",
    "messages": [{"role": "user", "content": "ping"}]
  }'
```

| 확인 | 방법 |
|------|------|
| AssumeRole 성공 | 보조 계정 CloudTrail `AssumeRole` + `InvokeModel` |
| 트래픽 분산 | 계정별 Bedrock 메트릭 / LiteLLM spend·요청 로그 |
| AssumeRole 미동작 | CloudTrail에 AssumeRole 없음 → 호출이 primary에만 모임 |

### 주의사항 · 트러블슈팅

1. **계정마다 모델 액세스·쿼터가 필요**합니다. IAM만으로는 부족합니다.
2. LiteLLM 일부 버전에서 `aws_role_name`이 optional params에서 빠져 AssumeRole이 안 되는 경우가 있습니다 ([Issue #25884](https://github.com/BerriAI/litellm/issues/25884)). 등록 후 **보조 계정**으로 실제 호출되는지 반드시 확인하세요.
3. **비용·빌링**은 호출된 계정 기준입니다. 거버넌스가 필요하면 계정별 spend / CloudTrail을 나눠 보세요.
4. **Mantle GPT** (`bedrock_mantle/openai.gpt-*`)도 동일 패턴이 가능하지만 리전·권한이 다릅니다 (`us-east-1`, Mantle IAM). Claude와 role/정책을 분리하는 것을 권장합니다.
5. `model_name`을 계정마다 다르게 등록하면 LB가 **아니라** 서로 다른 논리 모델이 됩니다. 반드시 **같은 이름**으로 여러 번 등록하세요.
6. Trust / `sts:AssumeRole` Resource ARN 오타, External ID 요구 시 미설정, ECS 태스크 재배포 전 정책 미반영 등이 흔한 원인입니다.

### 자동화 (선택)

`install/models.py`에 보조 계정 role ARN 목록을 두고, `register_models.py`가 동일 `model_name`으로 N번 `/model/new` 하며, `ensure_bedrock_iam`에 `sts:AssumeRole`을 넣도록 확장할 수 있습니다. 현재 스크립트는 primary 1회 등록만 하므로, 그전까지는 본 절의 API/UI 절차를 따릅니다.

---

## API 호출

[접속 정보](#접속-정보-url--admin-ui--master-key)에서 `LITELLM_URL` / `LITELLM_MASTER_KEY`를 export한 뒤:

```python
import os
from openai import OpenAI

client = OpenAI(
    base_url=os.environ["LITELLM_URL"],   # status의 URL
    api_key=os.environ["LITELLM_MASTER_KEY"],
)

response = client.chat.completions.create(
    model="claude-haiku-4-5",             # 등록한 model_name
    messages=[{"role": "user", "content": "Hello!"}],
)
print(response.choices[0].message.content)
```

Anthropic Messages API:

```bash
curl -X POST "$LITELLM_URL/v1/messages" \
  -H "Authorization: Bearer $LITELLM_MASTER_KEY" \
  -H "anthropic-version: 2023-06-01" \
  -H "Content-Type: application/json" \
  -d '{
    "model": "claude-haiku-4-5",
    "max_tokens": 64,
    "messages": [{"role": "user", "content": "Hello!"}]
  }'
```

> Admin UI·API로 발급한 **virtual key**를 master key 대신 쓰면 모델·예산을 제한할 수 있습니다. → [사용자/조직별 한도 설정](#사용자조직별-한도-설정)

---

## 사용자/조직별 한도 설정

Master key(`sk-…`)는 **관리자용**입니다. 실사용자·팀에는 **virtual key**를 나눠 주고, `max_budget` / RPM·TPM으로 사용량을 제한하세요.  
이 스택은 RDS에 키·spend를 저장하므로(`STORE_MODEL_IN_DB=True`) Admin UI와 `/key/*` API가 바로 동작합니다.

공식 문서: [Virtual Keys](https://docs.litellm.ai/docs/proxy/virtual_keys) · [Budgets, Rate Limits](https://docs.litellm.ai/docs/proxy/users)

### 계층 구조

한도는 **여러 레벨에 동시에** 걸 수 있습니다. 요청은 적용되는 한도 중 **하나라도** 넘으면 거부됩니다.

```
Organization (조직)     ← 회사/사업 단위 상한 (선택)
    └── Team (팀)       ← 팀 공유 예산·모델 허용 목록
          └── User      ← 사용자 개인 예산 (여러 키에 누적)
                └── Virtual Key  ← 앱/환경별 키 + 키 자체 예산·RPM
```

| 레벨 | 용도 | 대표 API |
|------|------|----------|
| Key | 앱·개발자 1명에게 줄 토큰 | `/key/generate`, `/key/update` |
| User | 한 사람의 키들을 합산한 한도 | `/user/new`, `/user/update` |
| Team | 팀 공유 예산·허용 모델 | `/team/new`, `/team/update` |
| Team member | 팀 안에서 개인 상한 | `/team/member_add` (`max_budget_in_team`) |

### Virtual key 발급

사전 준비: [접속 정보](#접속-정보-url--admin-ui--master-key)에서 `$LITELLM_URL` / `$LITELLM_MASTER_KEY` 를 export 해 둡니다.

#### 1) Admin UI (권장)

1. 브라우저에서 **Admin UI** 접속 → Username `admin` / Password = Master key
2. **Virtual Keys** (또는 Keys) → **Create Key**
3. 필요 시 Team / User / Models / Budget / Rate limit 지정 후 생성
4. 표시된 `sk-…` 를 사용자에게 전달 (다시 조회되지 않을 수 있으므로 안전하게 보관)

사용자는 API 호출 시 Master key 대신 이 키를 씁니다.

```bash
export LITELLM_USER_KEY="sk-...."   # 발급받은 virtual key
curl -s "$LITELLM_URL/v1/models" -H "Authorization: Bearer $LITELLM_USER_KEY"
```

#### 2) API — 개인 키 (예산·모델 제한)

```bash
curl -s "$LITELLM_URL/key/generate" \
  -H "Authorization: Bearer $LITELLM_MASTER_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "key_alias": "alice-dev",
    "user_id": "alice@example.com",
    "models": ["claude-haiku-4-5", "claude-sonnet-4-6"],
    "max_budget": 20,
    "budget_duration": "30d",
    "soft_budget": 15,
    "rpm_limit": 60,
    "tpm_limit": 100000
  }'
```

응답의 `key` 필드가 Bearer 토큰입니다.

#### 3) API — 팀 만들고 팀 키 발급

```bash
# 팀 생성 (월 $100, 허용 모델, RPM)
TEAM=$(curl -s "$LITELLM_URL/team/new" \
  -H "Authorization: Bearer $LITELLM_MASTER_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "team_alias": "platform-eng",
    "max_budget": 100,
    "budget_duration": "30d",
    "models": ["claude-haiku-4-5", "claude-sonnet-4-6", "gpt-5.5"],
    "rpm_limit": 120
  }')
echo "$TEAM" | jq -r .team_id

# 팀 소속 키 (팀 예산 + 키 예산 동시 적용)
curl -s "$LITELLM_URL/key/generate" \
  -H "Authorization: Bearer $LITELLM_MASTER_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "team_id": "<위에서 받은 team_id>",
    "user_id": "alice@example.com",
    "key_alias": "alice-platform",
    "max_budget": 25,
    "budget_duration": "30d"
  }'
```

팀 내 개인 상한:

```bash
curl -s "$LITELLM_URL/team/member_add" \
  -H "Authorization: Bearer $LITELLM_MASTER_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "team_id": "<team_id>",
    "max_budget_in_team": 30,
    "member": {"role": "user", "user_id": "alice@example.com"}
  }'
```

#### 4) API — 사용자 예산 먼저 만들고 키 추가 발급

`/user/new` 에 건 `max_budget`는 그 사용자의 **모든 키 spend 합**에 적용됩니다.

```bash
curl -s "$LITELLM_URL/user/new" \
  -H "Authorization: Bearer $LITELLM_MASTER_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "user_id": "alice@example.com",
    "max_budget": 50,
    "budget_duration": "30d",
    "models": ["claude-haiku-4-5"]
  }'

# 같은 user_id로 키만 추가
curl -s "$LITELLM_URL/key/generate" \
  -H "Authorization: Bearer $LITELLM_MASTER_KEY" \
  -H "Content-Type: application/json" \
  -d '{"user_id": "alice@example.com", "key_alias": "alice-laptop"}'
```

### Budget · Rate limit 파라미터

| 파라미터 | 적용 | 동작 |
|----------|------|------|
| `max_budget` | key / user / team | USD 한도. 초과 시 요청 **거부** (`BudgetExceeded`) |
| `budget_duration` | 위와 동일 | `"30d"`, `"24h"`, `"30m"` 등. 기간 끝이면 spend **리셋**. 미설정 시 누적만 |
| `soft_budget` | key / team 등 | 알림용 임계값. **차단하지 않음** |
| `budget_limits` | key | 여러 창 동시 예: 일 $10 + 월 $100 |
| `model_max_budget` | key | 모델별 한도 |
| `rpm_limit` / `tpm_limit` | key / team | 분당 요청 수 / 토큰 수 |
| `max_parallel_requests` | key / team | 동시 요청 상한 |
| `models` | key / user / team | 허용 `model_name` 목록 (비우면 정책에 따름) |
| `blocked` | key | `true`면 즉시 차단 |
| `duration` | key | 키 자체 만료 (예 `"90d"`) |

일·월 이중 한도 예:

```bash
curl -s "$LITELLM_URL/key/generate" \
  -H "Authorization: Bearer $LITELLM_MASTER_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "key_alias": "alice-capped",
    "user_id": "alice@example.com",
    "budget_limits": [
      {"budget_duration": "24h", "max_budget": 5},
      {"budget_duration": "30d", "max_budget": 50}
    ]
  }'
```

기존 키 수정:

```bash
curl -s "$LITELLM_URL/key/update" \
  -H "Authorization: Bearer $LITELLM_MASTER_KEY" \
  -H "Content-Type: application/json" \
  -d '{"key": "sk-....", "max_budget": 10, "rpm_limit": 30}'
```

### 한도 초과 시

- `max_budget` / 팀·유저 예산 초과 → HTTP 오류(예산 초과). **그 키로는 더 이상 호출 불가** (기간 리셋 또는 한도 상향 전까지)
- RPM/TPM 초과 → rate limit 오류
- Admin UI **Usage / Spend** 또는 `/key/info`, `/user/info`, `/team/info` 로 현재 spend 확인

```bash
curl -s "$LITELLM_URL/key/info?key=$LITELLM_USER_KEY" \
  -H "Authorization: Bearer $LITELLM_MASTER_KEY" | jq '{spend, max_budget, rpm_limit}'
```

### Claude Code · 클라이언트에 적용

Master key 대신 virtual key를 넣으면 해당 키의 모델·예산이 적용됩니다.

```bash
export ANTHROPIC_BASE_URL="$LITELLM_URL"
export ANTHROPIC_AUTH_TOKEN="$LITELLM_USER_KEY"   # virtual key
```

자세한 Claude Code 설정은 [Claude Code 연동](#claude-code-연동)을 보세요.

### IdP(SSO)와 연동하려면 (선택 · Enterprise)

OIDC JWT로 API를 인증하고, claim(`email` / `sub` 등)을 virtual key에 **매핑**하면 IdP 사용자별로 예산·사용량을 추적할 수 있습니다.  
`auto_register` 시 첫 요청에 키가 자동 발급됩니다. JWT Auth·SCIM은 **Enterprise** 기능입니다.

- [OIDC JWT Auth](https://docs.litellm.ai/docs/proxy/token_auth)
- [JWT → Virtual Key Mapping](https://docs.litellm.ai/docs/proxy/jwt_key_mapping)

현재 installer 기본 배포는 **Master key + Admin UI/API 키 발급** 경로입니다. Cognito 등 IdP는 별도 설정이 필요합니다.

---

## Claude Code 연동

LiteLLM을 Claude Code·Codex의 API 대행으로 쓰는 설정입니다.  
Claude Code는 Anthropic 호환 경로, Codex는 OpenAI 호환 `/v1` + Responses API를 사용합니다 ([Codex 적용](#codex-적용)).

```
Claude Code  →  ANTHROPIC_BASE_URL (= LiteLLM URL)
             →  ANTHROPIC_AUTH_TOKEN (= Master key 또는 virtual key)
Codex        →  ~/.codex/config.toml base_url (= LiteLLM URL/v1)
             →  LITELLM_API_KEY
                    ↓
              LiteLLM ALB  →  Bedrock / Mantle / …
```

### 1. 값 준비

```bash
STATE=install/.state-litellm.json
# 없거나 오래됐으면: python install/installer.py status --region us-west-2 --stack-name litellm

export LITELLM_URL=$(jq -r .url "$STATE")
export LITELLM_MASTER_KEY=$(jq -r .master_key "$STATE")
export ANTHROPIC_BASE_URL="$LITELLM_URL"
export ANTHROPIC_AUTH_TOKEN="$LITELLM_MASTER_KEY"
# 선택: pass-through → export ANTHROPIC_BASE_URL="$LITELLM_URL/anthropic"
```

| Claude Code 변수 | 출처 | 예시 |
|------------------|------|------|
| `ANTHROPIC_BASE_URL` | `.state`의 `url` | `http://litellm-alb-….elb.amazonaws.com` |
| `ANTHROPIC_AUTH_TOKEN` | `.state`의 `master_key` | `sk-…` |

모델은 먼저 [모델 등록](#모델-등록)을 해 두세요. `--model` 이름은 등록한 `model_name`과 같아야 합니다.

### 2. 설정

**영구 설정 (`~/.claude/settings.json`)** — 위에서 export한 뒤:

```bash
mkdir -p ~/.claude
cat > ~/.claude/settings.json <<EOF
{
  "env": {
    "ANTHROPIC_BASE_URL": "${LITELLM_URL}",
    "ANTHROPIC_AUTH_TOKEN": "${LITELLM_MASTER_KEY}"
  }
}
EOF
```

입력된 결과는 아래와 같이 확인합니다.

```bash
cat ~/.claude/settings.json
```

```json
{
  "env": {
    "ANTHROPIC_BASE_URL": "http://litellm-alb-….us-west-2.elb.amazonaws.com",
    "ANTHROPIC_AUTH_TOKEN": "sk-…"
  }
}
```

| OS | 경로 |
|----|------|
| macOS / Linux | `~/.claude/settings.json` |
| Windows | `%USERPROFILE%\.claude\settings.json` |

설정 변경 후 Claude Code를 **완전 종료**했다가 다시 실행합니다.

### 3. 실행

```bash
claude --model claude-haiku-4-5
# 세션 중: /model claude-haiku-4-5
```

프록시 모델 목록을 `/model` picker에 쓰려면 (Claude Code v2.1.129+):

```bash
export CLAUDE_CODE_ENABLE_GATEWAY_MODEL_DISCOVERY=1
```

## Claude Code Desktop

아래와 같이 메뉴에서 [Configure third-party inference]을 선택합니다.

<img width="554" height="250" alt="image" src="https://github.com/user-attachments/assets/6b9387aa-574b-4a44-88c9-d07f608bfb42" />

이후 아래와 같이 gateway base URL과 Gateway API key을 설정합니다. 

<img width="740" height="644" alt="image" src="https://github.com/user-attachments/assets/59a45bf3-de7f-4717-8b75-e390edc3254b" />




### Claude Code Desktop에서 Loopback 사용

Claude Code(특히 **Desktop** custom provider)는 `baseUrl`에 **HTTPS**를 요구합니다. 예외는 **loopback**(`http://127.0.0.1` / `http://localhost`)뿐입니다.

**권장:** 커스텀 도메인 `https://gateway.domain`을 Desktop `baseUrl`로 쓰면 loopback이 필요 없습니다.

installer가 만든 **HTTP ALB DNS**(`http://…elb.amazonaws.com`)만 있을 때 Desktop에 넣으면 다음 오류가 납니다.

```text
Invalid custom3p managed config: baseUrl: must use https (or http on loopback)
```

| 환경 | 권장 |
|------|------|
| Desktop + HTTPS 도메인 | `https://gateway.domain` (**권장**) |
| CLI (`claude`) | 위 HTTPS 또는 ALB URL ([위 설정](#2-설정)) |
| Desktop + HTTP ALB만 | 아래 **loopback 프록시** |

Gateway base URL이 http라면, 아래처럼 loopback을 설정합니다.

<img width="728" height="578" alt="image" src="https://github.com/user-attachments/assets/cdf78e7d-cc48-456a-9d1b-2768b7c8ab15" />


#### Loopback 프록시 실행

`install/loopback.sh`가 `.state-<stack>.json`의 `url`을 읽어 `127.0.0.1`로 포워딩합니다. **프록시를 켠 채** Desktop을 사용하세요.

```bash
./install/loopback.sh
# 포트 변경: ./install/loopback.sh --port 8080
# upstream 직접 지정: ./install/loopback.sh -u http://litellm-alb-….elb.amazonaws.com
```

정상 기동 시:

```text
loopback: http://127.0.0.1:4000  →  http://litellm-alb-….elb.amazonaws.com
Claude Code Desktop baseUrl: http://127.0.0.1:4000
```

다른 터미널에서 health 확인:

```bash
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1:4000/health/liveliness
# 200
```

#### 2. Desktop 설정

| 항목 | 값 |
|------|-----|
| baseUrl | `http://127.0.0.1:4000` (`--port`를 바꿨으면 그 포트) |
| API key / Auth token | `.state`의 `master_key` 또는 virtual key |

CLI를 loopback에 맞출 때도 동일합니다.

```bash
export ANTHROPIC_BASE_URL=http://127.0.0.1:4000
export ANTHROPIC_AUTH_TOKEN=$(jq -r .master_key install/.state-litellm.json)
```

> `loopback.sh`를 종료(`Ctrl+C`)하면 Desktop 연결도 끊깁니다. 장기 운영은 ALB에 HTTPS를 붙이는 편이 맞습니다([프로덕션 체크리스트](#프로덕션-체크리스트)).

### 원복

```bash
unset ANTHROPIC_BASE_URL ANTHROPIC_AUTH_TOKEN
# 또는 settings.json의 env에서 해당 키 삭제 후 Claude Code 재시작
```

### Claude Code 트러블슈팅

| 증상 | 해결 |
|------|------|
| `baseUrl: must use https (or http on loopback)` | Desktop + HTTP ALB → [`loopback.sh`](#claude-code-desktop에서-loopback-사용) 사용 |
| 연결 실패 | `$ANTHROPIC_BASE_URL/health/liveliness` → 200 (`loopback` 사용 시 `http://127.0.0.1:4000/…`) |
| `401` | `ANTHROPIC_AUTH_TOKEN` = master/virtual key |
| `model not found` | [모델 등록](#모델-등록)의 `model_name`과 `/model` 일치 |
| 설정 미반영 | Claude Code 완전 종료 후 재실행 |
| Bedrock `400 invalid beta` | `CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS=1` |

참고: [LiteLLM Claude Code Quickstart](https://docs.litellm.ai/docs/tutorials/claude_responses_api)

### Codex 적용

[OpenAI Codex](https://chatgpt.com/codex)도 같은 LiteLLM Gateway를 **단일 엔드포인트**로 쓸 수 있습니다. Claude Code는 Anthropic Messages 경로, Codex는 OpenAI **Responses API**만 지원합니다 (`wire_api = "responses"` — [`chat`은 제거됨](https://github.com/openai/codex/discussions/7782)).

아키텍처·거버넌스 배경은 AWS 기술 블로그 [단일 LLM Gateway 아키텍처](https://aws.amazon.com/ko/blogs/tech/single-llm-gw-arch/)를 참고하세요.

```
Codex  →  ~/.codex/config.toml (base_url = LiteLLM HTTPS /v1)
       →  LITELLM_API_KEY (= Master key 또는 virtual key)
              ↓
        LiteLLM ALB  →  Bedrock Mantle (openai.gpt-*)
```

LiteLLM 적용하면 아래와 같이 Model 활용량등에 대한 정보를 알수 있습니다.

<img width="869" height="337" alt="image" src="https://github.com/user-attachments/assets/64540435-296c-4aad-ba06-dce4e7ae0607" />


#### 1. 값 준비

```bash
STATE=install/.state-litellm.json
# 없거나 오래됐으면: python install/installer.py status --region us-west-2 --stack-name litellm

export LITELLM_URL=$(jq -r .url "$STATE")
export LITELLM_API_KEY=$(jq -r .master_key "$STATE")
# 예: LITELLM_URL=https://gateway.domain
```

| 구분 | 어디에 넣나 | 예시 |
|------|-------------|------|
| Codex `base_url` | `config.toml` | `https://gateway.domain/v1` |
| 환경변수 **이름** | `config.toml`의 `env_key` | `"LITELLM_API_KEY"` |
| API 키 **값** | `~/.zshrc`의 `LITELLM_API_KEY` | `sk-…` |
| 모델 | `config.toml`의 `model` | **`gpt-5.5`** (기본), `gpt-6-astra`, `gpt-5.4` |

GPT 모델(`gpt-6-astra`, `gpt-5.5`, `gpt-5.4` 등)이 등록되어 있어야 합니다. 없으면:

```bash
python install/register_models.py --region us-west-2 --stack-name litellm
```

> Codex는 OpenAI API `sk-`가 아니라 **LiteLLM 키**만 있으면 됩니다. Mantle 호출 인증은 ECS task role이 담당합니다.  
> Codex는 [`wire_api = "chat"`을 더 이상 지원하지 않습니다](https://github.com/openai/codex/discussions/7782). **`responses` 고정**.

#### 2. 셸 환경변수 (`LITELLM_API_KEY`) — 키 값은 여기

`env_key`는 키 자체가 아니라 **환경변수 이름**입니다. 실제 `sk-…` 값은 `~/.zshrc`(zsh) 또는 `~/.bashrc`(bash)에 등록합니다.

레포 루트에서 한 줄로 `~/.zshrc`에 추가:

```bash
# litellm-guide 레포 루트에서 실행
echo "export LITELLM_API_KEY=\"\$(jq -r .master_key $(pwd)/install/.state-litellm.json)\"" >> ~/.zshrc
```

bash면 `~/.bashrc`로 동일하게 추가합니다.

또는 파일을 열어 직접 넣기:

```bash
# ~/.zshrc 또는 ~/.bashrc
export LITELLM_API_KEY="$(jq -r .master_key /path/to/litellm-guide/install/.state-litellm.json)"
# 또는 직접: export LITELLM_API_KEY="sk-…"
```

적용:

```bash
source ~/.zshrc    # bash면: source ~/.bashrc
echo "LITELLM_API_KEY is set: ${LITELLM_API_KEY:+yes}"
```

> GUI로 Codex를 띄우면 터미널 `export`가 안 보일 수 있습니다. `launchctl setenv LITELLM_API_KEY "$(jq -r .master_key install/.state-litellm.json)"` 후 Codex를 재시작하세요.

#### 3. `~/.codex/config.toml`

```toml
model = "gpt-5.5"
model_provider = "litellm"

[model_providers.litellm]
name = "LiteLLM Proxy"
base_url = "https://gateway.domain/v1"
env_key = "LITELLM_API_KEY"
wire_api = "responses"
```

**주의:** `env_key`에 API 키 값(`sk-…`)을 넣지 마세요. Codex는 그 문자열을 **환경변수 이름**으로 해석합니다.

| 잘못된 예 | 결과 |
|-----------|------|
| `env_key = "sk-abcd…"` | `Missing environment variable: sk-abcd…` |
| `wire_api = "chat"` | Codex: `wire_api = "chat" is no longer supported` |

| 키 | 설명 |
|----|------|
| `model` | LiteLLM `model_name` (기본: `gpt-5.5`) |
| `base_url` | Gateway OpenAI 호환 엔드포인트 (`…/v1`) |
| `env_key` | `"LITELLM_API_KEY"` (이름만) |
| `wire_api` | **`responses` 필수** |

#### 4. 실행

1. Codex Desktop **완전 종료 후 재시작**  
2. 모델 `gpt-5.5`로 대화

```toml
model = "gpt-5.5"
# model = "gpt-6-astra"
# model = "gpt-5.4"
```

#### Codex 이슈 (알려진 제약)

이 Gateway(LiteLLM + Bedrock Mantle)와 Codex Desktop을 붙일 때 확인된 이슈입니다.

##### 1. `wire_api = "chat"` 더 이상 불가

Codex는 Chat Completions 경로를 제거했습니다. `wire_api = "chat"`이면 설정 단계에서 실패합니다.

```text
invalid configuration: `wire_api = "chat"` is no longer supported.
How to fix: set `wire_api = "responses"` in your provider config.
```

대응: 항상 `wire_api = "responses"`.  
참고: [openai/codex#7782](https://github.com/openai/codex/discussions/7782)

##### 2. Mantle이 Codex `input`의 `additional_tools`를 거절할 수 있음

일부 Codex Desktop 요청은 Responses `input`에 Mantle이 모르는 아이템을 넣습니다. 이 경우 Gateway 직결 `/v1/responses`가 500이 납니다.

```text
Bedrock_mantleException - Invalid 'input': value did not match any expected variant
POST /v1/responses HTTP/1.1" 500
```

```json
{"type": "additional_tools", "role": "developer", "tools":[{"type":"custom","name":"exec", ...}]}
```

단순 `message`만 있는 턴은 정상(200)인 경우가 많고, 에이전트/`additional_tools`가 붙는 턴에서 실패할 수 있습니다. **HTTP 헤더 문제가 아니라 `input` 본문 타입 문제**입니다.

##### 3. `env_key`에 API 키 값을 넣으면 안 됨

`env_key`는 **환경변수 이름**입니다. 키 문자열을 넣으면 Codex가 그 이름의 변수를 찾습니다.

```text
Missing environment variable: `sk-….`
```

대응: `env_key = "LITELLM_API_KEY"`, 키 값은 `~/.zshrc` / `launchctl setenv`.

##### 4. Desktop GUI가 `~/.zshrc` 환경변수를 못 읽는 경우

터미널에서 export해도 Codex Desktop 프로세스에는 안 들어갈 수 있습니다.

대응:

```bash
launchctl setenv LITELLM_API_KEY "$(jq -r .master_key install/.state-litellm.json)"
# 이후 Codex 완전 종료 후 재시작
```

##### 5. GPT 카탈로그 · 리전

기본 등록 GPT는 **`gpt-6-astra` / `gpt-6.1-sol` / `gpt-6-sol` / `gpt-6-luna` / `gpt-5.5`(기본) / `gpt-5.4` / `gpt-5.6-*`** 입니다. Mantle(5.4/5.5)은 **`us-east-1`**, Converse(5.6/GPT-6)는 **`us-west-2`** 입니다 (`install/models.py`).

#### Codex 트러블슈팅

| 증상 | 해결 |
|------|------|
| `wire_api = "chat" is no longer supported` | `wire_api = "responses"` |
| `Missing environment variable: sk-…` | `env_key`에 키 값을 넣은 경우 → `"LITELLM_API_KEY"` |
| `Missing environment variable: LITELLM_API_KEY` | zshrc/`launchctl setenv` 후 Codex 재시작 |
| `Invalid 'input'` / 500 | Codex `additional_tools` ↔ Mantle 비호환 ([이슈 2](#2-mantle이-codex-input의-additional_tools를-거절할-수-있음)) |
| `openai.gpt-* does not exist` | Mantle `us-east-1` 등록 여부 · `register_models.py --force` |
| 401 / auth | `LITELLM_API_KEY` = master/virtual key |
| model not found | [모델 등록](#모델-등록)의 `model_name`과 `model` 일치 |
| 연결 실패 | `$LITELLM_URL/health/liveliness` → 200 |

참고: [단일 LLM Gateway 아키텍처 (AWS 블로그)](https://aws.amazon.com/ko/blogs/tech/single-llm-gw-arch/) · [LiteLLM Claude Code Quickstart](https://docs.litellm.ai/docs/tutorials/claude_responses_api)

---

## 테스트

| 스크립트 | 용도 |
|----------|------|
| `litellm-test.py` | health + `/v1/messages` 스모크 |
| `litellm-load.py` | 동시성 부하 (기본 20회) |

URL·키를 안 넣어도 `--region` / `--stack-name`으로 ALB·Secrets(또는 `install/.state-*.json`)를 조회합니다.  
직접 지정하려면 `LITELLM_URL` + `LITELLM_MASTER_KEY`를 export하세요.



### 호출 경로 (Bedrock)

`--register-bedrock`으로 등록한 뒤 `claude-haiku-4-5`로 테스트하면, Anthropic 공식 API가 아니라 **AWS Bedrock**이 백엔드입니다.

```
클라이언트 (litellm-test / litellm-load / Claude Code)
        │  LITELLM_URL 또는 ANTHROPIC_BASE_URL
        │  /v1/messages  (api=anthropic)
        ▼
LiteLLM ALB  (예: litellm-alb-….us-west-2.elb.amazonaws.com)
        │  model_name = claude-haiku-4-5
        ▼
LiteLLM Proxy (ECS)
        │  litellm_params.model =
        │  bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0
        ▼
AWS Bedrock  (us-west-2 inference profile)
```

| 구분 | 값 |
|------|-----|
| 클라이언트가 치는 URL | LiteLLM ALB (`status` / `.state`의 `url`) |
| 요청에 넣는 모델명 | `claude-haiku-4-5` (LiteLLM 별칭) |
| 실제 추론 (Claude) | Bedrock runtime / inference profile |
| 실제 추론 (GPT) | **Bedrock Mantle** (`openai.gpt-*`) |
| 인증 | LiteLLM master/virtual key (OpenAI `sk-` 불필요) |

로그에 `api=anthropic`이 보여도 **와이어 포맷이 Anthropic Messages API**라는 뜻이지, Anthropic SaaS로 직접 가는 것은 아닙니다.

### 스모크

```bash
python3 litellm-test.py \
  --region us-west-2 \
  --stack-name litellm \
  --model claude-haiku-4-5 \
  --register-bedrock
```

| 옵션 | 설명 |
|------|------|
| `--register-bedrock` | Bedrock 모델 등록 + IAM |
| `--skip-messages` | health만 |
| `--model` | 기본 `claude-haiku-4-5` |

성공 시: liveliness/readiness **200**, `/v1/messages` reply `LITELLM-OK`.

### 부하

```bash
python3 litellm-load.py \
  --region us-west-2 \
  --model claude-haiku-4-5 \
  --count 20 \
  --concurrency 4

# OpenAI 호환 경로 (/v1/chat/completions) — 백엔드는 동일하게 Bedrock
python3 litellm-load.py --count 50 --concurrency 5 --openai
```

### 검증 결과 (us-west-2 · Bedrock)

| 항목 | 결과 |
|------|------|
| 백엔드 | **AWS Bedrock** (`claude-haiku-4-5` → inference profile) |
| Health | 200, DB connected |
| `/v1/messages` | PASS (`LITELLM-OK`) |
| Load 20 × concurrency 4 | **20/0 OK**, ~2.86 rps, p50 ~1.33s, p95 ~1.59s |

예시 출력:

```
url=http://litellm-alb-….us-west-2.elb.amazonaws.com
model=claude-haiku-4-5  count=20  concurrency=4
api=anthropic
…
=== summary ===
  ok/fail:     20/0
  wall time:   7.0s  (2.86 rps ok)
  tokens:      in=340 out=180 total=520
  latency:     p50=1.33s  p95=1.59s  max=1.59s
```

> Bedrock IAM을 막 붙인 직후 `403 InvokeModel`이 나면 수 분 대기 후 재시도하세요.

---

## 삭제

`installer.py`로 만든 **모든** 리소스(ECS, ALB, RDS, Secrets, IAM, SG, Logs, ECR, 로컬 state)를 제거합니다.

```bash
# 미리보기
python install/uninstaller.py --region us-west-2 --stack-name litellm --dry-run

# 실제 삭제 (스택 이름 재입력 확인)
python install/uninstaller.py --region us-west-2 --stack-name litellm --yes
```

동등한 경로: `python install/installer.py destroy …` (내부적으로 uninstaller 호출).

RDS 삭제에 약 5분 걸릴 수 있습니다.  
`--keep-state` 로 `install/.state-<stack>.json` 만 남길 수 있습니다.  
`--keep-ecr` 로 curl 이미지 ECR 리포지토리를 남길 수 있습니다.  
삭제에 실패한 항목이 있으면 종료 코드 1로 끝나며 다시 실행하면 됩니다.  
Default VPC/subnet, 직접 추가한 ACM 인증서와 Route 53 레코드는 삭제하지 않습니다. 클라이언트에서는 `ANTHROPIC_*` / `LITELLM_*` 환경변수를 제거하세요.

---

## 비용 검토

기준: 현재 installer 기본 배포 ([resource-list.md](resource-list.md)) · **us-west-2** · 스택 `litellm` · **24/7** · desired count **1**.  
요금은 On-Demand 대략치이며(2026년 공개 단가 기준), 리전·할인·실트래픽에 따라 달라집니다. **Bedrock/Mantle 토큰 요금은 인프라와 별도**입니다.

### 현재 설치 스펙 (과금 대상)

| 구성 | resource-list 기준 | 비고 |
|------|-------------------|------|
| ECS Fargate | 1 task · **1024 CPU (1 vCPU)** · **2048 MB** | `assignPublicIp=ENABLED` → **NAT Gateway 없음** |
| ALB | 1 × internet-facing HTTP :80 | LCU는 트래픽에 비례 |
| RDS | **db.t3.micro** · PostgreSQL 16 · **20 GB** · Single-AZ | 백업 7일 |
| Secrets Manager | **2** secrets | master-key, db-password |
| CloudWatch Logs | `/ecs/litellm*` | 보존 ~7일 |
| IAM / SG / ECS Cluster | — | 요금 없음 |
| Default VPC / Subnet | 기존 재사용 | 추가 VPC 비용 없음 |

### 월간 인프라 추정 (USD)

가정: 730시간/월. Fargate·ALB 단가는 us-east-1 공개가에 가깝게 두고, us-west-2는 유사 수준으로 봄.

| 항목 | 산식 (대략) | 월 추정 |
|------|-------------|---------|
| **ECS Fargate** | 1 vCPU × $0.04048/h + 2 GB × $0.004445/h × 730h | **~$36** |
| **Public IPv4** (task ENI) | $0.005/h × 730h | **~$4** |
| **ALB** | $0.0225/h × 730h ≈ $16 + LCU (저트래픽 ~$4–8) | **~$20–25** |
| **RDS db.t3.micro** | 인스턴스 ~$13–15 + 20 GB 스토리지 ~$2–3 | **~$15–18** |
| **Secrets Manager** | 2 × ~$0.40 | **~$0.80** |
| **CloudWatch Logs** | 수집·보관 소량 (수 GB) | **~$1–3** |
| **데이터 전송** | ALB→인터넷 소량 | **~$1–5** |
| **합계 (인프라)** | | **약 $80–95 / 월** |

저트래픽 개발·데모 기준 **~$85/월** 전후가 현실적입니다.  
resource-list의 넓은 밴드($70–140)와 비교하면, **NAT가 없고 task 1개**인 현재 구성은 그 밴드의 **하단~중하단**에 해당합니다.

### 비용이 커지는 경우

| 요인 | 영향 |
|------|------|
| ECS `--desired-count` / CPU·메모리 상향 | Fargate 비용 거의 선형 증가 |
| ALB 트래픽·LCU 증가 | ALB 수~수십 달러 추가 가능 |
| RDS 클래스 상향 / Multi-AZ | DB가 인프라 비중을 크게 키움 |
| private subnet + **NAT Gateway** | AZ당 ~$32+/월 + GB 요금 (현재 installer는 해당 없음) |
| **Bedrock / Mantle 추론** | 토큰·모델별 과금 — Haiku는 저렴, Sonnet/Opus/Fable·GPT Mantle은 사용량에 따라 **인프라보다 커질 수 있음** |

### 절감 팁

- 쓰지 않을 때 `uninstaller.py`로 스택 삭제 (RDS가 가장 비쌈)
- 개발용은 `--desired-count 1` 유지, 로그 보존 짧게
- 추론 비용은 LiteLLM Admin UI 사용량·저가 모델(`claude-haiku-4-5`, `gpt-5.5`) 우선

상세 리소스 목록·삭제 순서: [resource-list.md](resource-list.md) · [install/installer.md](install/installer.md)

---

## 프로덕션 체크리스트

- [ ] ACM **HTTPS(443)** + HTTP→HTTPS 리다이렉트
- [ ] RDS **private subnet** / Multi-AZ / 백업 정책
- [ ] ECS Auto Scaling
- [ ] WAF, VPC endpoints, 커스텀 도메인
- [ ] CloudWatch 알람 (task 실패, ALB 5xx, RDS CPU)
- [ ] `config.yaml`로 모델·라우팅·폴백 사전 설정
- [ ] Langfuse / OpenTelemetry 등 관찰가능성

---

## 트러블슈팅

| 증상 | 확인 |
|------|------|
| Task 재시작 반복 | CloudWatch `/ecs/{stack}` — 대개 DB 연결·환경변수. **`failed container health checks`** 이면 upstream 이미지에 `curl` 없음 → [ECS 워크로드](#2-ecs-워크로드)의 ECR curl 이미지 빌드·배포 |
| ALB 5xx / unhealthy | task healthy까지 60–120초. `python install/installer.py status`의 Running 확인. 롤링 중에는 ALB에 healthy target이 없어 **503**이 날 수 있음 |
| Default VPC 없음 | `aws ec2 create-default-vpc` 또는 installer 네트워킹 확장 |
| RDS 생성 실패 | 리전별 엔진 버전·인스턴스 클래스 (`--db-instance-class db.t3.small`). Postgres는 **16.14** 등 리전 지원 버전 사용 |
| URL·비밀번호 분실 | `status` 재실행 또는 `install/.state-<stack>.json` (로컬, gitignored) |

---

## 참고 자료

- LiteLLM 문서: https://docs.litellm.ai
- LiteLLM GitHub: https://github.com/BerriAI/litellm
- ECS Fargate: https://docs.aws.amazon.com/AmazonECS/latest/developerguide/AWS_Fargate.html

- 단일 LLM Gateway 아키텍처 : Claude Code와 Codex를 Amazon Bedrock을 통해 한 곳에서: https://aws.amazon.com/ko/blogs/tech/single-llm-gw-arch/

- Amazon Bedrock 위에 사내 LLM Gateway 구축하기: Claude Code, Codex를 위한 인증·비용·거버넌스: https://aws.amazon.com/ko/blogs/tech/llmgateway-on-amazon-bedrock/
