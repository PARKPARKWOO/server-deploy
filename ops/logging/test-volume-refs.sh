#!/usr/bin/env bash
# Local fixtures only. All docker calls stay in this process.
set -euo pipefail
cd "$(dirname "$0")"
fake_sid=$(printf '%025d' 1)
fake_node=$(printf '%025d' 2)
fake_original=$(printf '%025d' 3)
replacement=$(printf '%025d' 4)
main=$(printf '%064d' 5)
aux=$(printf '%064d' 6)
scenario=original

docker() {
  local target="${!#}" encoded path=/data source=$main
  case "$1 $2" in
    "config inspect")
      [[ $scenario != missing ]] || return 1
      local record="v1 $fake_sid $fake_node $fake_original $main"
      if [[ $target == dev_pyroscope_volume_ref_v1 && $scenario != missing_aux ]]; then
        record+=" $aux"
      fi
      if [[ $scenario == malformed ]]; then record+=' ; exit 0'; fi
      encoded=$(printf '%s' "$record" | base64 | tr -d '\n')
      printf '"%s"\n' "$encoded"
      ;;
    "service ps")
      case "$scenario" in
        original) echo "$fake_original" ;;
        two_tasks) printf '%s\n%s\n' "$fake_original" "$replacement" ;;
        *) echo "$replacement" ;;
      esac
      ;;
    "node inspect") echo 'example manager ready active' ;;
    "node ls")
      echo "$fake_node"
      if [[ $scenario == multiple_managers ]]; then echo "$fake_node"; fi
      ;;
    "service inspect"|"inspect --type")
      case "$*" in
        *Status.State*)
          [[ $3 == task ]] || return 1
          case "$scenario" in
            wrong_service) echo "$fake_node $fake_node running running" ;;
            wrong_node) echo "$fake_sid $fake_sid running running" ;;
            stopped) echo "$fake_sid $fake_node running shutdown" ;;
            *) echo "$fake_sid $fake_node running running" ;;
          esac
          ;;
        *Placement.Constraints*)
          if [[ $target == dev_prometheus ]]; then
            echo "$fake_sid 1 node.role == manager"
          else
            echo "$fake_sid 1 node.hostname == example"
          fi
          ;;
        *ContainerSpec.Mounts*)
          [[ $scenario != original && $scenario != stale ]] || return 0
          [[ $scenario != wrong_mount ]] || source=$aux
          if [[ $scenario == pending_update && $1 == inspect ]]; then return 0; fi
          [[ $service != prometheus ]] || path=/prometheus
          echo "$path volume $source false"
          if [[ $service == pyroscope && $scenario != lost_aux ]]; then
            echo "/data-compactor volume $aux false"
          fi
          ;;
        *) return 1 ;;
      esac
      ;;
    *) return 1 ;;
  esac
}

for scenario in original reattached; do
  source ./load-volume-refs.sh dev database
  source ./load-volume-refs.sh dev prometheus
  [[ $PROMETHEUS_DATA_VOLUME == "$main" ]]
  source ./load-volume-refs.sh dev observability
  [[ $REDIS_DATA_VOLUME == "$main" && $PROMETHEUS_DATA_VOLUME == "$main" ]]
  [[ $PYROSCOPE_DATA_VOLUME == "$main" && $PYROSCOPE_COMPACTOR_VOLUME == "$aux" ]]
done

for scenario in missing malformed missing_aux two_tasks multiple_managers wrong_service \
                wrong_node stopped stale wrong_mount pending_update lost_aux; do
  if message=$(source ./load-volume-refs.sh dev observability 2>&1); then
    echo "Expected rejection in $scenario" >&2
    exit 1
  fi
  [[ $message == 'Volume reference check failed for '* && $message != *"$main"* ]]
done
echo 'Volume reference fixtures passed.'
