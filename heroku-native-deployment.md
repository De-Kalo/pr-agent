# Deploying PR-Agent to Heroku Without Docker

This guide explains how to switch from Docker-based deployment to native Heroku buildpack deployment, which may resolve memory and stability issues.

## Why Switch?

- **Lower memory overhead**: No Docker container overhead
- **Better resource utilization**: Direct Python process execution
- **Easier debugging**: Standard Heroku logs and metrics
- **Faster deployments**: No Docker image building required

## Prerequisites

- Heroku CLI installed
- Git repository cloned
- Existing Heroku app (or create a new one)

## Steps to Switch

### 1. Update Heroku Stack (Remove Container)

```bash
cd ~/nodejs/pr-agent

# Check current stack
heroku stack -a pr-agent-app

# Switch from container to heroku-24
heroku stack:set heroku-24 -a pr-agent-app
```

### 2. Verify Required Files

The following files should now be in your repository:
- ✅ `Procfile` - Tells Heroku how to run your app
- ✅ `.python-version` - Python version (upstream, `3.12`)
- ✅ `pyproject.toml` + `uv.lock` - dependencies; the Heroku Python buildpack installs them with uv

Do not add `runtime.txt` or `requirements.txt`: the buildpack rejects more than one package manager file.
The buildpack bundles its own uv version; upstream's `[tool.uv] required-version` (`>=0.12.10`) accepts it.
Re-check this after each upstream sync.

The buildpack runs `uv sync --locked --no-default-groups`, which installs **no extras**. Upstream moved git-provider
clients into extras (`pr-agent[github]`), so the fork lists `PyGithub` in the base `dependencies` of `pyproject.toml`.
Without it every webhook fails with "module 'github' is not installed". After each upstream sync, check with:

```bash
UV_PROJECT_ENVIRONMENT=/tmp/hk uv sync --locked --no-default-groups
/tmp/hk/bin/python -c 'import pr_agent.git_providers as g; print(g._GIT_PROVIDERS["github"])'
```

### Use each PR author's Claude subscription

This setup is for an internal, self-hosted GitHub App whose authors opt in with their own Claude subscriptions.
The Heroku Python build runs `bin/post_compile` to install a pinned, checksum-verified Claude Code binary
and the existing `codecommit` extra, which includes `boto3`.

Set these deployment config vars. Keep the existing OpenAI credentials and model configuration. The author's
Claude model is tried first, then PR-Agent uses its regular model chain.

| Config var | Example value |
| --- | --- |
| `GITHUB_APP__AUTHOR_CLAUDE_TOKENS` | `true` |
| `GITHUB_APP__AUTHOR_CLAUDE_MODEL` | `claude-opus-5-6` |
| `GITHUB_APP__PR_COMMANDS` | `["/review"]` |

The GitHub App must subscribe to Pull request events and have a configured webhook secret. The automatic
commands run when the author opens their PR, subject to the existing repository, draft, and action filters.
Other configured PR actions can use the token when the author also triggered the event. Commands the author
comments on their own PR, such as `/review`, use the same order. PR-Agent uses the configured OpenAI fallback if
a token is missing or Claude Code cannot complete the request. Reviews after a push use the same order when the
author pushed. Commands that other people comment, pushes by anyone else, and submitted-review commands use the
regular backend and its configured model chain.
The **Reviewed with** line in the review identifies the model that answered and whether it used a Claude Code setup
token or an OpenAI API key.

Claude Opus 5.6 needs Claude Code 2.1.354 or later (pinned in `bin/post_compile`). If the author's plan refuses
`claude-opus-5-6`, for example because an Enterprise admin has not turned it on, that request is tried once with
`claude-opus-5-5` on the same token and a warning is logged. Usage limits, timeouts and expired tokens skip this retry.

The ChatGPT plan review path is disabled by default. Set `GITHUB_APP__AUTHOR_CHATGPT_PLAN_MODEL` to a model
that the ChatGPT plan's Codex backend offers, such as `gpt-5.6-sol`. Public API models such as `gpt-6.1-sol` are
not available there. The setting also shows a **Connect ChatGPT** form on the token screen below.

Members create a separate Codex sign-in, so a server-side refresh does not sign out their own Codex CLI:

