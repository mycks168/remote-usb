# remote-usb

Use USB devices from another Linux machine through standard USB/IP.
This project manages device export, attachment, and automatic reconnection. Standard drivers and applications handle the device data.

- **Server:** exports the selected physical USB devices.
- **Client:** imports devices from the configured servers.
- **Optional virtual device server:** exports USB gadgets created by other programs through standard USB/IP.

## Configuration

```bash
cp config.example.toml config.local.toml
```

Edit `config.local.toml`. Keep deployment settings out of Git and distribution archives.

| Setting | Purpose |
|---|---|
| `interval` | Delay in seconds after each monitoring cycle |
| `server.virtual_devices` | Enable export of virtual USB devices created externally |
| `export.ids` | Physical USB VID:PID values to export; obtain them with `lsusb` |
| `source.host` | Server hostname or IP address |
| `source.port` | Server listening port |
| `source.ids` | USB VID:PID values to import |

`usb-server.example` is a reserved example domain. Replace it with your server address.
Both physical and virtual device allowlists are empty by default. Add only the devices you want to share.
If multiple devices have the same VID:PID, all of them are selected. Use the same hostname or IP spelling consistently in configuration and manual attachments.
The program that creates a virtual device defines its input behavior, USB descriptors, and product ID. This project does not prescribe them.

## Installation

Replace `user`, `usb-server.example`, and `usb-client.example` with your account and machine addresses.

```bash
scp remote-usb.tar.gz config.local.toml user@usb-server.example:
scp remote-usb.tar.gz config.local.toml user@usb-client.example:
```

Run these commands as a regular user on the server:

```bash
mkdir -p ~/remote-usb
tar -xzf ~/remote-usb.tar.gz -C ~/remote-usb
sudo apt install usbip
sudo python3 ~/remote-usb/install.py server --config ~/config.local.toml
sudo reboot
```

Run these commands as a regular user on the client:

```bash
mkdir -p ~/remote-usb
tar -xzf ~/remote-usb.tar.gz -C ~/remote-usb
sudo apt install usbip
sudo python3 ~/remote-usb/install.py client --config ~/config.local.toml
sudo reboot
```

Python 3.11 or later and USB/IP kernel modules are required. No additional Python runtime libraries are needed.
The installer places code in `/opt/remote-usb`, configuration in `/etc/remote-usb/config.toml`, and units in `/etc/systemd/system`.
`--config` is required for the first installation. Reinstalling preserves the existing configuration.
The installer enables the services for the next boot. It does not manage services belonging to other projects.
Once the services are running, do not start competing manual attachment loops, monitors, or `usbipd` instances for the same endpoints.
Restart the monitoring services after editing their configuration. Rerun the installer to update units when enabling or disabling virtual device export.
Stop and disable any obsolete units yourself. When migrating from an older combined installation that also generated input devices, stop and disable its old services before rebooting.

## Services

| Unit | Function |
|---|---|
| `remote-usb-physical` | Physical USB export server, TCP 3240 |
| `remote-usb-export` | Detects physical USB devices by product ID and binds them |
| `remote-usb-virtual` (optional) | General virtual USB export server, TCP 3242 |
| `remote-usb-import` | Monitors servers and manages attachment, detachment, and reconnection |

Enabling virtual export loads `usbip_vudc` to provide a virtual USB controller.
Another program creates and configures the USB gadget. The server can wait without a gadget and make it available after it is created.
There is no dependency on the external program's systemd unit name or startup order.

## Automatic recovery

If a device is absent, the monitor waits and exports or attaches it when it appears. Devices are rediscovered by product ID even if unplugging and reconnecting changes their bus ID.
After three consecutive failures to contact a server, the client detaches only its managed devices and retries attachment when connectivity returns.
The client also checks kernel connection state, so a device is not detached merely because an in-use device disappears from the exportable device list.
The default delay after each monitoring cycle is three seconds, and each command has a five-second timeout. Recovery time also depends on DNS and kernel TCP state.
The connection monitor cannot detect a device that remains attached but stops producing data. Check that each application can reopen a device after reconnection.
USB/IP provides no authentication or encryption. Use it only on a trusted LAN and do not expose it publicly.

## Verification

On the client:

```bash
sudo usbip port
systemctl status remote-usb-import --no-pager
sudo journalctl -u remote-usb-import -n 40 --no-pager
```

On the server:

```bash
systemctl status remote-usb-physical remote-usb-export --no-pager
sudo journalctl -u remote-usb-export -n 40 --no-pager
```

Also check `remote-usb-virtual` if virtual export is enabled.
Verify attachment and actual device data after rebooting both machines, booting without a device and inserting it later, unplugging and reconnecting USB devices, and restoring network connectivity.

## Development

```bash
uv sync
uv run pytest
uv run ruff check *.py tests
uv run mypy *.py tests
uv run vulture *.py tests --min-confidence 60
uv run deptry .
```

Tests use substitutes for sysfs, kernel calls, and networking, with realistic state file formats.
USB enumeration, reboots, and application integration require separate hardware testing.
