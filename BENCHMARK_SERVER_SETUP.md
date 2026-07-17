---
title: Mux Terminal-Bench Server Setup
date: 2026-07-17
status: operational guide
---

# Mux Terminal-Bench Server Setup

> Recommended: use a disposable **hourly-billed bare-metal** server and destroy it immediately after each benchmark campaign. This avoids a monthly commitment while retaining predictable, non-shared CPU performance.

## TL;DR

- Use **hourly bare metal**, not a burstable/shared-vCPU VM. Terminal-Bench mixes builds, emulation, compilation, and long tool runs; noisy-neighbor or CPU-credit throttling adds benchmark noise.
- **Latitude.sh `f4.metal.small` is the current cost-first recommendation:** advertised at **$0.40/hour** for 12 high-frequency cores, 96 GB RAM, and NVMe. That is enough for 3 concurrent trials and avoids hundreds of dollars up front.
- A nine-task k=1 smoke run should cost only a few dollars of host time; a nine-task k=5 run should remain in the low tens of dollars. The model/API spend will likely dominate.
- **Stopping is not enough.** Copy results off the machine, then **destroy/delete** the server. A stopped bare-metal allocation still incurs hourly charges.
- Keep secrets in `~/.config/muxbench/env` (mode 600); do not commit them. Use this repo’s `run_muxbench.sh` from a local clone.

## 1. Pick a server

### Recommended configuration

| Component | Minimum | Recommended | Why |
|---|---:|---:|---|
| CPU | 8 modern physical cores | **12+ high-frequency physical cores** | High single-thread performance matters for builds; 12 cores supports 3 isolated trials without heavy contention. |
| RAM | 64 GB | **96 GB hourly sweet spot** | The current baseline caps each trial at 6144 MB. Three trials are safe in 64 GB; 96 GB gives room for 3–4 trials, Docker, and build cache without paying for a 128 GB monthly host. |
| Storage | 1 TB NVMe | 2 TB NVMe | Task images, package caches, Harbor artifacts, and retained job logs grow quickly. |
| Network | 1 Gbps | 1 Gbps+ with 20+ TB transfer | Needed primarily for image pulls and the engine tarball. |
| OS | Ubuntu 24.04 LTS | Ubuntu 24.04 LTS | Native Linux avoids WSL’s nested-container overhead. |

### Hourly-only shortlist — verify current inventory and the displayed hourly price before deploying

