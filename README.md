# Tiny Second-hand Shopping Platform

## 주요 기능

- 회원가입, 로그인, 로그아웃, 비밀번호 변경
- 사용자 목록·검색과 공개 프로필
- 상품 등록·검색·조회·수정·소프트 삭제
- PNG·JPEG 상품 이미지 업로드
- 전체 채팅과 1대1 채팅
- 사용자·상품 신고와 신고 3건 누적 시 자동 조치
- 사용자 간 가상 포인트 송금
- 사용자·상품·신고·송금 내역을 확인하는 관리자 화면
- 관리자 작업 기록

## 적용한 보안 기능

- 비밀번호를 원문이 아닌 해시로 저장
- `SECRET_KEY`를 환경변수에서만 불러오도록 설정
- 기본 debug 모드 비활성화
- 모든 상태 변경 요청에 CSRF 보호 적용
- 로그인, 회원가입, 신고, 채팅, 송금 요청 횟수 제한
- 서버에서 입력값의 형식·길이·범위 확인
- 로그인 상태, 사용자 상태, 관리자 역할, 상품 소유자 확인
- SQLite 외래키, `CHECK`, `UNIQUE` 제약 적용
- 신고 처리와 송금을 하나의 DB 작업으로 묶고 오류 시 취소
- Jinja 자동 이스케이프와 채팅의 `textContent` 사용
- CSP, 클릭재킹 방지, MIME 검사 방지 등 기본 보안 헤더 적용
- 일반 오류 화면을 사용해 SQL, 파일 경로, 오류 내용을 사용자에게 숨김
- 이미지 파일 종류·크기·해상도·구조와 접근 권한 확인

## 사용 기술

| 항목 | 버전 |
|---|---|
| Python | 3.9.25 |
| Flask | 3.1.3 |
| Flask-SocketIO | 5.6.1 |
| Flask-WTF | 1.2.2 |
| Flask-Limiter | 3.11.0 |
| pytest | 8.4.2 |
| 데이터베이스 | SQLite |

설치에 필요한 버전은 `enviroments.yaml`과 `requirements.txt`에 고정되어 있습니다.

## 빠른 시작 (새 환경에서 clone 후 실행)

```bash
# 1) 클론
git clone https://github.com/onxvyn/secure-coding.git
cd secure-coding

# 2) 의존성 (Conda 또는 pip 중 하나)
conda env create -f enviroments.yaml && conda activate secure_coding
# 또는
python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt

# 3) 환경변수 (.env는 저장소에 포함되지 않음)
export SECRET_KEY="$(openssl rand -hex 32)"   # 32자 이상 필수

# 4) 실행 — init_db()가 빈 market.db를 자동 생성
python app.py                                  # http://127.0.0.1:5000

# 5) (선택) 관리자 계정 생성
flask --app app create-admin --username admin --password '비밀번호'
```

> 반드시 `python app.py`로 실행하세요. `flask run`으로 띄우면 `init_db()`가 호출되지 않아 테이블이 없는 상태로 시작됩니다. 아래 각 섹션에 단계별 상세 설명이 있습니다.

## 설치

### Conda 사용

처음 환경을 만들 때:

```bash
conda env create -f enviroments.yaml
conda activate secure_coding
```

이미 환경이 있다면:

```bash
conda env update -n secure_coding -f enviroments.yaml --prune
conda activate secure_coding
```

### pip 사용

Python 3.9 가상환경에서 다음 명령을 실행합니다.

```bash
python -m pip install -r requirements.txt
```

## 환경변수 설정

애플리케이션을 실행하려면 32자 이상의 `SECRET_KEY`가 반드시 필요합니다.

예시 파일을 복사합니다.

```bash
cp .env.example .env
```

`.env`의 `SECRET_KEY` 값을 예측하기 어려운 값으로 바꾼 뒤 현재 셸에 불러옵니다.

```bash
set -a
source .env
set +a
```

애플리케이션은 `.env` 파일을 자동으로 읽지 않으므로 실행 전에 직접 불러와야 합니다.

| 환경변수 | 필수 여부 | 설명 |
|---|---|---|
| `SECRET_KEY` | 필수 | 32자 이상의 예측하기 어려운 값 |
| `FLASK_DEBUG` | 선택 | 기본값 `0` |
| `SESSION_COOKIE_SECURE` | 선택 | HTTPS 환경에서만 `1` 사용 |
| `DATABASE_PATH` | 선택 | 기본값은 프로젝트의 `market.db` |
| `PRODUCT_IMAGE_DIR` | 선택 | 기본값은 `instance/product_images` |
| `CONTENT_SECURITY_POLICY` | 선택 | 기본 CSP를 바꿀 때 사용 |

실제 비밀값이 들어 있는 `.env` 파일은 저장소에 올리지 않습니다.

## 데이터베이스

서버를 처음 실행하면 필요한 테이블을 생성합니다.

기존 DB를 백업하고 새 DB를 만들려면 다음 명령을 사용합니다.

```bash
flask --app app recreate-db --yes
```

이 명령은 기존 DB를 `backups/`에 복사한 뒤 새 DB를 만듭니다. 필요한 데이터가 있는지 먼저 확인해야 합니다.

