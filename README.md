# agent-link

## 설치

로컬 PC(hub)와 각 서버(spoke)에서 똑같이, 설치할 폴더에서 실행합니다. 서버에서는 이것으로 끝입니다.

```bash
git clone https://github.com/parktune/agent-link.git && cd agent-link && ./setup.sh
```

`setup.sh`는 다음을 처리합니다.
- Python 3.11+로 `.venv`를 만듭니다.
- Claude Code·Codex에 `/agent-link` 스킬과 MCP 서버를 등록합니다.
- Claude Code의 `~/.claude/settings.json`에 박스 감시 hook(SessionStart·Stop)을 추가합니다. 기존 hook은 그대로 둡니다.
- `~/.local/bin`에 `agent-link`를 링크합니다.

## 서버 연결 (로컬 PC에서)

```bash
agent-link hub discover
```

**호스트 목록의 출처**
`~/.ssh/config`에 적어 둔 `Host` 항목(alias)을 체크리스트로 보여 줍니다. `Include`된 파일도 읽고, `*` 같은 패턴 항목은 뺍니다.
- 연결할 서버를 ↑↓로 고르고 Space로 선택한 뒤 Enter로 확정합니다. `q`는 아무것도 바꾸지 않고 끝냅니다. 이미 연결된 서버는 `(등록됨)`으로 표시됩니다.
- 연결을 끊을 서버는 `(등록됨)` 서버에서 Space를 눌러 `(해제 예정)`으로 바꾸고 Enter를 누릅니다. 한 번 더 확인한 뒤 hub에서 지우고 그 서버의 토큰도 SSH로 지웁니다.
- 접속에는 그 alias에 적힌 `HostName`, `User`, `IdentityFile`, `ProxyJump`가 그대로 쓰입니다. agent-link가 따로 주소나 계정을 묻지 않습니다.
- 서버 이름(세션 ID의 앞부분)은 alias가 됩니다. 예를 들어 `Host gpu-server-1`이면 `gpu-server-1:claude:<세션>`입니다.

**고른 서버마다 일어나는 일**
SSH로 들어가 daemon을 띄우고, 1회용 초대로 토큰을 등록하고, 로컬 hub를 띄워 연결까지 확인합니다. 서버마다 한 번만 하면 되고, hub와 daemon은 systemd user 서비스로 등록돼 재부팅 후에도 다시 뜹니다.

**미리 준비할 것** (서버마다)
- 그 서버에 위의 설치가 끝나 있어야 합니다.
- `ssh <alias>`가 SSH 키로 비밀번호 입력 없이 되어야 합니다. hub는 백그라운드에서 다시 접속하므로 비밀번호를 받을 수 없습니다.
- 서버 host key가 known_hosts에 있어야 합니다. agent-link는 처음 보는 host key를 자동으로 받아들이지 않습니다.

준비 방법(키 등록, passphrase 키와 ssh-agent, host key, 오류별 해결)은 [SSH 준비](docs/ssh-setup.md)에 있습니다. `ssh -o BatchMode=yes <alias> true`가 성공하면 준비된 상태입니다.

연결되면 `agent-link status`에 `servers N/N connected`가 나옵니다. 이후 세션은 아래 사용법대로 `agent-link claude|codex resume <세션 이름>`으로 엽니다.

## 업데이트·상태

```bash
agent-link update          # 로컬 PC에서: 서버들 먼저, 그다음 이 PC를 올리고 hub 재시작 (서버에서 실행하면 그 서버만)
agent-link status          # 어디서든: PC면 hub와 서버 연결, 서버면 daemon과 hub 연결, 세션 목록
agent-link hub up          # 로컬 PC에서: hub를 띄운다. 떠 있으면 다시 시작한다
agent-link up              # 서버에서: daemon을 띄운다. 떠 있으면 다시 시작한다
```

`update`는 `--dry-run`(계획만), `--local-only`(이 머신만), `--hosts a,b`를 받습니다. `status --json`은 전체 정보를 보여 줍니다.

## 사용법

| 할 일 | 명령 |
|---|---|
| 새 세션을 만들면서 등록 | `agent-link claude register <새 이름>` · `agent-link codex register <새 이름>` |
| 기존 세션을 열면서 등록 | `agent-link claude resume <세션 이름>` · `agent-link codex resume <세션 이름>` |
| 메시지 보내기 | Claude `/agent-link <세션> <내용>` · Codex `$agent-link <세션> <내용>` |
| 받은 메시지 확인 | `/agent-link` (내용 없이) |
| 이 세션 설정 | `/agent-link` 뒤에 말로: 이름 바꾸기, 등록 철회, 박스 감시 켜기·끄기 |
| 등록 해제 | `agent-link unregister <세션 이름 또는 전체 ID>` (어느 머신에서 실행해도 됨) |
| 닫힌 세션 모두 해제 | `agent-link unregister --offline` (목록을 보여 주고 확인 후 해제) |

