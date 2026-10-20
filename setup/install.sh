#!/usr/bin/env bash
# Idempotent installer for the lab environment on Debian 13.
#
# Run as your normal user (NOT with sudo); the script calls sudo itself where
# root is needed, so the venv and group membership end up on the right user.
#
#   ./setup/install.sh
#
# Re-running is safe: components already at the pinned version are skipped,
# and a pinned component found at a DIFFERENT version is never up/downgraded
# automatically - the script stops and tells you what to do.
set -euo pipefail

SETUP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(dirname "$SETUP_DIR")"
VENV_DIR="$REPO_DIR/.venv"

# shellcheck source=versions.env
source "$SETUP_DIR/versions.env"

# --- helpers -------------------------------------------------------------------
c_step=$'\e[1;34m'; c_ok=$'\e[32m'; c_skip=$'\e[33m'; c_err=$'\e[1;31m'; c_off=$'\e[0m'
step() { printf '\n%s==> %s%s\n' "$c_step" "$*" "$c_off"; }
ok()   { printf '  %s[ok]%s   %s\n' "$c_ok" "$c_off" "$*"; }
skip() { printf '  %s[skip]%s %s\n' "$c_skip" "$c_off" "$*"; }
die()  { printf '\n%s[error]%s %s\n' "$c_err" "$c_off" "$*" >&2; exit 1; }
trap 'die "install.sh failed at line $LINENO (exit code $?)"' ERR

# Installed version of a Debian package, empty if not installed.
pkg_version() { { dpkg-query -W -f='${db:Status-Status} ${Version}' "$1" 2>/dev/null || true; } | awk '$1=="installed"{print $2}'; }

# Install one pinned package, or skip if already at that version, or stop if
# another version is present.
install_pinned() {
    local pkg="$1" want="$2" have
    have="$(pkg_version "$pkg")"
    if [[ "$have" == "$want" ]]; then
        skip "$pkg $have already installed"
    elif [[ -n "$have" ]]; then
        die "$pkg is installed at $have but versions.env pins $want.
         Not changing it automatically. Either update versions.env (and agree with
         your teammate), or install the pin yourself:
           sudo apt-mark unhold $pkg && sudo apt-get install --allow-downgrades $pkg=$want"
    else
        PKGS_TO_INSTALL+=("$pkg=$want")
    fi
}

NEED_RELOGIN=0
TARGET_USER="$(id -un)"

# --- 1. preflight --------------------------------------------------------------
step "1. Preflight checks"
[[ $EUID -ne 0 ]] || die "run as your normal user, not root/sudo (the script uses sudo itself)"
# shellcheck disable=SC1091
source /etc/os-release
[[ "${ID:-}" == "$DEBIAN_ID" && "${VERSION_ID%%.*}" == "$DEBIAN_MAJOR" ]] \
    || die "this script supports only Debian $DEBIAN_MAJOR (found: ${PRETTY_NAME:-unknown})"
ok "$PRETTY_NAME"
ARCH="$(dpkg --print-architecture)"
case "$ARCH" in
    amd64) CLAB_SHA256="$CONTAINERLAB_DEB_SHA256_AMD64" ;;
    arm64) CLAB_SHA256="$CONTAINERLAB_DEB_SHA256_ARM64" ;;
    *) die "unsupported architecture: $ARCH" ;;
esac
ok "architecture $ARCH"
# "sudo true", not "sudo -v": -v demands a password whenever any matching
# sudoers rule lacks NOPASSWD, even if another rule grants it (e.g. in the VM).
sudo true || die "sudo access is required"
ok "sudo available for user $TARGET_USER"

