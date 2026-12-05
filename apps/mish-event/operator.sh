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
  status)
    [[ $# -eq 1 ]] || exit 2
    systemctl show mish-event.target -p ActiveState -p SubState
    if [[ -S /run/mish-event/hook/gateway.sock ]]; then
      curl --fail --silent --show-error --max-time 3 \
        --unix-socket /run/mish-event/hook/gateway.sock http://localhost/status
      echo
    fi
    if [[ -f /run/mish-event/gateway/status.json ]]; then
      cat /run/mish-event/gateway/status.json
    fi
    ;;
  *)
    echo 'Usage: mish-event {start|stop|reset|enroll [--json]|status}' >&2
    exit 2
    ;;
esac