```
agent-link claude resume project-head
/agent-link gpu-server-1의 project-head 세션에게 학습 현황 보고를 요청해
$agent-link trainer 체크포인트 경로 알려줘
```

- **세션 이름:** `/rename`으로 붙인 이름을 씁니다. 세션 ID는 `<서버>:<종류>:<이름>`이고, 서버·종류·이름이 모두 같은 등록만 거부됩니다. 다른 서버나 다른 종류(Claude·Codex)는 같은 이름을 쓸 수 있습니다.
- **같은 이름이 여럿일 때:** 이름만(또는 `claude:<이름>`만) 주고 보내면 보내는 세션과 같은 서버의 세션이 먼저입니다. 같은 서버에 없고 다른 서버 여러 곳에 있으면 `ambiguous`로 거부되며 후보의 전체 ID가 안내됩니다. 이때는 "gpu-server-2의 codex trainer"처럼 서버와 종류를 말하면 됩니다.
- **등록 해제:** `agent-link unregister <이름 | 종류:이름 | 서버:종류:이름>`(예: `local:claude:project-head`). 어느 머신에서 실행해도 모든 머신의 등록을 확인하고, 여러 개가 맞으면 지우지 않고 후보의 전체 ID를 보여 줍니다. 닫혀 있는 옛 세션이 이름을 쥐고 있을 때도 이렇게 해제합니다.
- **닫힌 세션 한꺼번에 해제:** `agent-link unregister --offline`은 닫힌(offline) 세션 목록을 보여 주고 `[y/N]` 확인 후 모두 해제합니다. `--dry-run`은 목록만, `--yes`는 확인 없이, `--host <서버>`는 그 서버만 대상으로 합니다. hub에 연결되지 않은 서버의 세션은 그 서버의 등록에 닿을 수 없어 건너뛰고 따로 알려 줍니다. 서버에서 실행했는데 그 서버가 hub에 닿지 않으면 그 서버의 세션만 해제합니다.
- **이름 바꾸기:** 등록은 이름이 아니라 세션 ID로 추적합니다. 열린 세션에서 `/rename`하면 몇 초 안에 등록이 새 이름으로 옮겨지고, 박스의 메시지도 따라갑니다. 옛 이름으로는 더 이상 받지 않습니다. 새 이름이 이미 쓰이고 있으면 옛 이름을 유지합니다.
- **`register`:** 그 이름으로 새 세션을 만들어 열고 바로 등록합니다. Codex 세션은 Codex app-server(`codex queue`가 쓰는 백그라운드 서비스)로 이름 붙은 세션을 만든 뒤 엽니다. 같은 종류의 세션이 이미 그 이름을 쓰고 있으면 거부하고 `resume`을 안내합니다. `agent-link claude --register <이름>`처럼 옵션으로 써도 같고, `claude`를 빼고 `agent-link --register <이름>`으로도 됩니다.
- **자동 해제:** 닫힌 세션은 15일 동안 열리지 않았거나, 15일 동안 메시지를 보내거나 받지 않았으면 등록이 해제됩니다. 열려 있는 세션은 해제하지 않습니다. 해제된 세션은 기록이 남지 않으므로, 다시 쓰려면 `register`·`resume`으로 열거나 세션에서 `/agent-link`로 직접 등록합니다.
- **메일함 정리:** 읽은 메시지(`received/read/`)는 읽은 지 15일이 지나면 지워집니다. 읽지 않은 메시지는 지우지 않습니다. 등록이 해제된 세션의 메일함 폴더는 해제 후 15일이 지나면 폴더째 지워지고, 그 전에 같은 이름으로 다시 등록하면 그대로 이어 씁니다. 기간은 `config.toml`의 `read_retention_days`·`unregistered_box_days`로 바꿉니다. `hub.log`·`spoke.log`는 5MB를 넘으면 `.log.1`로 넘기고 하나만 남깁니다. hub의 메시지 기록은 최근 10,000건만 남고 본문은 저장하지 않습니다.
- **`resume`이 찾는 세션:** 그 이름으로 등록된 세션이 먼저입니다. Claude Code나 Codex가 그 세션을 다른 제목으로 보여 줘도 등록 이름으로 엽니다(예: 백그라운드 작업 안에서 `/resume`으로 다른 대화를 열면 Claude Code가 작업의 이름을 그 대화의 제목으로 써 넣습니다). 등록된 세션이 없으면 제목이 그 이름인 세션을 찾고, 그중 다른 이름으로 등록된 세션은 빼고 그 이름을 알려 줍니다. 전체 ID(`gpu-server-1:claude:project-head`)도 됩니다.
- **`resume` 옵션:** 이름 대신 세션 ID도 됩니다. `resume`만 쓰면 고르기 화면, `continue`(Codex는 `last`)는 지금 폴더의 최근 대화입니다. CLI에 넘길 인자는 `--` 뒤에 씁니다(`agent-link claude resume project-head -- --model opus`).
- **백그라운드로 보낸 Claude 세션:** Claude Code 는 세션을 백그라운드로 보낼 때 새 ID로 이어 씁니다. `agent-link claude resume <이름|옛 ID>` 는 그 이어진 최신 세션을 엽니다. 그 세션이 백그라운드 세션이면(멈춘 것 포함) `--resume` 대신 `claude attach <작업 ID>`(세션 ID 앞 8자리)로 열어 사본이 또 생기지 않게 합니다. 새 ID로 이어진 세션은 옛 ID의 닫힌 등록을 이름과 박스째 넘겨받습니다(세션 기록의 `continued-in`으로 확인). 새 ID가 대화 기록 없이 끝났으면 반대로 원래 세션이 그 닫힌 등록을 되찾습니다. 이름으로 열 때는 세션의 현재 이름(가장 최근에 이어진 세션의 마지막 `/rename`)만 찾고, 옛 이름을 주면 지금 이름을 알려 줍니다. 세션 ID로는 언제든 열 수 있습니다. 이름 없이 `resume`만 쓰는 고르기 화면은 Claude Code 것이라 옛 ID도 그대로 보입니다.
- **비동기:** 보낸 세션은 기다리지 않고 하던 일을 계속하며, 회신은 나중에 도착합니다. 서버 세션도 다른 머신의 세션을 이름으로 부를 수 있습니다.
- **무한 핑퐁 방지:** 회신에 다시 회신하는 것은 거부됩니다.

