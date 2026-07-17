---
title: Mux Terminal-Bench Server Setup
date: 2026-07-17
status: operational guide
---

# Mux Terminal-Bench Server Setup

> Recommended: rent a 128 GB Ryzen 9 7950X/9950X bare-metal host; it gives predictable, non-shared CPU performance and comfortably runs 3–4 Terminal-Bench containers concurrently.

## TL;DR

- Use **bare metal**, not a burstable/shared vCPU VM. Terminal-Bench mixes builds, emulation, compilation, and long tool runs; noisy-neighbor or CPU-credit throttling invalidates timing comparisons.
- Target **16 modern high-clock cores, 128 GB RAM, 2 TB NVMe, Ubuntu 24.04, and Docker Engine**. 64 GB is the floor, but 128 GB provides useful headroom for 4 concurrent 6 GB trials plus Docker/cache overhead.
- The pragmatic current recommendation is **HOSTKEY’s AMD Ryzen 7950X** offer: 16 cores, 128 GB RAM, 2×1.92 TB NVMe, 1 Gbps / 50 TB, advertised at **€129/month**. It has IPMI and a USA location option.
- Keep secrets in `~/.config/muxbench/env` (mode 600); do not commit them. Use this repo’s `run_muxbench.sh` from a local clone.

## 1. Pick a server

### Recommended configuration

| Component | Minimum | Recommended | Why |
|---|---:|---:|---|
| CPU | 16 modern physical cores | Ryzen 9 7950X/9950X or EPYC 4005+ | High single-thread performance matters for builds; 16 cores supports 3–4 isolated trials without heavy contention. |
| RAM | 64 GB | **128 GB** | The current baseline caps each trial at 6144 MB. Three trials are safe in 64 GB; four trials plus Docker and build cache are safer in 128 GB. |
| Storage | 1 TB NVMe | 2 TB NVMe | Task images, package caches, Harbor artifacts, and retained job logs grow quickly. |
| Network | 1 Gbps | 1 Gbps+ with 20+ TB transfer | Needed primarily for image pulls and the engine tarball. |
| OS | Ubuntu 24.04 LTS | Ubuntu 24.04 LTS | Native Linux avoids WSL’s nested-container overhead. |

### Shortlist — verify live inventory and checkout price before ordering

