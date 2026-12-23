# ADR 0003: 열린 세션에 push, 안 되면 박스 폴더

- 상태: 채택 (2026-11-02, 사용자 결정)

## 결정

1. 받는 세션이 열려 있고 push할 수 있으면 그 세션에 바로 넣는다.
   - Claude: channel 알림(`notifications/claude/channel`). 세션을 `--dangerously-load-development-channels server:agent-link`로 시작한 경우에만 가능하다.
   - Codex: `codex queue --thread=<스레드 ID 또는 /rename 이름> --resume`.
2. push할 수 없으면 받는 세션의 **박스 폴더**에 Markdown 파일로 저장한다. 해당하는 경우는 세 가지다.
   - 세션이 닫혀 있다. 등록된 적 있는 에이전트이면 저장한다(`stored_offline`).
   - push 수단이 없다(`delivery=box`, `stored`). 세션은 열려 있다.
   - push가 실패했다(`stored`). 세션은 열려 있다.
3. 박스 위치: 로컬 PC는 `<repo>/hub/`, 서버는 `<repo>/spoke/`. 그 아래 `<tool>-<name>/received/<YYYYMMDD-HHMMSS>_<보낸ID>_<id끝8자>.md`. 읽은 파일은 `received/read/`로 옮긴다. 두 폴더 모두 git에 올리지 않는다.
4. 세션은 처음 `/agent-link`를 쓰거나 `agent-link claude|codex resume`으로 열 때 등록한다. 이름 변경, 철회, 박스 감시 켜기·끄기도 `/agent-link`에서 말로 요청한다(MCP `register`·`unregister`·`set_watch`). 0.5~0.7의 `agent-link:register`·`agent-link:settings` 플러그인 스킬은 `agent-link --resume`과 겹쳐 2026-11-02에 없앴다. 사용자가 이름을 따로 지정하지 않으면 `/rename`으로 붙인 세션 이름을 쓴다. Claude는 세션 기록(`~/.claude/projects/*/<세션ID>.jsonl`의 `custom-title`), Codex는 `~/.codex/session_index.jsonl`에서 읽는다. 세션 이름이 없거나 에이전트 이름 형식에 맞지 않을 때만 묻는다. 철회하면 daemon이 등록 정보를 지우고 `/agent-link`가 다시 자동 등록하지 않는다(`whoami.withdrawn`). 등록은 spoke daemon(hub)에 영속 저장되고, 세션이 닫혀도 오프라인 에이전트로 남아 박스로 계속 받는다. 0.9부터 이름은 도구별로 유일하다(`claude:x`와 `codex:x`는 공존하며, 이름만 주면 `ambiguous`). 등록은 세션 ID(Claude 세션 ID, Codex thread ID)로 추적한다. MCP 서버가 몇 초마다 세션 기록에서 `/rename` 이름을 읽어(새로 붙은 부분만) 바뀌면 다시 등록하고, daemon은 같은 세션 ID의 옛 등록을 지우고 박스를 새 이름으로 옮긴다. 옛 이름은 바로 비워진다. 대기 중인 Claude hook은 박스가 옮겨지면 세션을 다시 조회해 새 박스를 기다린다. `register(name=...)`으로 직접 준 이름은 세션 이름이 다시 바뀔 때까지 유지된다. 0.10부터 닫힌 세션은 15일 미접속 또는 15일 무송수신(`last_message`, 보내거나 받은 마지막 시각. 세션을 다시 여는 것은 송수신으로 치지 않는다)이면 해제하고 기록을 남기지 않는다. `agent-link remove`는 `agent-link unregister`로 이름을 바꿨다. `agent-link claude register <이름>`은 `claude --session-id <미리 만든 UUID> --name <이름>`으로, `agent-link codex register <이름>`은 app-server의 `thread/start`·`thread/name/set`(`codex app-server proxy`의 WebSocket)으로 이름 붙은 세션을 만든 뒤 `codex resume <thread ID>`로 연다.