| Service | Candidate / evidence | Expected host cost | Why consider it | Caveat |
|---|---|---:|---|---|
| **Latitude.sh — recommended** | [`f4.metal.small`](https://www.latitude.sh/blog/equinix-metal-sunset-how-to-reduce-the-migration-burden): **12 cores, 96 GB RAM**, fast NVMe, advertised **$0.40/hr**. | $0.40/hr | True bare metal; enough headroom for 3 concurrent trials; low-risk cost to prove the workflow before a complete run. | Verify the plan is available in your selected region and the portal still shows on-demand $0.40/hr. The cited price is provider-published, but inventory and regional rates can change. |
| **Latitude.sh — lower-cost smoke option** | [`m4.metal.small`](https://www.latitude.sh/blog/a-small-giant-m4-small-is-the-server-you-didnt-know-you-needed): AMD EPYC 4244P, **6 cores / 64 GB DDR5**, dual 960 GB NVMe; pricing starts at $0.18/hr only under long-term commitments. | Check portal | Meets the 64 GB floor and is useful for a one- or two-concurrency validation. | The published $0.18/hr is explicitly a long-term-commitment floor, so do **not** assume that is its on-demand rate. |
| **phoenixNAP Bare Metal Cloud** | [BMC billing](https://phoenixnap.com/kb/phoenixnap-bare-metal-cloud-billing-models): non-virtualized physical servers, hourly billing, no prepaid commitment; [Xeon 6 P-core line](https://phoenixnap.com/bare-metal-cloud/intel-xeon-6-p-core) is advertised from $1.75/hr. | From $1.75/hr | Fast API/CLI/WebUI deployment, 100% dedicated hardware, 3–10 minute advertised provisioning, and 64 GB+ instance choices. | The public page does not expose every SKU’s RAM/price without the portal; select a 64–96 GB+ SKU and confirm the exact hourly rate before deploying. |
| **Vultr Bare Metal** | [Billing policy](https://docs.vultr.com/support/platform/billing/how-am-i-billed-for-my-servers): Bare Metal is hourly, one-hour minimum; plans are visible in its portal/CLI. | Check portal | Broad regions and straightforward create/destroy lifecycle. | Current 64 GB plan inventory/pricing is region-specific; stopped servers continue billing, so destroy rather than power off. |

**Do not choose** a provider that only promises “vCPUs,” “burstable CPU,” or “shared CPU” for the canonical result. A server can still thermally throttle under sustained load; select a dedicated physical machine and run the acceptance test below before launching k=5.

### Budget before launch

The goal is to pay only for active use, not a standing monthly server. At the $0.40/hr Latitude reference point:

| Campaign | Typical host time (estimate) | Host cost estimate |
|---|---:|---:|
| Provision + setup + 9-task k=1 smoke | 2–4 hours | **$0.80–$1.60** |
| Nine tasks, k=5 (45 trials), 3-way concurrency | 3–8 hours | **$1.20–$3.20** |
| Full 89-task k=5 campaign, 3-way concurrency | 25–40 hours | **$10–$16** |

These are host-only planning estimates derived from the official 551-second average trial duration and include setup/stragglers conservatively; task mix, model latency, image pulls, and retry behavior can move them materially. The model/API cost remains separate.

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
# Expected: 8+ CPUs, ~64 GB minimum (96 GB preferred), local NVMe storage.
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

If the host reports significantly fewer CPUs or less memory than ordered, or clocks collapse under this test, destroy it and choose a different SKU/provider before benchmarking. For the actual benchmark, begin with 3 concurrent trials; raise to 4 only after observing stable RAM, CPU, and Docker behavior.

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
- To stop a run, use Ctrl-C in the `tmux` session and let Harbor clean up. Avoid rebooting the host or killing Docker indiscriminately.

## 8. Mandatory teardown — this is what stops hourly billing

A powered-off bare-metal server still reserves physical hardware. **Do not merely stop or shut it down.** When the job is complete:

```bash
# 1. Copy the complete evidence directory to durable storage.
rsync -aH --info=progress2 ~/jobs/ \
  <your-nas-or-tailscale-target>:/path/to/muxbench-jobs/<campaign-id>/

# 2. Verify before deleting the host.
du -sh ~/jobs
# Compare size/file count with the remote copy.
```

Then use the provider portal/API to **destroy/delete** the bare-metal instance, and confirm it no longer appears as allocated in the billing page:

- [Vultr documents](https://docs.vultr.com/support/platform/billing/do-stopped-bare-metal-servers-incur-charges) that stopped bare-metal instances continue billing until they are destroyed.
- [phoenixNAP documents](https://phoenixnap.com/kb/phoenixnap-bare-metal-cloud-billing-models) the same rule: hourly billing ends only when the server is deleted.

Treat the host as disposable. A fresh server should be able to clone this repo, create `~/.config/muxbench/env`, install Harbor/Docker, and start a job in roughly 30 minutes. Keep the deploy key read-only and scoped to this one repository.

## Sources

- [Latitude.sh f4.metal.small on-demand pricing/example](https://www.latitude.sh/blog/equinix-metal-sunset-how-to-reduce-the-migration-burden) — accessed 2026-07-17.
- [Latitude.sh m4.metal.small specifications and long-term pricing caveat](https://www.latitude.sh/blog/a-small-giant-m4-small-is-the-server-you-didnt-know-you-needed) — accessed 2026-07-17.
- [phoenixNAP Bare Metal Cloud billing models](https://phoenixnap.com/kb/phoenixnap-bare-metal-cloud-billing-models) — accessed 2026-07-17.
- [phoenixNAP Xeon 6 P-core bare metal](https://phoenixnap.com/bare-metal-cloud/intel-xeon-6-p-core) — accessed 2026-07-17.
- [Vultr hourly billing policy](https://docs.vultr.com/support/platform/billing/how-am-i-billed-for-my-servers) — accessed 2026-07-17.
- [Vultr stopped bare-metal billing policy](https://docs.vultr.com/support/platform/billing/do-stopped-bare-metal-servers-incur-charges) — accessed 2026-07-17.
