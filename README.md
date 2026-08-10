# Electricity Price Display

Renders a 48-hour electricity spot-price bar chart (from the Tibber API)
onto a Waveshare 7.5" e-Paper B (black/white/red) display, and includes a
systemd service + timer to refresh it automatically every hour.

Features:
- Bars colored red for hours Tibber marks "expensive"/"very expensive" (▲ marks the latter)
- Current price callout box (top-right), including % vs. the 48h average
- Cheapest contiguous window highlighted (default 3h, configurable via `--cheapest-window-hours`) — handy for scheduling appliances/EV charging
- min/max price labels and a dashed "now" marker

![Example rendered chart](docs/preview.png)

## Layout

```
electricity-price-display/
├── electricity_price.py        # main script
├── install.sh                  # generates + installs the systemd units for this machine
├── requirements.txt
├── systemd/
│   ├── electricity-price.service.template
│   └── electricity-price.timer
├── docs/
│   └── preview.png              # example rendered chart, shown above
├── e-Paper/                    # git submodule: https://github.com/waveshare/e-Paper.git
└── README.md
```

The script reuses the Waveshare Python driver and fonts from the
`e-Paper` git submodule (`e-Paper/RaspberryPi_JetsonNano/python/lib` and
`.../pic`) rather than duplicating them.

## Installation (on the Raspberry Pi / Jetson Nano)

1. Clone this repo **with submodules**:
   ```bash
   git clone --recurse-submodules https://github.com/<you>/electricity-price-display.git
   cd electricity-price-display
   ```
   If you already cloned without `--recurse-submodules`, fetch it after the fact:
   ```bash
   git submodule update --init --recursive
   ```
2. Install Python dependencies:
   ```bash
   pip3 install -r requirements.txt
   ```
   (The Waveshare driver itself may additionally require `spidev` and
   `RPi.GPIO`/`gpiozero` — see `e-Paper/RaspberryPi_JetsonNano/python/lib`
   docs if not already installed.)
3. Get a free Tibber API token from
   https://developer.tibber.com/settings/access-token
4. Create an environment file with your token:
   ```bash
   sudo tee /etc/electricity-price.env >/dev/null <<'EOF'
   TIBBER_TOKEN=your_token_here
   # Optional: only needed if you're not using the default 7.5" B panel
   ELECTRICITY_PRICE_DISPLAY=epd7in5b_V2
   EOF
   sudo chmod 600 /etc/electricity-price.env
   ```
5. Test it manually first:
   ```bash
   python3 electricity_price.py --dry-run --output /tmp/preview
   # inspect /tmp/preview_black.png and /tmp/preview_red.png
   ```
   Once you're happy, run it for real against the display:
   ```bash
   sudo TIBBER_TOKEN=your_token_here python3 electricity_price.py
   ```

## Choosing your display model

By default the script targets the 7.5" B black/white/red panel
(`epd7in5b_V2`). To use a different Waveshare panel, pass `--display` (or set
`ELECTRICITY_PRICE_DISPLAY`) with the module name from
`e-Paper/RaspberryPi_JetsonNano/python/lib/waveshare_epd/`, e.g.:

```bash
python3 electricity_price.py --display epd7in5_V2       # 7.5" monochrome
python3 electricity_price.py --display epd4in2b_V2      # 4.2" black/red
```

The script detects at runtime whether the chosen panel has a second
black+red/yellow buffer. Color-capable panels get the full red-accent chart
(red bars for expensive/very-expensive hours); plain monochrome panels
automatically fall back to a diagonally hatched bar style instead, so
expensive hours are still visually distinct without needing a second ink
color. `--dry-run` works for any model even without the real hardware
attached — width/height/color-capability are read from the driver itself
when possible, or from a small built-in fallback table for previewing on a
non-Pi machine.

## Installing the systemd timer (runs hourly)

Use the bundled installer — it auto-detects the actual clone location and
`python3` path on this machine, so you don't need to manually edit unit
file paths (a hardcoded path is the #1 cause of
`Failed at step CHDIR ... No such file or directory` errors):

```bash
sudo ./install.sh
```

By default it runs the service as the user who invoked `sudo` (fallback:
`pi`). Override with `--user`/`--group` if the e-Paper HAT needs a
different account (e.g. one in the `gpio`/`spi` groups, or `root`):

```bash
sudo ./install.sh --user root --group root
```

Run `./install.sh --help` for all options. It also creates
`/etc/electricity-price.env` (add your `TIBBER_TOKEN` there) if it doesn't
already exist.

If you'd rather install manually, copy
`systemd/electricity-price.service.template` to
`/etc/systemd/system/electricity-price.service`, replace `__INSTALL_DIR__`,
`__PYTHON_BIN__`, `__SERVICE_USER__`, `__SERVICE_GROUP__` with real values,
copy `systemd/electricity-price.timer` alongside it, then:

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now electricity-price.timer
```

Check status / logs:

```bash
systemctl status electricity-price.timer
systemctl list-timers electricity-price.timer
journalctl -u electricity-price.service -f
```

Logs are also written to `/var/log/electricity_price/electricity_price.log`
(rotated automatically). Override the location with `--log-file` or the
`ELECTRICITY_PRICE_LOG_FILE` environment variable.

## Notes

- Adjust `--user`/`--group` when running `install.sh` to match whichever
  account has permission to access the SPI/GPIO pins on your device (often
  `root`, or a user in the `gpio`/`spi` groups).
- Tibber only publishes "tomorrow" prices once released by the grid
  operator (typically early afternoon local time); until then fewer than 48
  hours will be plotted.
- To update the vendored Waveshare driver later: `git submodule update --remote e-Paper`.
