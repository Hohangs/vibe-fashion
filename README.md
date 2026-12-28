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

브라우저에서 `http://127.0.0.1:5000`을 열어 확인합니다. 디버그 모드는 로컬 개발에만 사용하세요.

Bootstrap과 예시 이미지를 불러오려면 인터넷 연결이 필요합니다.

## 로그인 설정

1. Supabase 프로젝트의 Authentication에서 이메일 로그인과 회원가입을 활성화합니다.
2. `.env.example`을 `.env`로 복사하고 `SUPABASE_URL`과 공개 가능한 `SUPABASE_PUBLISHABLE_KEY`를 설정합니다. 서버의 secret 또는 service role 키는 사용하지 마세요. 기존 `.env`가 있다면 덮어쓰지 말고 필요한 항목만 확인하세요.
3. `python -c "import secrets; print(secrets.token_hex(32))"`로 비밀 키를 생성해 `FLASK_SECRET_KEY`에 설정합니다. 비밀 키와 `.env` 파일은 공개하지 마세요.
4. Supabase Authentication의 Site URL을 앱 주소로 설정하고, 이메일 확인이 활성화되어 있다면 가입 후 받은 메일의 링크를 확인합니다.

설정을 바꾼 뒤 서버를 다시 시작하세요. 이메일 확인이 꺼져 있더라도 회원가입 후 로그인 화면에서 로그인해야 합니다. 비밀번호는 최소 8자이며 Supabase 프로젝트의 추가 정책이 적용될 수 있습니다.

로그인 상태는 1시간 동안 서명된 Flask 쿠키에 사용자 ID와 이메일만 저장하며 Supabase 액세스 토큰은 저장하지 않습니다. 로그아웃은 이 브라우저의 Flask 세션만 지웁니다. 쿠키는 서버에서 개별적으로 강제 만료할 수 없으므로 권한이 필요한 기능을 추가할 때는 서버 측 세션과 인증 상태 재검증을 구현해야 합니다. 운영 환경에서는 HTTPS를 사용하고 `SESSION_COOKIE_SECURE=true`로 설정하세요. 회원 정보는 Supabase Authentication에서 관리합니다.

테스트는 `python -m unittest discover -s tests`로 실행합니다. 테스트는 Supabase 요청을 모의 처리하며 실제 프로젝트 연동 확인을 대체하지 않습니다.

## 상품 초기 데이터

강의의 CREATE TABLE로 테이블을 만든 테스트용 Supabase 프로젝트에서 `seed.sql`을 SQL Editor에 붙여넣어 실행하세요. 카테고리 7개, 상품 4개, 첫 상품의 옵션 9개를 추가합니다. 옵션 재고 10개와 추가금 0원은 실습용입니다. 카테고리 코드용 컬럼은 원본 스키마에 없어 저장하지 않습니다.

기존 데이터를 덮어쓰지 않도록 `categories` 또는 `products`에 데이터가 있으면 실행을 중단합니다. 강의 SQL의 초기 데이터까지 이미 실행했다면 다시 실행하지 마세요. 할인 가격이 없는 상품은 정가를 표시합니다. 공개 키로 활성 추천 상품을 읽을 수 있도록 Supabase의 읽기 권한과 RLS 정책을 확인하세요.

## 구조

- `app/__init__.py`: 앱을 생성하는 `create_app` 함수와 환경 설정
- `app/routes/`: 쇼핑 화면 및 인증 라우트
- `app/supabase.py`: 공개 키를 사용하는 Supabase 클라이언트
- `templates/`: HTML 템플릿
- `static/`: 스타일시트
- `seed.sql`: 테스트용 상품 초기 데이터

Gunicorn은 배포용 의존성이며 Windows를 지원하지 않습니다. Linux 등 지원되는 환경에서는 `gunicorn "app:create_app()"`으로 실행할 수 있습니다.