```bash
mkdir -p ~/.codex-pr-agent
CODEX_HOME=~/.codex-pr-agent codex login
```

They paste `~/.codex-pr-agent/auth.json` into the form. The app stores the access token, refresh token, account
ID, and expiry under `pr-agent/chatgpt-plan/<installation_id>/<user_id>` and refreshes the access token through
the Codex OAuth client before it expires. A refresh is saved only if the record is unchanged, so it never undoes a
disconnect. The runtime identity needs `secretsmanager:GetSecretValue`, `secretsmanager:PutSecretValue`,
`secretsmanager:CreateSecret`, and `secretsmanager:UpdateSecretVersionStage` on that prefix. Reviews try the author's
ChatGPT plan, then Claude Code if registered, then the regular model chain. Plan reviews use the author's own
Codex usage limits, and reviews fall back when those limits are reached. The footer identifies successful plan
reviews as **ChatGPT plan token**.

#### Review a bot's PR on its requester's tokens

An allowlisted bot that writes code for a human (for example `dbarnacle-bots-de-kalo[bot]`, through Imparity) can
have its PRs reviewed on that requester's own ChatGPT plan / Claude Code tokens. The bot puts this marker in the
PR body when it creates the PR:

```
<!-- imparity-requested-by: {"githubId":123,"login":"x","task":"<id>"} -->
```

