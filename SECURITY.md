# Security policy

## Reporting a vulnerability

Please report security problems **privately**. Do not open a public issue or pull request for them.

Use GitHub private vulnerability reporting: open the [Security tab](https://github.com/rcmiller01/kanban-workbench/security) of this repository and choose **Report a vulnerability**. If that option is not shown, open a public issue that says only that you need a private contact. Do not put details in it.

Include what you found, the steps to reproduce it, the Hermes version and commit you tested against, and what an attacker could do with it. Never include real credentials, board contents, or tokens. Redact them.

This is a small project maintained by one person. I will reply as soon as I can, and fixes are best effort.

## Supported versions

Only the current `main` branch is supported. There are no maintained release branches. Fixes land on `main`.

## Scope

In scope: the code in this repository.

- the Python plugin in `kanban-workbench/`
- the dashboard bundle in `kanban-workbench/dashboard/dist/` and the Desktop page in `kanban-workbench/desktop/`
- the Workbench review, budget, call-accounting, delivery-guard and forge-reader logic
- the GitHub Actions workflow in `.github/workflows/`
- secrets or private data committed to this repository

Out of scope:

- Bugs in Hermes itself, including the upstream Kanban dashboard, dispatcher and `hermes_cli` code. Report those to Nous Research through the [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent) security process. If you cannot tell where a bug lives, report it here and I will help route it.
- Issues that need a trusted Hermes user or an attacker who already has write access to the board database, the Hermes home directory, or the host. Workbench treats the Hermes user and the board as trusted.
- Problems in third-party services the plugin reads (GitHub, Forgejo) or in a Forgejo or Docker installation you configure.
- Server-side branch protection and forge permissions. Workbench's review checks and delivery guard do not replace them.

## Handling secrets

This repository should never contain credentials. The forge reader takes a token from an environment variable you name in your own configuration (`token_env`). The token is never stored in the repository. If you find a committed secret, report it privately as above.
