# agyswap 설치 및 배포

📖 [简体中文](../zh-CN/DEPLOY.md) | [繁體中文](../zh-TW/DEPLOY.md) | [English](../en/DEPLOY.md) | [日本語](../ja/DEPLOY.md) | [한국어](DEPLOY.md)

> agyswap 자체의 메시지는 중국어 간체입니다. 인용한 메시지와 중국어 인수는 원문 그대로 두고 괄호 안에 번역을 덧붙입니다.

이 문서는 `agyswap`을 설치하는 방법, 백그라운드 자동 전환 서비스를 시작하는 방법, 열려 있는 화면도 함께 계정을 전환하도록 구성하는 방법, 그리고 업그레이드 및 제거 방법을 설명합니다. 설치 후 평소 사용법은 [사용 설명서](USAGE.md)를 참고하시고, 각 명령어가 **정확히** 무엇을 하는지는 [동작 레퍼런스](REFERENCE.md)를 기준으로 삼으십시오.

[사전 조건](#사전-조건) · [agyswap 설치](#agyswap-설치) · [계정 풀 만들기](#계정-풀-만들기) · [자동 전환 서비스](#자동-전환-서비스) · [화면도 함께 계정 전환(선택 사항)](#화면도-함께-계정-전환선택-사항) · [agy를 호출하는 다른 상주 서비스](#agy를-호출하는-다른-상주-서비스) · [업그레이드](#업그레이드) · [제거](#제거) · [데이터 저장 위치](#데이터-저장-위치)

> [!WARNING]
> 계정 풀(`agyswap`이 각 계정의 로그인 파일을 저장하는 곳)과 각종 백업에는 **평문 자격 증명**이 들어 있으며 리프레시 토큰이 포함되어 있을 수 있습니다. 데이터 디렉터리(기본값 `~/.local/share/agyswap/`)는 업로드하거나, 클라우드 드라이브에 동기화하거나, 코드 저장소에 넣거나, 다른 사람에게 보내지 마십시오.
> `agyswap`은 본인의 몇몇 계정 사이에서 전환하는 용도에만 적합하며, 잦은 계정 전환은 Google의 리스크 통제 조치를 받을 위험이 있습니다. 이 프로젝트는 Google / Antigravity와 아무런 관련이 없습니다.

## 사전 조건

| 의존성 | 요구 사항 | 설명 |
|------|------|------|
| 운영 체제 | Linux | SSH로 로그인하는 서버처럼 데스크톱 키링이 없고 `agy`가 로그인을 파일로 저장하는 환경 |
| Python | 3.11 이상 | 표준 라이브러리만 사용하며 서드파티 패키지를 설치할 필요 없음. 서비스 파일에는 `/usr/bin/python3` 기준으로 작성되어 있음 |
| agy(Antigravity CLI) | 설치 및 로그인 완료 | 서비스 파일에는 `~/.local/bin/agy` 기준으로 작성되어 있음. 검증된 버전과 범위는 [동작 레퍼런스](REFERENCE.md#테스트-및-검증-범위) 참고 |
| git | — | 저장소 복제 및 업그레이드에 사용 |
| systemd 사용자 서비스 | — | 백그라운드 자동 전환 및 '화면도 함께 계정 전환' 구성을 실행하는 데 사용하며, 수동 계정 전환만 사용할 경우 불필요. `agy-server.service`에서 재시도 간격을 점차 늘리는 `RestartSteps`와 `RestartMaxDelaySec`에는 systemd 254 이상이 필요하며, 더 이전 버전은 이 두 줄을 무시하고 고정 3초 간격으로 재시도함 |
| bash | — | '화면도 함께 계정 전환' 구성을 사용할 때만 필요: `agy-server.service`는 `/bin/bash -lc`로 시작하며, `shell/agy.bash`에서는 `flock`과 `timeout`도 사용함 |

시작하기 전에 두 가지를 확인하십시오:

- **`agy`가 이미 설치되어 있고 계정 하나에 로그인되어 있어야 합니다.** `agy login --status`를 실행했을 때 `Signed in as 이메일`이 직접 출력되면 로그인된 상태입니다.
- **`agy`가 로그인을 파일로 저장해야 합니다.** `agyswap`은 `~/.gemini/antigravity-cli/`와 `~/.config/antigravity/` 아래의 네 파일만 로그인 파일로 취급하여 읽고 씁니다(목록은 [동작 레퍼런스 · 동작 원리](REFERENCE.md#동작-원리) 참고). 로그인 후 `~/.gemini/antigravity-cli/` 안에 `antigravity-oauth-token` 또는 `antigravity-oauth-token-unified`가 있으면 이 환경에 해당합니다. 로그인이 파일에 저장되지 않는 환경에서는 사용할 수 없습니다.

```bash
python3 --version                # 3.11 이상이어야 함
agy login --status               # Signed in as 이메일 출력 확인
ls ~/.gemini/antigravity-cli/    # 위에서 언급한 토큰 파일이 들어 있음
```

> [!NOTE]
> `agyswap`은 기본 파일 인증과 기본 설정 위치만 지원합니다. `HOME`은 비어 있지 않은 절대 경로여야 하며, 환경에 인증 방식을 바꾸거나 설정 디렉터리를 바꾸는 변수(예: `AGY_ADC_AUTH`, `GEMINI_HOME`)가 설정되어 있으면 실행을 거부합니다. 전체 목록은 [동작 레퍼런스 · 주의 사항](REFERENCE.md#주의-사항)의 '인증 환경 제한'과 '설정 경로 리디렉션 보호' 항목을 참고하십시오.

## agyswap 설치

```bash
git clone https://github.com/xwteam/agyswap.git ~/agyswap
mkdir -p ~/.local/bin
ln -s ~/agyswap/agyswap.py ~/.local/bin/agyswap
agyswap -V        # 버전 번호를 표시하며, 정상 출력되면 설치 완료
```

- **저장소를 `~/agyswap`에 복제하는 것이 약속된 위치이며**, 세 서비스 파일 모두 이 경로에 맞춰 작성되어 있습니다. 다른 곳에 두어도 되지만, 나중에 서비스를 설치할 때 서비스 파일의 경로를 수정해야 합니다.
- **`~/.local/bin`이 `PATH`에 포함되어 있어야 합니다.** `agyswap -V` 실행 시 명령어를 찾을 수 없다는 메시지가 나오면 `export PATH="$HOME/.local/bin:$PATH"`를 `~/.bashrc`에 추가하고 새 터미널을 열어 다시 시도하십시오.
- **`agyswap`이 `agy`를 찾는 방법**: 먼저 환경 변수 `AGYSWAP_AGY`를 확인하고, 다음으로 `PATH` 안의 `agy`를 찾으며, 마지막으로 `~/.local/bin/agy`를 시도합니다. 모두 없으면 「找不到 agy 程序」(agy 프로그램을 찾을 수 없습니다) 오류를 표시합니다.
- 다른 것을 설치할 필요가 없습니다: `agyswap.py`는 단일 파일 프로그램이며 표준 라이브러리만 사용합니다.

## 계정 풀 만들기

```bash
agyswap save      # agy가 현재 로그인 중인 계정을 계정 풀에 저장(먼저 쿼터를 한 번 조회해 사용 가능한지 확인)
agyswap add       # 현재 계정에 영향을 주지 않고 격리 환경에서 두 번째 계정에 로그인
agyswap list      # 계정 풀과 쿼터 목록 표시, *는 agy가 현재 사용 중인 해당 로그인을 뜻함
```

`save`를 실행하기 전에 이미 열려 있는 `agy` 세션을 먼저 종료하십시오. `add`를 실행하면 Google 로그인 URL이 표시되며, 브라우저에서 로그인한 뒤 인증 코드를 터미널에 붙여 넣으면 됩니다. 자동 전환은 풀에 계정이 최소 2개 이상 있어야 동작합니다. 각 단계에서 무엇이 표시되는지, 다른 HOME 디렉터리에서 가져오는 방법은 [사용 설명서 · 처음 사용하기](USAGE.md#처음-사용하기)를 참고하십시오.

## 자동 전환 서비스

백그라운드 서비스 `agyswap-auto`는 systemd 사용자 서비스이며 `agyswap auto`를 실행합니다. 일정 간격마다 현재 계정의 쿼터를 조회하고, 거의 소진되었을 때 잔여량이 가장 많은 계정으로 전환합니다. 수동 계정 전환만 사용할 경우 이 절은 건너뛰셔도 됩니다. 이 서비스를 장기간 무인으로 실행하기 전에 먼저 [동작 레퍼런스](REFERENCE.md#계정-전환-시-보장-사항)의 '기능적 한계'와 [주의 사항](REFERENCE.md#주의-사항) 절을 읽으십시오. 특히 계정 전환 전부터 열려 있던 기존 세션이 이전 로그인을 다시 써넣을 수 있습니다.

### 설치 및 시작

저장소가 `~/agyswap`에 없거나 `agy`가 `~/.local/bin/agy`에 없는 경우, 먼저 아래의 [경로가 다를 때 수정할 두 곳](#경로가-다를-때-수정할-두-곳)을 참고하십시오. 복사한 뒤 먼저 서비스 파일을 수정하고 나서 뒤의 두 줄을 실행하십시오.

```bash
mkdir -p ~/.config/systemd/user
cp ~/agyswap/systemd/agyswap-auto.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now agyswap-auto      # 사용자 서비스와 함께 시작되도록 설정하고 즉시 시작
```

임곗값, 간격 등의 설정은 `agyswap config`로 변경하며, 서비스를 재시작할 필요 없이 다음 회차부터 적용됩니다. 어떤 설정 항목이 있는지는 [동작 레퍼런스 · 설정 항목](REFERENCE.md#설정-항목)을 참고하십시오.

### 경로가 다를 때 수정할 두 곳

서비스 파일은 기본적으로 프로그램이 `~/agyswap/agyswap.py`에, `agy`가 `~/.local/bin/agy`에 있다고 가정합니다. 실제 경로가 다르면 복사한 뒤 먼저 `~/.config/systemd/user/agyswap-auto.service`의 다음 두 줄을 수정하고 `daemon-reload`를 실행하십시오:

```ini
# agy의 위치
Environment=AGYSWAP_AGY=%h/.local/bin/agy
# 사용할 Python과 프로그램의 위치
ExecStart=/usr/bin/python3 %h/agyswap/agyswap.py auto
```

`%h`는 systemd의 표기 방식으로, 사용자의 HOME 디렉터리를 뜻합니다.

### 로그 확인 및 중지

```bash
TZ=Asia/Shanghai journalctl --user -u agyswap-auto -n 30   # 최근 30줄; 시스템 시간대를 바꾸지 않고 타임스탬프를 베이징 시간(UTC+8)으로 표시
agyswap status                                             # 이 중 한 줄이 「自动切换服务：在运行」(자동 전환 서비스: 실행 중)으로 시작함
systemctl --user stop agyswap-auto                         # 중지
systemctl --user disable --now agyswap-auto                # 중지하고 앞으로 사용자 서비스와 함께 자동 시작되지 않도록 설정
```

- **로그 본문의 시각은 베이징 시간(UTC+8)입니다.** 예를 들어 `[12-22 11:11:38 北京时间] you@example.com 剩 62%，够用`([12-22 11:11:38 베이징 시간] you@example.com 잔여 62%, 충분함)과 같이 표시됩니다. `journalctl`이 줄 맨 앞에 자체적으로 붙이는 타임스탬프는 조회 시점의 시간대에 따라 달라지므로 명령어 앞에 `TZ=Asia/Shanghai`를 붙였습니다.
- 시작할 때 `agyswap <版本号> auto 启动`(agyswap <버전 번호> auto 시작)이라는 줄을 한 번 기록합니다. 이후 상태 변화가 없을 때는 매 회차마다 기록하지 않고 약 1시간마다 한 번씩 다시 보고합니다. 각 회차의 로그를 읽는 방법은 [사용 설명서 · 로그 확인](USAGE.md#로그-확인)을 참고하십시오.
- 잠시만 계정 전환을 멈추고 싶다면 서비스를 중지할 필요 없이 `agyswap pause`와 `agyswap resume`을 사용하십시오.
- **동일한 데이터 디렉터리에서는 `agyswap auto`를 하나만 실행할 수 있습니다.** 서비스가 실행 중일 때 `agyswap auto`(`--once` 포함)를 수동으로 다시 실행하면 「已经有一个 agyswap auto 在跑了」(이미 agyswap auto가 하나 실행 중입니다) 오류가 표시됩니다.

### 로그인한 사용자가 없을 때도 상주 실행

systemd 사용자 서비스는 기본적으로 로그인 세션을 따라갑니다. 해당 사용자의 마지막 세션이 종료되면 사용자 서비스도 중지되며, 머신이 재부팅된 뒤에도 그 사용자가 로그인해야 비로소 시작됩니다. 서버에서 로그인한 사람이 없을 때도 `agyswap-auto`가 평소처럼 실행되도록 하려면 해당 사용자에게 linger를 활성화하십시오:

```bash
loginctl enable-linger "$USER"          # 권한이 없다는 메시지가 나오면 앞에 sudo를 붙여 실행
loginctl show-user "$USER" -p Linger    # Linger=yes로 표시되면 활성화된 상태
```

### 서비스 파일의 SSH_CONNECTION

`agyswap-auto.service`에는 다음과 같은 한 줄이 들어 있으며(`agy-server.service`에도 들어 있습니다), 삭제하지 마십시오:

```ini
Environment="SSH_CONNECTION=127.0.0.1 0 127.0.0.1 22"
```

`agy`는 SSH 세션과 유사한 환경(`SSH_CONNECTION`, `SSH_CLIENT`, `SSH_TTY` 중 하나라도 비어 있지 않거나 `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`이 설정된 경우)에서만 신버전 로그인 파일 `antigravity-oauth-token-unified`를 읽습니다. systemd가 실행하는 서비스에는 이러한 변수가 없으므로 신버전 로그인 계정은 서비스에서 미로그인 상태('not signed in')로 취급되어 자동 전환이 해당 계정으로 전환하지 못하며, 구버전 파일명을 사용하는 계정은 영향을 받지 않습니다. 이 한 줄로 서비스에 동일한 환경을 보완해 주어야 서비스 안의 `agy`와 터미널에서 SSH로 접속한 `agy`가 같은 로그인을 보게 됩니다. `AGY_CLI_FORCE_FILE_TOKEN_STORAGE`로 바꾸지 마십시오. 이 변수가 비어 있지 않으면 `agyswap`이 실행을 거부합니다.

## 화면도 함께 계정 전환(선택 사항)

`agy`는 로그인을 메모리에 읽어 들인 뒤에는 로그인 파일을 다시 보지 않으므로, 계정을 전환한 뒤에도 이미 열려 있는 화면은 계속 이전 계정을 사용합니다. 저장소에는 이 문제를 해결하는 세 가지 구성 요소가 함께 제공됩니다. 화면을 agy에 기본 포함된 공유 백그라운드 서버(`agy server`)에 연결해 두고, 계정 전환 후 이 서버를 재시작하면 화면이 스스로 다시 연결되어 기존 대화를 이어 가며 새 계정을 사용합니다. 필요하지 않다면 이 절 전체를 건너뛰어도 수동 전환과 자동 전환에 영향을 주지 않습니다.

| 구성 요소 | 설명 |
|------|--------|
| `systemd/agy-server.service` | 공유 백그라운드 서버: systemd로 `agy server run`을 실행합니다. 평소에는 상주하지 않고 화면을 열 때만 시작하므로 `enable`할 필요가 없습니다 |
| `systemd/agy-server-follow.service` | 팔로워: `serverfollow.py watch`를 상주 실행하며, 계정이 전환된 것을 감지하면 위 서버를 재시작합니다. 연결된 화면이 없는 상태가 10분간 이어지면 서버를 중지합니다 |
| `shell/agy.bash` | `~/.bashrc`에 추가하는 `agy()` 함수: 터미널에서 일반적인 방식(`agy`, `agy -c`, `agy --model X` 등)으로 `agy`를 실행할 때 먼저 서버를 시작한 뒤 `agy --server`로 연결합니다. 연결되지 않거나 허용 목록 외의 인수(`-p`, `--add-dir`, `--sandbox`…)를 사용한 경우에는 기존과 마찬가지로 단독 실행합니다 |

### 설치

> [!WARNING]
> **`shell/agy.bash`의 함수를 그대로 사용하면 `agy`에 `--dangerously-skip-permissions`를 추가하여 모든 도구 권한 요청을 자동 승인합니다.** 아래 설치 명령어는 기본적으로 이 인수를 제거하며, 정말로 전체 권한을 원하는 경우에만 뒤에 안내된 대로 한 줄을 바꾸어 실행하십시오.

```bash
mkdir -p ~/.config/systemd/user
cp ~/agyswap/systemd/agy-server.service ~/agyswap/systemd/agy-server-follow.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now agy-server-follow.service
sed '/^ *command agy/s/ --dangerously-skip-permissions//' ~/agyswap/shell/agy.bash >> ~/.bashrc   # 함수를 ~/.bashrc에 추가하며(전체 권한 인수 제거), 새로 여는 터미널부터 적용됨
```

마지막 줄의 `sed`는 두 곳의 `command agy …`에서 전체 권한 인수만 제거하고 나머지는 건드리지 않습니다(함수 맨 앞의 주석에는 여전히 「默认全权限」(기본 전체 권한)이라고 적혀 있으므로 실제 명령어를 기준으로 삼으십시오). 정말로 전체 권한(모든 도구 권한 요청 자동 승인)을 원한다면 마지막 줄을 아래 줄로 바꾸어 실행하십시오:

```bash
cat ~/agyswap/shell/agy.bash >> ~/.bashrc
```

- `~/.bashrc`에 원래 `agy()` 함수가 이미 들어 있었다면 이 버전으로 교체하고 두 개를 함께 두지 마십시오.
- 저장소나 `agy`가 기본 위치에 없는 경우, 서비스 파일을 복사한 뒤 바로 다음 단계로 넘어가지 말고 실제 경로에 맞게 다음 항목들을 먼저 수정한 뒤 계속 진행하십시오: `agy-server.service`의 `ExecStartPre`, `ExecStartPost`와 `agy-server-follow.service`의 `ExecStart`는 `~/agyswap/serverfollow.py` 기준으로 작성되어 있고, `agy-server.service`의 `ExecStart`, `ExecStop`은 `~/.local/bin/agy` 기준으로 작성되어 있습니다. 팔로워가 자체적으로 `agy`를 호출할 때도 기본적으로 `~/.local/bin/agy`를 사용하므로, 경로를 바꾸려면 두 서비스 파일 모두에 `Environment=AGY_FOLLOW_AGY=실제_경로` 한 줄을 추가하십시오.

### 검증

```bash
systemctl --user status agy-server agy-server-follow
TZ=Asia/Shanghai journalctl --user -u agy-server-follow -n 20
```

- 팔로워(`agy-server-follow`)는 `active (running)` 상태여야 합니다. 막 설치했을 때 로그에 `[12-22 11:11:38 北京时间] 跟班启动：每 5 秒看一次，…`([12-22 11:11:38 베이징 시간] 팔로워 시작: 5초마다 한 번 확인, …)와 같은 형태의 줄이 기록되며, 로그 본문의 시각 역시 베이징 시간(UTC+8)입니다.
- `agy-server`는 화면을 열지 않았을 때 `inactive` 상태인 것이 정상입니다. 새 터미널을 열어 `agy`를 입력한 뒤 다시 확인하면 `active (running)` 상태가 됩니다.
- 화면이 연결되어 있을 때 계정을 전환하면 팔로워 로그에 「账号换了…」(계정이 전환되었습니다…)와 「后台服务已重启，开着的界面会自动重连并改用 …」(백그라운드 서버가 재시작되었으며, 열려 있는 화면이 자동으로 재연결되어 …을(를) 사용하게 됩니다)가 차례로 나타납니다. 화면이 대기 중일 때, 정상적인 경우 계정 전환부터 서버 재시작까지는 약 20초가 걸립니다.

### 일시적으로 연결하지 않기 및 완전히 끄기

```bash
AGY_NO_SERVER=1 agy     # 이번 실행만 공유 백그라운드 서버에 연결하지 않고 단독 실행(설치할 때 전체 권한 인수를 남겨 두었다면 그대로 추가됨)
command agy             # agy() 함수를 우회하여 agy 본체를 직접 실행: 연결하지 않으며 함수에서 추가하는 어떤 인수도 붙이지 않음
systemctl --user disable --now agy-server-follow agy-server   # 완전히 끄기; 이후 ~/.bashrc에서 해당 함수 부분 삭제(새로 여는 터미널부터 적용)
```

- **`agy server start` / `stop` / `restart`를 수동으로 실행하지 마십시오.** 서버는 systemd가 관리하므로 수동으로 띄운 프로세스는 팔로워가 인식하지 못합니다. 재시작할 때는 `systemctl --user restart agy-server`를 사용하십시오. 사용자가 직접 `systemctl --user stop agy-server`로 중지한 서버는 팔로워가 다시 시작하지 않습니다.
- `agy()` 함수로 백그라운드 서버에 연결된 화면만 함께 계정이 전환됩니다. 일상적인 사용법과 계정 전환 시 화면에 보이는 내용은 [사용 설명서](USAGE.md#열려-있는-화면도-함께-계정-전환)를, 팔로워가 동작하는 시점은 [동작 레퍼런스](REFERENCE.md#열려-있는-대화형-화면도-함께-계정-전환공유-백그라운드-서버)를 참고하십시오.

### 환경 변수

팔로워의 설정은 모두 환경 변수에 있으며 서비스 파일의 `Environment=`에 작성합니다. 아래 표의 앞 일곱 항목은 초 단위이며, 설정하지 않았거나 숫자가 아니거나 하한보다 작으면(하한이 표기되지 않은 항목은 0) 모두 기본값을 사용합니다. 마지막 두 항목은 경로입니다.

| 환경 변수 | 기본값 | 의미 |
|----------|--------|------|
| `AGY_FOLLOW_POLL` | `5` | 확인 주기(하한 1) |
| `AGY_FOLLOW_SETTLE` | `10` | 새 계정이 이 시간 동안 연속으로 확인되어야 동작 |
| `AGY_FOLLOW_MAX_WAIT` | `120` | 새 계정을 확인한 시점부터 실행 중인 턴(화면에서 현재 실행 중인 작업 차례)을 최대 얼마 동안 기다릴지 지정 |
| `AGY_FOLLOW_IDLE_STOP` | `600` | 연결된 화면이 없는 상태가 얼마 동안 이어지면 서버를 중지할지 지정; `0` = 자동 중지 안 함 |
| `AGY_FOLLOW_MIN_GAP` | `30` | 두 번의 재시작 사이 최소 간격; 연속으로 순조롭지 않으면 두 배씩 늘어나며 최대 32배(기본값 기준 16분) |
| `AGY_FOLLOW_READY_WAIT` | `20` | 시작 후 서버가 준비될 때까지 최대 대기 시간(하한 1) |
| `AGY_FOLLOW_RECORD_WAIT` | `20` | 시작 전에 완료되지 않은 계정 전환을 만났을 때 최대 대기 시간; 시간이 다 되면 이번에는 시작하지 않음 |
| `AGY_FOLLOW_AGY` | `~/.local/bin/agy` | 팔로워가 호출할 `agy`(`agy server status` 질의에 사용) |
| `AGY_FOLLOW_AGYSWAP` | `serverfollow.py`와 같은 위치에 있는 `agyswap.py` | 팔로워가 호출할 `agyswap`; 진입점을 바꾸려면 실행 가능한 파일의 경로로 설정 |

앞의 다섯 항목은 `serverfollow.py watch`가 사용하므로 `agy-server-follow.service`에 작성합니다. `AGY_FOLLOW_READY_WAIT`와 `AGY_FOLLOW_RECORD_WAIT`는 서버 시작 전후의 두 단계에서 사용하므로 `agy-server.service`에 작성합니다. `AGY_FOLLOW_AGY`와 `AGY_FOLLOW_AGYSWAP`은 두 파일 모두에 작성해야 합니다. 수정한 뒤에는 `systemctl --user daemon-reload`를 실행하고 이어서 `systemctl --user restart agy-server-follow`를 실행하십시오. `agy-server.service`에 작성한 항목은 다음번 서버가 시작될 때 적용됩니다.

## agy를 호출하는 다른 상주 서비스

사용자가 직접 운영하는, `agy`를 호출하는 다른 상주 서비스에도 [동일한 한 줄](#서비스-파일의-ssh_connection)을 추가해야 하며, 그렇지 않으면 신버전 로그인 계정으로 전환한 뒤 해당 서비스에서 사용할 수 없게 됩니다. systemd의 drop-in(`서비스명.service.d/` 디렉터리에 두는 보충 설정)으로 추가하면 원래 서비스 파일을 수정하지 않아도 됩니다:

```bash
mkdir -p ~/.config/systemd/user/서비스명.service.d
cat > ~/.config/systemd/user/서비스명.service.d/ssh-connection.conf <<'EOF'
[Service]
Environment="SSH_CONNECTION=127.0.0.1 0 127.0.0.1 22"
EOF
systemctl --user daemon-reload
systemctl --user restart 서비스명.service
```

- `systemctl --user edit 서비스명.service`를 실행하여 열리는 편집기에 위 `[Service]` 두 줄을 작성해도 됩니다. 시스템 단위 서비스(`--user`를 붙이지 않는 서비스)도 마찬가지이며, drop-in 디렉터리는 `/etc/systemd/system/서비스명.service.d/`입니다.
- 일괄적으로 `SSH_CONNECTION`을 사용하십시오. `AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1`도 `agy`에 동일한 효과가 있지만, 이 변수가 비어 있지 않으면 `agyswap`이 실행을 거부합니다.

## 업그레이드

업그레이드하기 전에 아래 네 가지를 먼저 마친 뒤 저장소를 건드리십시오:

1. **[변경 이력](../../CHANGELOG.md)의 새 버전 설명과 [동작 레퍼런스 · 주의 사항](REFERENCE.md#주의-사항)의 업그레이드 항목을 읽으십시오**: '이전 0.5 버전에서 업그레이드할 때도 두 로그인을 대조 확인해야 합니다', '0.3 / 0.4에서 업그레이드', '하나의 로그인은 하나의 agyswap에만 맡겨 관리하십시오'(구버전과 신버전을 섞어 실행하지 마십시오).
2. **실행 중인 자동 전환을 중지하고**(설치한 경우에만 필요), 로그인 파일을 쓸 수 있는 기존 `agy` 세션을 종료하십시오: `systemctl --user stop agyswap-auto`.
3. **현재 설치된 구버전으로 `agyswap status`를 실행해 그 출력을 확인하십시오**: 완료되지 않은 전환이 있다고 안내되면 먼저 구버전 자체의 방법으로 마무리하십시오(`recover` 명령이 있는 버전은 `agyswap recover` 사용). 종료 코드만 보는 것으로는 부족하며, 완료되지 않은 전환이 있을 때도 종료 코드가 0일 수 있습니다. 명확히 확인할 수 없으면 우선 업그레이드하지 마십시오.
4. **데이터 디렉터리를 백업하십시오**(기본값 `~/.local/share/agyswap/`). 백업에는 평문 자격 증명이 들어 있으므로 마찬가지로 자격 증명으로 안전하게 보관하십시오.

그다음 저장소를 업데이트하십시오:

```bash
git -C ~/agyswap pull
agyswap -V        # 버전 확인
```

- **`git pull`은 저장소 안의 파일만 업데이트합니다.** `~/.config/systemd/user/` 아래의 서비스 파일과 `~/.bashrc`의 `agy()` 함수는 처음에 복사해 둔 것이므로 함께 바뀌지 않습니다. 변경 이력에 이들이 바뀌었다고 나와 있으면 그 변경 사항을 설치해 둔 사본에 반영하십시오. 서비스 파일: 설치해 둔 사본을 한 번도 수정한 적이 없는 경우에만 그대로 다시 복사해도 됩니다. 수정한 경우(경로, `Environment=` 또는 그 밖의 부분)는 본인의 설정이 덮어쓰이지 않도록 대조하여 병합하고, 수정이 끝나면 `systemctl --user daemon-reload`를 실행하십시오. `agy()` 함수: 먼저 `~/.bashrc`에서 기존 함수 부분을 삭제한 뒤, 권한 설정이 바뀌지 않도록 처음 설치할 때와 같은 방식으로 다시 추가하십시오(기본 방식은 전체 권한 인수를 제거하는 `sed` 한 줄입니다). 예를 들어 0.5.1부터 저장소의 서비스 파일에 `SSH_CONNECTION` 줄이 포함되었으므로, 더 이전 버전에서 업그레이드할 때는 `agyswap-auto.service`를 업데이트해야 합니다. 서비스를 설치한 적이 없다면 설치할 필요가 없습니다.
- **마지막으로 원래 실행 중이던 서비스만 다시 시작하십시오**: 업그레이드 전에 자동 전환이 실행 중이었다면 `systemctl --user start agyswap-auto`를 실행하십시오. '화면도 함께 계정 전환'을 설치한 경우에는 이어서 `systemctl --user try-restart agy-server-follow`를 실행하십시오(원래 실행 중이 아니었다면 시작되지 않습니다).
- **계정 풀을 마이그레이션해야 하는 경우**(형식 버전이 바뀌었거나 풀에 새 버전에서 위치를 옮겨야 할 내용이 있는 경우), 새 버전은 처음 다시 쓰기 전에 기존 풀을 데이터 디렉터리의 `accounts.json.before-<버전>-*`로 먼저 백업하므로 업그레이드에 이상이 없음을 확인한 뒤 수동으로 삭제하십시오. 이 자동 백업이 반드시 생성된다는 보장은 없으므로, 4단계의 백업을 생략해서는 안 됩니다.
- `agy` 자체를 업그레이드한 뒤 자동 전환의 동작이 비정상적이면, 먼저 `agyswap pause`를 실행하고 이어서 `agyswap status`를 실행해 어떤 메시지를 출력하는지 확인하십시오.

## 제거

먼저 서비스를 중지하고, 상태를 확인한 뒤 삭제하십시오. 한 단계씩 진행하고 전체를 한꺼번에 복사해 실행하지 마십시오.

```bash
# 1. 서비스 중지 및 비활성화(설치한 항목만 기입; '화면도 함께 계정 전환'을 설치하지 않았다면 이 줄에는 agyswap-auto만 기입)
systemctl --user disable --now agyswap-auto agy-server-follow agy-server

# 2. 서비스를 중지한 뒤 상태를 한 번 확인
agyswap status
```

2단계의 출력을 보고 두 가지를 확인한 뒤 계속 진행하십시오. 완료되지 않은 전환이 없는지(있으면 먼저 `agyswap recover`로 마무리), 그리고 현재 로그인된 계정이 남겨 두고 싶은 계정인지(아니면 먼저 `agyswap use N`으로 전환)입니다. 확인한 뒤에 자동 전환이 다시 계정을 바꾸지 않도록 먼저 서비스를 중지한 다음 확인하십시오.

```bash
# 3. 서비스 파일 삭제: 처음에 이 저장소에서 복사해 둔 파일만 삭제합니다. 설치한 적이 없는 것은 삭제하지 말고, 이름이 같더라도 직접 작성한 파일은 삭제하지 마십시오
rm -f ~/.config/systemd/user/agyswap-auto.service          # 자동 전환 서비스를 설치한 경우
rm -f ~/.config/systemd/user/agy-server.service \
      ~/.config/systemd/user/agy-server-follow.service     # '화면도 함께 계정 전환'을 설치한 경우
systemctl --user daemon-reload

# 4. 편집기로 ~/.bashrc에서 해당 함수 부분을 삭제(「# agy 启动函数」(# agy 시작 함수) 주석 줄부터 agy() 함수 끝까지)

# 5. 심볼릭 링크 삭제(먼저 ls -l ~/.local/bin/agyswap 을 실행해, 저장소의 agyswap.py를 가리키는 심볼릭 링크 그대로인지 확인)
rm ~/.local/bin/agyswap
```

1, 3, 4, 5단계 자체로는 `agy`에서 로그아웃되지 않으며, 로그인 파일과 데이터 디렉터리도 삭제되지 않습니다. 2단계 이후에 사용자가 직접 실행하는 `agyswap recover`와 `agyswap use`는 각 명령의 규칙에 따라 로그인 파일을 변경합니다.

**저장소 디렉터리나 데이터 디렉터리 같은 디렉터리를 통째로 삭제할지는 사용자가 직접 결정하십시오. `agyswap`에는 이 디렉터리들을 대신 삭제해 주는 명령이 없으며, 여기서도 바로 쓸 수 있는 삭제 명령은 제공하지 않습니다. 작업에 착수하기 전에 항목별로 확인하고, 하나라도 확실하지 않으면 우선 그대로 두십시오:**

- **삭제하려는 디렉터리는 `agyswap` 전용이며, 그 안에 남겨 두어야 할 다른 항목이 없습니다.** 기본 배치에서는 저장소 디렉터리가 `~/agyswap`, 데이터 디렉터리가 `~/.local/share/agyswap/`이며, 두 곳 모두 `agyswap` 관련 항목만 들어 있습니다. `AGYSWAP_DIR`이나 `XDG_DATA_HOME`을 사용한 적이 있다면, 데이터 디렉터리를 다른 프로그램과 공유하고 있거나 데이터 디렉터리가 저장소 디렉터리 안에 있을 수 있습니다.
- **데이터 디렉터리와 두 로그인 디렉터리의 실제 위치는 어느 것도 삭제하려는 디렉터리 자체가 아니며, 그 안에 있지도 않습니다.** `readlink -e ~/.agyswap.data`, `readlink -e ~/.agyswap.auth`, `readlink -e ~/.agyswap.config`를 각각 한 번씩 실행하고 출력된 경로를 대조하십시오. 어느 명령이든 오류가 나거나 출력이 없으면 확인하지 못한 것으로 간주하십시오.
- **로그인 파일과 데이터 디렉터리에 이르는 경로는 삭제하려는 디렉터리를 거치지 않습니다.** `~/.gemini/antigravity-cli`, `~/.config/antigravity` 또는 데이터 디렉터리가 심볼릭 링크를 거쳐 실제 위치에 이르는 경우, 중간의 링크도 삭제하려는 디렉터리 안에 있어서는 안 됩니다.
- **데이터 디렉터리에는 평문 자격 증명이 들어 있습니다.** 남겨 두면 나중에 다시 설치했을 때 이어서 사용할 수 있지만 계속 자격 증명으로 보관해야 합니다. 삭제하면 풀에 있는 다른 계정의 로그인과 모든 백업이 사라지며, 나중에 사용하려면 다시 로그인해야 합니다.

아래는 `agyswap`이 다른 곳에 남긴 항목이며, 서비스, 함수 및 명령 진입점을 제거하는 1, 3, 4, 5단계에서는 이 항목들을 건드리지 않습니다:

- **`agyswap`이 데이터 디렉터리 바깥에 만든 관리 파일**은 모두 심볼릭 링크나 잠금 파일이며 로그인 파일이 아닙니다:
  - HOME 아래: `~/.agyswap.data`(데이터 디렉터리를 가리킴), `~/.agyswap.auth` 및 `~/.agyswap.config`(`~/.gemini/antigravity-cli`, `~/.config/antigravity`의 실제 디렉터리를 가리킴), `~/.agyswap.lock`(잠금 파일);
  - 인증 디렉터리와 설정 디렉터리 안: `~/.gemini/antigravity-cli/.agyswap.owner`, `~/.config/antigravity/.agyswap.owner`(`~/.agyswap.lock`을 가리킴);
  - 데이터 디렉터리 안에도 `.agyswap.home`(HOME을 되가리킴)이 하나 있으며, 데이터 디렉터리와 함께 처리합니다.

  앞으로 `agyswap`을 더 이상 사용하지 않을 것이 확실할 때만 이 파일들을 삭제하십시오. 계속 사용할 예정이라면 건드리지 마십시오. [동작 레퍼런스](REFERENCE.md#데이터-디렉터리의-파일)에는 오류를 없애기 위해 이러한 표시를 삭제하지 말라고 명시되어 있습니다. 프로그램이 비정상 종료된 적이 있다면 인증 디렉터리와 설정 디렉터리 안에 `.agyswap-tmp-*` 임시 파일이 남아 있을 수도 있으며, 이는 평문 자격 증명으로 취급하십시오.
- **`agy`의 로그인.** 서비스, 함수 및 명령 진입점을 제거하는 것 자체로는 `agy`에서 로그아웃되지 않으며, 로그인 파일도 삭제되지 않습니다. 사용자가 로그인 파일도 그 파일에 이르는 경로도 삭제하지 않았다면, `agy`는 제거하는 시점에 로그인되어 있던 계정을 계속 사용합니다.

## 데이터 저장 위치

기본 데이터 디렉터리는 `~/.local/share/agyswap/`(디렉터리 권한 `0700`)이며, 계정 풀, 전환 저널(계정 전환 시 로그인 파일을 건드리기 전에 기록하는 저널), 일시 중지 표시, 설정 및 각종 백업이 모두 그 안에 들어 있습니다. `AGYSWAP_DIR`이 설정되어 있으면 해당 디렉터리를 사용하고, `AGYSWAP_DIR`은 설정되지 않았지만 `XDG_DATA_HOME`이 설정되어 있으면 그 아래의 `agyswap/`을 사용합니다.

- 명령줄과 백그라운드 서비스는 반드시 같은 데이터 디렉터리를 사용해야 하며, 일치하지 않으면 거부됩니다. 사용자 지정 디렉터리를 사용하는 경우, 설치한 각 서비스 파일에도 동일한 `Environment=`(예: `Environment=AGYSWAP_DIR=지정_디렉터리`)를 추가해야 합니다.
- 동일한 HOME은 하나의 데이터 디렉터리만 사용할 수 있으며, 하나의 데이터 디렉터리도 하나의 HOME에만 속할 수 있습니다. 디렉터리를 자동으로 이전하는 명령은 없습니다.
- 각 파일의 용도, 정리 주체, 이전 방법은 [동작 레퍼런스 · 데이터 디렉터리의 파일](REFERENCE.md#데이터-디렉터리의-파일)을 참고하십시오.

## 도움말 보기

- 일상적인 사용법은 [USAGE.md](USAGE.md)를 참고하십시오
- 각 명령어의 정확한 동작은 [REFERENCE.md](REFERENCE.md)를 참고하십시오
- 프로젝트 개요는 [README.md](../../README.md)를 참고하십시오
- Issue 등록: [GitHub Issues](https://github.com/xwteam/agyswap/issues)