The requester's identity is used only when the PR author is in `github_app.requester_delegating_bots` and one of these holds:
the bot itself opened the PR (event sender is the bot, and the body is the one the bot wrote), the requester named in the marker comments a command such as `/review`, or the bot pushes to the PR and GitHub's
edit history shows that only the bot ever edited the body. A bot readying a draft does not
qualify, because a human may have edited the body since it was opened; the requester comments `/review` instead.
A marker on any other PR, a body with more than one marker, a malformed marker, or a commenter other than the requester changes nothing. The requester must have registered a
token on the token screen; otherwise the regular chain runs. The footer reads **requester's ChatGPT plan token**
(or **requester's Claude Code setup token**). Bot-opened events are processed even with `ignore_bot_pr` on, but
only for allowlisted bots opening a PR that carries a marker.

| Config var | Example value |
| --- | --- |
| `GITHUB_APP__REQUESTER_DELEGATING_BOTS` | `["dbarnacle-bots-de-kalo[bot]"]` |

The default is empty (disabled). It is set in `deploy/heroku-config.env` (see Deploy to Heroku).

#### Enable the internal token screen

1. In the GitHub App settings, add `https://<app-host>/claude-token/callback` as a user authorization callback
   URL. Grant the app **Members: Read-only** organization permission and approve the updated permissions on
   the installation.
2. Give the app AWS credentials with `secretsmanager:GetSecretValue`, `secretsmanager:PutSecretValue`, and
   `secretsmanager:CreateSecret` scoped to `pr-agent/claude-code/<installation_id>/*`.
3. Configure the screen with these deployment settings.

   | Config var | Value |
   | --- | --- |
   | `GITHUB_APP__CLAUDE_TOKEN_ORG` | Your GitHub organization login |
   | `GITHUB_APP__CLAUDE_TOKEN_INSTALLATION_ID` | The organization's numeric GitHub App installation ID |
   | `GITHUB_APP__CLAUDE_TOKEN_CALLBACK_URL` | The HTTPS callback URL from step 1 |
   | `GITHUB_APP__CLAUDE_TOKEN_CLIENT_ID` | The GitHub App's Client ID |
   | `GITHUB_APP__CLAUDE_TOKEN_CLIENT_SECRET` | The GitHub App's Client secret |
   | `GITHUB_APP__CLAUDE_TOKEN_SESSION_SECRET` | A dedicated random secret, generated with `openssl rand -hex 32` |
   | `AWS_SECRETS_MANAGER__REGION_NAME` | The AWS region that stores the tokens |

Members visit `https://<app-host>/claude-token`, sign in to GitHub, and paste the token they generated with
`claude setup-token`. The app verifies active membership and stores the token under that member's numeric
GitHub ID. Members can replace or remove it from the same screen. Removing it clears the current stored value.
AWS Secrets Manager can retain older versions, so revoke the token in Claude when you want to invalidate it.

With the screen enabled, the app reads tokens only from AWS Secrets Manager for the configured installation.
Authors with existing `PR_AGENT_CLAUDE_TOKEN_<installation_id>_<user_id>` config vars need to register through
the screen. Administrators can remove those config vars after migration. Deployments without the screen can
still provision tokens using the config vars.

[Claude Code setup-token documentation](https://code.claude.com/docs/en/authentication#generate-a-long-lived-token)

### 3. Deploy to Heroku (automated, no hand pushes)

Deploys and non-secret config go through the repo. Do not run `git push heroku` or `heroku config:set` by hand.

- **Workflow**: `.github/workflows/heroku-deploy.yml`.
  It runs after `Build-and-test` succeeds on `main`, or manually through **Run workflow** (`workflow_dispatch`, deploys `main`).
  Runs share the concurrency group `heroku-deploy-pr-agent-app` and queue; a deploy in progress is never cancelled.
- **Secret**: repo secret `HEROKU_API_KEY` (a Heroku API token with deploy access to `pr-agent-app`, e.g. from
  `heroku authorizations:create`). The job fails with a clear error if it is missing.
- **Config as code**: `deploy/heroku-config.env` holds non-secret config vars (`KEY=VALUE` per line, literal values).
  The workflow applies them with the Heroku API before the release. It only sets listed keys and never unsets vars
  that are absent from the file. Secrets (tokens, keys, webhook/session secrets, AWS credentials) never go in this file
  (the apply script rejects secret-looking names); set them in Heroku directly. To change config, edit the file in a PR.
- **Order guard**: a `workflow_run` deploy is skipped when the live slug commit already contains the sha, so builds finishing out of order never roll production back.
- **After release**: the job polls the app root (`GET /`, expects `{"status": "ok"}`) and writes the deployed sha and
  release version to the job summary.

Rollback: revert the commit on `main`, or re-run the workflow after fixing the file.

### 4. Verify Deployment

```bash
# Check app status
heroku ps -a pr-agent-app

# View logs
heroku logs --tail -a pr-agent-app

# Check config vars (should be the same as before)
heroku config -a pr-agent-app
```

## Configuration

Your existing environment variables should work without changes:
- `GITHUB.APP_ID`
- `GITHUB.PRIVATE_KEY`
- `GITHUB.WEBHOOK_SECRET`
- `OPENAI.KEY`
- `CONFIG.DEPLOYMENT_TYPE=app`
- `GIT_PYTHON_REFRESH=quiet`
- `GUNICORN_WORKERS` - optional; unset lets `gunicorn_config.py` pick 2-4 workers from the dyno's CPU limit

## What Changed?

1. **Procfile**: Added to tell Heroku to run gunicorn with the GitHub app server

Upstream `gunicorn_config.py` already binds to Heroku's `PORT`.

## Troubleshooting

### If deployment fails:

1. **Check build logs**:
   ```bash
   heroku logs --tail -a pr-agent-app
   ```

2. **Verify Python version**:
   ```bash
   heroku run python --version -a pr-agent-app
   ```

3. **Check if dependencies install correctly**:
   ```bash
   heroku run 'uv pip list' -a pr-agent-app
   ```

### If app still crashes:

1. **Check memory usage**:
   ```bash
   heroku ps:exec -a pr-agent-app
   # Then run: free -h
   ```

2. **Review dyno metrics**:
   - Go to Heroku dashboard → Metrics tab
   - Check memory and CPU usage

3. **Try different worker settings**:
   ```bash
   heroku config:set GUNICORN_WORKERS=1 -a pr-agent-app
   heroku restart -a pr-agent-app
   ```

## Rollback to Docker

If you need to rollback:

```bash
heroku stack:set container -a pr-agent-app
# Then redeploy with Docker
```

## Expected Benefits

- ✅ Lower memory footprint
- ✅ Faster startup time
- ✅ Better integration with Heroku's monitoring
- ✅ Easier to debug issues
- ✅ No Docker layer overhead

## Next Steps

After successful deployment:

1. Monitor the app for stability
2. Test webhook functionality
3. Check if the ~50 second crash issue is resolved
4. Adjust dyno size if needed (may be able to downgrade from Performance-M)
