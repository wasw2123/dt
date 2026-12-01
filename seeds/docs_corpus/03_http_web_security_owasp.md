---
source_name: MDN Web Docs & OWASP Cheat Sheet Series
domain: http-security
default_url: https://developer.mozilla.org/en-US/docs/Web/HTTP/CORS
---

## 출처(Origin), CORS 응답 읽기 차단 정책과 Preflight 조건
Source: https://developer.mozilla.org/en-US/docs/Web/HTTP/CORS

웹의 출처(Origin)는 **프로토콜(Scheme) + 호스트(Domain) + 포트(Port)** 세 요소가 모두 일치해야 동일 출처(Same-Origin)로 판정된다(`http://localhost:3000`과 `http://localhost:8000`은 교차 출처).
**CORS(Cross-Origin Resource Sharing)**는 공격이 아니라, **브라우저가 교차 출처 JavaScript 코드에게 서버의 HTTP 응답 본문을 읽게 허용할지 결정하는 브라우저 보안 정책**이다. 매우 중요한 점은 **단순 요청(Simple Request: `GET`, 또는 `application/x-www-form-urlencoded` / `multipart/form-data` 타입의 일반 HTML `<form method="POST">`)은 사전 `OPTIONS` Preflight 요청 없이 본 요청이 쿠키와 함께 즉시 서버로 전송되어 서버 비즈니스 로직이 실행된다**는 사실이다. 서버가 `Access-Control-Allow-Origin`을 허용하지 않았더라도 서버 측 상태 변경(송금, 발급)은 이미 완료되며, 브라우저는 단지 도착한 응답 본문을 공격자 JS가 읽지 못하게 차단할 뿐이다. 반면 `Content-Type: application/json`이나 `Authorization` 헤더가 포함된 `fetch`는 브라우저가 먼저 `OPTIONS` Preflight 요청을 보내 허용 여부를 확인한 뒤에만 본 요청을 전송한다.

## CSRF(교차 사이트 요청 위조) 원리와 방어 수단
Source: https://cheatsheetseries.owasp.org/cheatsheets/Cross-Site_Request_Forgery_Prevention_Cheat_Sheet.html

**CSRF(Cross-Site Request Forgery)**는 피해자가 대상 사이트(`mybank.com`)에 로그인해 세션 쿠키가 브라우저에 저장된 상태에서, 공격자 사이트(`evil.com`)가 숨겨진 `<form method="POST">` 등을 자동 제출해 브라우저의 **쿠키 자동 첨부**를 악용하여 피해자 의도와 무관한 상태 변경을 실행시키는 공격이다. 공격자는 응답 본문을 읽을 필요가 없으므로 **CORS를 모든 외부 도메인에 닫아 두어도 `SameSite=None` 쿠키 환경의 폼 POST CSRF는 막지 못한다**.
방어 수단:
1. 세션 쿠키에 `SameSite=Lax`(교차 출처 `POST` 쿠키 전송 차단) 또는 `SameSite=Strict` 설정.
2. 예측 불가능한 **CSRF 토큰**(Anti-CSRF Token)을 발급해 요청 헤더/본문에서 검증하거나 요청의 `Origin` 헤더를 서버에서 직접 검증.
3. 자동 전송되는 쿠키 대신 JS가 명시적으로 첨부하는 `Authorization: Bearer <token>` 헤더 기반 인증 사용.

## XSS(교차 사이트 스크립팅), HttpOnly 쿠키의 한계, Refresh 토큰 회전
Source: https://cheatsheetseries.owasp.org/cheatsheets/Cross_Site_Scripting_Prevention_Cheat_Sheet.html

