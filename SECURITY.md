# Security Policy

## Supported Versions

S6_cut does not publish versioned releases yet. Only the latest commit on the
`main` branch receives security fixes. If you run an older install, update it
first (see "Update an existing installation" in the README) and check whether
the issue still happens.

## Reporting a Vulnerability

**Please do not open a public issue, discussion, or pull request for security
problems.**

Report privately through GitHub:
**Security tab → Report a vulnerability**
(https://github.com/carmelo-schepis/S6_CUT/security/advisories/new)

Please include:
- what is affected (web gateway, engine API, installer, TrueNAS app, etc.)
- steps to reproduce, or a proof of concept
- the commit or install date you tested against, your OS, and your Docker version
- what an attacker could do with it

What to expect:
- an acknowledgement within 7 days
- an assessment (accepted or declined, with reasons) within 14 days
- for accepted reports, a fix on `main` and a published GitHub security
  advisory, with credit to you unless you prefer to stay anonymous

This is a volunteer-maintained project, so these are best-effort timelines.

## Scope

S6_cut is a local-first, single-user app. By design, the web gateway (default
port 8080) and the engine (default port 8001) have **no authentication** and
bind to `127.0.0.1` on supported setups. The following are known and documented
in the README, so they are not vulnerabilities on their own:

- the API being reachable without login from the local machine
- exposure caused by running Docker Engine older than 28.0.0 without the
  firewall rules described in the README
- exposure caused by deliberately publishing the ports to a network or the
  internet

In scope, for example:
- the default install exposing S6_cut beyond localhost
- path traversal, file read/write outside the project data directory, or
  command injection through uploaded media, URLs, or project files
- malicious media or URLs causing code execution in the engine
- installer or update scripts that can be abused (unsafe downloads, privilege
  issues)
- secrets or credentials committed to the repository
