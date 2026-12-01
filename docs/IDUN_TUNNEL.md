# NTNU IDUN LLM tunnel

The NPC AI uses the NTNU IDUN LiteLLM endpoint as its primary provider:

```
https://llm.hpc.ntnu.no
model: deepseek-ai/DeepSeek-V4.1-Flash-1017-instant
```

That hostname is only reachable from the NTNU VPN. The Oracle VM is not on the
VPN, so the VM runs a small SSH tunnel to the VPN-connected relay (`t3code`):

```
API pod
  └─ https://llm.hpc.ntnu.no:18443   (TLS SNI keeps the real hostname)
       └─ node 10.20.1.122:18443     (systemd idun-tunnel.service)
            └─ ssh → t3code → NTNU VPN → llm.hpc.ntnu.no:443
```

The API pod gets a `hostAliases` entry for `llm.hpc.ntnu.no` pointing at the
node's private IP. The tunnel carries raw TCP, so the real certificate is still
validated.

## Files on the VM

| Path | Purpose |
| --- | --- |
| `/etc/oracle-vm/idun-tunnel-key` | private key authorised on the relay (0600 root) |
| `/etc/oracle-vm/idun-known-hosts` | pinned relay host key |
| `/etc/systemd/system/idun-tunnel.service` | tunnel unit |
| `bootstrap/idun-tunnel.service` | unit template |
| `bootstrap/install-idun-tunnel.sh` | installer |

## Install / repair

The key and known-hosts file are provisioned out of band and never committed.

```bash
sudo install -d -m 0700 /etc/oracle-vm
sudo install -m 0600 /path/to/idun-tunnel-key /etc/oracle-vm/idun-tunnel-key
ssh-keyscan -t ed25519 <relay-ip> | sudo tee /etc/oracle-vm/idun-known-hosts
sudo chmod 0600 /etc/oracle-vm/idun-known-hosts
sudo TUNNEL_HOST=<relay-ip> TUNNEL_USER=<relay-user> \
  /opt/oracle-vm/bootstrap/install-idun-tunnel.sh
```

The relay's `~/.ssh/authorized_keys` entry for this key must be restricted:

```
command="/bin/false",restrict,port-forwarding,permitopen="llm.hpc.ntnu.no:443" ssh-ed25519 AAAA... ntnu-campus-tunnel
```

## Verify

```bash
ssh ubuntu@<vm-ip> 'systemctl status idun-tunnel --no-pager; ss -lnt | grep 18443'
ssh ubuntu@<vm-ip> 'curl -sS --max-time 10 --resolve llm.hpc.ntnu.no:18443:10.20.1.122 \
  -o /dev/null -w "%{http_code}\n" https://llm.hpc.ntnu.no:18443/v1/models'
```

`401` is expected without the LiteLLM key; `200` with it.

## Failure behaviour

If the relay, VPN, or tunnel is down, the API falls back to Gemini (when
`GEMINI_API_KEY` is set). NPCs never fall back to scripted text. The API caps
all upstream conversations at three concurrent streams (`config/npc-ai.json`).
