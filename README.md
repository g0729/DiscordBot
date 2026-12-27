# 디스코드 음악 봇

`음악채널`에 노래 제목이나 유튜브 링크를 올리면 음성 채널에서 틀어 주는 봇입니다.

## 기능

- 카드 패널 하나로 조작합니다. 썸네일, 재생바(5초마다 갱신), 신청자, 다음 곡을 보여 줍니다.
- 대기열이 비면 유튜브 믹스에서 추천곡을 골라 이어서 틉니다.
- 유튜브 Opus 음원은 다시 압축하지 않고 원본 그대로 보냅니다.
- `음악채널`에는 패널만 남기고 다른 글은 지웁니다. 봇이 꺼져 있던 동안 쌓인 글도 켜질 때 지웁니다(최근 200개).
- 음성 채널에 사람이 없으면 스스로 나갑니다.
- 재생 상태는 서버마다 따로 관리합니다.

## 쓰는 법

1. `!음악채널생성`으로 `음악채널`과 패널을 만듭니다.
2. 음성 채널에 들어간 뒤 `음악채널`에 노래 제목이나 링크를 보냅니다.

| 버튼 | 동작 |
| --- | --- |
| ⏪ 10초 / ⏩ 10초 | 10초 뒤로 / 앞으로 |
| ⏸️ 일시정지 | 멈추기 / 이어서 재생 |
| ⏭️ 스킵 | 다음 곡 |
| 🔁 반복 | 한 곡 반복 켜기 / 끄기 |
| ↔️ 구간 이동 | `1:30`처럼 적은 시간으로 이동 |
| ⏹️ 정지 | 대기열을 비우고 음성 채널에서 나가기 |

| 명령어 | 동작 |
| --- | --- |
| `!입장` | 내가 있는 음성 채널로 부르기 |
| `!add 제목이나 링크` | 곡 신청 |
| `!queue` | 대기열 보기 |
| `!remove 번호` | 대기열에서 빼기 |
| `!음악채널생성` | 음악 채널과 패널 만들기 |

## 설치

Apple Silicon 맥과 Python 3.11 기준입니다. `bot.py`가 Homebrew의 libopus 경로(`/opt/homebrew/lib/libopus.dylib`)를 직접 읽으므로 다른 환경에서는 그 줄을 고쳐야 합니다.

```sh
brew install ffmpeg opus node
pip install -r requirements.txt
```

`bot.py` 옆에 `config.py`를 만들고 봇 토큰을 적습니다. 이 파일은 커밋되지 않습니다.

```python
TOKEN = "디스코드 봇 토큰"
```

디스코드 개발자 포털에서 **Message Content Intent**를 켜고, 봇에게 채널 보기, 채널 관리, 메시지 보내기, 메시지 관리, 메시지 기록 보기, 연결, 말하기 권한을 줍니다.

### 유튜브 인증 토큰 서버

유튜브가 재생을 막는 일을 줄여 줍니다. 플러그인과 같은 버전을 설치합니다.

```sh
git clone --branch 2.0.2 https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git ~/bgutil-ytdlp-pot-provider
cd ~/bgutil-ytdlp-pot-provider/server
npm ci && npx tsc
```

## 실행

터미널 두 개에서 각각 켭니다.

```sh
node ~/bgutil-ytdlp-pot-provider/server/build/main.js
python bot.py
```

토큰 서버가 꺼져 있어도 재생은 되지만 곡을 여는 데 더 오래 걸립니다.

## 테스트

봇 토큰과 인터넷 없이 돕니다. ffmpeg는 필요합니다.

```sh
python -m unittest test_bot
```