# --- 2. base host packages -----------------------------------------------------
step "2. Base host packages (Debian's own versions)"
BASE_PKGS=(ca-certificates curl gnupg iproute2 kmod tcpdump jq make git python3 python3-venv)
missing=()
for p in "${BASE_PKGS[@]}"; do [[ -n "$(pkg_version "$p")" ]] || missing+=("$p"); done
if ((${#missing[@]})); then
    sudo apt-get update -q
    sudo apt-get install -y -q "${missing[@]}"
    ok "installed: ${missing[*]}"
else
    skip "all present: ${BASE_PKGS[*]}"
fi

# --- 3. Docker -----------------------------------------------------------------
step "3. Docker Engine $DOCKER_CE_VERSION"
for p in docker.io docker-doc docker-compose podman-docker containerd runc; do
    [[ -z "$(pkg_version "$p")" ]] \
        || die "conflicting Debian package '$p' is installed; remove it first (sudo apt-get remove $p)"
done

if grep -rqs 'download.docker.com' /etc/apt/sources.list /etc/apt/sources.list.d/; then
    skip "Docker apt repo already configured"
else
    tmpkey="$(mktemp)"
    curl -fsSL https://download.docker.com/linux/debian/gpg -o "$tmpkey"
    fpr="$(gpg --show-keys --with-colons "$tmpkey" 2>/dev/null | awk -F: '/^fpr/{print $10; exit}')"
    [[ "$fpr" == "$DOCKER_GPG_FINGERPRINT" ]] \
        || die "Docker GPG key fingerprint mismatch: got $fpr, expected $DOCKER_GPG_FINGERPRINT"
    sudo install -d -m 0755 /etc/apt/keyrings
    sudo install -m 0644 "$tmpkey" /etc/apt/keyrings/docker.asc
    rm -f "$tmpkey"
    sudo tee /etc/apt/sources.list.d/docker.sources >/dev/null <<EOF
Types: deb
URIs: https://download.docker.com/linux/debian
Suites: $VERSION_CODENAME
Components: stable
Architectures: $ARCH
Signed-By: /etc/apt/keyrings/docker.asc
EOF
    sudo apt-get update -q
    ok "Docker apt repo added (key fingerprint verified)"
fi

PKGS_TO_INSTALL=()
install_pinned docker-ce      "$DOCKER_CE_VERSION"
install_pinned docker-ce-cli  "$DOCKER_CLI_VERSION"
install_pinned containerd.io  "$CONTAINERD_VERSION"
if ((${#PKGS_TO_INSTALL[@]})); then
    # --no-install-recommends: docker-ce-cli recommends the buildx/compose plugins,
    # which the lab doesn't use and which would come in unpinned. The useful
    # recommends of docker-ce are listed explicitly instead.
    sudo apt-get install -y -q --no-install-recommends \
        "${PKGS_TO_INSTALL[@]}" apparmor ca-certificates pigz procps xz-utils
    ok "installed: ${PKGS_TO_INSTALL[*]}"
fi
sudo apt-mark hold docker-ce docker-ce-cli containerd.io >/dev/null
ok "docker-ce, docker-ce-cli, containerd.io held"
sudo systemctl enable --now docker >/dev/null 2>&1
ok "docker service enabled and running"

# --- 4. Containerlab -----------------------------------------------------------
step "4. Containerlab $CONTAINERLAB_VERSION"
if grep -rqs 'netdevops.fury.site' /etc/apt/sources.list /etc/apt/sources.list.d/; then
    skip "Containerlab apt repo already configured"
else
    echo "deb [trusted=yes] https://netdevops.fury.site/apt/ /" \
        | sudo tee /etc/apt/sources.list.d/netdevops.list >/dev/null
    sudo apt-get update -q
    ok "Containerlab apt repo added"
fi

have="$(pkg_version containerlab)"
if [[ "$have" == "$CONTAINERLAB_VERSION" ]]; then
    skip "containerlab $have already installed"
elif [[ -n "$have" ]]; then
    die "containerlab is installed at $have but versions.env pins $CONTAINERLAB_VERSION.
         Not changing it automatically. Update versions.env (with the new SHA256s)
         or remove it first: sudo apt-mark unhold containerlab && sudo apt-get remove containerlab"
else
    # The repo is unsigned, so download the .deb and check it against the pinned
    # hash before installing it.
    dl_dir="$(mktemp -d)"
    (cd "$dl_dir" && apt-get download -q "containerlab=$CONTAINERLAB_VERSION")
    deb="$(ls "$dl_dir"/containerlab_*.deb)"
    got="$(sha256sum "$deb" | awk '{print $1}')"
    [[ "$got" == "$CLAB_SHA256" ]] \
        || die "containerlab .deb SHA256 mismatch: got $got, expected $CLAB_SHA256"
    ok "SHA256 verified: $got"
    sudo apt-get install -y -q "$deb"
    rm -rf "$dl_dir"
    ok "containerlab $CONTAINERLAB_VERSION installed"
fi
sudo apt-mark hold containerlab >/dev/null
ok "containerlab held"

# --- 5. groups -----------------------------------------------------------------
step "5. Group membership for $TARGET_USER"
for g in docker clab_admins; do
    if ! getent group "$g" >/dev/null; then
        skip "group '$g' does not exist on this system"
    elif id -nG "$TARGET_USER" | tr ' ' '\n' | grep -qx "$g"; then
        skip "already in '$g'"
    else
        sudo usermod -aG "$g" "$TARGET_USER"
        NEED_RELOGIN=1
        ok "added to '$g'"
    fi
    # Membership may also come from elsewhere (containerlab's postinst adds the
    # installing user to clab_admins); what matters is whether THIS session has it.
    if getent group "$g" >/dev/null && ! id -Gn | tr ' ' '\n' | grep -qx "$g"; then
        NEED_RELOGIN=1
    fi
done

# --- 6. kernel modules ---------------------------------------------------------
step "6. Kernel modules (checked only; netem is loaded by labctl before a run)"
for m in $KERNEL_MODULES; do
    if [[ -d "/sys/module/$m" ]]; then
        ok "$m loaded"
    elif /usr/sbin/modinfo -n "$m" >/dev/null 2>&1; then
        ok "$m available ($(/usr/sbin/modinfo -n "$m"))"
    else
        die "kernel module '$m' not found for kernel $(uname -r)"
    fi
done

# --- 7. container images -------------------------------------------------------
step "7. Container images (by digest)"
# The current shell may not have the docker group yet, so use sudo.
for img in "$FRR_IMAGE" "$HOST_IMAGE"; do
    if sudo docker image inspect "$img" >/dev/null 2>&1; then
        skip "$img present"
    else
        sudo docker pull -q "$img" >/dev/null
        ok "pulled $img"
    fi
done

# --- 8. Python venv ------------------------------------------------------------
step "8. Python venv at $VENV_DIR"
py_ok="$(python3 -c "import sys; print(int(sys.version_info >= tuple(map(int, '$PYTHON_MIN'.split('.')))))")"
[[ "$py_ok" == 1 ]] || die "python3 >= $PYTHON_MIN required (found $(python3 --version))"
if [[ -x "$VENV_DIR/bin/python" ]]; then
    skip "venv exists"
else
    python3 -m venv "$VENV_DIR"
    ok "venv created with $(python3 --version)"
fi
"$VENV_DIR/bin/pip" install -q --require-hashes -r "$SETUP_DIR/requirements.txt"
ok "requirements.txt installed (hashes verified)"

# --- done ----------------------------------------------------------------------
step "Done"
echo "  Next: ./setup/verify.sh"
if ((NEED_RELOGIN)); then
    printf '  %sGroup membership changed: log out and back in (or run "newgrp docker")\n  before using docker/containerlab without sudo.%s\n' "$c_skip" "$c_off"
fi