## 받는 방식

| 세션 | 받는 방식 |
|---|---|
| Claude, Channels를 쓸 수 있는 계정 | `agent-link claude resume`이 채널 플래그를 붙여 열어 메시지가 세션에 바로 들어감 |
| Claude, 조직이 Channels를 막은 Team/Enterprise 계정 | 박스에 저장되고, agent-link hook이 몇 초 안에 세션을 깨움(대화에 프롬프트를 넣지 않음) |
| Codex | `agent-link codex resume`으로 열면 메시지가 그 대화에서 바로 실행됨. request는 돌고 있던 턴을 끊고 들어감. 안 되면 박스에 쌓이고 `$agent-link`로 확인 |
| 닫혀 있는 세션 | 박스에 저장, 다음에 열었을 때 확인 |

**보낸 결과 읽는 법.** `send_message` 결과의 `status`와 `receiver`가 받는 세션의 상태를 알려 줍니다.

| status | receiver | 뜻 |
|---|---|---|
| `delivered` | `open` | 열린 세션에 바로 들어감 |
| `stored` | `open` | **열린 세션**의 박스에 저장됨. Claude 세션이면 hook이 보통 1분 안에 깨워 읽음. 닫힌 것이 아님 |
| `stored_offline` | `closed` | 닫힌 세션의 박스에 저장됨. 다시 열 때 읽음 |

세션이 열려 있는지는 MCP 서버 연결만으로 정하지 않습니다(0.16.1). Claude 세션은 MCP 서버가 죽어도 hook이 메시지를 계속 넘기므로, hook이 메일을 기다리고 있거나 hook이 마지막으로 돈 Claude 프로세스가 살아 있으면 열린 세션으로 봅니다. `agent-link status`의 online/offline도 같은 기준입니다.

**Codex는 request가 오면 하던 턴을 끊습니다(0.16).** agent-link로 보내는 request는 지시라서, 받는 Codex 세션이 턴을 돌리는 중이면 그 턴을 중단하고 메시지를 바로 실행합니다. 화면에는 "Conversation interrupted"와 받은 메시지가 차례로 보입니다. 턴이 기다리던 명령(학습처럼 오래 도는 것)은 죽지 않고 백그라운드로 남아, Codex의 `/ps`에서 보고 `/stop`으로 끕니다. reply는 턴을 끊지 않고 그 턴이 끝난 뒤 읽힙니다. 보낸 쪽의 `send_message` 결과에 `turn`이 붙어 어떻게 들어갔는지 알려 줍니다: `interrupted`(돌던 턴을 끊고 들어감), `started`(쉬고 있어서 바로 시작), `queued`(돌고 있는 턴이 끝나야 읽힘). 이 동작은 Codex app-server daemon이 그 대화를 돌릴 때만 됩니다. `agent-link codex ...`는 daemon을 띄우고 Codex를 그 daemon의 터미널로 엽니다(`-c` 옵션을 붙이면 Codex가 자체 엔진으로 돌아 밖에서 턴을 끊을 수 없으므로 붙이지 않습니다). 세션 등록은 Codex가 대화를 연 직후 agent-link가 daemon을 통해 대신 해 줍니다. `codex`로 직접 연 세션도 daemon에 붙으므로 `$agent-link`로 한 번 등록하면 같습니다. 0.16 전에 연 세션, `-c`를 붙여 연 세션, daemon이 없는 옛 Codex는 전처럼 `codex queue`로 대기열에 넣고 턴이 끝나기를 기다립니다(`turn: queued`). Claude 세션은 밖에서 턴을 끊는 방법이 없어 이 동작이 없습니다. 닫힌 Codex 대화를 자동으로 열지는 않습니다. 닫힌 대화는 사용자가 `agent-link codex resume <이름>`으로 엽니다. daemon이 아닌 다른 Codex 앱이 대화의 쓰기 잠금을 보유하면 실행 전에 안내합니다. 그 앱에서 해당 대화를 닫거나 `/quit`으로 종료한 뒤 다시 시도하세요. 단순 스레드 전환으로 잠금이 해제되지 않을 수 있으며, lock 파일 삭제나 다른 세션 강제 종료는 하지 않습니다.

