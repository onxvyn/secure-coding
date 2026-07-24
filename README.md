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

서버 실행에 필요한 `SECRET_KEY`를 설정한 뒤 애플리케이션을 실행합니다.

```bash
export SECRET_KEY="$(openssl rand -hex 32)"
python app.py
```

서버 주소:

```text
http://127.0.0.1:5000
```

