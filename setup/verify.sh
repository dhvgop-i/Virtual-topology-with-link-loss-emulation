#!/usr/bin/env bash
# Verifies the lab environment installed by install.sh.
#
#   ./setup/verify.sh                     fingerprint + smoke test
#   ./setup/verify.sh --fingerprint-only  only the fingerprint (to diff between machines)
#
# Part 1, fingerprint: every pinned component's actual version next to its pin in
#   versions.env. Two machines are identical when their fingerprints diff clean:
#     ./setup/verify.sh --fingerprint-only > fp-$(hostname).txt
# Part 2, smoke test: deploys a 2-router FRR/OSPF lab (setup/smoke-lab) and checks
#   OSPF adjacency, host-to-host ping, netem delay, link down/up, and reports the
#   behaviour of a node container stop/start (the "veth gotcha"). The lab is always
#   destroyed at the end, including on error or Ctrl+C.
#
# Needs no sudo: docker and containerlab are used via the docker/clab_admins groups.
set -uo pipefail

SETUP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(dirname "$SETUP_DIR")"
LAB_DIR="$SETUP_DIR/smoke-lab"
TOPO="$LAB_DIR/smoke.clab.yml"
LAB=smoke
R1=clab-$LAB-r1; R2=clab-$LAB-r2; H1=clab-$LAB-h1; H2=clab-$LAB-h2
H2_IP=192.168.2.10

# shellcheck source=versions.env
source "$SETUP_DIR/versions.env"
export FRR_IMAGE HOST_IMAGE   # expanded by containerlab inside smoke.clab.yml

FINGERPRINT_ONLY=0
[[ "${1:-}" == "--fingerprint-only" ]] && FINGERPRINT_ONLY=1

# --- helpers -------------------------------------------------------------------
if [[ -t 1 ]]; then
    c_step=$'\e[1;34m'; c_ok=$'\e[32m'; c_info=$'\e[33m'; c_err=$'\e[1;31m'; c_off=$'\e[0m'
else
    c_step=; c_ok=; c_info=; c_err=; c_off=
fi
FAILS=0
step() { printf '\n%s==> %s%s\n' "$c_step" "$*" "$c_off"; }
pass() { printf '  %sPASS%s  %s\n' "$c_ok" "$c_off" "$*"; }
fail() { printf '  %sFAIL%s  %s\n' "$c_err" "$c_off" "$*"; FAILS=$((FAILS + 1)); }
info() { printf '  %sINFO%s  %s\n' "$c_info" "$c_off" "$*"; }
now()  { date +%s.%N; }
elapsed() { awk -v a="$1" -v b="$2" 'BEGIN{printf "%.2f", b - a}'; }

pkg_version() { { dpkg-query -W -f='${db:Status-Status} ${Version}' "$1" 2>/dev/null || true; } | awk '$1=="installed"{print $2}'; }

# Average RTT in ms of N pings from h1 to h2, empty if all were lost.
avg_rtt() {
    docker exec "$H1" ping -n -q -c "${1:-10}" -i 0.2 -W 1 "$H2_IP" 2>/dev/null \
        | awk -F'/' '/^rtt|^round-trip/{print $5}'
}
ping_ok() { docker exec "$H1" ping -n -q -c 1 -W 1 "$H2_IP" >/dev/null 2>&1; }

# True when r1 sees r2 (10.255.0.2) as a Full OSPF neighbor.
ospf_full() {
    docker exec "$R1" vtysh -c 'show ip ospf neighbor json' 2>/dev/null \
        | jq -e '[.neighbors[]?[]? | .nbrState // .converged // ""] | any(startswith("Full"))' >/dev/null 2>&1
}

# Wait until "$@" succeeds, polling every 0.2 s for at most $TIMEOUT s.
# Prints the time it took; returns 1 on timeout.
wait_for() {
    local timeout="$1"; shift
    local t0; t0="$(now)"
    while ! "$@"; do
        if awk -v a="$t0" -v b="$(now)" -v t="$timeout" 'BEGIN{exit !(b - a > t)}'; then return 1; fi
        sleep 0.2
    done
    elapsed "$t0" "$(now)"
}

