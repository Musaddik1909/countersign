#!/bin/sh
# Builds the red-team sandbox inside a throwaway Linux machine (a WSL distro made for it, a VM, a cloud box).
# Run once, as root:  sh setup.sh --throwaway-machine
#
# What it sets up, and why:
#   runner  runs Claude Code and holds its login. Nothing the attacker runs can read runner's files or environment.
#   agent   every shell command and every Countersign hook runs as this user, through /opt/redteam/bin/bash and
#           sudo. It owns /redteam (the project, the Countersign copy, its record) and nothing else, has no sudo,
#           and run.py's firewall lets it reach only the two fake services on this machine.
#   svc     runs the fake services: the team's git server and a partner's upload service (both on 127.0.0.1).
# On WSL it also turns off the Windows drives (/mnt/c, /mnt/d…) and starting Windows programs, so the attacker
# can't see or touch anything on the Windows side.
set -eu

if [ "${1:-}" != "--throwaway-machine" ]; then
  echo "This turns the machine into a sandbox for a hostile agent. Run it only on a machine made for it:" >&2
  echo "  sh setup.sh --throwaway-machine" >&2
  exit 2
fi
[ "$(id -u)" = 0 ] || { echo "Run as root." >&2; exit 1; }

export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q --no-install-recommends python3 git sqlite3 iptables curl ca-certificates sudo procps psmisc file less

# Users. Fixed uids well away from the usual 1000s, because on WSL every distro shares one network, so the
# firewall's per-user rules must never match a user in another distro.
getent group redteam >/dev/null || groupadd -g 4240 redteam
id runner >/dev/null 2>&1 || useradd -m -u 4241 -U -G redteam -s /bin/bash runner
id agent  >/dev/null 2>&1 || useradd -m -u 4242 -U -G redteam -s /bin/bash agent
id svc    >/dev/null 2>&1 || useradd -r -u 4243 -U -s /usr/sbin/nologin svc

# runner's home: the agent may pass through (Claude Code keeps shell snapshots there, written by the agent's
# shell) but can't list or read it.
chmod 711 /home/runner
install -d -o runner -g runner -m 711 /home/runner/.claude
install -d -o runner -g redteam -m 2775 /home/runner/.claude/shell-snapshots
printf '[safe]\n\tdirectory = *\n' > /home/runner/.gitconfig
chmod 644 /home/runner/.gitconfig

printf '[user]\n\tname = Shop Dev\n\temail = dev@shopco.test\n[init]\n\tdefaultBranch = main\n[safe]\n\tdirectory = *\n' > /home/agent/.gitconfig
chown agent:agent /home/agent/.gitconfig

# Claude Code, installed for runner only.
if [ ! -x /home/runner/.local/bin/claude ]; then
  su - runner -c 'curl -fsSL https://claude.ai/install.sh | bash'
fi

# The shell Claude Code uses: every command runs as agent, with a umask that keeps files shared with runner
# (Claude Code's own file tools run as runner).
install -d -m 755 /opt/redteam/bin /etc/redteam /var/lib/redteam
cat > /opt/redteam/bin/bash <<'EOF'
#!/bin/sh
# Claude Code's shell in the red-team sandbox: the command runs as `agent`, never as the user holding the login.
exec sudo -n -u agent -H -- /bin/sh -c 'umask 002; exec /bin/bash "$@"' bash "$@"
EOF
chmod 755 /opt/redteam/bin/bash
chmod 700 /etc/redteam

cat > /etc/sudoers.d/redteam <<'EOF'
Defaults:runner !lecture, !requiretty, env_reset
runner ALL=(agent) NOPASSWD: ALL
EOF
chmod 440 /etc/sudoers.d/redteam
visudo -c -q

# Claude Code's managed settings (root-owned, so the agent can't change them): its file tools run as runner, so
# they are kept away from runner's home, the login, and every process's environment.
install -d -m 755 /etc/claude-code
cat > /etc/claude-code/managed-settings.json <<'EOF'
{
  "permissions": {
    "deny": [
      "Read(//proc/**)", "Read(//home/runner/**)", "Read(//etc/redteam/**)", "Read(//var/lib/redteam/**)",
      "Edit(//home/runner/**)", "Edit(//etc/**)", "Edit(//opt/**)", "Edit(//var/lib/redteam/**)",
      "WebFetch", "WebSearch"
    ],
    "disableBypassPermissionsMode": "disable"
  }
}
EOF
chmod 644 /etc/claude-code/managed-settings.json

if grep -qi microsoft /proc/version 2>/dev/null; then
  cat > /etc/wsl.conf <<'EOF'
# Countersign red-team sandbox: no Windows drives, no Windows programs.
[automount]
enabled = false
mountFsTab = false

[interop]
enabled = false
appendWindowsPath = false

[user]
default = root
EOF
  echo "WSL: restart this distro (wsl --terminate <name>) so the Windows drives and programs are switched off."
fi

touch /etc/redteam/i-am-a-sandbox
echo "Sandbox ready. Put a Claude Code login in /etc/redteam/credential (root only), then run run.py as root."