5. 플래그 없이 연 Claude 세션은 박스 감시로 깨운다(2026-11-02 추가, 같은 날 hook 방식으로 변경). Channels는 실행 중에 켤 수 없으므로, 세션을 깨우는 데 Claude Code hook의 `asyncRewake`를 쓴다. `setup.sh`가 `~/.claude/settings.json`에 SessionStart·Stop hook `agent-link wait-box --hook`(timeout 7일, 0.13.1부터 20일)을 다른 hook은 그대로 둔 채 추가한다. Claude Code는 이 hook을 세션 시작 때와 매 턴이 끝날 때 백그라운드로 띄운다. hook은 입력의 `session_id`로 hub/daemon에 물어(`lookup`) 박스로 받는 Claude 세션이고 감시가 켜져 있을 때만 기다리고, 아니면 바로 0으로 끝난다. 새 메일이 오면 메시지 본문(최대 5건, 건당 4000자, `[agent-link]` 수신 형식)을 stderr에 쓰고 그 메일을 `read/`로 옮긴 뒤 exit 2로 끝나며, 그 종료가 대기 중인 세션도 깨운다. 세션은 `check_box`를 부르지 않고 바로 처리하며, 메시지마다 `from <보낸 세션> (<종류>): <내용 또는 한 줄 요약>`을 사용자에게 보여 준다. 더 긴 메시지와 한도를 넘은 메시지는 읽지 않은 채로 남겨 `check_box`로 읽게 한다. 이미 알린 읽지 않은 메일은 `<tool>-<name>/watch.seen`에 남겨 같은 메일로 다시 깨우지 않는다. `watch.pid`로 같은 박스에 감시가 둘 생기지 않게 하므로, Stop hook이 매 턴 떠도 하나만 돈다. 사용자는 `/agent-link`에서 말로 끄고 켠다(`set_watch`). 끄면 `watch.off`를 남기고 돌고 있는 감시를 SIGTERM으로 끝낸다. 처음에는 `agent-link claude resume`이 첫 프롬프트로 세션에게 `wait-box`를 Bash `run_in_background`로 띄우게 했지만, 그 턴과 매번 다시 거는 지시가 토큰과 시간을 써서 hook으로 바꿨다. 받은 메시지는 사용자 입력이 아니라 hook 알림 뒤 `check_box` 도구 결과로 들어가므로 "믿을 수 없는 입력" 전제가 유지된다.

## 명세와의 차이

명세 2장은 "오프라인 에이전트로의 큐잉 전달"을 MVP 밖으로 두고 오프라인이면 즉시 오류를 요구한다.
사용자는 박스 저장을 택했다. 다만 박스는 **세션 단위**의 저장이다. 호스트 자체에 연결할 수 없을 때(hub ↔ 서버 단절)는 지금도 `offline` 오류를 돌려주고 hub가 큐에 넣지 않는다.
서버 → hub 방향만 명세 8.4대로 outbox에 버퍼링한다.

## 근거

- Claude channel은 세션이 opt-in하지 않으면 알림을 조용히 버린다. 그래서 push가 됐다고 말할 수 없는 경우가 생기고, 그때 메시지를 잃지 않을 곳이 필요하다.
- Codex는 app-server에 붙은 활성 세션에만 넣을 수 있다. 실제 TUI 주입은 아직 미검증이다.
- 사람이 폴더에서 직접 확인할 수 있어서 디버깅과 감사가 쉽다.

## 결과

- 등록 정보가 남아 있는 한 이름 해석(`list_agents`)에 오프라인 세션도 나온다. 상태 열(`status`)로 구분한다.
- push의 "읽힘" 여부는 추적하지 않는다(명세의 상태 추적은 후속 단계).

## 2026-11-04 추가

