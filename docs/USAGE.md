# Usage

## Create a GitHub token

Prefer a fine-grained PAT with the shortest practical expiry and access to only the required repository. Grant Administration: read/write permission for self-hosted runner registration/removal. Organization runners may require organization approval and organization-level permissions. Consult the [GitHub documentation](https://docs.github.com/actions/hosting-your-own-runners/managing-self-hosted-runners).

## Add a runner

1. Sign in to Runner Kit.
2. Select Repository or Organization.
3. Paste a canonical URL, such as https://github.com/acme/project or https://github.com/acme.
4. Enter a runner name, PAT, TTL and labels.
5. Click Create runner. The PAT is used to request a temporary registration token and is encrypted at rest in SQLite so the scheduler can unregister the runner when its TTL expires. The encryption key remains in .env.

## Use it in a workflow

~~~yaml
name: CI
on:
  push:
  pull_request:
jobs:
  test:
    runs-on: [self-hosted, linux, x64, sk-runner]
    steps:
      - uses: actions/checkout@v4
      - run: echo "Runner is online"
~~~

Use labels and architecture matching your runner image/host. Do not run untrusted pull-request code on a runner that can access production secrets or internal networks.

## Manage and update

The dashboard shows status, target and expiry. Use Logs, Extend 24h or Remove. Removal attempts to unregister the runner from GitHub using the encrypted PAT. If the PAT was revoked or lost its permissions, remove any stale registration manually in repository/organization Settings → Actions → Runners.

~~~bash
cd /opt/selfhosted-runner-kit
sudo git pull --ff-only
sudo docker compose build --pull panel
sudo docker compose up -d
~~~

Back up .env and data first.
