# Running FirstResponder on AWS ECS (Fargate)

One-time setup for `.github/workflows/deploy-ecs.yml`. Do it once for staging
and once for production (separate clusters or services, task families,
secrets, Slack apps and databases).

1. **Database.** Create an RDS for PostgreSQL instance (or Aurora PostgreSQL)
   in private subnets. Store the URL in Secrets Manager as `DATABASE_URL`:
   `postgresql+psycopg://firstresponder:<password>@<endpoint>:5432/firstresponder`.
   Migrations run on their own at start-up.
2. **Secrets.** One Secrets Manager secret per environment (for example
   `firstresponder/production`) holding `SLACK_BOT_TOKEN`, `SLACK_APP_TOKEN`,
   `DATABASE_URL`, and any variable your settings name (`secret_env`,
   `routing_key_env`, `token_env`, `client_secret_env`, `ANTHROPIC_API_KEY`).
   The task execution role needs `secretsmanager:GetSecretValue` on it.
3. **ECR.** Create the repository named in `ECR_REPOSITORY` (for example
   `firstresponder`), with tag immutability on and a lifecycle rule that
   keeps the last 50 `config-*` images.
4. **Task definition.** Register [`task-definition.json`](task-definition.json)
   once, with your account, region, roles and secret ARNs. The pipeline then
   only replaces the image. Settings in `firstresponder.yaml` for a container:
   `api.host: 0.0.0.0` if the web UI or API is on, and leave `audit.file`
   unset (the audit log is kept in the database; CloudWatch has stdout).
   The health check needs the web UI or API on; remove it otherwise.
5. **Service.** Exactly one task, never two at once (two would both answer
   every Slack event):
   ```
   aws ecs create-service --cluster firstresponder --service-name firstresponder-production \
     --task-definition firstresponder-production --desired-count 1 --launch-type FARGATE \
     --deployment-configuration "minimumHealthyPercent=0,maximumPercent=100,deploymentCircuitBreaker={enable=true,rollback=true}" \
     --network-configuration "awsvpcConfiguration={subnets=[subnet-...],securityGroups=[sg-...],assignPublicIp=DISABLED}"
   ```
   Slack uses Socket Mode, so the task needs outbound internet (a NAT
   gateway) and no inbound access. Put an internal ALB with TLS in front of
   port 8080 only if you use the web UI or API.
6. **GitHub OIDC.** Add the identity provider `token.actions.githubusercontent.com`
   (audience `sts.amazonaws.com`) to the account, and create the deploy role
   from [`github-deploy-role.json`](github-deploy-role.json).
7. **GitHub.** Create the environments `build`, `staging` and `production`
   (production with required reviewers), and set the variables listed at the
   top of `deploy-ecs.yml`. Delete `deploy.yml` (the SSH deploy) if you use this one.

**Rolling back.** Re-run the deploy workflow for an earlier commit
(`workflow_dispatch` on that commit), or revert the change in git and merge.
A task that fails to start is rolled back by the circuit breaker on its own,
and the deploy job fails.

**What a deploy affects.** With one task and `minimumHealthyPercent=0`, ECS
stops the old task before starting the new one: about a minute without the
bot. Slash commands typed in that window fail and can be run again; the
database keeps everything else.
