# dev-news-bot

매일 아침 프론트엔드·백엔드·AI 관련 새 글을 8개 소스에서 모아 날짜별 md 파일로 정리하는 GitHub Actions 봇입니다.
글마다 **제목(링크) · 출처 · 날짜**만 기록하고, 분류는 키워드 규칙으로 합니다 (LLM 사용 안 함).

결과는 main 에 바로 들어가지 않고 **날짜별 PR** 로 올라옵니다. 확인하고 머지하면 됩니다.

## 동작 방식

```
매일 KST 08:30, 09:00  cron-job.org → GitHub API(workflow_dispatch) → GitHub Actions 실행
         KST 10:00     GitHub schedule (cron-job.org 가 실패한 날을 위한 안전망)
  │
  ├─ 8개 소스 수집 → 키워드 분류 → seen.json 으로 중복 제거
  │
  ├─ news/2026-12-11 브랜치에 news/2026/12/2026-12-11.md 커밋
  │     └─ PR "news: 2026-12-11" 생성 (PR 설명에 그날 글 목록 전체가 들어감)
  │        같은 날 다음 실행: 같은 PR 에 커밋 추가 + 설명의 목록 갱신 + 새로 추가된 글만 코멘트
  │
  └─ bot-state 브랜치에 seen.json 저장 (봇 전용, main 에는 없음)
```

