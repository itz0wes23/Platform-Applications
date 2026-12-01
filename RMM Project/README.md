# Homelab RMM

Homelab RMM is a LAN patching platform for Windows, Ubuntu, and Debian. macOS agent and inventory support are planned for a later release. Unattended macOS patching will be evaluated separately.

## Current deployment

The pilot dashboard is available at [https://rmm.home.arpa/](https://rmm.home.arpa/). It supports Windows inventory, individual and bulk patch scans, per-device patch installs, signed agent updates, and per-device reboots. Patch scheduling is pending.

| Component | Current setup |
| --- | --- |
| Development | Windows workspace at `Z:\Git\Scripts\Platform-Applications\RMM Project`. Updates are copied over SSH. The planned longer-term workflow uses a private GitHub repository and tagged deployments. |
| RMM VM | Ubuntu 26.04 at `192.168.0.23`, with 4 vCPUs, 2 GB RAM, and a 20 GB virtual disk. Root was expanded to about 18 GB using the available LVM space. |
| Application | Python and Django for the dashboard and sign-in, Gunicorn for serving the app, and PostgreSQL 17 in Docker Compose. |
| Deployment directory | `/home/wes/RMM Project` on Ubuntu. The VM's `.env` holds deployment secrets, and a named Docker volume holds PostgreSQL data. |
| LAN access | Pi-hole points `rmm.home.arpa` to the existing Caddy LXC at `192.168.0.20`. Caddy terminates HTTPS and forwards to the VM at `192.168.0.23:8000`. A systemd socket forwards that connection to Django's loopback port. |
| Firewall | UFW denies inbound traffic by default. The intended exceptions are SSH from `192.168.0.0/24` and TCP 8000 from the Caddy LXC or the LAN subnet when direct IP access is enabled. |
| Time zone | The VM and app use `Europe/London`. Recurring patch windows will use London wall-clock time. |

## Start the dashboard

### HTTP-only pilot on a separate VM

Use the v0.2.33 dashboard and Windows agent together. On an Ubuntu VM with Docker and the Compose plugin, unpack the project into `/opt/rmm` and run the setup wizard as the deployment user.

```sh
cd /opt/rmm
bash deploy/setup-lan.sh
```

The wizard prompts for a LAN address already assigned to the VM, generates deployment secrets, starts the stack, and asks you to create a dashboard admin. Give the VM a stable address with a DHCP reservation or static configuration before enrolling Windows agents.

From a PC on that LAN, open the HTTP address shown by the wizard, sign in, and use **Enroll device → Download Windows installer (.exe)**. The installer uses the same server address you opened in the browser. Each VM has its own database and account. Keep this pilot on the private LAN and leave router port forwarding disabled.

### Existing deployments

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

### Customer and site enrollment with v0.2.35

In **Customers**, create a customer and add sites on its page. To enroll a Windows device from that page, select a site if known and download the customer installer. The download embeds a single-use token for that customer and site. It expires after ten minutes.

The generic installer under **Enroll device** prompts for a token. Generate one from the intended customer's page and choose a site if known. Both approaches use the dashboard address where you downloaded the installer. Unused tokens from before customer enrollment was introduced must be replaced.

Existing devices appear unassigned. Open a device's **Overview → Customer and site** to move it between customers and sites without reinstalling the agent.

### Scheduled Windows patching with v0.2.34

Deploy the dashboard with migration `devices.0014_scheduled_patching` and publish the signed v0.2.34 agent. In **Patch policy**, select Windows devices and set days and local times for scans, installs, patch reboots, or unconditional reboots. Times use the deployment's `RMM_TIME_ZONE`. Allow time between installs and reboots. Installs process up to 20 eligible updates per occurrence. Use **Run history** for outcomes, missing and installed patch snapshots, and original execution times.

Agents keep the last saved policy and queue reports on disk during an outage. Removing a device from a policy takes effect after the device reconnects and saves the change. A scheduled occurrence can start up to 15 minutes after its configured time, including after a short downtime. Older missed occurrences are not replayed. Each operation runs at most once per local date. The agent's existing boot and daily scan task can also refresh the dashboard.

Patch reboots use the current boot's pending restart marker from a patch installation performed by the RMM agent. An unconditional reboot can run with no marker. Both use an unattended restart, and both skip an active Windows Update operation. A reboot is reported as completed after the agent starts on the next boot.

To build the agent, install `tzdata` alongside PyInstaller, pywin32, and cryptography in the Windows build environment.

### Dashboard restarts

Deploy the dashboard with migration `devices.0013_rebootjob` and publish the current signed agent release. Open a Windows device on the HTTPS dashboard and update it under **Agent software**. After the update, go to **Overview → Reboot status**, select a mode, and confirm the request.

Force restarts immediately after the agent accepts the request. Polite Forced allows deferrals of half the remaining time until the two-hour deadline. Polite gives the signed-in user the option to decline. From v0.2.32, agents can claim requests through the configured LAN HTTP fallback when HTTPS is unavailable. A request expires after five minutes if the device has not picked it up. If a patch or agent update task is active when the restart would run, the dashboard shows the device as busy.

The dashboard reports when the agent issues the restart command. Confirm the restart from the device's next check-in and uptime. A restart request that was already claimed is interrupted if the dispatcher service stops during the prompt.

### Windows agent v0.2.29

Agent check-in and inventory errors, patch scan uploads, patch installation outcomes, and agent update transitions are recorded in **Event Viewer → Windows Logs → Application**. Install and update entries include the dashboard job ID.

Run the v0.2.29 executable from an elevated PowerShell on a pilot device. Save open work before trying a restart.

```powershell
.\HomelabRmmAgent.exe reboot --mode polite
.\HomelabRmmAgent.exe reboot --mode polite-forced
.\HomelabRmmAgent.exe reboot --mode force
```

Polite asks the user at the Windows console and permits a decline. Polite forced starts a two-hour countdown when the command runs and offers deferrals of half the remaining time. Force restarts immediately. The polite-forced command must stay running until the user accepts or the deadline is reached. These commands run locally on the device.

To remove the installation, run `.\HomelabRmmAgent.exe uninstall` from a copy of the v0.2.29 executable outside the agent installation directory. Wait for Windows Update or the agent updater to finish first. Uninstall removes the agent services, tasks, installation directory, and the pilot enrollment file for the account running the command. The dashboard device record and Windows Application event history remain available.

### Enrollment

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
py .\agent\windows\updater\build_windows_release.py --key "$env:LOCALAPPDATA\HomelabRMMBuild\release-signing.dpapi" --release-version 0.2.32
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

## Patch profiles and assignments

- `PatchProfile` stores a named policy, enablement, archival, applicability and versioned settings. Schema 1 uses the existing Windows payload. It supports the existing scan, installation, patch-related reboot and independent scheduled reboot actions, using a time zone and weekday/time slots. Update selection stays on the existing security or all offered software rule.
- `PatchAssignment` stores a profile selection or a deliberate disable for a device, site, customer or the system. A missing row means inherit. Within the same site, customer or system, a matching server, workstation or laptop rule takes precedence over the rule for all classes. Devices with no class recorded use the all-classes rule. Phase 1 stores the classification but does not infer it from inventory or provide a new class editor.
- `DevicePatchConfiguration` stores the last issued effective source, payload and delivery version. Management views and previews use the same live resolver as agent delivery, so they can show a new assignment before an agent has polled.
- `PatchAuditEvent` records management changes with the actor, timestamp, target and before-and-after values. Existing scan, job and run records are preserved.

The nearest explicit decision wins in the order **device → site → customer → system**. Explicitly disabling patch management stops resolution. Assigning a disabled, archived or incompatible profile also stops resolution and sends an empty configuration. A profile can be deleted only after every reference has been explicitly removed or replaced. An intentional override removal can restore parent scheduling, and requires confirmation when it enables unattended installation or reboot.

The **Patch Profiles** page is the entry point for profile settings and assignments. Create, edit, duplicate or archive shared profiles in **All Customers**. Customer and site scopes show relevant profiles and let administrators change rules within the selected scope. A duplicate starts without assignments. Archiving keeps assignment references and stops their scheduled configuration from being offered on future check-ins. Each assignment change is previewed and audited using the shared services in `devices/patch_profile_changes.py`.

On a Windows device, open **Schedules → Manage assignment** to set its device class, assign a profile directly, explicitly disable patching or restore inheritance. Class changes use the same impact confirmation as assignments. The fleet **Patch Schedules** page shows the configuration source, next estimated windows, last observed activity, and whether the current configuration is awaiting delivery or acknowledged. Estimates use the configured profile time zone and the legacy weekday/time schedule. The fleet and device pages cannot see which local schedule slots were already consumed by the agent.

The original singleton editor URL remains available for operators using an existing bookmark. It edits only the legacy profile and its direct Windows assignments. Removing a legacy selection records an explicit disable if an inherited profile would otherwise take over.

### Agent configuration versions

The Windows agent uses its existing authenticated patch-policy endpoint. It receives the resolved schema 1 payload and a per-device integer version. The server locks the device row before resolving or creating its delivery state, including on first contact. A changed source, profile identity, decision or payload advances the version. Unchanged check-ins reuse the version. If the agent reports a version above the server's current version, the server issues a higher version so the existing agent can accept the intended configuration. The signed 32-bit version limit is part of the legacy protocol.

An assigned configuration is the resolver's current result. A delivered version records that the server issued it in a response. Acknowledgement is recorded when subsequent check-in reports that issued version as saved. Confirmed application requires an explicit signal from the agent and remains unknown for the current agent protocol. The agent runs its last saved schedule while disconnected. When it reconnects, an empty configuration cancels the old service-driven schedule once saved. This leaves the existing Windows discovery and manual job tasks available.

### Deploy Phase 1

1. Record the current application revision or image and take a verified PostgreSQL backup, for example with `docker compose exec -T db pg_dump -U rmm -d rmm -Fc -f /tmp/rmm-before-patch-profiles.dump`. Copy the dump out of the database container to the backup destination before deploying. Record the legacy policy payload and device memberships for the rollout comparison.
2. Rehearse the upgrade on a restored copy of the database. Migrations `devices.0016_patch_profile_architecture` and `devices.0017_migrate_legacy_patch_policy` create the schema and copy the singleton into **Legacy Windows Patch Policy**. The data migration copies the scheduled settings verbatim and creates direct assignments only for the existing policy's selected devices. It seeds version state for Windows devices without creating a system default. The old singleton and memberships remain available for rollback.
3. Stop all old web writers and deploy with `docker compose stop web` followed by `docker compose up -d --build web`. The Compose startup command applies the migrations. Check `docker compose logs web` for migration and server startup success. Keep the database volume in place.
4. Verify an assigned Windows pilot receives its existing scan, install and reboot configuration. Verify a previously excluded pilot receives an empty configuration, and compare acknowledgement on their next check-ins. Check the existing scan, install and history views. Include an offline pilot and check its state after reconnecting. No Windows agent upgrade is required.

### Roll back Phase 1

1. Stop all web workers and take a fresh database backup to retain profile-era changes, audits and delivery versions. Keep the Phase 1 image available for the migration and version preparation. Review the rollback target in the retained `PatchPolicy` row and its device membership. The retained row is the pre-Phase-1 configuration. Phase 1 changes to profiles and assignments do not flow back into it. If the rollback must preserve later changes, explicitly choose and review one compatible legacy configuration and membership before continuing. Differing effective profiles cannot be represented by the legacy singleton.
2. Use the Phase 1 image to raise the singleton version above every version issued or observed by the server before going back to the old application. With web workers still stopped, run `docker compose run --rm --no-deps web python manage.py shell` and enter:

   ```python
   from django.db import transaction
   from django.db.models import Max
   from devices.models import Device, DevicePatchConfiguration, PatchPolicy

   with transaction.atomic():
       policy, _ = PatchPolicy.objects.select_for_update().get_or_create(pk=1)
       issued = DevicePatchConfiguration.objects.aggregate(latest=Max("version"))["latest"] or 0
       seen = Device.objects.aggregate(latest=Max("patch_policy_seen_version"))["latest"] or 0
       floor = max(policy.version, issued, seen)
       if floor >= 2**31 - 1:
           raise RuntimeError("Legacy patch version limit reached. Stop rollback and resolve agent cache versions.")
       policy.version = floor + 1
       policy.save(update_fields=["version"])
   ```

3. Reverse the additive schema with `docker compose run --rm --no-deps web python manage.py migrate devices 0015_customers_and_sites`, then start the recorded previous image or application revision. Run the reverse migration using the Phase 1 image before switching revisions. Reversing the schema removes the profile-era tables, so keep the export from step 1. Scan, job, scheduled history, credentials and reboot fields remain in the existing tables.
4. Verify both assigned and excluded online agents accept the higher version. Track offline devices until they reconnect and acknowledge it. If a pilot has a higher cached version that the server never observed, use the agent's reported version to raise the legacy version again within the protocol limit. Restoring a database backup alone can put the server version behind the agent cache.

### Deploy Phase 2

1. Verify Phase 1 migrations `0016` and `0017` are applied and legacy agents acknowledge their original payload. Keep the pre-deployment web image or revision available for rollback.
2. Sync the Phase 2 server files, templates and static assets. From the Compose directory, rebuild only the web service with `sudo docker compose up -d --build --no-deps web`, then check `sudo docker compose logs --tail=100 web`. Phase 2 adds no migrations and requires no Windows agent upgrade.
3. Open **Patch Profiles** and **Patch Schedules**. Review the migrated legacy profile and verify one legacy-assigned and one unmanaged device. For an assignment pilot, use a detection-only profile and confirm that its next agent check-ins update the delivery and acknowledgement status.
4. To revert the UI, redeploy the previous Phase 1 web source or image. Phase 2 stores changes in the Phase 1 tables, so a UI rollback retains profiles, assignments and the current configuration each agent receives.

### Phase 3 advanced patch scheduling pilot

Migration `devices.0018_patch_schedule_windows` adds capability and apply-error fields to device delivery state, adds structured occurrence identity and timing fields to scheduled run history, and gives existing schedules stable window UUIDs. It leaves profiles in schema 1 compatibility mode and strips window metadata from their agent payload. Schema 2 adds named windows with a UUID, an action, enablement, recurrence, time, duration, and an optional catch-up period. One effective profile still supplies the entire schedule. Migration does not change assignments or enable any new runs.

In **Patch Profiles**, open a profile and select **View and manage scheduling windows** on the Detection, Installation, or Reboots tab. **Preview advanced scheduling** lists affected devices that have yet to advertise schema 2. Promotion and assignment changes are blocked while that list is non-empty. The listed devices keep their current schedules. Where an unenrolled or downgraded agent cannot consume an inherited schema 2 policy, the server returns an upgrade-required response and the agent keeps its last saved compatible configuration, if any.

Every X hours is available for detection and uses a stable UTC anchor. Calendar rules use the profile time zone. Monthly dates absent in a given month are skipped. Advanced schedules skip nonexistent local times and use the first occurrence when a clock time repeats. Installation duration is elapsed time. An expired window prevents new downloads or installation calls, while a Windows Update installation already underway may finish. Catch-up is off by default, and can be enabled per window for up to 24 hours after its normal window ends. The worker reconstructs missed windows from up to 48 hours of history.

The dispatcher records an occurrence before beginning work. A meaningful schedule change establishes a new starting point for catch-up. A rename keeps the existing start point. Occurrence claims survive device and service restarts, and a run with an uncertain install outcome is reported as interrupted without retrying that occurrence. Active V2 installs finish before the scheduler can fetch the next configuration. Complete V2 reports queue locally by occurrence and retry without creating duplicate server history. Devices without connectivity continue using their last applied policy.

**Patch History** shows the window, planned and actual times, result, duration, and lifecycle stages including Windows Update outcomes and HRESULTs. A patch-related reboot is confirmed by a boot change. Its post-reboot detection is tracked separately from the reboot itself. An independent maintenance reboot remains a distinct action.

#### Pilot deployment

For a VM already running Phase 2, upload the Phase 3 server files from PowerShell in the project directory:

```powershell
$archive = Join-Path $env:TEMP 'rmm-patch-phase3.tar.gz'
$files = @(
    'README.md'
    'rmm/urls.py'
    'devices/customers.py'
    'devices/models.py'
    'devices/navigation.py'
    'devices/patch_forms.py'
    'devices/patch_policy.py'
    'devices/patch_profile_changes.py'
    'devices/patch_profile_views.py'
    'devices/patch_profiles.py'
    'devices/views.py'
    'devices/migrations/0018_patch_schedule_windows.py'
    'devices/static/devices/dashboard.css'
    'devices/static/devices/patch_profile_editor.js'
    'devices/templates/devices/device_patch_schedules.html'
    'devices/templates/devices/patch_assignments.html'
    'devices/templates/devices/patch_delivery.html'
    'devices/templates/devices/patch_impact.html'
    'devices/templates/devices/patch_profile_editor.html'
    'devices/templates/devices/patch_schedule_summary.html'
    'devices/templates/devices/patch_schedules.html'
    'devices/templates/devices/patch_windows.html'
    'devices/templates/devices/run_history.html'
    'devices/templates/devices/scheduled_run.html'
    'agent/windows/services/patch_recurrence.py'
)
tar.exe -czf $archive @files
if ($LASTEXITCODE -eq 0) { scp $archive wes@192.168.0.23:~/ }
```

1. Back up PostgreSQL and retain the current web revision and signed Windows release. In `/opt/rmm`, extract `"$HOME/rmm-patch-phase3.tar.gz"` with `tar -xzf`, then rebuild the Compose web service with `sudo docker compose up -d --build --no-deps web`. Check `sudo docker compose logs --tail=100 web` for `0018_patch_schedule_windows ... OK` and Gunicorn startup.
2. Verify an existing agent still receives the same schema 1 payload and continues its original schedule. Use a separate profile and explicitly assigned Windows test devices for the advanced pilot.
3. Build on the Windows signing machine using the existing trusted DPAPI signing key and Phase 3 agent source. Publish the generated signed release bundle through the existing dashboard mechanism, then queue the upgrade for the Windows pilot only.

   ```powershell
   py .\agent\windows\updater\build_windows_release.py --key "$env:LOCALAPPDATA\HomelabRMMBuild\release-signing.dpapi" --release-version 0.2.36
   ```

   Keep the existing release and installer in service until the new signed artifacts are ready. The source version is 0.2.36. The release signer and Windows pilot are separate deployment steps.
4. Confirm promotion blocks an old agent. After the pilot advertises schema 2, promote its test profile and verify **Application confirmed** for the new configuration version.
5. Test multiple detection windows, a download and install using Windows Update, and a patch-required reboot. Verify observable lifecycle stages and a follow-up scan after the reboot. Test a missed window, explicit catch-up, an install that passes its deadline, an overlapping manual request, a service restart during an operation, and a disconnected run whose result uploads after reconnection.
6. Rename, disable, and reassign a window after it runs, then restart the dispatcher and verify its consumed occurrence does not repeat. Restore a legacy configuration and confirm it is applied before testing rollback of the agent. Keep wider deployment pending until these Windows checks pass.

#### Pilot rollback

Keep the dual-schema server running while you restore the pilot profile to legacy scheduling or move its devices to an explicitly reviewed compatible profile. Back up advanced profile and execution data before discarding window definitions. Confirm the higher legacy configuration version is applied, allow active operations to finish, and verify that queued reports have uploaded. Devices still disconnected retain their last state until they reconnect. Use the existing signed upgrade channel for a compatible forward-version recovery build if reversing the agent code is necessary. A prior server revision requires a separate database rollback rehearsal. Migration `0018` blocks reversal while advanced profiles remain.

## Windows agent folders

The Windows source lives under `agent/windows/`, grouped by core agent, services,
patching, and updater. On Windows, setup installs into `%ProgramFiles%\Homelab RMM`
and groups the components into `agent`, `patching`, `updater`, and `watchdog`.
The existing `identity` folder stays in place to preserve enrollment and patch state.

On an existing device with a flat install, run the current Windows installer as
administrator to switch the service and task paths. Setup archives old flat files
under `legacy` after switching the paths. A dashboard upgrade on a flat install
keeps the existing layout so older updater binaries can still find the agent.
