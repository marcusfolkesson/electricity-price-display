#!/usr/bin/env python3
# -*- coding:utf-8 -*-
"""
electricity_price.py

Renders a 48-hour electricity spot-price chart (fetched from the Tibber
GraphQL API) onto a Waveshare e-Paper display. Any of the two/three-color
panels supported by the waveshare_epd driver library can be selected with
--display (defaults to the 7.5" B black/white/red panel).

Designed to be run unattended (e.g. from the bundled systemd timer), so it
favors explicit logging, retries, and clean exit codes over interactivity.

Usage:
    electricity_price.py [--token TOKEN] [--display MODEL] [--dry-run]
                          [--output FILE] [--log-file FILE] [--log-level LEVEL]

Configuration:
    The Tibber API token is read from the TIBBER_TOKEN environment variable
    by default, or can be passed explicitly with --token. Generate a token
    at https://developer.tibber.com/settings/access-token

    The display model is read from the ELECTRICITY_PRICE_DISPLAY environment
    variable, or passed explicitly with --display. It must match one of the
    module names under e-Paper/RaspberryPi_JetsonNano/python/lib/waveshare_epd
    (e.g. epd7in5b_V2, epd7in5_V2, epd4in2b_V2, epd2in13_V4, ...).

Dependencies:
    pip install -r requirements.txt
"""
from __future__ import annotations

import argparse
import importlib
import inspect
import logging
import logging.handlers
import os
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests
from PIL import Image, ImageDraw, ImageFont

# --- Repository layout -------------------------------------------------
# The waveshare/e-Paper repo is vendored as a git submodule at ./e-Paper.
# We reuse its waveshare_epd driver and bundled fonts rather than
# duplicating them.
REPO_ROOT = Path(__file__).resolve().parent
EPD_PYTHON_DIR = REPO_ROOT / "e-Paper" / "RaspberryPi_JetsonNano" / "python"
EPD_LIB_DIR = EPD_PYTHON_DIR / "lib"
EPD_PIC_DIR = EPD_PYTHON_DIR / "pic"

if not EPD_LIB_DIR.exists():
    raise SystemExit(
        f"Could not find {EPD_LIB_DIR}. Did you forget to init the e-Paper "
        "submodule? Run: git submodule update --init --recursive"
    )

if str(EPD_LIB_DIR) not in sys.path:
    sys.path.append(str(EPD_LIB_DIR))

DEFAULT_LOG_FILE = "/var/log/electricity_price/electricity_price.log"
DEFAULT_DISPLAY = "epd7in5b_V2"
TIBBER_API_URL = "https://api.tibber.com/v1-beta/gql"
TIBBER_QUERY = """
{
  viewer {
    homes {
      currentSubscription {
        priceInfo {
          today { total startsAt currency level }
          tomorrow { total startsAt currency level }
        }
      }
    }
  }
}
"""
MAX_FETCH_RETRIES = 3
RETRY_BACKOFF_SECONDS = 5

log = logging.getLogger("electricity_price")


EXPENSIVE_LEVELS = {"EXPENSIVE", "VERY_EXPENSIVE"}


@dataclass
class PricePoint:
    starts_at: datetime
    total: float
    currency: str
    level: str = "NORMAL"

    @property
    def is_expensive(self) -> bool:
        return self.level in EXPENSIVE_LEVELS

    @property
    def is_very_expensive(self) -> bool:
        return self.level == "VERY_EXPENSIVE"


class PriceFetchError(RuntimeError):
    """Raised when the price data could not be retrieved or parsed."""


