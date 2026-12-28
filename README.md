# VIBE-FASHION

Flask 앱 팩토리 패턴으로 만든 패션 쇼핑몰 예제입니다. 추천 상품은 Supabase에서 조회하며, 주문 및 결제 기능은 포함되어 있지 않습니다.

## 실행하기

Python 3.13을 설치한 뒤 프로젝트 폴더에서 실행하세요.

```powershell
py -3.13 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
flask --app app:create_app run --debug
```

브라우저에서 `http://localhost:5000`을 열어 확인합니다. 인증 흐름에서는 접속 주소의 호스트와 포트를 `SITE_URL`과 일치시켜야 합니다. 예를 들어 `localhost`와 `127.0.0.1`은 브라우저 쿠키가 별도입니다. 디버그 모드는 로컬 개발에만 사용하세요.

Bootstrap과 예시 이미지를 불러오려면 인터넷 연결이 필요합니다.

## 로그인 설정

1. Supabase 프로젝트의 Authentication에서 이메일 로그인과 회원가입을 활성화합니다.
2. `.env.example`을 `.env`로 복사하고 `SUPABASE_URL`과 공개 가능한 `SUPABASE_PUBLISHABLE_KEY`를 설정합니다. 서버의 secret 또는 service role 키는 사용하지 마세요. 기존 `.env`가 있다면 덮어쓰지 말고 필요한 항목만 확인하세요.
3. `python -c "import secrets; print(secrets.token_hex(32))"`로 비밀 키를 생성해 `FLASK_SECRET_KEY`에 설정합니다. 비밀 키와 `.env` 파일은 공개하지 마세요.
4. `SITE_URL`을 앱 주소로 설정합니다. 기본값은 `http://localhost:5000`이며 마지막 `/`는 제거됩니다. HTTPS 주소에서는 `SESSION_COOKIE_SECURE=true`가 필요합니다.
5. Supabase Authentication의 Site URL과 Redirect URLs에 앱 주소 및 `SITE_URL/auth/confirm`, `SITE_URL/auth/reset-password`, `SITE_URL/auth/callback`을 등록합니다. 이메일 템플릿의 기본 `{{ .ConfirmationURL }}`은 유지합니다.
6. 소셜 로그인을 사용하려면 Supabase에서 Microsoft Azure(이메일 scope)와 Kakao 공급자를 각각 활성화하고 공급자 설정을 완료합니다.

설정을 바꾼 뒤 서버를 다시 시작하세요. 가입 또는 비밀번호 재설정 이메일은 요청을 시작한 **같은 브라우저**에서 열어야 PKCE 검증이 가능합니다. 비밀번호는 최소 8자이며 숫자와 특수문자를 각각 포함하고 이메일과 달라야 합니다. Supabase 프로젝트의 추가 정책도 적용될 수 있습니다.

브라우저에는 무작위 세션 식별자만 저장합니다. 사용자 토큰과 PKCE 정보는 `FLASK_SECRET_KEY`로부터 분리된 키로 암호화해 서버 측 SQLite에 저장하며, 한 시간 후 만료됩니다. 비밀 키는 충분히 긴 무작위 값이어야 하며 모든 워커에서 동일해야 합니다. 키를 변경하면 기존 세션이 무효화됩니다. 로그아웃 시 Supabase의 현재 세션을 종료하고 로컬 세션도 지웁니다. 원격 종료에 실패해도 로컬 로그아웃은 진행되며 안내가 표시됩니다.

세션 DB의 기본 위치는 `instance/sessions.sqlite3`이고 `SESSION_DATABASE_PATH`로 변경할 수 있습니다. 해당 디렉터리는 앱 계정만 접근하도록 운영체제 권한을 설정하고, 사용자 지정 DB 파일도 Git에 포함하지 마세요. **단일 서버의 두 Gunicorn 워커**는 같은 로컬 파일을 공유해야 합니다. SQLite 파일 잠금을 지원하지 않는 네트워크 파일시스템에서는 사용하지 마세요. Azure에서는 두 워커가 공유하는 컨테이너 로컬 경로를 지정할 수 있지만, 재시작 시 세션이 사라질 수 있고 여러 인스턴스에는 공유되지 않습니다. 다중 인스턴스나 재시작 후 유지가 필요하면 별도의 공유 세션 저장소로 전환해야 합니다.

운영 환경에서는 HTTPS, `SESSION_COOKIE_SECURE=true`, 디버그 비활성화를 사용하세요. 앱은 인증 콜백의 쿼리를 자체 Werkzeug/Gunicorn 접근 로그에서 가리지만, Azure 프록시·모니터링 등 **앱 외부 로그**도 쿼리 문자열을 기록하지 않도록 별도로 설정해야 합니다. 회원 프로필은 Supabase 가입 트리거가 관리합니다.

테스트는 `python -m unittest discover -s tests`로 실행합니다. 테스트는 Supabase 요청을 모의 처리하며 실제 프로젝트 연동 확인을 대체하지 않습니다.

## 상품 초기 데이터

강의의 CREATE TABLE로 테이블을 만든 테스트용 Supabase 프로젝트에서 `seed.sql`을 SQL Editor에 붙여넣어 실행하세요. 카테고리 7개, 상품 4개, 첫 상품의 옵션 9개를 추가합니다. 옵션 재고 10개와 추가금 0원은 실습용입니다. 카테고리 코드용 컬럼은 원본 스키마에 없어 저장하지 않습니다.

기존 데이터를 덮어쓰지 않도록 `categories` 또는 `products`에 데이터가 있으면 실행을 중단합니다. 강의 SQL의 초기 데이터까지 이미 실행했다면 다시 실행하지 마세요. 할인 가격이 없는 상품은 정가를 표시합니다. 공개 키로 활성 추천 상품을 읽을 수 있도록 Supabase의 읽기 권한과 RLS 정책을 확인하세요.

## 구조

- `app/__init__.py`: 앱을 생성하는 `create_app` 함수와 환경 설정
- `app/routes/`: 쇼핑 화면 및 인증 라우트
- `app/supabase.py`: 공개 키를 사용하는 Supabase 클라이언트
- `app/session_store.py`: 암호화된 서버 측 세션과 일회용 인증 흐름
- `templates/`: HTML 템플릿
- `static/`: 스타일시트
- `seed.sql`: 테스트용 상품 초기 데이터

Gunicorn은 배포용 의존성이며 Windows를 지원하지 않습니다. Linux 등 지원되는 단일 서버 환경에서 두 워커로 실행하려면 `gunicorn --workers 2 --bind 0.0.0.0:8000 "app:create_app()"`을 사용합니다.
