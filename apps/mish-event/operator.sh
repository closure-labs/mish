relay_socket=/run/mish-event/hook/gateway.sock
gateway_status=/run/mish-event/gateway/status.json

relay_status() {
  curl --fail --silent --show-error --max-time 3 \
    --unix-socket "$relay_socket" http://localhost/status
}

case "${1-}" in
  start)
    [[ $# -eq 1 ]] || exit 2
    systemctl start mish-event.target
    ;;
  stop|reset)
    [[ $# -eq 1 ]] || exit 2
    # Wait for the mount job as well as the target job. A target's stop job
    # can finish before the services and mount in its stop transaction.
    systemctl stop mish-event.target "$MISH_EVENT_MOUNT_UNIT" mish-event-window.service
    if mountpoint -q /run/mish-event; then
      echo 'Event storage is still mounted. Check the event units before continuing.' >&2
      exit 1
    fi
    ;;
  enroll)
    if [[ $# -eq 2 && $2 == --json ]]; then
      cat "$MISH_EVENT_ENROLLMENT"
      echo
    elif [[ $# -eq 1 ]]; then
      qrencode -8 -t ANSIUTF8 < "$MISH_EVENT_ENROLLMENT"
    else
      exit 2
    fi
    ;;
  preflight)
    [[ $# -eq 1 || ( $# -eq 2 && $2 == --json ) ]] || exit 2
    shift
    exec "$MISH_EVENT_PREFLIGHT" check --config "$MISH_EVENT_PREFLIGHT_CONFIG" "$@"
    ;;
  compare-sites)
    shift
    exec "$MISH_EVENT_PREFLIGHT" compare "$@"
    ;;
  status)
    if [[ $# -eq 2 && $2 == --json ]]; then
      unit=$(systemctl show mish-event.target -p ActiveState -p SubState \
        | jq -Rn '[inputs | split("=") | {key: .[0], value: .[1]}] | from_entries')
      relay=null
      backhaul=null
      if [[ -S $relay_socket ]]; then
        relay=$(relay_status)
      fi
      if [[ -f $gateway_status ]]; then
        backhaul=$(cat "$gateway_status")
      fi
      jq -n --slurpfile enrollment "$MISH_EVENT_ENROLLMENT" \
        --argjson observedAt "$(date +%s)" --argjson unit "$unit" \
        --argjson relay "$relay" --argjson backhaul "$backhaul" \
        '{observed_at: $observedAt, event: $enrollment[0], unit: $unit, relay: $relay, backhaul: $backhaul}'
    elif [[ $# -eq 1 ]]; then
      systemctl show mish-event.target -p ActiveState -p SubState
      if [[ -S $relay_socket ]]; then
        relay_status
        echo
      fi
      if [[ -f $gateway_status ]]; then
        cat "$gateway_status"
      fi
    else
      exit 2
    fi
    ;;
  radio-status)
    [[ $# -eq 1 ]] || exit 2
    if [[ -z ${MISH_EVENT_RADIO_STATUS-} ]]; then
      echo 'The Local Event Reticulum backhaul is disabled.' >&2
      exit 1
    fi
    radio_pid=$(systemctl show mish-event-radio.service -p MainPID --value)
    if ! [[ $radio_pid =~ ^[1-9][0-9]*$ ]]; then
      echo 'The Local Event Reticulum daemon is inactive.' >&2
      exit 1
    fi
    exec timeout --kill-after=1s 5s nsenter --target "$radio_pid" --net -- \
      runuser -u mish-event-bridge -- "$MISH_EVENT_RADIO_STATUS" --config "$MISH_EVENT_RADIO_CONFIG"
    ;;
  *)
    echo 'Usage: mish-event {start|stop|reset|enroll [--json]|preflight [--json]|compare-sites A B [--json]|status [--json]|radio-status}' >&2
    exit 2
    ;;
esac
