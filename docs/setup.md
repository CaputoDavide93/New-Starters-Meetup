# Setup

This project is self-hosted: nothing is running for you, so you deploy your own
copy. This walks through a first deployment. Steps 1 and 2 were run in this repository's
checks; steps 3 to 6 need your own AWS, Slack, Azure AD and Google accounts and are
unverified here. There are no screenshots because the product has no interface
beyond a Slack modal.

## 1. Build the packages

You need Python 3.13, `pip` and `zip`, plus network access.

```bash
git clone https://github.com/CaputoDavide93/New-Starters-Meetup.git
cd New-Starters-Meetup
./scripts/build.sh
```

The script installs the hash-pinned `requirements.txt` for Python 3.13 on ARM64
into `build/layer/`, copies `src/common/*.py` into the layer as the `intro_common`
package, and writes `dist/ui-lambda.zip`, `dist/worker-lambda.zip` and
`dist/layer-python313-arm64.zip`.

## 2. Check the code

```bash
make venv
make check
```

## 3. Store the configuration

All application config is one JSON secret in AWS Secrets Manager. Both Lambdas
read it once at cold start. The region is taken from the `CONFIG_SECRET` ARN, so
the secret can live in any region. If you set a plain secret name instead of an
ARN, the Lambda's own region is used (`eu-west-1` when that is unset).

| Key | Required | Description |
|-----|:--------:|-------------|
| `slack_bot_token` | yes | Slack bot token (`xoxb-...`) |
| `slack_signing_secret` | yes | Slack app signing secret |
| `slack_trigger_channel_id` | yes | Fallback channel for status messages (the older key `slack_trigger_channel` is still read) |
| `allowed_email_domains` | yes in practice | Comma-separated domains that may be booked, such as `example.com,example.org`. The built-in default is the placeholder `example.com` |
| `azure_tenant_id`, `azure_client_id`, `azure_client_secret` | yes | Azure AD app that reads the coffee-intro group |
| `azure_group_id` | yes | Azure AD group holding coffee-intro partners |
| `buddy_azure_tenant_id`, `buddy_azure_client_id`, `buddy_azure_client_secret` | no | Buddy-intro override; falls back to the coffee values |
| `buddy_azure_group_id` | yes | Azure AD group holding buddy-intro partners |
| `google_service_account_key` | yes | Service-account key as a JSON string |
| `google_delegated_user` | yes | Workspace user the service account impersonates |
| `google_calendar_id` | yes | Calendar the events are created on |
| `dynamodb_table_name` | yes | Partner table for coffee intros |
| `buddy_dynamodb_table_name` | yes | Partner table for buddy intros |
| `meeting_title_template`, `meeting_description_template` | no | Coffee event title and description |
| `buddy_meeting_title_template`, `buddy_meeting_description_template` | no | Buddy event title and description |

Templates take `{person1}` and `{person2}` (display names) and `{email1}` and
`{email2}`. An unknown placeholder falls back to a plain default title.

## 4. Create the tables and the Lambdas

Create two DynamoDB tables (the names are the values of `dynamodb_table_name` and
`buddy_dynamodb_table_name`) with a string partition key named `email`.

Publish the layer and create the functions with your usual tooling, then upload the
code:

```bash
aws lambda publish-layer-version \
  --layer-name newstarters-deps \
  --compatible-runtimes python3.13 \
  --compatible-architectures arm64 \
  --zip-file fileb://dist/layer-python313-arm64.zip

aws lambda update-function-code --function-name intro-ui-lambda \
  --zip-file fileb://dist/ui-lambda.zip
aws lambda update-function-code --function-name intro-worker-lambda \
  --zip-file fileb://dist/worker-lambda.zip
```

Settings for both functions: runtime Python 3.13, architecture arm64, the layer
attached. Handlers are `ui_entry.lambda_handler` and `worker_entry.lambda_handler`.
Set `CONFIG_SECRET` on both and `WORKER_FUNCTION_NAME` on the UI function. Give the
worker the 15-minute maximum timeout; it posts a warning at 14 minutes and stops at
14.5 minutes, checked before every email, meeting, partner and day it tries. When
it stops it posts a partial summary.

Turn off asynchronous retries on the worker. By default Lambda retries a failed
asynchronous invoke twice, and a retry after a timeout would book the same
meetings again, send duplicate invites and post the same Slack message twice.
This repository holds no infrastructure code, so the setting is yours to apply.
With the CLI:

```bash
aws lambda put-function-event-invoke-config \
  --function-name intro-worker-lambda \
  --maximum-retry-attempts 0
```

If you manage the function with Terraform, the equivalent is an
`aws_lambda_function_event_invoke_config` with `maximum_retry_attempts = 0`. This
is a sketch that assumes your worker function is the resource
`aws_lambda_function.worker`:

```hcl
resource "aws_lambda_function_event_invoke_config" "worker" {
  function_name          = aws_lambda_function.worker.function_name
  maximum_retry_attempts = 0
}
```

Optional access control, set on the UI function: `ALLOWED_SLACK_USER_IDS` and
`ALLOWED_SLACK_CHANNEL_IDS`, each a comma-separated list of Slack IDs. When a list
is set, only those users, or only those channels, may open the modal or submit it.
When both are unset, anyone in the Slack workspace who can run `/newintro` can send
invites from the organisation calendar to any address on `allowed_email_domains`,
so set at least one of them unless the workspace is fully trusted.

IAM permissions the code uses:

| Role | Actions |
|------|---------|
| Both | `secretsmanager:GetSecretValue` on the config secret |
| UI | `lambda:InvokeFunction` on the worker |
| Worker | `dynamodb:GetItem`, `BatchGetItem`, `PutItem`, `UpdateItem`, `DeleteItem`, `Scan` on both tables |

## 5. Create the Slack app

1. Create a Slack app and copy its signing secret into the config secret.
2. Add a slash command `/newintro` and set its request URL to the UI Lambda's URL.
3. Add the bot token scopes `commands` and `chat:write`, install the app, and copy the bot token into the config secret.
4. Invite the bot to any channel where you will run the command.

## 6. Try it with a dry run, then run it

A dry run does everything except the changes. The worker refreshes the partner
list from Azure AD, reads the calendars, picks partners and slots, and posts a
`Would book ...` line per meeting. It creates no calendar event, sends no invite,
leaves the intro counts alone and deletes nobody. Check the output, then book for
real.

Start one without Slack by invoking the worker directly (use a channel ID the bot
is in and addresses on an allowed domain):

```bash
aws lambda invoke --function-name intro-worker-lambda \
  --invocation-type Event --cli-binary-format raw-in-base64-out \
  --payload '{"mode":"coffee","channel":"C0XXXXXXXXX","emails":"jane.doe@example.com","start":"2026-01-05","count":1,"dry_run":true}' \
  /dev/stdout
```

`mode` is `coffee` or `buddy`, `start` is `YYYY-MM-DD`, and the results appear in
the channel. To make every run a dry run, set `DRY_RUN=1` on the worker function
and remove it when you are ready; `/newintro` itself still says `Booking Coffee...`
first, and the worker follows with a line that says it is a dry run.

If the worker reports `Missing or empty keys in the config secret`, add the keys it
names; see step 3.

For a real booking, run `/newintro` in Slack, choose Coffee or Buddy, enter one test
address on an allowed domain, pick a start date and set meetings per person to 1.
The channel shows `Booking Coffee...`, a line per booked meeting and a final summary.

If nothing happens, see [Troubleshooting](troubleshooting.md).