| Service | Candidate / evidence | Why consider it | Caution |
|---|---|---|---|
| **HOSTKEY — recommended** | [Ryzen 7950X offer](https://hostkey.com/dedicated-servers/ultra-fast/): 16 cores @ 4.5 GHz, **128 GB RAM**, 2×1.92 TB U.2 NVMe, 1 Gbps / 50 TB, **€129/mo** advertised; IPMI; USA and European locations. | Strong per-core performance, enough RAM for 4-way concurrency, clear monthly deal, full remote console. | Confirm the specific offer is in stock in the desired region and whether traffic/location terms changed. |
| **Hetzner AX102** | [AX server matrix](https://docs.hetzner.com/robot/dedicated-server/server-lines/ax-server/): Ryzen 9 7950X3D, **128 GB DDR5**, 2×1.92 TB datacenter NVMe. | Excellent hardware and mature rescue/VNC/root workflow. | 2026 pricing/availability changed materially; check Robot checkout or Server Auction rather than relying on old price references. |
| **OVHcloud Advance / Scale 2026** | [Bare Metal 2026 announcement](https://corporate.ovhcloud.com/en/newsroom/news/ovhcloud-bare-metal-2026-amd/): Advance uses EPYC 4005 up to 16c/32t; Scale uses EPYC 9005; US availability; 1–5 Gbps public bandwidth depending on model. | Large provider, US locations, predictable dedicated infrastructure, DDoS/network operations. | Choose a 64 GB+ configuration explicitly and verify exact RAM/price in the regional configurator. |
| **phoenixNAP Bare Metal Cloud** | [Dedicated/BMC page](https://phoenixnap.com/dedicated-servers): single-tenant non-virtualized instances, API/CLI/IPMI, hourly or monthly billing, US locations. | Best if you want API-driven short-lived capacity and fast teardown after a campaign. | Its catalogue is Intel-led; validate core generation, RAM, and current hourly price before committing. |

**Do not choose** a provider that only promises “vCPUs,” “burstable CPU,” or “shared CPU” for the canonical result. A server can still thermally throttle under sustained load; select a dedicated physical machine and run the acceptance test below before launching k=5.

## 2. Provision and secure Ubuntu

Choose Ubuntu 24.04 LTS and add your SSH public key during provisioning. After first login, create a benchmark user and basic host protections:

```bash
sudo adduser bench
sudo usermod -aG sudo bench
sudo install -d -m 700 -o bench -g bench /home/bench/.ssh
sudo apt update
sudo apt install -y ca-certificates curl git jq tmux htop iotop ncdu \
  python3 python3-venv python3-pip build-essential ripgrep ufw

# Keep SSH key-only. Verify a second SSH session works before closing the first.
sudo tee /etc/ssh/sshd_config.d/20-bench-hardening.conf >/dev/null <<'EOF'
PermitRootLogin no
PasswordAuthentication no
KbdInteractiveAuthentication no
EOF
sudo systemctl reload ssh
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw allow OpenSSH
sudo ufw --force enable
```

Optional but recommended: connect the host to Tailscale and allow SSH only over the tailnet. Do **not** publicly expose the model/proxy API port; bind it to localhost or a Tailscale address.

## 3. Install Docker Engine

Use standard rootful Docker for Terminal-Bench. Some task images and compose workflows are less compatible with rootless Docker.

```bash
curl -fsSL https://get.docker.com | sudo sh
sudo usermod -aG docker bench

# Log out and back in as bench, then verify.
docker run --rm hello-world
```

Limit Docker log growth:

```bash
sudo tee /etc/docker/daemon.json >/dev/null <<'EOF'
{
  "log-driver": "json-file",
  "log-opts": {"max-size": "50m", "max-file": "3"}
}
EOF
sudo systemctl restart docker
```

## 4. Clone and prepare the benchmark workspace

Use a deploy key (preferred) or a fine-grained GitHub token scoped only to this private repository. Clone to local NVMe, **not** a NAS mount.

```bash
sudo -iu bench
mkdir -p ~/src ~/jobs ~/bench
cd ~/src
git clone git@github.com:jnotsknab/muxbench-adapter.git muxbench
cd muxbench

python3 -m venv ~/bench/venv
~/bench/venv/bin/pip install --upgrade pip
~/bench/venv/bin/pip install 'harbor==0.18.0' jinja2
```

Create the protected runtime environment outside Git:

```bash
install -d -m 700 ~/.config/muxbench
cp .env.example ~/.config/muxbench/env
chmod 600 ~/.config/muxbench/env
nano ~/.config/muxbench/env
```

Set the actual API key and endpoint in that file. The endpoint must be reachable from the benchmark host and should use private routing/VPN where possible.

## 5. Confirm the machine before spending on a run

```bash
# Expected: 16+ CPUs, ~64 GB minimum (128 GB preferred), local NVMe storage.
nproc
free -h
lsblk -o NAME,SIZE,TYPE,MODEL
lscpu | egrep 'Model name|CPU\(s\)|Thread|Core|Socket'

docker info --format 'Docker {{.ServerVersion}}; CPUs={{.NCPU}}; Mem={{.MemTotal}}'
```

Run a 10-minute sustained acceptance test before a campaign. It does not prove the provider never throttles, but it catches obvious provisioning or thermal/cgroup limits:

```bash
sudo apt install -y stress-ng
stress-ng --cpu "$(nproc)" --cpu-method matrixprod --timeout 600s --metrics-brief
```

If the host reports significantly fewer CPUs or less memory than ordered, or clocks collapse under this test, open a provider ticket before benchmarking. For the actual benchmark, begin with 3 concurrent trials; raise to 4 only after observing stable RAM, CPU, and Docker behavior.

## 6. Run Terminal-Bench

Use `tmux` so an SSH interruption cannot kill the run.

```bash
tmux new -s muxbench
cd ~/src/muxbench
```

### Nine-task smoke run — one attempt each

```bash
MUXBENCH_VENV=~/bench/venv \
MUXBENCH_K=1 \
MUXBENCH_CONCURRENCY=3 \
MUXBENCH_JOBS_DIR=~/jobs \
./run_muxbench.sh --n-tasks 9
```

### Nine-task confidence run — five attempts each

This runs **45 trials** (9 tasks × k=5):

```bash
MUXBENCH_VENV=~/bench/venv \
MUXBENCH_K=5 \
MUXBENCH_CONCURRENCY=3 \
MUXBENCH_JOBS_DIR=~/jobs \
./run_muxbench.sh --n-tasks 9
```

### Full canonical run

After a clean nine-task confidence run, omit `--n-tasks 9` for all 89 tasks × k=5 (445 trials):

```bash
MUXBENCH_VENV=~/bench/venv \
MUXBENCH_K=5 \
MUXBENCH_CONCURRENCY=3 \
MUXBENCH_JOBS_DIR=~/jobs \
./run_muxbench.sh
```

Do not pass `--print-config` while the real secret is loaded: Harbor’s resolved configuration can contain agent environment values. Use a disposable placeholder secret for configuration-only checks.

## 7. Monitor, retain, and recover

```bash
# From another SSH session.
tmux attach -t muxbench
htop
watch -n 5 'free -h; df -h /; docker ps --format "table {{.Names}}\t{{.Status}}"'

tail -F ~/jobs/<job-id>/job.log
```

- Preserve each completed `~/jobs/<job-id>/` directory; it is the evidence for score, failures, and trajectories.
- Do not resume/patch a job intended as a public canonical comparison. Use a new job after changing adapter, prompt, model route, resource limits, or retry policy.
- To stop safely, use Ctrl-C in the `tmux` session and let Harbor clean up. Avoid rebooting the host or killing Docker indiscriminately.

## Sources

- [HOSTKEY Ryzen dedicated servers](https://hostkey.com/dedicated-servers/ultra-fast/) — accessed 2026-07-17.
- [Hetzner AX server configurations](https://docs.hetzner.com/robot/dedicated-server/server-lines/ax-server/) — accessed 2026-07-17.
- [Hetzner dedicated-server/RAM standardization FAQ](https://docs.hetzner.com/general/infrastructure-and-availability/faq-standardization-and-price-adjustment/) — accessed 2026-07-17.
- [OVHcloud Bare Metal 2026 AMD line-up](https://corporate.ovhcloud.com/en/newsroom/news/ovhcloud-bare-metal-2026-amd/) — accessed 2026-07-17.
- [phoenixNAP dedicated and Bare Metal Cloud overview](https://phoenixnap.com/dedicated-servers) — accessed 2026-07-17.
