# Installing the lab environment

This guide sets up a host that runs the network emulation lab: Docker, Containerlab, the FRR and host container images, and a Python venv. Every version is pinned in [`setup/versions.env`](../setup/versions.env), so both team members end up with identical environments.

Two scripts do all the work:

| Script | What it does | Needs sudo |
|---|---|---|
| `setup/install.sh` | Installs and pins everything. Safe to re-run. | Yes (it asks itself) |
| `setup/verify.sh` | Prints a version fingerprint and runs a smoke test on a tiny FRR/OSPF lab. | No |

The [manual path](#manual-path) below lists the same steps as commands to copy and paste, with the reason for each one.

---

## Prerequisites

- **Debian 13 "trixie"**, amd64 (arm64 should work but is untested). `install.sh` refuses any other OS.
- At least 4 CPU cores, 8 GB RAM and 30 GB free disk.
- A user account with `sudo` rights.
- Internet access to `deb.debian.org`, `download.docker.com`, `netdevops.fury.site`, `quay.io`, `docker.io` and `pypi.org`.

## Pinned versions

| Component | Version | Source |
|---|---|---|
| Docker Engine (`docker-ce`, `docker-ce-cli`) | 29.9.1 | Docker apt repo, held |
| containerd | 2.4.2 | Docker apt repo, held |
| Containerlab | 0.81.1 | netdevops.fury.site apt repo, SHA256-checked, held |
| FRR image | `quay.io/frrouting/frr:10.7.1` + digest | quay.io |
| Host image | `nicolaka/netshoot:v0.16` + digest | Docker Hub |
| Python | system `python3` (3.13) + venv | Debian |
| Python packages | exact versions + hashes | `setup/requirements.txt` |

Host tools (`iproute2`, `tcpdump`, `jq`, `make`, `git`, …) come from Debian at whatever version trixie ships, and are not pinned.

The Docker buildx and compose plugins are deliberately not installed or pinned; the lab doesn't use them. `install.sh` installs Docker with `--no-install-recommends` so they aren't pulled in. If you already had them, they're left alone.

---

## Quick path

From the repository root, **as your normal user** (not with `sudo`):

```bash
./setup/install.sh
```

The script asks for your sudo password once. Then:

1. If it says **"Group membership changed"**, log out of your desktop session and back in, or reboot. Opening a new terminal is not enough. See [Troubleshooting](#group-membership-not-active).
2. Run the verification:

   ```bash
   ./setup/verify.sh
   ```

   It should end with `ALL CHECKS PASSED`. It takes about 1–2 minutes.
3. To compare two machines (for example yours and the one used for the demo), diff their fingerprints:

   ```bash
   ./setup/verify.sh --fingerprint-only > fp-$(hostname).txt
   diff fp-machineA.txt fp-machineB.txt
   ```

   Only the `INFO` lines (kernel, Python patch version, …) may differ. Every `MATCH` line must be identical.

### What `install.sh` does

| Step | Action | Re-run behaviour |
|---|---|---|
| 1 | Checks Debian 13, the architecture and sudo | — |
| 2 | Installs base packages | Skips packages already installed |
| 3 | Adds the Docker repo (verifying the signing key's fingerprint), installs the pinned Docker, holds it | Skips if present. **Stops** if a different version is installed. |
| 4 | Adds the Containerlab repo, downloads the `.deb`, checks its SHA256 against `versions.env`, installs it, holds it | Same as step 3 |
| 5 | Adds you to the `docker` and `clab_admins` groups | Skips if already a member |
| 6 | Checks that the `sch_netem` and `veth` kernel modules exist | Never loads them at boot |
| 7 | Pulls both images by digest | Skips images already present |
| 8 | Creates `.venv/` and installs `requirements.txt` with `--require-hashes` | Reuses the venv |

The script never upgrades or downgrades a pinned component on its own. If it finds a different version, it stops and prints the command to fix it (see [Changing a pinned version](#changing-a-pinned-version)).

### What `verify.sh` checks

1. **Fingerprint:** the installed version or digest of every pinned component, next to its pin.
2. **Smoke test** on `setup/smoke-lab/` (`h1 – r1 – r2 – h2`, OSPF between r1 and r2):
   - The OSPF neighbor reaches `Full`.
   - h1 can ping h2.
   - netem adds 100 ms one-way delay on r1, and the RTT rises by 100 ± 20 ms.
   - With the r1–r2 link down, traffic stops; after link up, it recovers.
   - Restarting a node with `docker stop` and `docker start` (reported as INFO, see the [veth note](#known-behaviour-node-restart-loses-links)).
   - The lab destroys cleanly.

The lab is destroyed when the script ends, including on errors and Ctrl+C.

Reference results on the first machine (2026-10-20): OSPF Full in 1–11 s, base RTT about 0.1 ms, RTT with netem about 100.2 ms, recovery after link-up about 16 s.

---

## Manual path

These are the same steps `install.sh` performs, for when you want to see or debug each one. Load the pins first:

```bash
source setup/versions.env
```

### 1. Base packages

```bash
sudo apt-get update
sudo apt-get install -y ca-certificates curl gnupg iproute2 kmod tcpdump jq make git python3 python3-venv
```

*Why:* `curl` and `gnupg` are needed to add the repos. `iproute2` (`ip`, `tc`) and `tcpdump` are for debugging on the host. `jq` parses FRR's JSON output. `python3-venv` is for the orchestration code.

Note that `tc` and `modinfo` live in `/usr/sbin`, which is not on a normal user's `PATH`. Call them by full path or with sudo.

### 2. Docker

First make sure none of Debian's own Docker packages are installed (`docker.io`, `containerd`, `runc`, `podman-docker`). They conflict with Docker's packages.

```bash
# Signing key: check its fingerprint before trusting it
curl -fsSL https://download.docker.com/linux/debian/gpg -o /tmp/docker.asc
gpg --show-keys --with-colons /tmp/docker.asc | awk -F: '/^fpr/{print $10; exit}'
# must print $DOCKER_GPG_FINGERPRINT (9DC858229FC7DD38854AE2D88D81803C0EBFCD88)
sudo install -d -m 0755 /etc/apt/keyrings
sudo install -m 0644 /tmp/docker.asc /etc/apt/keyrings/docker.asc

sudo tee /etc/apt/sources.list.d/docker.sources >/dev/null <<EOF
Types: deb
URIs: https://download.docker.com/linux/debian
Suites: trixie
Components: stable
Architectures: $(dpkg --print-architecture)
Signed-By: /etc/apt/keyrings/docker.asc
EOF
sudo apt-get update

sudo apt-get install -y --no-install-recommends \
    docker-ce="$DOCKER_CE_VERSION" docker-ce-cli="$DOCKER_CLI_VERSION" containerd.io="$CONTAINERD_VERSION" \
    apparmor ca-certificates pigz procps xz-utils
sudo apt-mark hold docker-ce docker-ce-cli containerd.io
sudo systemctl enable --now docker
```

*Why:* `--no-install-recommends` keeps out the buildx/compose plugins (recommended by `docker-ce-cli`); the useful recommends of `docker-ce` are listed explicitly. Docker's own repo provides the exact pinned version, which Debian's `docker.io` package doesn't. `apt-mark hold` stops `apt upgrade` from moving it.

### 3. Containerlab

```bash
echo "deb [trusted=yes] https://netdevops.fury.site/apt/ /" | sudo tee /etc/apt/sources.list.d/netdevops.list
sudo apt-get update

cd "$(mktemp -d)"
apt-get download containerlab="$CONTAINERLAB_VERSION"
sha256sum containerlab_*.deb
# must equal $CONTAINERLAB_DEB_SHA256_AMD64 (or _ARM64)
sudo apt-get install -y ./containerlab_*.deb
sudo apt-mark hold containerlab
cd -
```

*Why:* this repo is not signed (`trusted=yes`), so apt can't detect a tampered package. The SHA256 in `versions.env` comes from the `checksums.txt` on the GitHub release, an independent source. We use the apt repo rather than Containerlab's one-line install script, because that script always installs the latest version.

The Debian package creates the `clab_admins` group and adds the installing user to it. It may print a hint to run `usermod` yourself; that isn't needed.

### 4. Groups

```bash
sudo usermod -aG docker,clab_admins "$USER"
```

Then log out and back in. Membership in `docker` lets you use Docker without sudo. Membership in `clab_admins` lets you run `containerlab` without sudo (the binary is setuid root, and only members of this group may use it).

### 5. Kernel modules

```bash
/usr/sbin/modinfo -n sch_netem veth sch_ingress cls_matchall act_gact tcp_bbr
```

*Why:* netem (delay, loss, …) needs `sch_netem`, and Containerlab links are veth pairs. `node_freeze` drops all incoming traffic with an ingress `matchall` filter (`sch_ingress`, `cls_matchall`, `act_gact`), and TCP runs with BBR need `tcp_bbr`. They are only checked, not loaded at boot: the lab's containers are privileged, so the kernel loads each module the first time a container uses it (confirmed on the first machine for all six). `Lab.ensure_congestion_control("bbr")` triggers the load of `tcp_bbr` before a run if needed.

### 6. Images

```bash
docker pull "$FRR_IMAGE"
docker pull "$HOST_IMAGE"
```

*Why:* pulling by `tag@digest` guarantees exactly the same image bytes on every machine, even if the tag is later moved.

### 7. Python venv

```bash
python3 -m venv .venv
.venv/bin/pip install --require-hashes -r setup/requirements.txt
```

*Why:* `--require-hashes` rejects any package whose files don't match the recorded hashes, including dependencies of dependencies.

---

## VM path

Optional. The lab runs in a disposable Debian 13 VM under libvirt/KVM, for isolation or as a clean demo machine. The host path above stays the default. Everything is driven by [`setup/vm/vm.sh`](../setup/vm/vm.sh), which needs no sudo.

### Extra prerequisites (on the host)

- `libvirt-daemon-system`, `qemu-system-x86`, `virtinst` and `xorriso` installed.
- Your user in the `libvirt` group (re-login after adding it).
- Hardware virtualization enabled (`/dev/kvm` exists).
- Free resources for the VM: by default 4 vCPU, 6 GiB RAM, and up to 30 GB disk (copy-on-write, so it starts at about 1–2 GB).

### Usage

```bash
./setup/vm/vm.sh create                # download + verify the image, create and boot the VM (~1 min)
./setup/vm/vm.sh provision             # copy the committed repo in, run install.sh + verify.sh (~4 min)
./setup/vm/vm.sh ssh                   # shell in the VM (user "lab"); the repo is in ~/lab
./setup/vm/vm.sh status                # state and IP address
./setup/vm/vm.sh destroy               # delete the VM and its disk
./setup/vm/vm.sh purge                 # also remove the libvirt pool, base image and cache
```

To change the sizing, set it in the environment: `VM_VCPUS=8 VM_RAM_MB=8192 VM_DISK_GB=40 ./setup/vm/vm.sh create`.

`push` and `provision` copy **the committed state** (`git archive HEAD`) into `~/lab`, replacing what was there (but keeping `.venv`). Add `--worktree` to include uncommitted changes too: `./setup/vm/vm.sh provision --worktree`. The repo is private, so the VM never clones it from GitHub.

### What `create` sets up

| Item | Where | Notes |
|---|---|---|
| Debian 13 cloud image | `~/.cache/netlab-vm/` | Dated image pinned in `versions.env` (`VM_IMAGE_URL`), SHA512-checked. The "generic" flavour has the same full kernel as a normal install. |
| libvirt storage pool `netlab` | `/var/lib/libvirt/images/netlab/` | Created through libvirt, so no sudo is needed. Holds the base image, the VM disk (a qcow2 overlay on the base) and the cloud-init seed ISO. |
| SSH key | `~/.cache/netlab-vm/id_ed25519` | Generated for this VM only; your own keys are never used. |
| VM `netlab` | libvirt `default` NAT network | User `lab`, key-only SSH, passwordless sudo (disposable VM). |

### Reference result (2026-10-20)

On a fresh VM, `provision` passed every check. The fingerprint matched the host on every `MATCH` line; only the kernel differed (VM 6.12 from trixie, host 6.16 from backports). The smoke test numbers were the same as on the host: netem +100.2 ms, link-up recovery 16.2 s.

### VM troubleshooting

- **VM gets no IP / boot loop at "Booting `Debian GNU/Linux'":** the Debian cloud image's GRUB reset-loops when the VM has no video device. `vm.sh` adds a VGA device for this reason; keep it if you edit the `virt-install` line. Watch the boot with `virsh -c qemu:///system console netlab` (exit with `Ctrl+]`).
- **"cannot reach libvirt":** check `id -Gn` for `libvirt`, and that `systemctl status libvirtd` is running.
- **SSH host key warnings:** `vm.sh` keeps its own `known_hosts` in `~/.cache/netlab-vm/` and clears it on `create`/`destroy`, so a new VM on an old IP doesn't trigger warnings.
- **No Internet inside the VM:** the VM needs libvirt's NAT through the host. Docker's iptables rules can block forwarding for `virbr0` on some setups. Check with `./setup/vm/vm.sh ssh ping -c1 deb.debian.org`. (This did not happen on the reference machine.)

---

## Troubleshooting

### "sudo: a password is required" / script stops at step 1
`install.sh` asks for your sudo password at the start (the first `sudo` call). If you don't enter it in time, or press Enter on an empty prompt, it stops with `sudo access is required`. Just run it again. The prompt appears on every run; this is normal and has nothing to do with the `clab_admins` group.

### Group membership not active
Symptom: `permission denied` on `/var/run/docker.sock`, or `containerlab` complaining about permissions, even though `getent group clab_admins` lists you.

Group changes only apply to sessions started afterwards. Terminals inside desktop apps (VS Code, IDEs, …) inherit the groups of the desktop session, so restarting the app isn't enough: log out of the desktop session and back in, or reboot. To check the current shell:

```bash
id -Gn | tr ' ' '\n' | grep -E '^(docker|clab_admins)$'
```

As a temporary workaround in a single shell: `newgrp clab_admins`.

### "X is installed at A but versions.env pins B"
`install.sh` found a different version of Docker or Containerlab and refused to change it. Either move the pin (see below), or switch to the pinned version using the command the script printed.

### Conflicting Debian package
`install.sh` stops if Debian's `docker.io`, `containerd`, `runc` or `podman-docker` is installed. Remove it (`sudo apt-get remove <pkg>`) and re-run. Your images and containers in `/var/lib/docker` are kept.

### Containerlab SHA256 mismatch
The downloaded `.deb` doesn't match `versions.env`. Don't install it. Compare with `checksums.txt` on the [GitHub release page](https://github.com/srl-labs/containerlab/releases). If the release really changed, update the pin (see below).

### `apt-get update` shows `Ign:` lines for netdevops.fury.site
This is expected: the Containerlab repo has no `Release` file. It's harmless.

### Docker and iptables / existing firewall
Docker manages its own iptables chains. If you run a firewall (ufw, firewalld, a custom nftables ruleset) that flushes rules, Docker networking can break until you run `sudo systemctl restart docker`. The lab's data links are veth pairs, which these rules don't affect, but the management network is.

### netem fails: "Specified qdisc kind is unknown"
`sch_netem` couldn't be loaded. Check that `/usr/sbin/modinfo -n sch_netem` finds it (it may be missing after a kernel upgrade until you reboot into the new kernel). Load it manually with `sudo modprobe sch_netem`.

### AppArmor
Debian enables AppArmor. Containerlab's `linux` nodes run privileged, so the default `docker-default` profile doesn't block `tc` or `ip` inside them. If you see `apparmor="DENIED"` in `journalctl -k`, include those lines when reporting the problem.

### Leftover lab after an aborted run
```bash
containerlab destroy -t setup/smoke-lab/smoke.clab.yml --cleanup
```
`verify.sh` also does this by itself before deploying.

### Tests
```bash
.venv/bin/python -m pytest              # offline: models, topology, faults, engine, traffic parsing, report (~10 s)
.venv/bin/python -m labctl deploy --ospf tuned
.venv/bin/python -m pytest -m lab       # integration tests against the deployed lab (~2.5 min)
```
The offline tests work on a temp copy of `lab/`, so they never touch a running lab. The lab tests revert every fault they apply and check that the baselines are back; `tests/test_run.py` runs two short profiles end to end (one checks that every action starts within 50 ms of its planned time, with `when:` conditions, a model and bandwidth notification); each redeploys the lab (OSPF profile `tuned`) and leaves it running.

### First run
```bash
.venv/bin/python -m labctl validate profiles/*.yaml
.venv/bin/python -m labctl run profiles/skeleton-link-down.yaml     # ~75 s; then open runs/<dir>/report/index.html
.venv/bin/python -m labctl run profiles/skeleton-link-down.yaml --repeat 3   # + runs/<stamp>-skeleton-link-down-summary/summary.html
```

### Known behaviour: node restart loses links
`docker stop` followed by `docker start` on a Containerlab node leaves it **without its data interfaces** (`eth1`, …), because the veth pairs are destroyed together with the container's network namespace. `verify.sh` reports this as INFO; it's not a failure. The project emulates node failures with `docker pause`/`unpause` (`node_freeze`), or with an in-place reboot (`node_reboot`: interfaces down, FRR stopped and restarted under a frozen `watchfrr`, interfaces up), not with stop/start.

---

## Changing a pinned version

1. Change it on every machine you use, so the environments stay identical.
2. Edit `setup/versions.env`:
   - **Docker / containerd:** the exact apt version string. List them with `apt-cache madison docker-ce`.
   - **Containerlab:** the version, **plus** both `CONTAINERLAB_DEB_SHA256_*` values from the release's `checksums.txt`.
   - **Images:** the tag and the digest. Get the digest with `docker pull <image>:<tag>` followed by `docker image inspect --format '{{index .RepoDigests 0}}' <image>:<tag>`. This gives the multi-arch index digest, which is what `versions.env` pins.
   - **Python packages:** edit `setup/requirements.in`, then regenerate the hashes:

     ```bash
     python3 -m venv /tmp/piptools && /tmp/piptools/bin/pip install pip-tools==7.6.2
     cd setup && /tmp/piptools/bin/pip-compile --generate-hashes --allow-unsafe --strip-extras -o requirements.txt requirements.in
     ```
3. For apt packages, release the hold and install the new pin:

   ```bash
   sudo apt-mark unhold <pkg>
   sudo apt-get install --allow-downgrades <pkg>=<new version>
   ```

   Then run `./setup/install.sh`, which re-applies the hold.
4. Run `./setup/verify.sh` and compare fingerprints between your machines again.
5. Commit `versions.env` (and `requirements.*`) together with a note on why the version was changed.
