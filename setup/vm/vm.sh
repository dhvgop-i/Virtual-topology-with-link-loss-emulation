#!/usr/bin/env bash
# Optional Debian 13 libvirt VM for running the lab in isolation (clean demo
# machine). The host path (setup/install.sh on the host) stays the default.
#
#   ./setup/vm/vm.sh create      download + verify the pinned image, create and boot the VM
#   ./setup/vm/vm.sh provision   copy the committed repo into the VM, run install.sh + verify.sh
#   ./setup/vm/vm.sh push        only copy the committed repo (git HEAD) to ~/lab in the VM
#                                (push/provision --worktree: copy the working tree instead,
#                                 i.e. uncommitted changes too, minus .gitignore'd files)
#   ./setup/vm/vm.sh ssh [cmd]   shell (or a command) in the VM, as user "lab"
#   ./setup/vm/vm.sh status      VM state and IP address
#   ./setup/vm/vm.sh destroy     delete the VM and its disk (cached base image is kept)
#   ./setup/vm/vm.sh purge       destroy + remove the libvirt pool, base image and cache
#
# Sizing can be overridden from the environment, e.g. VM_RAM_MB=8192 ./setup/vm/vm.sh create
# Needs no sudo: uses qemu:///system via the "libvirt" group.
set -euo pipefail

SETUP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
REPO_DIR="$(dirname "$SETUP_DIR")"
VM_DIR="$SETUP_DIR/vm"
# shellcheck source=../versions.env
source "$SETUP_DIR/versions.env"

VM_NAME="${VM_NAME:-netlab}"
VM_VCPUS="${VM_VCPUS:-4}"
VM_RAM_MB="${VM_RAM_MB:-6144}"
VM_DISK_GB="${VM_DISK_GB:-30}"
POOL=netlab                                   # libvirt storage pool for the VM disks
POOL_DIR=/var/lib/libvirt/images/netlab       # created by libvirtd, not by us
BASE_VOL="debian13-base-$(basename "$VM_IMAGE_URL")"
VM_VOL="$VM_NAME.qcow2"
SEED_VOL="$VM_NAME-seed.iso"                  # cloud-init NoCloud seed (label "cidata")
CACHE_DIR="${XDG_CACHE_HOME:-$HOME/.cache}/netlab-vm"
SSH_KEY="$CACHE_DIR/id_ed25519"
KNOWN_HOSTS="$CACHE_DIR/known_hosts"
export LIBVIRT_DEFAULT_URI=qemu:///system

# --- helpers -------------------------------------------------------------------
c_step=$'\e[1;34m'; c_ok=$'\e[32m'; c_skip=$'\e[33m'; c_err=$'\e[1;31m'; c_off=$'\e[0m'
step() { printf '\n%s==> %s%s\n' "$c_step" "$*" "$c_off"; }
ok()   { printf '  %s[ok]%s   %s\n' "$c_ok" "$c_off" "$*"; }
skip() { printf '  %s[skip]%s %s\n' "$c_skip" "$c_off" "$*"; }
die()  { printf '\n%s[error]%s %s\n' "$c_err" "$c_off" "$*" >&2; exit 1; }

vm_exists() { virsh dominfo "$VM_NAME" >/dev/null 2>&1; }
vm_ip() {
    virsh domifaddr "$VM_NAME" --source lease 2>/dev/null \
        | awk '/ipv4/{split($4, a, "/"); print a[1]; exit}'
}
ssh_opts=(-i "$SSH_KEY" -o UserKnownHostsFile="$KNOWN_HOSTS" -o StrictHostKeyChecking=accept-new
          -o LogLevel=ERROR -o ConnectTimeout=5)
vm_ssh() {
    local ip; ip="$(vm_ip)"; [[ -n "$ip" ]] || die "VM '$VM_NAME' has no IP address (is it running? ./setup/vm/vm.sh status)"
    ssh "${ssh_opts[@]}" "lab@$ip" "$@"
}
# Same with a TTY (for interactive output such as sudo/apt progress).
vm_ssh_t() {
    local ip; ip="$(vm_ip)"; [[ -n "$ip" ]] || die "VM '$VM_NAME' has no IP address"
    ssh -t "${ssh_opts[@]}" "lab@$ip" "$@"
}
has_ip() { [[ -n "$(vm_ip)" ]]; }

# Retry "$@" every 2 s for at most $1 seconds.
retry() {
    local timeout="$1" t=0; shift
    until "$@" >/dev/null 2>&1; do
        ((t >= timeout)) && return 1
        sleep 2; t=$((t + 2))
    done
}

preflight() {
    command -v virt-install >/dev/null || die "virt-install not found (sudo apt-get install virtinst)"
    command -v xorriso >/dev/null || die "xorriso not found (sudo apt-get install xorriso)"
    virsh uri >/dev/null 2>&1 || die "cannot reach libvirt at $LIBVIRT_DEFAULT_URI (are you in the 'libvirt' group?)"
    [[ -e /dev/kvm ]] || die "/dev/kvm missing: enable virtualization (VT-x/AMD-V) in firmware"
}

