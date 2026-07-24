# Tiny Second-hand Shopping Platform.



## Requirements

Miniconda 또는 Anaconda가 없다면 [Miniconda 설치 안내](https://docs.anaconda.com/miniconda/)를 참고하세요.

## Installation

```bash
git clone https://github.com/onxvyn/secure-coding
cd secure-coding

conda env create -f enviroments.yaml
conda activate secure_coding
```

## Usage

서버 실행에 필요한 `SECRET_KEY`를 설정합니다.

```bash
export SECRET_KEY="$(openssl rand -hex 32)"
```

관리자 기능을 테스트하려면 서버를 실행하기 전에 관리자 계정을 생성합니다.

```bash
python -m flask --app app create-admin \
  --username 'user_id' \
  --password 'password1'
```

사용자명은 영문, 숫자, 밑줄로 구성된 4자 이상 20자 이하여야 합니다.
비밀번호는 8자 이상 64자 이하이며 영문과 숫자를 각각 하나 이상 포함해야
합니다. 위 비밀번호는 예시이므로 실제 환경에서는 다른 비밀번호를
사용하세요.

관리자 계정 생성이 완료되면 애플리케이션을 실행합니다.

```bash
python app.py
```

서버 주소:

```text
http://127.0.0.1:5000
```
