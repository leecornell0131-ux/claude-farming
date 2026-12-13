# 클로드 파밍 (레퍼런스 보드)

릴스·쇼츠를 넘기다가 쓸 만한 Claude 스킬 영상을 보면 **공유 → 클로드 파밍** 버튼 두 번.
PC에서 돌아가는 이 보드가 Claude Code로 영상을 읽고, 쓸 만한 스킬·깃허브 저장소만 골라 **설치 후보** 탭에 쌓아 줘요.
설치는 공식 저장소를 다시 확인한 뒤, 사용자가 두 번 눌러야만 실행돼요.

👉 **설치 가이드: https://leecornell0131-ux.github.io/claude-farming/**

## 하는 일
- 유튜브 "레퍼런스" 재생목록과 폰 공유로 보낸 인스타·유튜브 링크를 카드로 모아요.
- 카드마다 Claude(Haiku)가 제목·설명·자막을 읽고 짧게 판정해요.
- **🧩 파밍**: Claude(Sonnet)가 웹에서 공식 저장소를 확인하고 쓸 만한 스킬·MCP·깃허브를 최대 3개 골라 설치 후보에 넣어요.
- **🎬 영상 배우기**: 영상을 받아 [rea-video](https://github.com/JuneYaooo/rea-video)로 컷 단위 분해하고 편집 스타일 평과 내 버전 제안을 써요.
- **설치 후보 탭**: 하는 일 · 나한테 맞는지 · 설치 방법 확인 → 명령 미리보기 → 두 번 눌러야 설치. 정해진 명령(pip, pipx, uv tool, npm -g, npx skills add, winget, git clone github, claude mcp/plugin)만 실행해요.

## 준비물
- Windows PC, Python 3.10+
- [Claude Code](https://docs.claude.com/en/docs/claude-code) (Pro 이상 구독으로 로그인, 또는 Console API 키)
- [yt-dlp](https://github.com/yt-dlp/yt-dlp), [FFmpeg](https://www.ffmpeg.org/)
- (선택) [rea-video](https://github.com/JuneYaooo/rea-video): 영상 배우기
- (선택) [Tailscale](https://tailscale.com/): 집 밖에서 폰 → PC
- 폰: 아이폰 단축어 앱, 또는 갤럭시 [HTTP Shortcuts](https://github.com/Waboodoo/HTTP-Shortcuts)

## 빠른 시작
```
git clone https://github.com/leecornell0131-ux/claude-farming
cd claude-farming
python -m pip install -U yt-dlp
winget install Gyan.FFmpeg
클로드파밍_켜기.cmd
```
처음 켜면 `config.json`, `내_목표.md`가 생겨요. `내_목표.md`와 `*_제안_규칙.md`를 내 프로젝트에 맞게 고치세요.

폰에서 쓰려면 `config.json`에 `"listen_host": "0.0.0.0"`을 넣고 다시 켜세요. 이때 PC 밖에서 오는 요청은 토큰(주소의 `?token=` 또는 쿠키)이 있어야만 열려요. 토큰은 비밀번호처럼 다루세요.

## 파일
- `board.py` 서버 (표준 라이브러리만, 기본 포트 4330)
- `board.html` 화면
- `내_목표.md`, `제안_규칙.md`, `게임_/앱_/웹_제안_규칙.md` Claude가 판단할 때 읽는 내 기준
- `docs/` 설치 가이드 페이지

## 크레딧
이 프로젝트는 아래 도구를 불러 쓰며, 각 도구는 자기 라이선스를 따라요.
[yt-dlp](https://github.com/yt-dlp/yt-dlp) (Unlicense) · [rea-video](https://github.com/JuneYaooo/rea-video) (Apache-2.0) · [FFmpeg](https://www.ffmpeg.org/) (LGPL/GPL) · [Tailscale](https://tailscale.com/) · [HTTP Shortcuts](https://github.com/Waboodoo/HTTP-Shortcuts) (MIT) · [Pretendard](https://github.com/orioncactus/pretendard) (OFL, 가이드 페이지 글꼴).
Claude와 Claude Code는 Anthropic의 제품이며, 이 저장소는 Anthropic과 관계없는 개인 프로젝트예요.

만든 사람: [@amoo._.lab](https://www.instagram.com/amoo._.lab/)

## 라이선스
MIT
