# 프로덕션 클라우드 HTTPS 배포 및 포트폴리오 연동 가이드 (DEPLOYMENT)

이 문서는 `03-deep_teaching`을 단일 출처(Single-Origin) 자동 HTTPS 리버스 프록시(`Caddy`) + `Docker Compose`로 클라우드 VPS(Ubuntu 24.04 등)에 배포하고, GitHub Webhook과 웹 포트폴리오 데모 링크를 연결하는 절차를 정리한다.

---

## 1. 프로덕션 네트워크 및 보안 토폴로지

```text
Internet (HTTPS 443 / HTTP 80 → 443 리다이렉트)
   │
   ▼
[Caddy 2.9]  (Let's Encrypt 자동 TLS · HSTS · 보안 헤더)
   ├── /api/*, /webhooks/*, /health ──▶ [backend:8000]  (flush_interval -1 SSE 스트리밍)
   └── /*                           ──▶ [frontend:3000] (Next.js 15 standalone)
                                             │
            ┌────────────────────────────────┴────────────────────────┐
            ▼                                ▼                        ▼
      [postgres:5432]                   [redis:6379]             [worker]
  (pgvector:pg16, 내부 전용)        (requirepass, 내부 전용)   (Celery Worker + Beat 1대)
```

- **단일 출처(Single-Origin) 쿠키 안전성**: 프론트엔드 빌드 시 `NEXT_PUBLIC_API_URL=same-origin`을 주입해 브라우저가 동일 HTTPS 출처(`/api/v1/*`)로 요청하므로 `HttpOnly; Secure; SameSite=Lax` 쿠키가 Safari ITP를 포함한 모든 브라우저에서 안정적으로 동작한다.
- **내부 네트워크 격리**: PostgreSQL(`5432`)과 Redis(`6379`)는 호스트 포트를 열지 않고 `dt_internal` 브리지 네트워크 내부에만 노출한다.
- **리버스 프록시 IP 신뢰 경계**: `uvicorn`은 `--proxy-headers --forwarded-allow-ips="172.16.0.0/12,10.0.0.0/8,127.0.0.1"`로 실행해 내부 브리지의 Caddy가 설정한 `X-Forwarded-For`만 신뢰하며, 외부 직접 스푸핑을 차단한다.

---

## 2. 서버 배포 절차

### 2.1 사전 준비
1. 클라우드 서버(권장: RAM 4 GiB 이상, `ollama` 컨테이너로 `bge-m3`를 함께 구동할 경우 RAM 8 GiB 이상)에 Docker Engine과 Docker Compose v2 설치.
2. 도메인 DNS에 서버 공인 IPv4를 가리키는 `A` 레코드 등록(예: `deep-teaching.example.com`).
3. 방화벽(UFW / 보안 그룹)에서 인바운드 `80/tcp`, `443/tcp`, `443/udp`만 개방.

### 2.2 환경 변수 설정
```bash
git clone <repository-url> 03-deep_teaching
cd 03-deep_teaching

cp .env.prod.example .env.prod
chmod 600 .env.prod
```

`.env.prod`에서 최소 아래 항목을 실제 값으로 교체한다:
- `DT_DOMAIN`: 실제 도메인 (예: `deep-teaching.example.com`)
- `ACME_EMAIL`: Let's Encrypt 인증서 알림용 이메일
- `CORS_ALLOWED_ORIGINS`: `https://<실제-도메인>`
- `COOKIE_SECURE=true`
- `POSTGRES_PASSWORD`, `REDIS_PASSWORD`: `openssl rand -hex 24` 등으로 생성한 강도 높은 비밀번호
- `AI_API_KEY`, `AI_API_BASE_URL`
- `GITHUB_WEBHOOK_SECRET`: `openssl rand -hex 32`

### 2.3 컨테이너 기동 및 시드 적재
```bash
# 1) 자체 Ollama 컨테이너까지 함께 띄우는 경우 (--profile local-embed)
docker compose -f docker-compose.prod.yml --env-file .env.prod --profile local-embed up -d --build

# 2) Ollama 모델 다운로드 (최초 1회)
docker compose -f docker-compose.prod.yml --env-file .env.prod exec ollama ollama pull bge-m3

# 3) 5개 도메인 공식 문서/개념 시드 적재 + 오너 Personal API Token 1회 발급
docker compose -f docker-compose.prod.yml --env-file .env.prod exec backend \
  python -m dt_backend.seeds.loader --owner-email owner@deep-teaching.local --issue-token
```

### 2.4 정상 동작 확인
```bash
# HTTPS /health 및 X-Request-ID 헤더 확인
curl -i https://<실제-도메인>/health

# 응답 예시:
# HTTP/2 200
# x-request-id: <32자리 hex>
# {"status":"ok","database":"ok","redis":"ok","pgvector":true,"embedding_model":"bge-m3"}
```

---

## 3. GitHub Webhook 연동 (자동 수집)

1. 학습 대상 GitHub 저장소 → **Settings → Webhooks → Add webhook**:
   - **Payload URL**: `https://<실제-도메인>/webhooks/github`
   - **Content type**: `application/json`
   - **Secret**: `.env.prod`의 `GITHUB_WEBHOOK_SECRET` 값
   - **Events**: `Just the push event`
2. 저장 직후 GitHub가 보내는 `ping` 이벤트에 서버가 `200 OK`를 반환하면 서명 검증(`X-Hub-Signature-256`)과 경로 연결이 완료된다.
3. 로컬 `dt` CLI도 원격 서버를 바라보도록 `~/.config/dt/config.toml`을 설정할 수 있다:
   ```toml
   api_base_url = "https://<실제-도메인>"
   api_token = "dt_live_..."
   ```

---

## 4. 웹 포트폴리오 데모 링크 연동

포트폴리오 프로젝트 카드에서 아래 URL을 바로 연결한다:
- **라이브 데모 URL**: `https://<실제-도메인>/`
  - 방문자는 회원가입·CLI 설치 없이 첫 화면의 **"로그인 없이 즉시 데모 체험 시작"** 버튼 1회 클릭으로 24시간 격리 데모 계정을 발급받아 3블록 대시보드, SSE 실시간 학습 루프(`/reveal`·2단계 심화·Citation), 웹 직접 입력을 체험할 수 있다.
  - IP·세션별 Redis 슬라이딩 윈도우 한도(시간당 10회 / 일 30회)에 도달해도 사전 생성된 완료 세션 미리보기는 `429` 차단 없이 상시 열람 가능하다.
  - 만료된 데모 계정은 `worker`의 Celery Beat 스케줄러가 매시 정각(`cleanup_expired_demo_users`) 자동 정리한다.
- **운영 로그 추적**: 모든 HTTP 응답 헤더에 `X-Request-ID`가 포함되며 `docker compose -f docker-compose.prod.yml logs -f backend`에서 `request_id` 단위로 JSON 구조화 로그와 LLM 단계별 `latency_ms`·토큰 사용량을 추적할 수 있다.