Channels가 막힌 Claude 세션은 hook이 깨웁니다. Claude Code가 세션 시작과 매 턴 끝에 `agent-link wait-box --hook`을 백그라운드로 띄우고, 새 메일이 오면 그 hook이 메시지 내용을 담아 끝나면서 세션이 깨어납니다. 화면에는 `agent-link: new message`가 뜨고, 세션은 메시지마다 `from <보낸 세션> (<종류>): <내용>` 한 줄을 보여 줍니다(짧은 메시지는 원문 그대로). Channels로 받는 세션은 Claude Code가 `← agent-link: from <보낸 세션> (<종류>): <내용>`을 직접 보여 주므로 세션이 다시 쓰지 않습니다. agent-link에 박스로 등록된 세션이 아니면 hook은 바로 끝납니다. 같은 메일로 두 번 깨우지 않습니다. 깨울 때 Claude 프로세스가 멈춰 있거나(Ctrl+Z) 꺼져 있어 메시지가 세션에 들어가지 못했으면, 다음 hook(턴 종료나 세션 재시작)이 세션 기록에서 그 메시지 ID를 찾지 못해 메시지를 다시 읽지 않은 상태로 돌리고 다시 깨웁니다. hook은 Claude Code가 정한 시간(20일)이 지나면 끝나고 다음 턴이 끝날 때에야 다시 뜨므로, 세션이 그동안 한 번도 쓰이지 않으면 끝나기 1시간 전에 "새 메시지 없음"으로 세션을 한 번 깨워 감시를 다시 겁니다.

박스는 로컬 PC `<repo>/hub/<tool>-<name>/received/`, 서버 `<repo>/spoke/<tool>-<name>/received/`에 메시지 1건당 Markdown 파일 1개로 쌓입니다.

## 구조

```
[로컬 PC] 세션들 ── hub (agent-link hub serve) ──SSH──┬── [서버 A] daemon (agent-link daemon) ── 세션들
                                                     └── [서버 B] daemon ── 세션들
```

연결은 항상 로컬 PC에서 서버로 SSH를 겁니다. 서버에 SSH 외에 여는 포트는 없습니다. 같은 서버 안의 세션끼리는 hub를 거치지 않습니다. hub와 daemon은 systemd user 서비스로 돕니다.

## 수동 연결

`discover`를 쓸 수 없을 때(터미널이 아닌 곳 등)만 씁니다.

```bash
agent-link hub add-host gpu-server-1                  # alias 하나를 직접 연결 (--name으로 서버 이름 변경)
agent-link hub discover --hosts gpu-server-1,gpu-server-2   # 체크리스트 없이 여러 개
agent-link hub remove-host gpu-server-1               # 연결 해제 (서버에서는 agent-link revoke)
```

## 알아두기

- Codex가 턴을 끊은 뒤에는 그 대화의 `codex queue` 대기열이 다음 턴이 끝날 때까지 멈춥니다(Codex 0.180에서 확인). 그래서 agent-link는 턴을 끊은 뒤 메시지를 대기열에 넣지 않고 턴으로 직접 시작합니다. 대기열에 먼저 쌓여 있던 메시지는 그 턴이 끝난 뒤 이어서 실행됩니다.
- 받은 메시지는 다른 에이전트가 보낸 신뢰할 수 없는 입력으로 다룹니다. 세션의 권한 설정이 실제 경계입니다([SECURITY.md](SECURITY.md)).
- 운영 상세(전용 계정, 설정 키, 폐기)는 [운영 가이드](docs/operations.md), 프레임은 [프로토콜](docs/protocol.md), 결정 기록은 [ADR](docs/adr/)에 있습니다.

Apache-2.0.