# --- create --------------------------------------------------------------------
cmd_create() {
    preflight
    vm_exists && die "VM '$VM_NAME' already exists (./setup/vm/vm.sh destroy first)"
    mkdir -p "$CACHE_DIR"

    step "1. SSH key for the VM"
    if [[ -f "$SSH_KEY" ]]; then
        skip "$SSH_KEY exists"
    else
        ssh-keygen -q -t ed25519 -N '' -C "netlab-vm" -f "$SSH_KEY"
        ok "generated $SSH_KEY (used only for this VM)"
    fi

    step "2. Debian 13 cloud image"
    local img; img="$CACHE_DIR/$(basename "$VM_IMAGE_URL")"
    if [[ -f "$img" ]] && echo "$VM_IMAGE_SHA512  $img" | sha512sum -c --status; then
        skip "$(basename "$img") cached, SHA512 ok"
    else
        curl -fL --progress-bar -o "$img.part" "$VM_IMAGE_URL"
        echo "$VM_IMAGE_SHA512  $img.part" | sha512sum -c --status \
            || { rm -f "$img.part"; die "image SHA512 mismatch (expected $VM_IMAGE_SHA512)"; }
        mv "$img.part" "$img"
        ok "downloaded, SHA512 verified"
    fi

    step "3. libvirt storage pool '$POOL' ($POOL_DIR)"
    if virsh pool-info "$POOL" >/dev/null 2>&1; then
        skip "pool exists"
    else
        virsh -q pool-define-as "$POOL" dir --target "$POOL_DIR"
        virsh -q pool-build "$POOL"
        virsh -q pool-autostart "$POOL"
        ok "pool defined"
    fi
    [[ "$(virsh pool-info "$POOL" | awk '/^State:/{print $2}')" == running ]] || virsh -q pool-start "$POOL"

    if virsh vol-info --pool "$POOL" "$BASE_VOL" >/dev/null 2>&1; then
        skip "base volume $BASE_VOL present"
    else
        virsh -q vol-create-as "$POOL" "$BASE_VOL" "$(stat -c %s "$img")" --format qcow2
        virsh -q vol-upload --pool "$POOL" "$BASE_VOL" "$img"
        virsh -q pool-refresh "$POOL"
        ok "base image uploaded as $BASE_VOL"
    fi

    step "4. VM disk: ${VM_DISK_GB} GB copy-on-write overlay on the base image"
    virsh vol-info --pool "$POOL" "$VM_VOL" >/dev/null 2>&1 && virsh -q vol-delete --pool "$POOL" "$VM_VOL"
    virsh -q vol-create-as "$POOL" "$VM_VOL" "${VM_DISK_GB}G" --format qcow2 \
        --backing-vol "$BASE_VOL" --backing-vol-format qcow2
    ok "$VM_VOL created"

    step "5. cloud-init seed"
    # Built here and uploaded into the pool (rather than virt-install --cloud-init),
    # because qemu runs as libvirt-qemu and cannot read files under \$HOME.
    local seed; seed="$(mktemp -d)"
    sed "s|@SSH_PUBKEY@|$(cat "$SSH_KEY.pub")|" "$VM_DIR/user-data.tmpl" >"$seed/user-data"
    printf 'instance-id: %s-%s\nlocal-hostname: netlab\n' "$VM_NAME" "$(date +%s)" >"$seed/meta-data"
    xorriso -as mkisofs -quiet -V cidata -J -r -o "$seed/seed.iso" "$seed/user-data" "$seed/meta-data" 2>/dev/null
    virsh vol-info --pool "$POOL" "$SEED_VOL" >/dev/null 2>&1 && virsh -q vol-delete --pool "$POOL" "$SEED_VOL"
    virsh -q vol-create-as "$POOL" "$SEED_VOL" "$(stat -c %s "$seed/seed.iso")" --format raw
    virsh -q vol-upload --pool "$POOL" "$SEED_VOL" "$seed/seed.iso"
    rm -rf "$seed"
    ok "$SEED_VOL uploaded"

    step "6. Create and boot VM '$VM_NAME' (${VM_VCPUS} vCPU, ${VM_RAM_MB} MiB RAM)"
    rm -f "$KNOWN_HOSTS"     # a new VM has a new host key, possibly on an old IP
    # --video vga: the Debian cloud image's GRUB reset-loops on a VM without any
    # video device, which is what "--graphics none" alone gives.
    virt-install -q \
        --name "$VM_NAME" \
        --osinfo debian13 \
        --vcpus "$VM_VCPUS" --memory "$VM_RAM_MB" --cpu host-passthrough \
        --disk "vol=$POOL/$VM_VOL,bus=virtio" \
        --network network=default,model=virtio \
        --disk "vol=$POOL/$SEED_VOL,device=cdrom" \
        --import --graphics none --video model.type=vga --noautoconsole
    ok "VM started"

    step "7. Wait for network, SSH and cloud-init"
    retry 120 has_ip || die "VM got no IP within 120 s (check: virsh console $VM_NAME)"
    ok "IP $(vm_ip)"
    retry 180 vm_ssh true || die "SSH not reachable within 180 s"
    ok "SSH reachable"
    vm_ssh cloud-init status --wait >/dev/null || die "cloud-init failed (./setup/vm/vm.sh ssh sudo cloud-init status --long)"
    ok "cloud-init finished"

    step "Done"
    echo "  Next: ./setup/vm/vm.sh provision"
}

