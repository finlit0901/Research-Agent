# Linux에서 실행하기

프로젝트 루트에서 Docker Compose를 사용합니다. 예시는 Linux 호스트 네트워크를 사용하고 세 서비스 모두 서버 내부 주소에 바인딩합니다. 실제 DB 접속 정보, 공개 도메인, 인증과 리버스 프록시 설정은 운영 환경에서 관리하세요.

이미지 빌드에는 [Linux 의존성 목록](../requirements/linux.lock.txt), [웹 화면](../web/), [조회 API](../research/web/)가 필요합니다. 전체 프로젝트 루트를 빌드 컨텍스트로 사용합니다.

## 처음 설치할 때

```bash
cp -n deploy/compose.example.yaml deploy/compose.yaml
cp -n deploy/server.env.example .env.server
chmod 600 .env.server
mkdir -p data/chroma output .langgraph_api.server
```

- `.env.server`의 `DATABASE_URL`에 준비된 MariaDB 주소를 지정합니다. 비밀번호에 특수문자가 있다면 URL 인코딩합니다.
- 컨테이너의 실행 계정은 UID·GID 1001입니다. 위 데이터 디렉터리에 읽기·쓰기 권한이 있는지 확인하세요.
- 예시 설정은 검색어 임베딩을 끈 상태입니다. 사용할 경우 `RESEARCH_SEARCH_API_KEY`와 `RESEARCH_SEMANTIC_SEARCH_ENABLED=true`를 함께 설정합니다. 검색어에 따라 임베딩 비용이 발생합니다.

## 보고서 웹과 Chroma

```bash
docker compose -f deploy/compose.yaml config --quiet
docker compose -f deploy/compose.yaml build reader
# 새 DB에서 최초 한 번만 실행
docker compose -f deploy/compose.yaml run --rm --no-deps reader python cli.py init
docker compose -f deploy/compose.yaml up -d chroma reader
docker compose -f deploy/compose.yaml ps
curl -f http://127.0.0.1:18501/api/health
```

기존 DB를 연결할 때는 초기화 명령을 건너뜁니다. 웹은 18501번, Chroma는 18000번 포트를 사용합니다. 일반 사용자가 접속하는 프록시는 웹에만 연결하고 Chroma와 분석 실행 경로는 비공개로 유지하세요.

## 일일 대상 미리보기

새 이미지에는 일일 실행 모듈이 포함됩니다. 열람 컨테이너에서 아래 명령으로 대상 기업과 과거 자료 부족분을 확인합니다.

```bash
docker compose -f deploy/compose.yaml exec -T reader python -m scripts.service daily --plan
```

이 명령은 유료 분석을 실행하지 않습니다. 열람 컨테이너에는 생성 API 키를 제공하지 않습니다. 실제 [일일 작업](../docs/usage.md#일일-갱신)은 별도로 설정한 작업 환경에서 실행합니다. Studio 서버가 만든 API 중지 파일이 있는 경우 일반 예약 작업도 중지됩니다.

## 선택 사항 · Studio 개발 서버

```bash
docker compose -f deploy/compose.yaml --profile studio up -d studio
curl -f http://127.0.0.1:12024/ok
```

`langgraph dev`를 사용하는 개발·검증용 서버입니다. 예시의 `RESEARCH_STUDIO_READ_ONLY=true`는 조회 전용입니다. 운영자용 인증을 적용한 별도 경로를 통해 연결하세요.

[시작 코드](studio_launcher.py)는 일반 작업의 API 호출을 중지하는 `data/api_paused.json`을 생성합니다. 수동 실행에 쓰는 예산 기록은 `data/studio/`에 남아 재시작 후에도 유지됩니다. 보고서 원본과 벡터는 `data/`, 출력 파일은 `output/`에 보관합니다.
