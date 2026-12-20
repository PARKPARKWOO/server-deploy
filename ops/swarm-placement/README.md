# 두 노드 Swarm 앱 자동 전환과 복귀

A는 워커 한 대, B는 유일한 매니저다. 대상은 Eureka, Mirror-View, Forest, Storage의 단일 복제 서비스다. 스택에서 네 앱과 Gateway 조합이 하나로 식별돼야 한다. 관리자는 B에서 로컬 Docker 소켓을 사용한다. 실행 중인 앱의 이미지, 복제 수, 포트, 데이터 서비스와 볼륨은 이 도구가 바꾸지 않는다.

## 동작

- 평상시에는 A에만 서비스별 `app_home_*` 라벨 값 `eligible`이 있다. Compose는 앱마다 자기 라벨을 요구한다. 새 이미지를 배포해도 이 조건을 유지한다. 두 노드 모두 Active여야 하며 Drain, Pause, Unknown은 전환 신호가 아니다.
- B의 systemd 타이머가 실행 종료 약 15초 뒤 다시 검사한다. Swarm에서 A의 Down이 45초 이상 연속 관측되면 Eureka부터 위 순서로 검사마다 하나씩 B에도 라벨을 부여한다. 기동은 Swarm이 담당한다. B의 가용 메모리가 1,280 MiB 미만이면 신규 배치를 보류한다. 관측 간격이 50초를 넘으면 안정 시간을 다시 잰다.
- A가 Ready로 5분 이상 연속 관측되고 A에 MySQL 주 서버와 MongoDB 태스크가 실행 중이면 순차 복귀를 시작한다. 활성 배포나 일시 중단된 롤아웃이 있으면 새 복귀를 보류한다. 각 서비스를 워커로 잠시 제한하고 같은 태스크의 정상 응답을 45초 이상 확인한 후 B의 해당 라벨과 임시 제약을 순서대로 제거한다. Swarm이 먼저 A에 올린 태스크도 확인한다.
- Gateway에서 새 Eureka 태스크의 등록 목록에 UP 인스턴스가 있는지 본다. 다른 앱은 해당 서비스의 유일한 UP 등록 주소가 A의 현재 태스크에 속하고 그 주소의 헬스가 UP이어야 한다. 전체 등록과 사용자 기능은 별도로 확인한다.
- 복귀를 시도한 태스크가 8분 이상 정상화되지 않으면 B로 재배치를 시도한다. B에서 다시 실행되면 임시 제약을 해제하고 15분 뒤 재시도한다. Swarm 자체 롤백 진행 중에는 개입하지 않는다. 임시 제약이 없는 앱이 8분 이상 미기동 또는 미등록이면 B 자격을 남기고 경고한다. Eureka가 미복구인 동안에는 다음 복귀를 진행하지 않는다.
- 이 시간들은 감지·판정 기준이다. Swarm의 장애 판정, 명령 실행, 이미지 다운로드, 앱 기동, 등록과 캐시 갱신 시간은 별도다. 한 번에 라벨 하나를 추가하므로 앞 서비스의 기동 완료 전에도 다음 배치가 가능하다.

## 적용과 점검

저장소 루트에서 `python3 -B -m unittest discover -s ops/swarm-placement`와 `docker compose -f compose/dev/server/docker-compose.yml config --quiet`를 실행한다. `render.py`는 종전 선언의 대상 제약만 변환해 표준 출력으로 보낸다. 기존 파일은 변경하지 않는다.

최초 설치 또는 노드 교체 시에만 노드 역할, 기존 라벨, 서비스 제약, 이미지 다이제스트, B의 여유 자원과 독립 복구 경로를 확인한다. 원래 제약과 단위 파일을 보존한다. 네 앱의 현재 이미지가 B에서도 사용 가능한지 확인하고 A에 먼저 라벨을 부여한다. 새 제약을 서비스별로 적용하고 실행 노드, 실제 태스크와 헬스를 확인한다. B에 라벨을 상시 붙이지 않는다.

B에는 검토한 `placement.py`를 `/usr/local/lib/swarm-app-placement/`에, 두 unit을 `/etc/systemd/system/`에 루트 소유로 설치한다. 변경 전에는 타이머를 정지하고 실행 중인 작업의 종료를 확인한다. 관리자 승인 후 다음 순서로 확인한다.

1. `systemd-analyze verify /etc/systemd/system/swarm-app-placement.service /etc/systemd/system/swarm-app-placement.timer`
2. `systemctl daemon-reload && systemctl cat swarm-app-placement.service swarm-app-placement.timer`에서 ExecStart가 파일과 같은 한 줄인지 확인한다.
3. `/usr/bin/python3 -I -B /usr/local/lib/swarm-app-placement/placement.py`로 적용 없이 현재 상태를 확인한다. 평상시 네 항목 모두 on_worker와 healthy가 참이고 backup, pinned, rescue가 거짓이어야 한다.
4. `systemctl enable --now swarm-app-placement.timer && systemctl start swarm-app-placement.service`
5. `systemctl show swarm-app-placement.timer -p ActiveState -p UnitFileState -p LastTriggerUSec`와 `systemctl show swarm-app-placement.service -p Result -p ExecMainStatus -p ExecMainStartTimestamp`를 30초 이상 간격으로 비교한다. 일회 실행 서비스는 완료 후 inactive가 정상이며 실행 시각이 계속 갱신돼야 한다.
6. `journalctl -u swarm-app-placement.service --since '10 minutes ago' --no-pager`에서 오류와 보류 원인을 확인한다. 복귀 후 서비스별 태스크 수, Eureka 등록 중복, 외부 HTTPS와 데이터 의존 기능을 점검한다.

## 수동 중지와 복구

- 데이터 손상 또는 네트워크 분리가 의심되면 즉시 자동 변경을 보류한다. B에서 `systemctl disable --now swarm-app-placement.timer && systemctl show swarm-app-placement.service -p ActiveState -p Result`로 타이머를 끄고 실행 중 작업의 종료를 확인한다. 이미 적용된 라벨, Swarm의 자체 재시작과 앱 쓰기는 계속될 수 있다. 쓰기 경로와 예약 작업은 별도 통제가 필요하다.
- 변경을 철회할 때는 먼저 A가 정상이고 실제 태스크가 A에 있는지 확인한다. 저장한 이전 제약을 서비스별로 복구하고 헬스를 확인한 뒤 더 이상 쓰이지 않는 전용 라벨만 제거한다. 다음 배포 전 Compose의 네 조건을 함께 되돌린다. 다른 변경이 들어간 전체 스택을 과거 버전으로 돌리지 않는다.
- 재개 전 두 노드의 역할, 상태, 라벨, 진행 중인 배포와 단일 쓰기 원본을 검증한다. 데이터 이상이 없을 때만 위 점검 순서로 타이머를 재개한다. 앱 배포만으로 호스트 프로그램이 갱신되지는 않는다.

## 한계

A가 단절되어도 기존 프로세스가 계속 실행될 수 있다. 이 도구는 A를 강제 격리하지 않으며 DB 승격, 데이터 검증, 쓰기 차단을 수행하지 않는다. DB 태스크의 실행 여부만으로 일관성이 보장되지 않는다. B 장애, 디스크 부족, 이미지 접근 실패, 외부 진입점 장애, Eureka 교체와 등록 지연, 단일 데이터 원본 중단은 별도 대응이 필요하다. 두 노드에 설치한 애플리케이션만으로 무중단 서비스를 보장할 수 없다.