# --- push / provision ----------------------------------------------------------
# Tar stream of the repo: committed HEAD, or with --worktree every tracked and
# untracked-but-not-ignored file as it is on disk.
repo_tar() {
    if [[ "${1:-}" == --worktree ]]; then
        (cd "$REPO_DIR" && git ls-files -z --cached --others --exclude-standard \
            | xargs -0 -I{} sh -c 'test -e "$1" && printf "%s\0" "$1"' _ {} \
            | tar --null -T - -cf -)
    else
        git -C "$REPO_DIR" archive --format=tar HEAD
    fi
}

cmd_push() {
    git -C "$REPO_DIR" rev-parse HEAD >/dev/null 2>&1 || die "$REPO_DIR is not a git repository with commits"
    local what; what="$(git -C "$REPO_DIR" rev-parse --short HEAD)"
    if [[ "${1:-}" == --worktree ]]; then
        what="working tree (HEAD $what + uncommitted changes)"
    elif [[ -n "$(git -C "$REPO_DIR" status --porcelain)" ]]; then
        printf '  %s[warn]%s uncommitted changes are NOT copied (use --worktree to include them)\n' "$c_skip" "$c_off"
    fi
    repo_tar "${1:-}" \
        | vm_ssh 'rm -rf ~/lab.new && mkdir ~/lab.new && tar -x -C ~/lab.new \
                  && { [ ! -d ~/lab/.venv ] || mv ~/lab/.venv ~/lab.new/; } \
                  && rm -rf ~/lab && mv ~/lab.new ~/lab'
    ok "repo at $what copied to ~/lab in the VM"
}

cmd_provision() {
    step "1. Copy repo into the VM"
    cmd_push "${1:-}"
    step "2. install.sh in the VM"
    vm_ssh_t 'cd ~/lab && ./setup/install.sh'
    # New SSH session, so the docker/clab_admins groups added by install.sh apply.
    step "3. verify.sh in the VM"
    vm_ssh_t 'cd ~/lab && ./setup/verify.sh'
}

# --- misc ----------------------------------------------------------------------
cmd_ssh() { vm_ssh "$@"; }

cmd_status() {
    if vm_exists; then
        echo "VM:    $VM_NAME ($(virsh domstate "$VM_NAME"))"
        echo "IP:    $(vm_ip || true)"
        echo "Disk:  $POOL/$VM_VOL"
        echo "SSH:   ./setup/vm/vm.sh ssh"
    else
        echo "VM '$VM_NAME' does not exist (./setup/vm/vm.sh create)"
    fi
}

cmd_destroy() {
    if vm_exists; then
        [[ "$(virsh domstate "$VM_NAME")" == "shut off" ]] || virsh -q destroy "$VM_NAME"
        virsh -q undefine "$VM_NAME" --nvram 2>/dev/null || virsh -q undefine "$VM_NAME"
        ok "VM '$VM_NAME' removed"
    else
        skip "VM '$VM_NAME' does not exist"
    fi
    for v in "$VM_VOL" "$SEED_VOL"; do
        if virsh vol-info --pool "$POOL" "$v" >/dev/null 2>&1; then
            virsh -q vol-delete --pool "$POOL" "$v"
            ok "volume $v deleted"
        fi
    done
    rm -f "$KNOWN_HOSTS"
}

cmd_purge() {
    cmd_destroy
    if virsh pool-info "$POOL" >/dev/null 2>&1; then
        virsh vol-info --pool "$POOL" "$BASE_VOL" >/dev/null 2>&1 && virsh -q vol-delete --pool "$POOL" "$BASE_VOL"
        [[ -z "$(virsh vol-list --pool "$POOL" | awk 'NR>2 && NF')" ]] \
            || die "pool '$POOL' still holds other volumes; not removing it"
        virsh -q pool-destroy "$POOL" 2>/dev/null || true
        virsh -q pool-delete "$POOL"
        virsh -q pool-undefine "$POOL"
        ok "pool '$POOL' removed"
    fi
    rm -rf "$CACHE_DIR"
    ok "cache $CACHE_DIR removed"
}

case "${1:-}" in
    create)    cmd_create ;;
    provision) cmd_provision "${2:-}" ;;
    push)      cmd_push "${2:-}" ;;
    ssh)       shift; cmd_ssh "$@" ;;
    status)    cmd_status ;;
    destroy)   cmd_destroy ;;
    purge)     cmd_purge ;;
    *) sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'; exit 1 ;;
esac
