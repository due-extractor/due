# Scheduling and resources

DUE has no scheduler or server of its own (ADR-010). It registers runs with the scheduler you already have, or writes a ready-to-commit template for it. Every scheduled job simply calls `due run`.

## On one machine: cron or Task Scheduler

```console
due schedule add usgs --cron "15 6 * * *"            # every day at 06:15
due schedule add all --cron "0 * * * *" --profile prod
due schedule list
due schedule remove usgs
```

On Linux and macOS this edits your crontab; on Windows it creates a Task Scheduler task in a `\DUE\` folder. DUE only touches entries it created (between its own markers, or in its own folder). `--dry-run` shows what would be registered.

## Orchestrators and the cloud

`due schedule export` writes a file for you to commit:

| `--to` | Output |
|---|---|
| `airflow` | a DAG with one task per table, sized from measured cost (below) |
| `github-actions` | a workflow that installs this DUE version and runs it on a schedule |
| `cloud-scheduler` | a script that deploys a Google Cloud Run job running `due run` and a Cloud Scheduler trigger for it |
| `eventbridge` | an Amazon EventBridge Scheduler definition that runs `due run` as an ECS (Fargate) task; fill in the ARNs |

```console
due schedule export all --to github-actions --cron "0 2 * * *" -o .github/workflows/due.yml
```

Cron expressions for exports are in UTC.

## Memory budget

Each DUE process works within a memory budget:

```yaml
engine:
  memory: auto        # the container's memory limit if there is one, else 512 MB; or a size such as 2GB
```

DUE sizes its buffers from the budget (deduplication, the key index, Parquet row groups), moves data to disk early when memory gets tight, and stops a unit cleanly, resumable, before going over. It never just gets killed by the OS. `due run` prints the peak against the budget. Set it per environment with `DUE__ENGINE__MEMORY=2GB`.

On macOS the operating system doesn't report current memory use, so the budget is advisory there; peaks are still recorded.

## Measured cost per table

Every run records each table's peak memory, CPU time, wall time, requests and 429s, in the run summary, `due runs`, the HTML report, OpenTelemetry and the stream's history. Later runs and orchestrators use these measurements instead of guesses.

**Inside one run**, tables load in parallel as far as measured memory and CPU allow, up to `run.max_concurrency` (8 by default). A table that has never run is assumed to need a modest amount, so first runs are cautious.

**Across processes**, the shared rate limit (`rate_limit.scope: machine`, see [Reliability](reliability.md#rate-limits)) stops parallel tasks from exceeding an API's limit together.

## Airflow, sized by evidence

```console
due schedule export all --to airflow --cron "0 2 * * *" --project-path /opt/lake --due-command /opt/due/bin/due -o dags/due_lake.py
```

The DAG has one task per table, in an Airflow **pool that stands for the machine** (100 slots by default):

- Each task takes the **slots its table measured**: its share of the machine's memory or CPU, whichever is larger. A table that needs a quarter of the machine's memory takes 25 slots, so Airflow never runs more than fits.
- Each task gets a **matching DUE memory budget**, so DUE adapts within its share.
- Child streams depend on their parents.
- A last task refreshes the slot sizes after every run, so the DAG follows the tables as they grow.

The export prints the command to create the pool once. `due plan --json` gives the same numbers for any other orchestrator:

```console
due plan --json --capacity auto            # or --capacity memory=8GB,cpus=4
```

## Containers

The [DUE image](install.md#with-docker) (`ghcr.io/abhishekmanjunatha/due`) runs anywhere containers run: Kubernetes CronJobs, ECS tasks (the EventBridge export), Cloud Run jobs (the Cloud Scheduler export) or Airflow's `DockerOperator` and `KubernetesPodOperator`. Mount or bake in the project and pass secrets as environment variables. With a memory limit on the container, `engine.memory: auto` uses it, so nothing needs tuning.

Each container is its own machine as far as the shared rate limit goes. When several containers call the same API at once, give each a share of the rate, or limit them with an orchestrator pool.
