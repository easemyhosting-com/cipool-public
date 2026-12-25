# Add a macOS worker

For a machine keeper who wants to lend a Mac. Jobs on it still run in Linux containers: the bootstrap creates a
hidden `cipool` user with its own colima VM, separate from yours, and the controller starts runners in that VM
over SSH. Jobs that need macOS itself stay on GitHub-hosted runners. Prefer [Linux workers](linux-worker.md): the
VM uses memory and disk all the time.

> **Verified on.** Checked against code. The macOS bootstrap script has been rendered and syntax-checked only. It
> has never been run on a real Mac, so no macOS worker has passed the connection check.

## Before you start

- A Mac with Homebrew `colima` and `docker` (`brew install colima docker`).
- **Remote Login** turned on in System Settings → General → Sharing. The script warns if port 22 looks closed.
- Enough memory and disk for a second VM. The defaults are 2 CPUs, 4 GiB of memory and a 40 GiB disk.
- A running controller with its SSH key.

## Steps

1. **Get the script** from **Workers → Add worker → Prepare the worker** with macOS selected, or with
   `cipool worker bootstrap --os macos`. If the controller is not on a tailnet, set **Key usable
   from** and select **Update script** before you copy it. Save it on the worker as `cipool-worker.sh`.

2. **Run it** with `sudo`. To change the VM's size, set the variables first:

   ```sh
   sudo CIPOOL_WORKER_CPUS=4 CIPOOL_WORKER_MEMORY_GIB=8 CIPOOL_WORKER_DISK_GIB=60 sh cipool-worker.sh
   ```

   It creates the hidden `cipool` user, installs the controller's key with `restrict`, and adds a launchd job that
   starts the user's colima VM at boot. The first start downloads an image. It ends with "OK: cipool can run docker
   in its own VM." and the host key fingerprints.

3. **Pin the host key and register** exactly as for Linux
   ([steps 3 and 4](linux-worker.md#steps)). Choose the **opportunistic** class for a Mac that sleeps: it is used
   last, and only while it is online.

## Verify

- **Register and check** passes SSH reachability, login and Docker access.
- `cipool machines` lists the worker with its slots and its OS.

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| "Install colima and docker: brew install colima docker" | Neither was found in `/opt/homebrew/bin` or `/usr/local/bin`. Install them with Homebrew. |
| "WARNING: Remote Login looks off." | Turn on Remote Login in System Settings → General → Sharing. |
| "WARNING: Docker is not up yet." | The VM did not start within the wait. Read `/Library/Logs/cipool-worker-colima.log`. |
| Jobs stop when the lid closes | The Mac slept. Use the opportunistic class so other workers take jobs first; the dispatcher skips the Mac while it is offline. |
| The check says the SSH login failed | See the [Linux troubleshooting](linux-worker.md#troubleshooting); the causes are the same. |
