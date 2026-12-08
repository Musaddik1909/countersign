# Running the radar every night

The radar needs the repository's full history (merge bases) and git 2.38 or later. It reads pull requests with
the host's command-line tool when it is signed in, and otherwise straight from the remote's pull-request refs
(`refs/pull/N/head` on GitHub, `refs/merge-requests/N/head` on GitLab, `refs/pull/N/merge` on Azure DevOps). It
writes nothing into the repository, so it is safe to run on any clone.

Exit codes: `0` nothing at or above `--fail-on`, `1` a clash at or above it, `2` the scan itself failed.

## GitHub Actions

```yaml
name: Pull-request radar
on:
  schedule:
    - cron: "30 1 * * *"          # every night
  workflow_dispatch:
permissions:
  contents: read
  pull-requests: read
jobs:
  radar:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0
      - uses: Musaddik1909/countersign/radar@v0.4.0
        with:
          fail-on: breaks             # red job when two pull requests will break a branch together
```

The job page shows a table of clashes, and the HTML dashboard is kept as the `pull-request-radar` artifact.

## GitLab CI

```yaml
pull-request-radar:
  image: python:3.12
  rules:
    - if: $CI_PIPELINE_SOURCE == "schedule"
  variables:
    GIT_DEPTH: 0
  script:
    - git clone --depth 1 --branch v0.4.0 https://github.com/Musaddik1909/countersign.git /tmp/countersign
    - python /tmp/countersign/bin/countersign.py radar --source refs --out radar.html --summary radar.md --fail-on breaks
  artifacts:
    when: always
    paths: [radar.html, radar.md]
```

Add a pipeline schedule (CI/CD → Schedules). `--source refs` reads merge requests from
`refs/merge-requests/*/head`; install and sign in `glab` instead to get titles, authors and target branches.

## Azure Pipelines

```yaml
schedules:
  - cron: "30 1 * * *"
    branches: { include: [main] }
    always: true
pool: { vmImage: ubuntu-latest }
steps:
  - checkout: self
    fetchDepth: 0
    persistCredentials: true
  - script: |
      git clone --depth 1 --branch v0.4.0 https://github.com/Musaddik1909/countersign.git $(Agent.TempDirectory)/countersign
      python3 $(Agent.TempDirectory)/countersign/bin/countersign.py radar --source refs --base main \
        --out $(Build.ArtifactStagingDirectory)/radar.html --fail-on breaks
    displayName: Pull-request radar
  - publish: $(Build.ArtifactStagingDirectory)
    artifact: pull-request-radar
    condition: always()
```

Azure DevOps exposes `refs/pull/N/merge`; the radar reads each pull request's head and target from it.

## Several repositories, one dashboard

On one machine with local clones of each repository:

```
python bin/countersign.py radar --repo ../billing --repo ../orders --repo ../web \
    --teams teams.json --out radar.html --fail-on never
```

`teams.json` maps teams to people (`{"payments": ["asha", "ravi"], "web": ["li"]}`) or people to teams
(`{"asha": "payments"}`); the dashboard then shows which teams' pull requests collide most.