**XSS(Cross-Site Scripting)**는 이스케이프되지 않은 악성 스크립트가 **내 서비스 출처(`mybank.com`) 내부에서 직접 실행**되는 공격이다. 동일 출처 안에서 실행되므로 CORS나 `SameSite` 제약이 전혀 작동하지 않는다.
Refresh 토큰을 `HttpOnly` 쿠키에 저장하면 공격자 스크립트가 `document.cookie`로 **Refresh 토큰 문자열 자체를 읽어 외부 서버로 반출하는 행위는 차단**된다. 그러나 공격자 스크립트가 내 출처 안에서 `fetch('/auth/refresh', { method: 'POST', credentials: 'include' })`를 호출해 새 Access 토큰 응답을 받아 읽거나, 피해자의 권한으로 상태 변경 API를 직접 대리 호출하는 행위는 `HttpOnly`만으로 막을 수 없다. 따라서 XSS는 출력 인코딩과 `Content-Security-Policy(CSP)`로 원천 차단해야 하며, 토큰 탈취 피해 확산을 줄이기 위해 Refresh 토큰 **회전(Rotation)**과 **재사용 감지 시 해당 토큰 계열(Token Family) 전체 무효화**(네트워크 재시도 오탐 방지를 위한 짧은 유예 시간 포함)를 함께 적용한다.

## HTTP 메서드의 멱등성(Idempotency)과 Idempotency-Key 패턴
Source: https://developer.mozilla.org/en-US/docs/Glossary/Idempotent

**멱등성(Idempotency)**은 동일한 요청을 1번 전송하든 여러 번 반복 전송하든 **서버의 최종 리소스 상태가 동일하게 유지되는 성질**이다.
- `GET`: 리소스 조회만 수행하므로 안전(Safe)하며 멱등하다.
- `PUT`: 대상 URI의 리소스를 요청 본문으로 **전체 교체(덮어쓰기)**하므로 동일 요청을 반복해도 최종 상태가 같아 멱등하다.
- `DELETE`: 대상 리소스를 삭제된 상태로 만드므로(두 번째 요청의 상태 코드가 404여도 서버 상태는 동일) 멱등하다.
- `POST`: 호출할 때마다 새 리소스를 생성하거나 결제를 중복 승인하므로 **비멱등(Non-idempotent)**이다.
결제·주문 같은 `POST` API에서 응답 직전 네트워크 타임아웃으로 클라이언트가 재시도할 때 중복 결제를 막으려면, 클라이언트가 요청마다 고유 UUID를 `Idempotency-Key` 헤더로 보내고 서버가 `(user_id, idempotency_key)` 유니크 제약 아래 처리 상태와 직렬화된 응답 본문을 DB/Redis에 기록해 재요청 시 로직 재실행 없이 저장된 응답을 그대로 반환한다.

## 비밀번호 저장(Salt + Argon2id/bcrypt) · API 토큰 해시 · Webhook HMAC
Source: https://cheatsheetseries.owasp.org/cheatsheets/Password_Storage_Cheat_Sheet.html

비밀번호는 복호화가 불필요하므로 단방향 해시로 저장한다. 그러나 **SHA-256** 같은 범용 암호학 해시는 파일 무결성 검증을 위해 초고속으로 설계되어 DB 유출 시 GPU로 초당 수십억 회 무차별 대입이 가능하고, Salt가 없으면 동일 비밀번호가 동일 해시값을 가져 레인보우 테이블에 즉시 노출된다. 따라서 비밀번호 저장에는 반드시 **사용자별 고유 난수 Salt**와 **의도적으로 연산·메모리 비용을 높인 느린 해시 함수인 `Argon2id`(OWASP 1순위 권장, 메모리 하드 특성으로 GPU 병렬 공격 저항) 또는 `bcrypt`**를 사용해야 한다.
반면 서버가 `secrets.token_urlsafe(32)`로 발급한 256비트 **API 토큰**은 이미 엔트로피가 충분히 높아 무차별 대입이 불가능하므로, 매 API 호출 시 지연을 줄이기 위해 `SHA-256` 해시만 저장해 비교한다. 또한 GitHub Webhook 서명(`X-Hub-Signature-256`) 검증 시에는 일반 문자열 비교(`==`) 대신 타이밍 부채널 공격을 차단하는 상수 시간 비교 함수 `hmac.compare_digest(expected, received)`를 사용한다.
