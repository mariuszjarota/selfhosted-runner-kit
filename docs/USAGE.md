# Usage

## Create a GitHub token

Prefer a fine-grained PAT with the shortest practical expiry and access to only the required repository.

### Repository runner token

1. Open GitHub → Settings → Developer settings → Personal access tokens → Fine-grained tokens.
2. Select Generate new token.
3. Choose the resource owner and restrict repository access to the one target repository.
4. Set an expiry that matches your operational policy.
5. Under Repository permissions, set Administration to Read and write (required for managing self-hosted runners).
6. Generate the token and copy it once. Paste it directly into the Add runner form.

### Organization runner token

1. Create a fine-grained token with the organization as its resource owner.
2. Ensure the organization permits fine-grained PATs and approve the token if required by organization policy.
3. Grant the organization-level permission required to manage self-hosted runners (the available permission name can vary with GitHub's current token UI and organization policy).
4. Confirm the token can create an organization runner registration token before using it on a production runner.

GitHub may restrict organization runner management to organization owners or approved applications. Consult the current [GitHub runner documentation](https://docs.github.com/actions/hosting-your-own-runners/managing-self-hosted-runners) and [REST API permissions](https://docs.github.com/rest/actions/self-hosted-runners).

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

The **Updates** card shows the installed and latest version and installs releases with backup and automatic rollback; see [UPDATES.md](UPDATES.md). The manual commands below remain valid for tracking the repository directly.

The dashboard shows status, target and expiry. Use Logs, Extend 24h or Remove. Removal attempts to unregister the runner from GitHub using the encrypted PAT. If the PAT was revoked or lost its permissions, remove any stale registration manually in repository/organization Settings → Actions → Runners.

~~~bash
cd /opt/selfhosted-runner-kit
sudo git pull --ff-only
sudo docker compose build --pull panel
sudo docker compose up -d
~~~

Back up .env and data first.