`market.db`, 백업 DB와 업로드 이미지는 Git에 포함되지 않습니다.

## 관리자 설정

`create-admin` CLI 명령으로 관리자 계정을 생성합니다.

```bash
flask --app app create-admin --username admin --password '비밀번호'
```

사용자명은 영문·숫자·밑줄 4~20자, 비밀번호는 8~64자에 영문과 숫자를 각각 하나 이상 포함해야 합니다. 이미 존재하는 사용자명이면 생성이 거부됩니다.

이미 가입한 일반 사용자를 관리자로 올리려면 Flask 셸에서 역할을 변경할 수도 있습니다.

```bash
flask --app app shell
```

```python
from app import get_db

db = get_db()
db.execute(
    "UPDATE user SET role = 'ADMIN', status = 'ACTIVE' WHERE username = ?",
    ("admin",),
)
db.commit()
exit()
```

관리자로 로그인한 뒤 `/admin`에 접속합니다.

관리자 화면에서는 다음 작업을 할 수 있습니다.

- 사용자 역할과 상태 변경
- 상품 상태 변경
- PENDING 신고 기각
- 전체 송금 내역 확인
- 관리자 작업 기록 확인

관리자가 자기 계정을 휴면 상태로 바꾸거나 마지막 ACTIVE 관리자를 없애는 요청은 거부됩니다.

## 서버 실행

Conda 환경을 활성화한 뒤 실행합니다.

```bash
python app.py
```

기본 주소:

```text
http://127.0.0.1:5000
```

환경을 활성화하지 않고 실행하려면 다음 명령을 사용할 수 있습니다.

```bash
conda run -n secure_coding python app.py
```

## 기본 사용 방법

1. 로그인하지 않은 상태에서도 ACTIVE 상품 목록·검색·상세를 볼 수 있습니다.
2. 회원가입 후 로그인합니다. 신규 사용자는 가상 포인트 100,000점을 받습니다.
3. 상품을 등록하고 본인 상품을 수정하거나 소프트 삭제할 수 있습니다.
4. 사용자 목록에서 공개 프로필을 보고 1대1 채팅, 신고, 송금 기능을 사용할 수 있습니다.
5. 전체 채팅은 `/chat`에서 사용할 수 있습니다.
6. 관리자는 `/admin`에서 사용자·상품·신고와 송금 내역을 확인할 수 있습니다.

## 테스트

전체 자동 테스트:

```bash
python -m pytest -q -p no:cacheprovider
```

Conda 환경을 직접 지정하려면:

```bash
conda run -n secure_coding python -m pytest -q -p no:cacheprovider
```

Python 파일의 문법 확인:

```bash
python -m py_compile app.py tests/test_app.py
```

최종 결과:

| 대상 | 결과 |
|---|---|
| 자동 테스트 105건 | PASS |
| 브라우저 전체·1대1 채팅 | PASS |
| 브라우저 XSS 문자열 표시 | PASS |
| 브라우저 쿠키·CSP·CDN·화면 흐름 | PASS |

완전히 새 환경을 만든 뒤 설치하고 실행하는 테스트는 아직 진행하지 않았습니다.

자세한 테스트 내용은 `docs/TEST_RESULTS.md`에서 확인할 수 있습니다.

## 알려진 한계

- 실제 금융·결제·현금 충전·출금 기능은 제공하지 않습니다.
- Flask-Limiter와 채팅 요청 횟수 제한은 서버 메모리를 사용하므로 재시작하면 초기화됩니다.
- 여러 서버를 동시에 실행하면 요청 횟수 제한 정보가 서로 공유되지 않습니다.
- SQLite는 동시에 많은 쓰기 요청을 처리하는 서비스에 적합하지 않습니다.
- HTTPS/WSS, 인증서와 Secure 쿠키는 배포 환경에서 따로 설정해야 합니다.
- CSP는 `base.html`의 인라인 스타일 때문에 `style-src`에 `'unsafe-inline'`을 허용합니다.
- 이메일 인증, 비밀번호 찾기, MFA, 채팅 첨부 파일과 읽음 상태는 제공하지 않습니다.

## 프로젝트 구조

```text
.
├── app.py
├── README.md
├── enviroments.yaml
├── requirements.txt
├── .env.example
├── templates/
├── static/
│   └── chat.js
├── instance/
│   └── product_images/
├── tests/
│   └── test_app.py
├── docs/
│   ├── DEVELOPMENT_PLAN.md
│   ├── DESIGN.md
│   ├── REQUIREMENTS.md
│   ├── SECURITY_CHANGES.md
│   ├── TEST_RESULTS.md
│   └── REPORT.md
└── secure_coding_checklist.csv
```

`instance/`는 실행 중 생성되는 이미지 저장 경로이며 Git에 포함되지 않습니다.

## 관련 문서

- `docs/DEVELOPMENT_PLAN.md`: 개발 순서와 작업 내용
- `docs/DESIGN.md`: 화면, DB, 권한과 기능 흐름
- `docs/SECURITY_CHANGES.md`: 수정 전 보안 문제와 개선 내용
- `docs/TEST_RESULTS.md`: 테스트 항목과 실제 결과
- `docs/REPORT.md`: 프로젝트 최종 보고서