def setup_logging(log_file: Optional[str], log_level: str) -> None:
    level = getattr(logging, log_level.upper(), logging.INFO)
    log.setLevel(level)
    log.handlers.clear()

    formatter = logging.Formatter(
        "%(asctime)s %(levelname)-8s %(name)s: %(message)s"
    )

    console_handler = logging.StreamHandler()
    console_handler.setFormatter(formatter)
    log.addHandler(console_handler)

    if log_file:
        try:
            Path(log_file).parent.mkdir(parents=True, exist_ok=True)
            file_handler = logging.handlers.RotatingFileHandler(
                log_file, maxBytes=1_000_000, backupCount=3
            )
            file_handler.setFormatter(formatter)
            log.addHandler(file_handler)
        except OSError as exc:
            log.warning("Could not open log file %s: %s", log_file, exc)


def fetch_tibber_prices(token: str) -> List[PricePoint]:
    """Fetch today+tomorrow hourly prices from Tibber, with retries."""
    headers = {"Authorization": f"Bearer {token}"}
    last_error: Optional[Exception] = None

    for attempt in range(1, MAX_FETCH_RETRIES + 1):
        try:
            response = requests.post(
                TIBBER_API_URL,
                json={"query": TIBBER_QUERY},
                headers=headers,
                timeout=15,
            )
            response.raise_for_status()
            payload = response.json()

            if "errors" in payload:
                raise PriceFetchError(f"Tibber API error: {payload['errors']}")

            homes = payload["data"]["viewer"]["homes"]
            if not homes:
                raise PriceFetchError("No homes found on this Tibber account")

            price_info = homes[0]["currentSubscription"]["priceInfo"]
            entries = list(price_info["today"]) + list(price_info["tomorrow"])

            prices = [
                PricePoint(
                    starts_at=datetime.fromisoformat(entry["startsAt"]),
                    total=float(entry["total"]),
                    currency=entry["currency"],
                    level=entry.get("level", "NORMAL"),
                )
                for entry in entries
            ]
            prices.sort(key=lambda p: p.starts_at)
            return prices

        except (requests.RequestException, KeyError, ValueError, PriceFetchError) as exc:
            last_error = exc
            log.warning("Fetch attempt %d/%d failed: %s", attempt, MAX_FETCH_RETRIES, exc)
            if attempt < MAX_FETCH_RETRIES:
                time.sleep(RETRY_BACKOFF_SECONDS * attempt)

    raise PriceFetchError(f"Failed to fetch Tibber prices after {MAX_FETCH_RETRIES} attempts") from last_error


def next_48h_prices(prices: List[PricePoint]) -> List[PricePoint]:
    """Filter to the current hour onward, capped at 48 entries."""
    now = datetime.now(timezone.utc).astimezone()
    current_hour = now.replace(minute=0, second=0, microsecond=0)
    upcoming = [p for p in prices if p.starts_at >= current_hour]
    return upcoming[:48]


def find_cheapest_window(
    prices: List[PricePoint], window_hours: int
) -> Optional[Tuple[int, int, float]]:
    """Return (start_idx, end_idx, avg_price) for the contiguous run of
    `window_hours` hours with the lowest average price, or None if there
    isn't enough data. `end_idx` is exclusive."""
    n = len(prices)
    if window_hours <= 0 or window_hours > n:
        return None

    window_sum = sum(p.total for p in prices[:window_hours])
    best_start = 0
    best_sum = window_sum

    for i in range(1, n - window_hours + 1):
        window_sum += prices[i + window_hours - 1].total - prices[i - 1].total
        if window_sum < best_sum:
            best_sum = window_sum
            best_start = i

    return best_start, best_start + window_hours, best_sum / window_hours


class DisplayError(RuntimeError):
    """Raised when the requested e-Paper display model can't be loaded."""


@dataclass
class Display:
    name: str
    module: object
    epd: object
    width: int
    height: int
    supports_color: bool  # True if the panel has a second (red/yellow) buffer


