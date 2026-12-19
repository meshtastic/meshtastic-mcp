# Long-running work: jobs and tasks

An MCP client usually gives up on a call after about 60 seconds. A PlatformIO build or a serial upload takes minutes, so this server runs that work as a job and gives you a `job_id` to follow it.

## Jobs

A job runs in the server process and keeps a log under the data dir. Its id is good until the server restarts; jobs are not saved. Under `meshtastic-mcp serve` every client shares one job registry.

| Start | Follow | Stop |
| --- | --- | --- |
| `build_firmware(background=True)` | `poll_firmware_job(kind="build", job_id=...)` | cancel the `build_firmware` task (below) |
| `flash_firmware(background=True)` | `poll_firmware_job(kind="flash", job_id=...)` | cannot be stopped mid-write |
| `start_vanity_grind` | `preview_vanity_identity(job_id=...)` | `stop_vanity_grind` |
| `start_ble_sniff` | `get_ble_sniffer_status(job_id=...)` | `stop_ble_sniff` |
| `start_display_drive` | `poll_display_drive` | |
| `start_screenshot_set` | `poll_screenshot_set` | |

Poll every few seconds until `status` is `done` or `failed`. A poll returns the exit code, the artifacts and the tail of the log.

## Tools that wait for their own job

`build_firmware`, `flash_firmware` (`mode="pio"|"erase"|"update"`), and `flash_hardware_image(backend="nrf52_uf2", ...)` start a job and wait for it in the same call. Their result carries the `job_id`, and a failure is a tool error with the tail of the output.

Before it waits, each flash tool logs a line to the client naming its job, for example `flashes job 3f2a... started for heltec-v3; ... poll_firmware_job(kind='flash', job_id='3f2a...') follows it`. A flash cannot be canceled, so if the call times out or is canceled, that id is how you follow the write to the end. `build_firmware`'s job is the same one `background=True` would make, so `poll_firmware_job(kind="build", job_id=<job_id>)` reads it.

## Progress

While they wait, these tools send MCP progress notifications to a client that asked for them with a progress token. The hardware flashing tools (`run_vendor_tool`, `flash_hardware_image`, `erase_hardware_flash`) send them while they run.

- esptool's write counts bytes over the images esptool has named a flash range for, so the total grows when the next image starts.
- picotool's bar counts percent.
- adafruit-nrfutil prints no total, so its notifications count DFU packets.
- A UF2 copy counts bytes copied. The drive receives them during the sync that follows, and the message says so.
- A compile has nothing to count, so its notifications carry the last line of output and no total.

A caller gets at most one notification a second however fast a build prints, and the progress value only grows. In a background task the same updates show as the task's status message. A client that sends no progress token gets no notifications and the same result.

## MCP background tasks

Install the `[tasks]` extra to let those five tools run as MCP background tasks:

```bash
uv tool install 'meshtastic-mcp[tasks]'
```

A client that supports tasks gets a task handle back at once and collects the result later. Other clients, and servers without the extra, run the tools inline: the call blocks until the job ends, so for those prefer `build_firmware(..., background=True)` and `flash_firmware(..., background=True)` with `poll_firmware_job`.

Canceling a `build_firmware` task stops the build and its whole process group. Canceling a flash task leaves the write running; follow it with `poll_firmware_job(kind="flash", job_id=...)`. An inline `build_firmware` that a client abandons on a timeout keeps building, and only an explicit task cancel stops it. A build that runs past its 15 minute limit is killed with every process it started.

A gated tool inside a task still asks for confirmation; see [confirmations.md](confirmations.md).

## Choosing

- The client runs tasks: call `build_firmware` or `flash_firmware` and wait for the task.
- It does not: call `build_firmware(..., background=True)` or `flash_firmware(..., background=True)`, then poll with `poll_firmware_job`.
- A call failed or was canceled after it started a job: find the job id in the log line or the result, and poll it with `poll_firmware_job`.
