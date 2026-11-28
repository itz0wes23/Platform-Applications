# Homelab RMM

Homelab RMM is a LAN patching platform for Windows, Ubuntu, and Debian. macOS agent and inventory support are planned for a later release. Unattended macOS patching will be evaluated separately.

## Current deployment

The dashboard is running at [https://rmm.home.arpa/](https://rmm.home.arpa/). Sign-in and the Devices page were confirmed from Windows after the latest Compose update. The dashboard shows enrolled devices, agent versions, the last check-in transport, search and OS filters, and a Europe/London maintenance summary. Update scanning and scheduling are pending.

| Component | Current setup |
| --- | --- |
| Development | Windows workspace at `Z:\Git\RMM Project`. Updates have been copied over SSH. The planned longer-term workflow uses a private GitHub repository and tagged deployments. |
| RMM VM | Ubuntu 26.04 at `192.168.0.23`, with 4 vCPUs, 2 GB RAM, and a 20 GB virtual disk. Root was expanded to about 18 GB using the available LVM space. |
| Application | Python and Django for the dashboard and sign-in, Gunicorn for serving the app, and PostgreSQL 17 in Docker Compose. |
| Deployment directory | `/home/wes/RMM Project` on Ubuntu. The VM's `.env` holds deployment secrets, and a named Docker volume holds PostgreSQL data. |
| LAN access | Pi-hole points `rmm.home.arpa` to the existing Caddy LXC at `192.168.0.20`. Caddy terminates HTTPS and forwards to the VM at `192.168.0.23:8000`. A systemd socket forwards that connection to Django's loopback port. |
| Firewall | UFW denies inbound traffic by default. The intended exceptions are SSH from `192.168.0.0/24` and TCP 8000 from the Caddy LXC or the LAN subnet when direct IP access is enabled. |
| Time zone | The VM and app use `Europe/London`. Recurring patch windows will use London wall-clock time. |

## Start the dashboard

For a fresh installation, copy `.env.example` to `.env` and fill in both secrets with different randomly generated values. On Linux, use `chmod 600 .env` to restrict access. When upgrading, keep the existing `.env` and PostgreSQL volume. Set `RMM_TIME_ZONE` if the VM time zone differs from Europe/London.

```sh
docker compose up -d --build
docker compose logs web
docker compose exec web python manage.py createsuperuser
```

Wait for Gunicorn to start before creating your first account. Use your existing account after an upgrade.

For a loopback-only HTTP preview, set `RMM_PROXY_HOSTNAME=` in `.env` before starting Compose, then open an SSH tunnel from Windows and visit [the dashboard](http://localhost:8000/).

```powershell
ssh -N -L 127.0.0.1:8000:127.0.0.1:8000 wes@192.168.0.23
```

## Use the existing Caddy LXC

### On the RMM VM

Deploy the updated files into the existing project directory. Compose defaults to `rmm.home.arpa` when `RMM_PROXY_HOSTNAME` is omitted. Django uses this hostname to enable forwarded HTTPS detection and secure cookies. Set `RMM_PROXY_HOSTNAME` in `.env` to use a different hostname.

Replace `CADDY_LXC_IP` with the IPv4 address of the **existing Caddy LXC**. Remove the previous subnet-wide preview rule if it was added. Keep the SSH rule.

```sh
cd "$HOME/RMM Project"
CADDY_LXC_IP='REPLACE_WITH_CADDY_LXC_IP'
sudo ufw delete allow from 192.168.0.0/24 to 192.168.0.23 port 8000 proto tcp
sudo ufw allow from "$CADDY_LXC_IP" to 192.168.0.23 port 8000 proto tcp
sudo ufw status verbose
sudo docker compose up -d --build --remove-orphans
sudo install -m 0644 deploy/rmm-backend.socket deploy/rmm-backend.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now rmm-backend.socket
sudo systemctl status rmm-backend.socket --no-pager
```

The old subnet rule may already be absent. Stop any old foreground `socat` listener before enabling the socket. The socket accepts traffic on the VM's LAN address and forwards it to the existing Docker loopback port. If the VM IP changes, also update `ListenStream` in the socket unit and the UFW rule. By default, restrict the HTTP backend to the Caddy LXC, which sets the forwarded HTTPS header. To also use the IP from Windows, enable direct LAN access below. PostgreSQL stays on the Compose network.

### On the Caddy LXC and Pi-hole

Add this block to the existing Caddyfile on the LXC and reload Caddy.

```caddyfile
rmm.home.arpa {
    tls internal
    reverse_proxy 192.168.0.23:8000
}
```

In Pi-hole, set `rmm.home.arpa` to the **Caddy LXC IP**. Open [the RMM dashboard](https://rmm.home.arpa/) from a PC that uses Pi-hole DNS and trusts your Caddy root certificate. Verify you can sign in and reach Devices.

For troubleshooting, inspect the RMM VM with `sudo docker compose logs --tail=100 web` and `sudo journalctl -u rmm-backend.socket -u rmm-backend.service -n 50 --no-pager`.

## Optional direct LAN access

Add `RMM_HTTP_LAN_IP=192.168.0.23` to the VM's existing `.env`, then run the following from the deployment directory.

```sh
sudo docker compose up -d --build --no-deps web
sudo ufw allow from 192.168.0.0/24 to 192.168.0.23 port 8000 proto tcp
```

Open [the direct IP dashboard](http://192.168.0.23:8000/) from the LAN. The IP and [HTTPS hostname](https://rmm.home.arpa/) use separate browser sessions. The IP sends credentials and session cookies over plain HTTP. The HTTPS hostname continues to use secure cookies. To disable direct access again, remove `RMM_HTTP_LAN_IP` from `.env`, recreate the web container, and remove the subnet-wide UFW rule. Keep the Caddy-specific UFW rule. Disabling the direct IP also disables agent HTTP fallback.

## Troubleshooting notes

| Symptom | What resolved it |
| --- | --- |
| Browser returned `ERR_SSL_PROTOCOL_ERROR` for RMM while existing Caddy sites worked | Validated and reloaded the Caddy configuration on the existing LXC. |
| Caddy reached Django, but the browser showed `400 Bad Request` | The running container received an empty `RMM_PROXY_HOSTNAME`. Adding `rmm.home.arpa` and recreating the web container fixed it. Compose now defaults to that hostname when the variable is omitted. |
| Need to pause the deployment | Run `sudo docker compose stop` from the deployment directory. The named volume preserves the database and admin account. To also stop the RMM backend listener, run `sudo systemctl stop rmm-backend.socket rmm-backend.service`. |

## Roadmap

1. **Windows enrollment.** Make **Enroll device** issue a short-lived, single-use token. Enroll one test device, show hostname, OS build, agent version, and last check-in, and verify that an agent restart keeps the same device record.
2. **Inventory and patch discovery.** Gather installed apps and system details. Reuse the scan logic from the existing Windows Update scripts and use APT for Ubuntu and Debian. Show what applies, the last successful scan, and errors or stale results.
3. **Manual patching.** Add a per-device **Patch now** action with run history, per-update results, and pending reboot status.
4. **Scheduled patching.** Assign one effective policy per device or group. Use the server's London time zone for recurrence, maintenance window length, update scope, and reboot behaviour. Define how missed runs and UK clock changes are handled before enabling unattended patching.
5. **Pilot and expansion.** Complete a scheduled cycle on a Windows device, an Ubuntu VM, and a Debian VM, then test database restore. Add macOS check-in and inventory before evaluating unattended macOS updates.


## Windows agent pilot

Deploy the updated Django code and rebuild the web container so its startup applies the enrollment migration. On the Windows test VM, verify that the HTTPS dashboard opens without a certificate warning and install Python if it is missing. Include the `agent/` folder when deploying the server so the dashboard can serve the download.

Sign in to the HTTPS dashboard and select **Enroll device** to generate a ten-minute token, then select **Download Windows agent (.py)**. Run these commands from the folder containing the script.

```powershell
py .\windows_agent.py enroll
py .\windows_agent.py check-in
```

Paste the token at the first command's prompt. Refresh Devices after each command. The second command should update the existing row. The script stores its credential in `%LOCALAPPDATA%\HomelabRMM\agent.json` and uses it on later invocations. Use the HTTPS dashboard to create tokens and keep the Windows test VM on the LAN.


The dashboard sidebar shows the server release. The enrollment page labels the downloadable executable, and each enrolled device shows its reported agent version. Run `HomelabRmmAgent.exe --version` to verify the local file.

The packaged agent tries its configured HTTPS hostname first. If the connection fails or the proxy returns 502, 503, or 504, it retries enrollment or check-in at `http://192.168.0.23:8000`. The RMM VM needs direct LAN access enabled for fallback to work. An invalid token or credential is returned to the user without a transport retry. HTTP transmits enrollment tokens and device credentials in plaintext.


## Install or upgrade the Windows service

From **Enroll device**, select **Download Windows installer (.exe)**. Double-click the downloaded installer on the test VM within 10 minutes and approve the administrator prompt. Each download carries one enrollment token. Keep the file private and delete it after setup. An existing service or pilot identity is reused during upgrades. The generic executable and manual tokens are available under **Other installation options**.

The agent uses the Windows certificate trust store for HTTPS. If validation or connectivity fails, it tries the configured LAN IP over HTTP. Setup does not install a certificate.

To verify the running service and the downloaded version, open PowerShell in Downloads and run:

```powershell
.\HomelabRmmAgentSetup.exe --version
Get-Service HomelabRmmAgent
```

The service checks in immediately after startup and every 60 seconds after a successful check-in. When both transports fail, retry intervals increase up to five minutes. After upgrading, reboot the test VM and check **Last seen** from another PC before signing in. The same device row should show the new agent version. If check-ins stop, inspect the Application log in Event Viewer.


## Windows asset inventory

Upgrade the server and the agent to v0.2.6. The web container applies migration `devices.0004_device_inventory` on startup. Double-click the current installer on an enrolled VM to upgrade the service while keeping the device identity. Click the hostname on **Devices** to see the last successful scan.

The read-only PowerShell collector reports Windows edition and build, system model, BIOS and motherboard, CPU, memory, fixed-drive capacity and free space, machine-wide installed apps, and visible printers. The service collects inventory on startup and daily thereafter, with a five-minute retry after a failure. The existing heartbeat continues independently. The dashboard retains the last successful scan.

Windows lifecycle dates, temperature alerts, and patch discovery are separate milestones.

## Windows patch discovery

Upgrade the dashboard and Windows agent to v0.2.10. The server applies migration `devices.0005_device_patch_discovery` if it is pending. Setup registers **Homelab RMM Patch Discovery**, a Windows scheduled task that runs the read-only scan as SYSTEM at installation, at boot, and daily, with up to three 15-minute retries after failure. The LocalService agent uploads the latest result independently of inventory and check-in.

The search uses the device's configured Windows Update source and reports applicable, visible software updates. Drivers and update installation are outside this release. Click the device name to see update titles, KB references, categories, severity, and the last successful scan. A successful empty scan is displayed as **No updates available**. Failed scans preserve the last successful results. A successful scan is considered stale after 36 hours.

Run `HomelabRmmAgent.exe patch-scan` from the Windows account that enrolled the pilot to run and upload a scan manually. For comparison, run the bundled `agent/windows/patching/windows_patch_scan.ps1` on the same device. To trigger discovery manually on an installed device, run `Start-ScheduledTask -TaskName 'Homelab RMM Patch Discovery'` from elevated PowerShell. Check the task result with `Get-ScheduledTaskInfo` if a scan fails.


## Update the Windows agent from the dashboard

Deploy the dashboard, agent folder, and requirements. The web container applies migration `devices.0006_agent_update`. Install the v0.2.13 bootstrap on one already enrolled Windows test VM. It adds the **Homelab RMM Agent Updater** scheduled task and preserves the existing identity.

The existing service still checks in every minute. The updater polls about once a minute. It tries HTTPS first, then the configured direct LAN HTTP endpoint if HTTPS is unavailable. Open the device through the HTTPS dashboard and select **Update agent** in **Agent software**. The signed test release is v0.2.14. The task downloads the queued release, checks the pinned Ed25519 signature and package digest, replaces the service executable, and waits for the new version to check in. It restores the previous build if the service fails to start or confirm the update. The installer is needed again if the separate updater itself changes.

The updater runs as SYSTEM. It uses Windows machine certificate trust for HTTPS. If HTTPS is unavailable, update polling, downloads, and results can use `http://192.168.0.23:8000` when direct LAN access is enabled. HTTP carries the device credential in plaintext. Signed manifest and digest checks apply to both transports. Queue updates from the HTTPS dashboard. Older HTTPS-only updaters need the v0.2.13 installer once to add the fallback.

The private release key is DPAPI-protected on the build PC at `%LOCALAPPDATA%\HomelabRMMBuild\release-signing.dpapi`. Keep it outside Git, the shared folder, and the RMM VM. The application and installer contain only the pinned public key. Signing future releases requires the same Windows account on the build PC. Publish one release at a time. A queued job for a superseded release can be replaced by selecting **Update agent** again. Let any active installation finish before publishing another release.

To reproduce these builds with PyInstaller, pywin32, and cryptography installed in the build environment:

```powershell
py .\agent\windows\updater\build_windows_release.py --key "$env:LOCALAPPDATA\HomelabRMMBuild\release-signing.dpapi" --release-version 0.2.14
```


## Device tabs and patch details

Dashboard and installer v0.2.15 add **Overview**, **Asset**, and **Patches** to each device. Deploy the Django update first so it can apply migration `devices.0007_device_patch_details`. Double-click the v0.2.15 installer once on an existing VM to refresh the privileged PowerShell collector and updater while preserving the device identity. The v0.2.14 updater only replaces the main executable, so use the installer for this upgrade. Future signed upgrades from the v0.2.15 updater refresh the collector as well.

The Patches tab shows applicable software updates and updates Windows reports as installed. A successful Windows Update history event supplies the installation time when available. The dashboard shows **Date unavailable** when Windows reports an update as installed without a matching event. For reboot status, the scanner checks the Windows Update API, Component Based Servicing, and the Windows Update registry key. Any positive signal shows **Reboot required**. Missing checks can produce **Reboot status unavailable**.


## Request patch discovery on demand

Dashboard and agent v0.2.16 add **Scan now** to a Windows device's **Patches** tab. The web container applies migration `devices.0008_patch_scan_job`. Agents with the v0.2.15 updater can install the signed v0.2.16 release from **Overview**. For devices with an older updater, use the v0.2.16 installer once to register the updated task permissions.

The request stays queued until the agent checks in and the scheduled discovery task is available. The LocalService agent can start that fixed read-only SYSTEM task and sends the new scan result back over its normal connection. Refresh the page to see **Queued**, **Running**, **Succeeded**, or **Failed**. Existing scan results stay visible while a new scan runs.

If a v0.2.16 device remains queued and the task has no LocalService entry in its security descriptor, use the v0.2.17 installer. Setup now applies the read and run permission explicitly and verifies the descriptor. The pending scan can be picked up after the service restarts.


Agent v0.2.18 moves on-demand scan polling to the **Homelab RMM Scan Requests** task. It runs as SYSTEM once a minute and launches the fixed discovery task when a request is waiting. The LocalService agent still checks in and uploads the result. Remote upgrades through the v0.2.15 or later updater register the new task. If an older updater is still installed, run the v0.2.18 installer once.


Dashboard and agent v0.2.19 use the automatic **Homelab RMM Scan Dispatcher** Windows service for on-demand scans. It verifies the fixed discovery task is enabled and polls immediately, then every minute. Setup disables the earlier Scan Requests scheduled task after the dispatcher service starts. The dashboard enables **Scan now** after a dispatcher check-in and shows its last check-in if it becomes unavailable. Previously queued scans remain available for the dispatcher when it reconnects.

Deploy migration `devices.0009_device_patch_dispatcher` with the dashboard. On a device with a v0.2.15 or later updater, apply the signed v0.2.19 release from **Overview**. If the device shows v0.2.19 and the dispatcher service is missing, its older updater needs a one-time v0.2.19 installer run to register it. Use `Get-Service HomelabRmmScanDispatcher` to check the service without triggering a scan.


## Install selected Windows patches

Dashboard and agent v0.2.20 add **Patch now**. Deploy migration `devices.0010_patch_install_job` and upgrade a Windows test VM. The signed agent update refreshes the dispatcher and registers **Homelab RMM Patch Installation** through the existing privileged setup hook. A device that still has a legacy updater may need the v0.2.20 installer once.

Open a recent successful scan, tick up to 20 available patches, select **Patch now**, and confirm the device and selection. The Windows task rechecks each update ID and revision, then downloads and installs the selected updates using the configured Windows Update source. It records each result, requests a follow-up scan, and reports when Windows needs a restart. Restart the device manually when ready. The Patches tab shows the latest installation job and its results.

## Windows agent folders

The Windows source lives under `agent/windows/`, grouped by core agent, services,
patching, and updater. On Windows, setup installs into `%ProgramFiles%\Homelab RMM`
and groups the components into `agent`, `patching`, `updater`, and `watchdog`.
The existing `identity` folder stays in place to preserve enrollment and patch state.

On an existing device with a flat install, run the current Windows installer as
administrator to switch the service and task paths. Setup archives old flat files
under `legacy` after switching the paths. A dashboard upgrade on a flat install
keeps the existing layout so older updater binaries can still find the agent.