def load_display(name: str) -> Display:
    """Import waveshare_epd.<name> and instantiate its EPD class.

    Whether the panel supports a second ink color is detected generically
    from the number of parameters its display() method takes (1 for plain
    monochrome/palette panels, 2 for black+red/yellow panels), so this
    works for any driver in the waveshare_epd package without needing a
    hardcoded per-model list.
    """
    try:
        module = importlib.import_module(f"waveshare_epd.{name}")
        epd = module.EPD()
    except Exception as exc:
        raise DisplayError(
            f"Could not load display model '{name}': {exc}. It must match a "
            f"module name under {EPD_LIB_DIR / 'waveshare_epd'} (e.g. "
            "epd7in5b_V2, epd7in5_V2, epd4in2b_V2, epd2in13_V4, ...). Note "
            "that the underlying driver auto-detects the host platform at "
            "import time, so this can also fail when run on a machine that "
            "isn't the target Raspberry Pi/Jetson board."
        ) from exc

    param_count = len(inspect.signature(epd.display).parameters)
    supports_color = param_count >= 2

    return Display(
        name=name,
        module=module,
        epd=epd,
        width=epd.width,
        height=epd.height,
        supports_color=supports_color,
    )


# Fallback (width, height, supports_color) for common panels, used only by
# --dry-run when the real hardware driver can't be imported on this host
# (e.g. developing/previewing on a laptop instead of the target Pi/Jetson).
# Real, non-dry-run rendering always uses load_display()'s live introspection.
KNOWN_DISPLAY_SPECS: Dict[str, Tuple[int, int, bool]] = {
    "epd7in5b_V2": (800, 480, True),
    "epd7in5_V2": (800, 480, False),
    "epd7in5_HD": (880, 528, False),
    "epd7in5bc": (640, 384, True),
    "epd4in2b_V2": (400, 300, True),
    "epd4in2_V2": (400, 300, False),
    "epd2in13_V4": (250, 122, False),
    "epd2in13b_V4": (212, 104, True),
}


def resolve_display_for_dry_run(name: str) -> Display:
    """Like load_display(), but falls back to a static spec table for
    --dry-run previews when the real driver can't be imported here."""
    try:
        return load_display(name)
    except DisplayError as exc:
        if name not in KNOWN_DISPLAY_SPECS:
            raise
        width, height, supports_color = KNOWN_DISPLAY_SPECS[name]
        log.warning(
            "Could not load the real '%s' driver (%s); using known "
            "dimensions for the dry-run preview instead.", name, exc,
        )
        return Display(
            name=name, module=None, epd=None,
            width=width, height=height, supports_color=supports_color,
        )


def _draw_hatched_bar(draw: ImageDraw.ImageDraw, x0: int, y0: int, x1: int, y1: int, spacing: int = 4) -> None:
    """Draw a bar outline filled with 45-degree hatch lines, clipped to the
    bar's bounds. Used as the "expensive" visual cue on monochrome (no red
    ink) displays, so it stays distinguishable from solid-black normal bars."""
    draw.rectangle((x0, y0, x1, y1), outline=0)
    bar_h = y1 - y0
    for offset in range(-bar_h, (x1 - x0) + 1, spacing):
        x_start, y_start = x0 + offset, y1
        x_end, y_end = x0 + offset + bar_h, y0
        if x_start < x0:
            y_start -= (x0 - x_start)
            x_start = x0
        if x_end > x1:
            y_end += (x_end - x1)
            x_end = x1
        if x_start <= x_end:
            draw.line((x_start, y_start, x_end, y_end), fill=0)