- **새 글이 0개면** 커밋도 PR 도 만들지 않습니다.
- `seen.json` 을 별도 브랜치에 두기 때문에, PR 머지를 며칠 미뤄도 같은 글이 다시 수집되지 않고 날짜별 PR 끼리 충돌하지 않습니다.
- GitHub 자체 schedule 은 부하에 따라 수십 분씩 늦어지거나 빠지기도 해서, 정시 실행은 외부 서비스 [cron-job.org](https://cron-job.org) 가 맡습니다.
- 하루에 여러 번 실행돼도 이미 수집한 글은 건너뛰므로 중복이 생기지 않습니다.

## 처음 설정 (한 번만)

레포 Secrets 는 필요 없습니다. 아래 세 가지를 설정하세요.

### 1. 레포 설정

1. **Settings → Actions → General → Workflow permissions**
   - `Read and write permissions` 선택
   - `Allow GitHub Actions to create and approve pull requests` 체크 ← **이게 꺼져 있으면 PR 생성이 실패합니다**
2. (권장) **Settings → General → Pull Requests → `Automatically delete head branches`** 체크
   머지한 `news/*` 브랜치가 자동으로 지워집니다.

### 2. cron-job.org 용 GitHub 토큰 만들기

cron-job.org 가 워크플로를 실행하려면 GitHub 토큰이 필요합니다. **이 레포의 Actions 실행 권한만** 가진 토큰을 만드세요.

1. GitHub 우측 상단 프로필 → **Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token**
2. 설정
   - **Token name**: `itnews-cron-job` 등
   - **Expiration**: 원하는 기간 (만료되면 새로 만들어 cron-job.org 에 다시 넣어야 함)
   - **Repository access**: `Only select repositories` → 이 레포 하나만 선택
   - **Permissions → Repository permissions → Actions**: `Read and write`
     (Metadata: Read-only 는 자동으로 붙음. 그 외 권한은 주지 않음)
3. 생성된 토큰(`github_pat_...`)을 복사해 둡니다. 이 토큰은 **레포 파일이나 커밋에 절대 넣지 마세요.**

토큰이 맞는지 먼저 터미널에서 확인할 수 있습니다 (실제로 워크플로가 한 번 실행됩니다):

```bash
curl -i -X POST \
  -H "Accept: application/vnd.github+json" \
  -H "Authorization: Bearer <토큰>" \
  -H "X-GitHub-Api-Version: 2022-11-28" \
  https://api.github.com/repos/Leewonno/itnews/actions/workflows/daily.yml/dispatches \
  -d '{"ref":"main"}'
```

`HTTP/2 200` 또는 `204` 가 오면 성공입니다. `401`·`403` 이면 토큰 권한, `404` 면 레포/파일 이름이나 토큰의 레포 선택을 확인하세요.

### 3. cron-job.org 작업 등록

[cron-job.org](https://cron-job.org) 에 가입 후 **CREATE CRONJOB** 으로 작업을 만듭니다.

| 항목 | 값 |
|---|---|
| Title | `itnews daily` |
| URL | `https://api.github.com/repos/Leewonno/itnews/actions/workflows/daily.yml/dispatches` |
| Execution schedule | 매일 **08:30** (같은 설정으로 작업을 하나 더 만들어 **09:00** 으로 지정) |
| Time zone | **Asia/Seoul** ← 기본값이 다를 수 있으니 꼭 확인 |
| Request method (Advanced) | `POST` |
| Request headers (Advanced) | `Accept: application/vnd.github+json`<br>`Authorization: Bearer <토큰>`<br>`X-GitHub-Api-Version: 2022-11-28`<br>`Content-Type: application/json` |
| Request body (Advanced) | `{"ref":"main"}` |
| Notifications | 실행 실패 시 메일 알림 켜기 (토큰 만료 등을 바로 알 수 있음) |

> 08:30 과 09:00 을 작업 하나에 넣으려고 분 `0,30` + 시 `8,9` 로 지정하면 08:00·08:30·09:00·09:30 네 번 실행됩니다.
> (중복은 생기지 않지만) 정확히 두 번만 원하면 작업을 2개로 나누는 것이 가장 간단합니다.
> 첫 작업을 만든 뒤 목록에서 복제(Clone)하고 시각만 바꾸면 됩니다.

저장 후 작업 화면의 **TEST RUN** 으로 한 번 실행해 보고, GitHub Actions 탭에 `daily-news` 실행이 생기는지 확인하세요.
cron-job.org 의 실행 기록(History)에서 응답 코드가 200/204 면 정상입니다.

## 수동 실행

- **웹**: Actions 탭 → `daily-news` → `Run workflow` → 브랜치 `main` 선택 → `Run workflow`
- **CLI**: `gh workflow run daily.yml --ref main`
  진행 상황: `gh run watch`

수동 실행도 스케줄 실행과 똑같이 동작합니다 (오늘 날짜 브랜치·PR 에 추가).

## 로컬에서 실행

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt

.venv/bin/python collect.py --dry-run -v   # 파일을 쓰지 않고 수집 결과만 확인
.venv/bin/python collect.py                # ./news 에 md, ./seen.json 에 기록
```

로컬 실행으로 생긴 `seen.json` 은 `.gitignore` 에 들어 있어 커밋되지 않습니다.
`news/` 는 커밋 대상이니, 로컬 테스트 결과를 main 에 올리지 않도록 주의하세요.

## 키워드 추가·수정 (`keywords.yaml`)

```yaml
priority: [ai, backend, frontend]   # 여러 카테고리에 걸리면 앞쪽 하나에만 들어감

categories:
  ai:
    - llm
    - 인공지능
  backend:
    - spring
  frontend:
    - react
```

- 카테고리 목록에 한 줄 추가하면 됩니다. 대소문자는 무시합니다.
- **제목과 태그/카테고리(피드에 있으면)** 만 보고 판정합니다. 본문은 보지 않습니다.
- 영문 키워드는 **단어 단위**로 매칭합니다: `go` 는 "Google" 에 안 걸리고, `ai` 는 "AI가" 에 걸립니다.
- 한글 키워드는 **부분 문자열**로 매칭합니다: `서버` 는 "서버리스" 에도 걸립니다.
- 키워드가 하나도 안 맞으면 토스·카카오·D2 처럼 `keep_unmatched: true` 인 소스는 "📌 기타" 섹션에, 나머지는 제외됩니다.
- Hacker News 는 이 파일의 **영문 키워드로 검색**합니다. 키워드를 늘리면 HN 요청 수도 늘어납니다.

키워드를 바꾼 뒤에는 `python collect.py --dry-run -v` 로 분류 결과를 먼저 확인해 보세요.

## 소스 추가·수정 (`sources.yaml`)

```yaml
sources:
  - name: 예시 기술블로그            # md 의 "출처" 칸에 그대로 표시
    type: rss
    url: https://example.com/feed.xml
    keep_unmatched: true            # 회사 기술 블로그면 키워드 불일치 글도 "기타"로 남김
```

`type` 은 세 가지입니다.

| type | 필수 | 선택 옵션 |
|---|---|---|
| `rss` | `url` (RSS/Atom 모두 가능) | `max_items`, `keep_unmatched`, `per_author` |
| `hn_algolia` | `url` | `min_points`(100), `within_hours`(48), `hits_per_keyword`(20), `keywords`(지정 시 keywords.yaml 대신 사용) |
| `devto` | `url`, `tags` | `top_days`(1), `min_reactions`(20), `per_page`(30), `request_delay`(1.0초) |

공통 옵션:
- `max_items`: 소스당 최대 수집 개수 (기본 `settings.default_max_items` = 10). 첫 실행 때 과거 글이 쏟아지는 것을 막습니다.
- `per_author`: 같은 작성자 글 최대 개수 (velog 에서 사용).
- `settings.max_age_days`: 날짜가 있는 글 중 이보다 오래된 글은 제외 (기본 7일).

새 소스는 추가 후 `python collect.py --dry-run -v` 로 몇 건이 잡히는지, 날짜가 제대로 나오는지 확인하세요.
한 소스가 실패해도 나머지는 계속 수집되고, 실패한 소스는 md 하단에 `수집 실패: 소스명` 으로 표시됩니다.

## md 형식

```
# 2026-12-11 개발 소식

## 🎨 프론트엔드
| 제목 | 출처 | 날짜 |
|---|---|---|
| [글 제목](링크) | GeekNews | 2026-12-10 |

## 🛠 백엔드 / ## 🤖 AI / ## 📌 기타 (기업 기술 블로그)
...

---
수집 시각: 08:31 KST · 소스 8개 중 8개 성공
```

- 날짜는 한국 시간 기준입니다. 날짜 정보가 없는 요즘IT 글은 `2026-12-11 (수집일)` 로 표시됩니다.
- 표 안은 날짜 최신순, 글이 없는 섹션은 생략됩니다.
- 같은 날 두 번째 실행은 기존 표에 새 글만 추가하고 `수집 시각` 줄을 하나 더 남깁니다.

## 알아둘 점

- **velog**: 공식 RSS 에는 최신 20개만 들어 있어(약 15~30분 분량) 실행 직전 글만 보입니다. 하루 전체를 커버하지 못합니다.
- **같은 소식 중복**: GeekNews 는 원문이 아니라 자기 토픽 페이지로 링크하기 때문에, HN 에 같은 원문이 있어도 URL 이 달라 둘 다 남습니다.
- **비공식 피드(요즘IT, velog)** 는 형식이 바뀔 수 있습니다. 파싱에 실패하면 해당 소스만 "수집 실패"로 표시되고 봇은 계속 동작합니다.
- **중복 기록 초기화**: `bot-state` 브랜치를 삭제하면 다음 실행에서 빈 상태로 다시 만들어집니다 (최근 글이 다시 수집됨). 기록은 30일이 지나면 자동 정리됩니다.
- **토큰 만료**: cron-job.org 에 넣은 토큰이 만료되면 08:30/09:00 실행이 401 로 실패하고, 10:00 안전망만 동작합니다. 만료 전에 새 토큰으로 교체하세요.
- 공개 레포에서 schedule 이 있는 워크플로는 60일간 레포 활동이 없으면 GitHub 가 **워크플로 자체를 비활성화**합니다. 이때는 cron-job.org 호출도 실패합니다.
  봇의 브랜치 푸시와 PR 머지로 활동이 유지되겠지만, 비활성화 메일을 받으면 Actions 탭 → `daily-news` → `Enable workflow` 를 누르세요.
  이 위험을 아예 없애려면 `daily.yml` 에서 `schedule:` 블록(10:00 안전망)을 지우면 됩니다.