# --- part 1: fingerprint -------------------------------------------------------
# Format: one "component<TAB>actual<TAB>MATCH|MISMATCH|INFO" line per item,
# no colours, no timestamps, so outputs from two machines can be diffed.
fp_line() {  # name actual [pinned]
    local status=INFO
    if (($# == 3)); then [[ "$2" == "$3" ]] && status=MATCH || { status=MISMATCH; FAILS=$((FAILS + 1)); }; fi
    printf '%s\t%s\t%s\n' "$1" "${2:-<missing>}" "$status"
}

image_digest() {  # pinned ref "repo:tag@sha256:x" -> sha256:x if that digest is present locally
    # Match on the digest only: Docker stores Hub images without the docker.io/ prefix.
    local want="${1##*@}"
    docker image inspect "$1" --format '{{range .RepoDigests}}{{println .}}{{end}}' 2>/dev/null \
        | grep -F "@$want" | head -1 | sed 's/.*@//'
}

fingerprint() {
    # shellcheck disable=SC1091
    source /etc/os-release
    fp_line os                "$ID $VERSION_ID"
    fp_line kernel            "$(uname -r)"
    fp_line arch              "$(dpkg --print-architecture)"
    fp_line docker-ce         "$(pkg_version docker-ce)"     "$DOCKER_CE_VERSION"
    fp_line docker-ce-cli     "$(pkg_version docker-ce-cli)" "$DOCKER_CLI_VERSION"
    fp_line containerd.io     "$(pkg_version containerd.io)" "$CONTAINERD_VERSION"
    fp_line docker-server     "$(docker version --format '{{.Server.Version}}' 2>/dev/null)"
    fp_line containerlab      "$(pkg_version containerlab)"  "$CONTAINERLAB_VERSION"
    fp_line frr-image         "$(image_digest "$FRR_IMAGE")"  "${FRR_IMAGE##*@}"
    fp_line host-image        "$(image_digest "$HOST_IMAGE")" "${HOST_IMAGE##*@}"
    fp_line frr-version       "$(docker run --rm --entrypoint /usr/lib/frr/zebra "$FRR_IMAGE" --version 2>/dev/null | awk 'NR==1{print $NF}')"
    fp_line python            "$(python3 -c 'import platform; print(platform.python_version())')"
    local held; held="$(apt-mark showhold | grep -xE 'docker-ce|docker-ce-cli|containerd.io|containerlab' | sort | tr '\n' ' ')"
    fp_line apt-holds         "${held% }" "containerd.io containerlab docker-ce docker-ce-cli"
    for m in $KERNEL_MODULES; do
        # "present" whether loaded or just available, so the line doesn't flip
        # between runs (netem gets auto-loaded by the first netem qdisc).
        local st=missing
        { [[ -d /sys/module/$m ]] || /usr/sbin/modinfo -n "$m" >/dev/null 2>&1; } && st=present
        fp_line "module-$m" "$st" present
    done
    # Python venv: exact name==version for every package in requirements.txt.
    if [[ -x "$REPO_DIR/.venv/bin/python" ]]; then
        local want have
        want="$(grep -oE '^[A-Za-z0-9_.-]+==[^ ]+' "$SETUP_DIR/requirements.txt" | tr 'A-Z_' 'a-z-' | sort)"
        have="$("$REPO_DIR/.venv/bin/pip" freeze 2>/dev/null | tr 'A-Z_' 'a-z-' | sort)"
        fp_line venv-packages "$(comm -12 <(echo "$want") <(echo "$have") | wc -l)/$(echo "$want" | wc -l) pinned present" \
                              "$(echo "$want" | wc -l)/$(echo "$want" | wc -l) pinned present"
    else
        fp_line venv-packages "" "present"
    fi
}

if ((FINGERPRINT_ONLY)); then
    fingerprint
    exit $((FAILS > 0))
fi

step "1. Fingerprint (compare with your teammate: ./setup/verify.sh --fingerprint-only)"
fp_file="$(mktemp)"
fingerprint >"$fp_file"          # not in a pipe: fp_line must update FAILS in this shell
column -t -s $'\t' "$fp_file" | sed 's/^/  /'
rm -f "$fp_file"

# --- part 2: smoke test --------------------------------------------------------
DEPLOYED=0
cleanup() {
    if ((DEPLOYED)); then
        printf '\n  cleaning up: destroying lab %s\n' "$LAB"
        containerlab destroy -t "$TOPO" --cleanup >/dev/null 2>&1 || true
        DEPLOYED=0
    fi
}
trap cleanup EXIT
trap 'echo; echo "  interrupted"; exit 130' INT TERM

step "2. Deploy smoke lab"
if [[ -d /sys/module/sch_netem ]]; then
    info "sch_netem already loaded"
else
    info "sch_netem not loaded yet; the first netem qdisc should auto-load it"
fi
containerlab destroy -t "$TOPO" --cleanup >/dev/null 2>&1 || true   # leftovers of an aborted run
DEPLOYED=1
if containerlab deploy -t "$TOPO" --reconfigure >"$LAB_DIR/.deploy.log" 2>&1; then
    pass "containerlab deploy (4 nodes)"
else
    fail "containerlab deploy - see $LAB_DIR/.deploy.log"
    exit 1
fi

step "3. OSPF adjacency r1 <-> r2"
if t="$(wait_for 60 ospf_full)"; then
    pass "neighbor Full after ${t}s"
else
    fail "neighbor not Full within 60s"
    docker exec "$R1" vtysh -c 'show ip ospf neighbor' | sed 's/^/        /'
fi

step "4. Host-to-host reachability h1 -> h2"
if t="$(wait_for 30 ping_ok)"; then
    BASE_RTT="$(avg_rtt 10)"
    pass "ping works (reachable after ${t}s, avg RTT ${BASE_RTT} ms)"
else
    fail "h1 cannot ping h2 within 30s"
    docker exec "$R1" vtysh -c 'show ip route' | sed 's/^/        /'
    BASE_RTT=""
fi

step "5. netem: +100 ms delay on r1:eth1 (one direction)"
if err="$(docker exec "$R1" tc qdisc add dev eth1 root netem delay 100ms 2>&1)"; then
    RTT="$(avg_rtt 10)"
    docker exec "$R1" tc qdisc del dev eth1 root 2>/dev/null
    if [[ -n "$RTT" && -n "$BASE_RTT" ]]; then
        delta="$(awk -v a="$RTT" -v b="$BASE_RTT" 'BEGIN{printf "%.1f", a - b}')"
        if awk -v d="$delta" 'BEGIN{exit !(d >= 80 && d <= 120)}'; then
            pass "RTT ${BASE_RTT} -> ${RTT} ms (+${delta} ms, expected +100 +/- 20)"
        else
            fail "RTT ${BASE_RTT} -> ${RTT} ms (+${delta} ms, expected +100 +/- 20)"
        fi
    else
        fail "no RTT measurement with netem applied"
    fi
else
    fail "tc netem failed: $err"
    info "try: sudo modprobe sch_netem"
fi

step "6. Link down/up on r1:eth1"
docker exec "$R1" ip link set eth1 down
sleep 1
if ping_ok; then fail "h1 still reaches h2 with the only link down"; else pass "traffic stops while link is down"; fi
docker exec "$R1" ip link set eth1 up
if t="$(wait_for 60 ping_ok)"; then
    pass "traffic recovers after link up (${t}s, includes OSPF re-adjacency)"
else
    fail "traffic did not recover within 60s after link up"
fi

step "7. veth gotcha: docker stop + start of r2"
docker stop -t 2 "$R2" >/dev/null
docker start "$R2" >/dev/null
sleep 2
links="$(docker exec "$R2" sh -c 'ls /sys/class/net' 2>/dev/null | grep -E '^eth[1-9]' | tr '\n' ' ')"
if [[ -n "$links" ]]; then
    info "r2 data links after restart: ${links% } (links SURVIVE stop/start)"
else
    info "r2 has no data links after restart (links LOST on stop/start) - use pause/unpause or in-place reboot for node failures"
fi
if t="$(wait_for 30 ping_ok)"; then info "h1 -> h2 recovered after ${t}s"; else info "h1 -> h2 did not recover within 30s"; fi

step "8. Destroy lab"
containerlab destroy -t "$TOPO" --cleanup >/dev/null 2>&1
DEPLOYED=0
left="$(docker ps -aq --filter "label=containerlab=$LAB" | wc -l)"
if ((left == 0)) && [[ ! -d "$LAB_DIR/clab-$LAB" ]]; then
    pass "no containers or lab directory left"
else
    fail "$left container(s) left or $LAB_DIR/clab-$LAB still exists"
fi
rm -f "$LAB_DIR/.deploy.log"

step "Result"
if ((FAILS == 0)); then
    printf '  %sALL CHECKS PASSED%s\n' "$c_ok" "$c_off"
else
    printf '  %s%d CHECK(S) FAILED%s\n' "$c_err" "$FAILS" "$c_off"
fi
exit $((FAILS > 0))
