#!/usr/bin/env bash
# Source in the deploy step only. Never persist these references in runner files.
set +x

validate_mount_set() {
  local mounts=$1 path=$2 primary=$3 secondary=$4 initial=$5
  local target kind volume readonly data_seen=no compactor_seen=no
  while read -r target kind volume readonly; do
    case "$target" in
      "$path")
        [[ $data_seen == no && $kind == volume && $volume == "$primary" && $readonly == false ]] || return 1
        data_seen=yes ;;
      /data-compactor)
        [[ $compactor_seen == no && -n $secondary && $kind == volume &&
           $volume == "$secondary" && $readonly == false ]] || return 1
        compactor_seen=yes ;;
    esac
  done <<< "$mounts"
  # A newly generated anonymous mount after a task replacement is never trusted.
  if [[ $data_seen == no && $compactor_seen == no ]]; then
    [[ $initial == yes ]]
  else
    [[ $data_seen == yes && ( -z $secondary || $compactor_seen == yes ) ]]
  fi
}

load_volume_ref() {
  local service=$2 path=$3 name="$1_$2"
  local encoded record version sid node original primary secondary extra
  local task status placement hostname role state availability initial=no
  local current proposed template
  local id='^[a-z0-9]{25}$' volume='^[a-f0-9]{64}$'
  encoded=$(docker config inspect --format '{{json .Spec.Data}}' "${name}_volume_ref_v1") || return 1
  [[ $encoded =~ ^\"([a-zA-Z0-9+/]+=*)\"$ ]] || return 1
  record=$(printf '%s' "${BASH_REMATCH[1]}" | base64 --decode) || return 1
  [[ $record != *$'\n'* ]] || return 1
  read -r version sid node original primary secondary extra <<< "$record" || return 1
  [[ $version == v1 && $sid =~ $id && $node =~ $id && $original =~ $id &&
     $primary =~ $volume && -z $extra ]] || return 1
  if [[ $service == pyroscope ]]; then
    [[ $secondary =~ $volume && $primary != "$secondary" ]] || return 1
  else
    [[ -z $secondary ]] || return 1
  fi

  task=$(docker service ps --filter desired-state=running --no-trunc -q "$name") || return 1
  [[ $task =~ $id ]] || return 1
  status=$(docker inspect --type task --format '{{.ServiceID}} {{.NodeID}} {{.DesiredState}} {{.Status.State}}' "$task") || return 1
  [[ $status == "$sid $node running running" ]] || return 1
  [[ $task != "$original" ]] || initial=yes

  status=$(docker node inspect --format '{{.Description.Hostname}} {{.Spec.Role}} {{.Status.State}} {{.Spec.Availability}}' "$node") || return 1
  read -r hostname role state availability <<< "$status" || return 1
  [[ $state == ready && $availability == active ]] || return 1
  placement=$(docker service inspect --format '{{.ID}} {{.Spec.Mode.Replicated.Replicas}} {{range .Spec.TaskTemplate.Placement.Constraints}}{{println .}}{{end}}' "$name") || return 1
  if [[ $service == prometheus ]]; then
    [[ $role == manager && $placement == "$sid 1 node.role == manager" ]] || return 1
    status=$(docker node ls --filter role=manager -q) || return 1
    [[ $status == "$node" ]] || return 1
  else
    [[ $placement == "$sid 1 node.hostname == $hostname" ]] || return 1
  fi

  template='{{.Target}} {{.Type}} {{.Source}} {{if .ReadOnly}}true{{else}}false{{end}}{{println}}{{end}}'
  proposed=$(docker service inspect --format "{{range .Spec.TaskTemplate.ContainerSpec.Mounts}}$template" "$name") || return 1
  current=$(docker inspect --type task --format "{{range .Spec.ContainerSpec.Mounts}}$template" "$task") || return 1
  [[ $current == "$proposed" ]] || return 1
  validate_mount_set "$current" "$path" "$primary" "$secondary" "$initial" || return 1

  case "$service" in
    redis) export REDIS_DATA_VOLUME="$primary" ;;
    prometheus) export PROMETHEUS_DATA_VOLUME="$primary" ;;
    pyroscope) export PYROSCOPE_DATA_VOLUME="$primary" PYROSCOPE_COMPACTOR_VOLUME="$secondary" ;;
    *) return 1 ;;
  esac
}

require_volume_ref() {
  if ! load_volume_ref "$@" 2>/dev/null; then
    printf 'Volume reference check failed for %s. Verify task, placement and data mounts before deploying.\n' "$2" >&2
    return 1
  fi
}

case "$2" in
  database) require_volume_ref "$1" redis /data || return 1 ;;
  prometheus) require_volume_ref "$1" prometheus /prometheus || return 1 ;;
  observability)
    require_volume_ref "$1" prometheus /prometheus || return 1
    require_volume_ref "$1" pyroscope /data || return 1 ;;
  *) return 1 ;;
esac