def draw_price_chart(
    width: int,
    height: int,
    prices: List[PricePoint],
    font_title: ImageFont.FreeTypeFont,
    font_small: ImageFont.FreeTypeFont,
    font_callout: ImageFont.FreeTypeFont,
    cheapest_window_hours: int = 3,
    supports_color: bool = True,
) -> Tuple[Image.Image, Optional[Image.Image]]:
    black_img = Image.new("1", (width, height), 255)
    draw_b = ImageDraw.Draw(black_img)

    if supports_color:
        red_img: Optional[Image.Image] = Image.new("1", (width, height), 255)
        draw_r = ImageDraw.Draw(red_img)
    else:
        # No second ink color available: emphasis elements (accents, "now"
        # marker, cheapest-window bracket) land on the single black layer
        # instead, and "expensive" bars use a hatched fill rather than
        # solid black so they stay visually distinct from normal bars.
        red_img = None
        draw_r = draw_b

    currency = prices[0].currency if prices else ""
    values = [p.total for p in prices]
    avg_price = sum(values) / len(values)
    min_price = min(values)
    max_price = max(values)
    min_idx = values.index(min_price)
    max_idx = values.index(max_price)

    # --- Title ---
    title = f"Electricity price - next {len(prices)}h"
    draw_b.text((10, 5), title, font=font_title, fill=0)
    subtitle = f"avg {avg_price:.2f} {currency} | updated {datetime.now().strftime('%Y-%m-%d %H:%M')}"
    draw_b.text((10, 32), subtitle, font=font_small, fill=0)

    # --- Current price callout (top-right) ---
    current = prices[0]
    diff_pct = ((current.total - avg_price) / avg_price * 100) if avg_price else 0.0
    sign = "+" if diff_pct >= 0 else ""
    callout_x0, callout_y0 = width - 220, 4
    callout_x1, callout_y1 = width - 10, 62
    # Route the whole callout to the red layer when the current hour itself
    # is expensive/very expensive, so it visually matches its chart bar.
    callout_draw = draw_r if current.is_expensive else draw_b
    callout_draw.rectangle((callout_x0, callout_y0, callout_x1, callout_y1), outline=0, width=2)
    callout_draw.text((callout_x0 + 8, callout_y0 + 2), "NOW", font=font_small, fill=0)
    callout_draw.text(
        (callout_x0 + 8, callout_y0 + 16),
        f"{current.total:.2f} {currency}",
        font=font_callout,
        fill=0,
    )
    callout_draw.text(
        (callout_x0 + 8, callout_y1 - 15),
        f"{sign}{diff_pct:.0f}% vs avg",
        font=font_small,
        fill=0,
    )

    # --- Chart geometry ---
    margin_left = 55
    margin_right = 15
    margin_top = 88
    margin_bottom = 66
    chart_x0 = margin_left
    chart_y0 = margin_top
    chart_x1 = width - margin_right
    chart_y1 = height - margin_bottom
    chart_w = chart_x1 - chart_x0
    chart_h = chart_y1 - chart_y0

    price_range = max(max_price - min_price, 0.0001)
    padding = price_range * 0.15
    y_min = min_price - padding
    y_max = max_price + padding

    def price_to_y(price: float) -> int:
        ratio = (price - y_min) / (y_max - y_min)
        return chart_y1 - int(ratio * chart_h)

    draw_b.line((chart_x0, chart_y0, chart_x0, chart_y1), fill=0)
    draw_b.line((chart_x0, chart_y1, chart_x1, chart_y1), fill=0)

    for label_price in (y_min + padding, avg_price, y_max - padding):
        y = price_to_y(label_price)
        draw_b.line((chart_x0 - 4, y, chart_x1, y), fill=0)
        draw_b.text((2, y - 7), f"{label_price:.2f}", font=font_small, fill=0)

    n = len(prices)
    bar_gap = 2
    bar_w = max(1, (chart_w - bar_gap * (n - 1)) // n)

    for i, p in enumerate(prices):
        x0 = chart_x0 + i * (bar_w + bar_gap)
        x1 = x0 + bar_w
        y0 = price_to_y(p.total)
        y1 = chart_y1

        if p.is_expensive:
            if supports_color:
                draw_r.rectangle((x0, y0, x1, y1), fill=0)
            else:
                _draw_hatched_bar(draw_b, x0, y0, x1, y1)
        else:
            draw_b.rectangle((x0, y0, x1, y1), outline=0, fill=0)

        if p.is_very_expensive:
            # extra marker above the bar to distinguish "very expensive"
            # from plain "expensive" hours, since both otherwise share the
            # same fill (solid red, or hatching, depending on the display).
            mid_x = (x0 + x1) // 2
            draw_r.polygon(
                [(mid_x - 4, y0 - 3), (mid_x + 4, y0 - 3), (mid_x, y0 - 10)],
                fill=0,
            )

        if p.starts_at.hour % 3 == 0:
            hour_label = p.starts_at.strftime("%H")
            draw_b.text((x0, chart_y1 + 4), hour_label, font=font_small, fill=0)
            draw_b.line((x0, chart_y1, x0, chart_y1 + 3), fill=0)

    # "now" marker: small downward-pointing triangle above the chart, so it
    # stays visible regardless of how the current bar itself is filled.
    now_x = chart_x0 + bar_w // 2
    draw_r.polygon(
        [(now_x - 5, chart_y0 - 12), (now_x + 5, chart_y0 - 12), (now_x, chart_y0 - 3)],
        fill=0,
    )
    now_label_w = draw_r.textlength("now", font=font_small)
    draw_r.text((now_x - int(now_label_w) // 2, chart_y0 - 26), "now", font=font_small, fill=0)

    min_x = chart_x0 + min_idx * (bar_w + bar_gap)
    max_x = chart_x0 + max_idx * (bar_w + bar_gap)
    draw_b.text((min_x, price_to_y(min_price) - 16), "min", font=font_small, fill=0)
    draw_b.text((max_x, price_to_y(max_price) - 16), "max", font=font_small, fill=0)

    # --- Cheapest contiguous window bracket ---
    window = find_cheapest_window(prices, cheapest_window_hours)
    if window:
        w_start, w_end, w_avg = window
        bx0 = chart_x0 + w_start * (bar_w + bar_gap)
        bx1 = chart_x0 + (w_end - 1) * (bar_w + bar_gap) + bar_w
        bracket_y = chart_y1 + 20
        draw_r.line((bx0, bracket_y, bx1, bracket_y), fill=0, width=2)
        draw_r.line((bx0, bracket_y, bx0, bracket_y + 4), fill=0, width=2)
        draw_r.line((bx1, bracket_y, bx1, bracket_y + 4), fill=0, width=2)
        start_label = prices[w_start].starts_at.strftime("%H:%M")
        end_label = (prices[w_end - 1].starts_at + timedelta(hours=1)).strftime("%H:%M")
        bracket_text = f"cheapest {cheapest_window_hours}h: {start_label}-{end_label} (avg {w_avg:.2f} {currency})"
        text_w = draw_r.textlength(bracket_text, font=font_small)
        text_x = min(max(chart_x0, (bx0 + bx1) // 2 - int(text_w) // 2), chart_x1 - int(text_w))
        draw_r.text((text_x, bracket_y + 5), bracket_text, font=font_small, fill=0)

    if supports_color:
        legend = "red = expensive/very expensive (\u25b2)   \u25bc = now   bracket = cheapest window"
    else:
        legend = "hatched = expensive/very expensive (\u25b2)   \u25bc = now   bracket = cheapest window"
    draw_b.text((10, height - 16), legend, font=font_small, fill=0)

    return black_img, red_img


def render_to_display(display: Display, black_img: Image.Image, red_img: Optional[Image.Image]) -> None:
    """Push the rendered image(s) to the physical e-Paper display."""
    epd = display.epd
    try:
        log.info("Initializing display (%s)", display.name)
        epd.init()
        epd.Clear()
        if display.supports_color:
            epd.display(epd.getbuffer(black_img), epd.getbuffer(red_img))
        else:
            epd.display(epd.getbuffer(black_img))
        time.sleep(2)
        log.info("Putting display to sleep")
        epd.sleep()
    except IOError as exc:
        log.error("Display IO error: %s", exc)
        raise
    except KeyboardInterrupt:
        display.module.epdconfig.module_exit(cleanup=True)
        raise


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--token",
        default=os.environ.get("TIBBER_TOKEN"),
        help="Tibber API token (defaults to TIBBER_TOKEN env var)",
    )
    parser.add_argument(
        "--display",
        default=os.environ.get("ELECTRICITY_PRICE_DISPLAY", DEFAULT_DISPLAY),
        help=(
            "Waveshare display model to render to, matching a module name "
            "under e-Paper/RaspberryPi_JetsonNano/python/lib/waveshare_epd "
            f"(default: {DEFAULT_DISPLAY}). Panels with a black+red/yellow "
            "buffer (e.g. epd7in5b_V2, epd4in2b_V2) get the full red-accent "
            "chart; plain monochrome panels (e.g. epd7in5_V2) automatically "
            "fall back to a hatched-fill style for emphasis instead."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Render the chart to PNG files instead of the physical display",
    )
    parser.add_argument(
        "--output",
        default="/tmp/electricity_price",
        help="Output path prefix used with --dry-run (writes <prefix>_black.png / _red.png)",
    )
    parser.add_argument(
        "--cheapest-window-hours",
        type=int,
        default=int(os.environ.get("ELECTRICITY_PRICE_CHEAPEST_WINDOW_HOURS", 3)),
        help="Length (in hours) of the cheapest contiguous window to highlight (default: 3)",
    )
    parser.add_argument(
        "--log-file",
        default=os.environ.get("ELECTRICITY_PRICE_LOG_FILE", DEFAULT_LOG_FILE),
        help="Path to log file (set empty string to disable file logging)",
    )
    parser.add_argument(
        "--log-level",
        default=os.environ.get("ELECTRICITY_PRICE_LOG_LEVEL", "INFO"),
        help="Logging level (DEBUG, INFO, WARNING, ERROR)",
    )
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    setup_logging(args.log_file or None, args.log_level)

    if not args.token:
        log.error("No Tibber API token provided (set TIBBER_TOKEN or use --token)")
        return 2

    try:
        if args.dry_run:
            display = resolve_display_for_dry_run(args.display)
        else:
            display = load_display(args.display)
    except DisplayError as exc:
        log.error("%s", exc)
        return 2
    log.info(
        "Using display %s (%dx%d, %s)",
        display.name, display.width, display.height,
        "black+red/yellow" if display.supports_color else "monochrome",
    )

    try:
        log.info("Fetching electricity prices from Tibber")
        all_prices = fetch_tibber_prices(args.token)
    except PriceFetchError as exc:
        log.error("%s", exc)
        return 1

    prices = next_48h_prices(all_prices)
    if not prices:
        log.error("No upcoming price data available")
        return 1

    log.info(
        "Got %d hourly prices (%s .. %s)",
        len(prices), prices[0].starts_at, prices[-1].starts_at,
    )

    font_title = ImageFont.truetype(str(EPD_PIC_DIR / "Font.ttc"), 22)
    font_small = ImageFont.truetype(str(EPD_PIC_DIR / "Font.ttc"), 14)
    font_callout = ImageFont.truetype(str(EPD_PIC_DIR / "Font.ttc"), 22)

    black_img, red_img = draw_price_chart(
        display.width, display.height, prices, font_title, font_small, font_callout,
        cheapest_window_hours=args.cheapest_window_hours,
        supports_color=display.supports_color,
    )

    if args.dry_run:
        black_path = f"{args.output}_black.png"
        black_img.save(black_path)
        log.info("Dry run: saved %s", black_path)
        if red_img is not None:
            red_path = f"{args.output}_red.png"
            red_img.save(red_path)
            log.info("Dry run: saved %s", red_path)
        return 0

    try:
        render_to_display(display, black_img, red_img)
    except Exception as exc:  # noqa: BLE001 - top level catch for unattended runs
        log.error("Failed to render to display: %s", exc)
        return 1

    log.info("Done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