- 받은 메시지 표시: Channels 메시지는 Claude Code가 `← agent-link: <content>`로 직접 보여 주므로(모델 토큰 없음) content 앞에 `from <보낸 세션> (<종류>): `를 붙이고, 세션이 같은 내용을 다시 쓰지 않게 했다. Codex는 `codex queue`로 넣은 메시지가 화면에 보이므로 역시 다시 쓰지 않는다. hook으로 깨운 세션은 화면에 고정 문구만 보이므로(메시지별 문구 `rewakeSummary`는 공식 마켓플레이스 플러그인에만 허용) 모델이 한 줄을 쓰되 짧은 메시지는 원문 그대로 옮긴다. hook 설정에 `rewakeSummary: "agent-link: new message"`와 `rewakeMessage`를 넣어 "Stop hook feedback" 대신 이 문구가 보이게 했다(v2.1.318에서 확인).
- 백그라운드 세션: Claude Code는 `--resume`으로 연 세션을 백그라운드로 보낼 때 `--fork-session`으로 새 ID를 만들고 옛 transcript에 `continued-in`을 남긴다. `agent-link claude resume`은 백그라운드 세션(`claude agents --json --all`)을 `claude attach`로 연다. MCP 서버는 자기 ID로 등록을 못 찾으면 `continued-in`을 거슬러 올라가 옛 ID의 등록을 찾고, `register`에 `continues`로 옛 ID들을 보낸다. daemon은 그 ID의 닫힌 등록이 이름을 쥐고 있어도 넘겨준다. `<이름> (2)` 같은 사본 제목은 이름 변경으로 보지 않는다.
- 같은 세션 ID의 등록은 다른 연결이 쥐고 있어도 이름 충돌이 아니라 같은 세션이다(0.11.2). 새 연결이 넘겨받고, 쥐고 있던 연결에는 `withdrawn`을 보내 그 MCP 서버가 다시 등록하지 않게 한다. 한 세션에 MCP 서버가 둘 생기거나(옛 프로세스가 남은 경우), `name_taken`으로 실패한 MCP 서버가 재연결 때마다 등록을 다시 시도하다가 이름이 비자 등록해 버려, 도구 호출을 받는 MCP 서버는 미등록인데 daemon에는 같은 세션이 online으로 보이던 문제를 막는다.
- `agent-link claude resume <이름>`은 continuation을 따라간 최종 세션의 현재 이름으로만 찾는다(`<이름> (N)` 사본 제목은 같은 이름). 옛 이름이면 찾지 못했다고 하고 지금 이름을 알려 준다.
- 0.12: 등록의 유일성 단위를 서버·종류·이름 전체(에이전트 ID)로 바꿨다. 다른 서버는 같은 `claude:<이름>`을 쓸 수 있다. 이름(또는 `종류:이름`)만으로 보낼 때는 보내는 세션의 서버를 먼저 찾고, 없으면 hub가 다른 서버들에서 찾아 둘 이상이면 후보 전체 ID와 함께 `ambiguous`로 거부한다. `agent-link unregister`는 어느 머신에서든 hub를 통해 모든 머신을 확인하고(서버가 자기에게 하나 있다고 그것을 지우지 않는다), 전체 ID(`local:claude:<이름>` 등)를 받는다. hub에 닿지 않는 서버는 자기 등록과 hub가 마지막으로 보낸 목록으로 판단한다.
- 0.13: `agent-link unregister --offline`은 닫힌 세션을 한꺼번에 해제한다. 목록은 `status`로 만들고 해제는 세션마다 전체 ID로 기존 `remove`를 부른다. 세션 상태 `offline`은 세션이 닫힌 경우와 서버 연결이 끊긴 경우를 구분하지 않으므로, hub는 연결이 끊긴 서버의 세션에 `reachable: false`를 붙이고 directory에도 그대로 넘긴다. 연결이 끊긴 서버의 세션은 hub 목록에서만 지우면 다시 연결될 때 되살아나므로 건너뛴다.
- 0.13.1: Claude Code는 hook을 timeout(7일)에 말없이 끝내고, hook은 다음 턴의 Stop에서야 다시 뜬다. 그래서 7일 넘게 쓰지 않은 세션은 메일이 와도 깨어나지 않았다. timeout을 20일(32비트 밀리초 타이머 한도 24.8일 안)로 늘리고, hook이 끝나기 1시간 전까지 메일이 없으면 "새 메시지 없음" 문구로 exit 2를 해 세션을 한 번 깨운다. 그 턴이 끝나는 Stop에서 새 hook이 뜬다. 옛 timeout으로 설치된 hook은 설치되지 않은 것으로 보고 `setup.sh`(`agent-link update`)가 다시 넣는다.
- 0.13.1: 메시지를 띄어쓰기 없이 붙여 쓰지 말라는 지침이 SKILL.md에만 있어, 스킬을 열지 않고 `[agent-link]` 블록의 안내대로 바로 답하는 Codex 세션에는 보이지 않았다. 같은 지침을 `send_message` 도구 설명, Codex MCP instructions, `[agent-link]` 블록의 답장 안내에도 넣었다. 전송 경로(소켓, 박스 파일, `codex queue` 인자)는 공백을 바꾸지 않음을 테스트로 확인한다.
- 0.14: 메일함을 정리한다. 읽은 메시지는 `read/`로 옮길 때 파일 시각을 읽은 시각으로 바꾸고, 그 뒤 `read_retention_days`(15일)가 지나면 지운다. 읽지 않은 메시지는 지우지 않는다. 등록된 세션이 쓰지 않는 메일함 폴더는 처음 발견할 때 `unregistered` 표시를 남기고, 그로부터 `unregistered_box_days`(15일)가 지나면 폴더째 지운다. 같은 이름으로 다시 등록하면 표시를 지우고 이어 쓴다. 정리는 hub·daemon이 한 시간에 한 번 한다. `hub.log`·`spoke.log`는 5MB를 넘으면 `.log.1`로 넘긴다.
- 0.14.1: hook은 메시지를 `read/`로 옮긴 뒤 exit 2로 세션을 깨우는데, Claude 프로세스가 멈춰 있으면(Ctrl+Z) 그 알림을 받지 못해 메시지가 읽음으로만 남았다. hook은 넘긴 메시지 ID와 세션 기록(`transcript_path`)의 그때 길이를 `watch.pending`에 남기고, 다음 hook이 그 뒤에 기록된 내용에서 ID를 찾는다. Claude Code는 hook 알림을 큐에 넣을 때 그 내용을 세션 기록에 바로 쓰므로, ID가 없으면 전달되지 않은 것으로 보고 `received/`로 되돌리고 `watch.seen`에서 빼서 다시 깨운다. 세션 기록을 읽을 수 없으면 예전처럼 전달된 것으로 본다. 멈춘 옛 프로세스를 나중에 다시 살리면 같은 메시지를 두 번 볼 수 있다.
- 0.15.1: `agent-link claude|codex resume <이름>`은 그 이름으로 등록된 세션을 먼저 찾는다. 그 전에는 Claude Code가 보여 주는 제목만 봤다. Claude Code는 백그라운드 작업 안에서 `/resume`으로 다른 대화를 열면 작업의 이름을 그 대화에 제목으로 써 넣는다. 그러면 등록 이름과 제목이 갈려, 그 이름으로는 `register`도(이미 등록됨) `resume`도(그 제목의 세션 없음) 할 수 없었다. 이름의 기준은 등록이다. 제목이 같아도 다른 이름으로 등록된 세션은 후보에서 빼고 그 이름을 안내한다.
- 0.15.1: 백그라운드로 가며 받은 새 ID가 대화 기록 없이 끝나면 그 ID는 다시 열 수 없는데, 등록은 그 ID로 넘어가 있어서 원래 세션이 제 이름을 되찾지 못했다. 원래 세션의 MCP 서버가 그런 ID(자기 기록의 `continued-in` 중 기록 파일이 없는 것)를 `continues`에 함께 보내, 닫힌 등록을 넘겨받는다. 열려 있는 등록은 넘겨받지 않는다.
- 0.16.0: Codex로 가는 request는 받는 세션이 돌리던 턴을 끊고 들어간다. 그 전에는 `codex queue`만 써서, 몇 시간짜리 턴을 도는 세션에는 "하던 일을 멈추라"는 지시도 턴이 끝난 뒤에야 읽혔다. Codex 0.180의 app-server daemon에서 확인한 사실은 이렇다. (1) `codex`로 연 터미널은 daemon이 돌리는 thread에 붙은 클라이언트이고, 다른 클라이언트가 `turn/interrupt`로 그 턴을 끊을 수 있다. `-c` 옵션을 붙여 열면 터미널이 자체 엔진으로 돌아 daemon에는 `notLoaded`로 보이고 밖에서 손댈 수 없다. (2) 턴을 끊어도 그 턴이 기다리던 명령은 백그라운드 터미널로 남는다. (3) 턴을 끊으면 그 thread의 대기열은 다음 턴이 끝날 때까지 멈춘다. 끊은 뒤 `codex queue`로 넣은 메시지는 60초가 지나도 시작되지 않았고, `turn/start`로 넣은 메시지는 바로 실행된 뒤 대기열이 이어서 풀렸다. (4) daemon은 thread의 MCP 서버를 그 도구가 처음 쓰일 때에야 띄우고, 명령줄의 `-c` 힌트를 넘기지 않는다. (5) `mcpServer/tool/call`로 밖에서 thread의 MCP 도구를 부를 수 있다. 그래서 `codex_app.start_turn`은 thread가 daemon에 떠 있으면 request일 때 `turn/interrupt` 뒤 `turn/start`로, 쉬고 있으면 `turn/start`로 넣는다. reply는 턴을 끊지 않으므로 턴이 돌고 있으면 전처럼 `codex queue`로 넣는다. daemon에 없는 thread와 daemon을 못 쓰는 경우도 `codex queue`다. 받는 쪽 어댑터는 넣은 방식을 `turn`(`interrupted`·`started`·`queued`)으로 돌려주고, daemon·hub가 그 값을 보낸 세션의 `send_message` 결과까지 전달한다. `agent-link codex ...`는 `codex app-server daemon start`가 되면 `-c` 없이 열고, 떼어 낸 자식 프로세스가 thread가 열리기를 기다렸다가 `mcpServer/tool/call`로 `register(thread_id, name)`를 부른다. daemon이 대화를 잡고 있어 쓰기 잠금이 걸린 경우는 막지 않는다(같은 daemon에 붙기 때문). daemon을 못 쓰면 전처럼 `-c` 힌트로 연다. app-server JSON-RPC는 experimental이라 호출이 실패하면 언제나 `codex queue`로 넘어간다. Claude는 밖에서 턴을 끊는 문서화된 방법이 없어 바뀌지 않았다. request마다 턴을 끊는 것은 사용자가 정한 방침이다("agent-link로 보내는 지시는 급한 건").
- 0.16.1: 열려 있는 세션에 보냈는데 보낸 세션이 "닫혀 있어 박스에 저장됐다"고 보고하는 일이 잦았다. 원인은 둘이다. (1) `stored`는 열린 박스 세션에 저장했다는 뜻인데, 스킬과 도구 설명이 `stored`와 `stored_offline`을 묶어 "닿지 않았거나 닫힘"이라고 안내했다. 읽은 시각이 남아 있는 `stored` 125건 중 119건은 1분 안에 읽혔다. 두 상태를 따로 설명하고, `send_message` 결과에 `receiver`(`open`/`closed`)를 붙인다. 이 값은 보내는 쪽 MCP 서버가 status에서 만들므로 프로토콜은 그대로다. (2) 세션이 열렸는지를 MCP 서버 연결로만 판정했다. Claude 세션은 MCP 서버가 죽거나 등록을 다른 연결에 넘겨준 뒤에도 hook이 메시지를 넘기므로, `stored_offline`으로 기록된 12건 중 11건이 1분 안에 읽혔다. 이제 hook 대기 프로세스가 살아 있거나, hook이 뜰 때마다 `watch.session`에 적는 Claude 프로세스(PID와 시작 시각)가 살아 있으면 열린 세션이다. 대기 프로세스만 보면 hook이 세션을 깨운 뒤 그 턴이 끝날 때까지가 비므로 둘 다 본다. 이 판정은 전달 status, `status`와 `list_agents`의 online/offline, 자동 해제, `unregister --offline`에 같이 쓰인다. 이름 넘겨받기는 그대로 연결을 본다.
- 0.16.1: 같은 세션 ID의 다른 연결이 등록을 넘겨받으면 원래 MCP 서버는 `withdrawn`을 받고 다시 등록하지 않는다(0.11.2). 넘겨받은 연결이 한 번 보내고 끝나는 스크립트이면 등록은 아무 연결도 없이 남아, 열린 세션이 닫힌 것으로 보이고 보내지도 못했다. 밀려난 MCP 서버는 5초마다 `lookup`의 `connected`를 보고, 그 등록을 쥔 연결이 없어지면 되찾는다. 사용자가 해제한 등록은 되찾지 않는다.
