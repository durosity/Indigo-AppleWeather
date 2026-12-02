#! /usr/bin/env python
# -*- coding: utf-8 -*-
####################
# Apple Weather - Indigo plugin for Apple's WeatherKit REST API
# https://github.com/durosity/Indigo-AppleWeather
# MIT License
#
# Each user supplies their own Apple Developer credentials (Team ID, Key ID,
# Service ID and .p8 private key). No credentials are bundled with the plugin.
####################

import calendar
import json
import logging
import math
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

try:
    import jwt
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import load_pem_private_key
    IMPORT_ERROR = None
except ImportError as exc:  # Indigo installs these from requirements.txt
    jwt = None
    IMPORT_ERROR = exc

API_BASE = "https://weatherkit.apple.com/api/v1"
TOKEN_LIFETIME = 3600          # seconds a signed token is valid for
TOKEN_REFRESH_MARGIN = 300     # re-sign this long before expiry
HTTP_TIMEOUT = 20
MIN_BACKOFF = 60
MAX_BACKOFF = 3600

DATASET_FOR_TYPE = {
    "currentConditions": ("currentWeather", "forecastDaily"),   # daily for today's rain chance
    "dailyForecast": ("forecastDaily", "forecastHourly"),
    "hourlyForecast": ("forecastHourly",),
    "nextHour": ("forecastNextHour",),
    "weatherAlerts": ("weatherAlerts",),
    "rainOutlook": ("forecastHourly",),
    "forecastSummary": ("forecastDaily", "forecastHourly"),
    "sunPosition": ("currentWeather",),        # cloud cover only, and only if the device uses it
}
ALL_DATASETS = sorted({name for names in DATASET_FOR_TYPE.values() for name in names})

SEVERITY_RANK = {"unknown": 1, "minor": 1, "moderate": 2, "severe": 3, "extreme": 4}

CARDINALS = ["N", "NNE", "NE", "ENE", "E", "ESE", "SE", "SSE",
             "S", "SSW", "SW", "WSW", "W", "WNW", "NW", "NNW"]

# SQL Logger: these low-volume event states are always recorded
SQL_ALWAYS_LOG = {"onOffState", "rainNow", "alertCount", "highestSeverity", "quotaExceeded"}

# Weather values recorded only when the device's "Log weather history" box is ticked
SQL_METRIC_STATES = {
    "currentConditions": {"sensorValue", "temperature", "apparentTemperature", "dewPoint", "humidity", "pressure",
                          "windSpeed", "windGust", "windDirection", "uvIndex", "visibility", "cloudCover",
                          "precipitationIntensity"},
    "dailyForecast": {"sensorValue", "temperatureMax", "temperatureMin", "precipitationChance", "precipitationAmount",
                      "snowfallAmount", "uvIndexMax", "windSpeedMax", "windGustMax"},
    "hourlyForecast": {"sensorValue", "temperature", "apparentTemperature", "dewPoint", "humidity",
                       "precipitationChance", "precipitationAmount", "precipitationIntensity", "windSpeed", "windGust",
                       "windDirection", "uvIndex", "cloudCover", "pressure", "visibility"},
    "nextHour": {"peakChance", "peakIntensity", "minutesUntilRain", "minutesUntilStop"},
    "weatherAlerts": set(),
    "rainOutlook": {"peakChance", "totalPrecipitation", "hoursUntilRain"},
    "apiUsage": {"sensorValue", "callsToday", "callsThisMonth"},
    "sunPosition": {"sensorValue", "elevation", "azimuth", "sunOnSurface", "estimatedRadiation"},
    "forecastSummary": {"sensorValue"},
}

# Native sensor features each device type needs: (SupportsOnState, SupportsSensorValue)
SENSOR_KIND = {
    "currentConditions": (False, True), "dailyForecast": (False, True), "hourlyForecast": (False, True),
    "apiUsage": (False, True), "nextHour": (True, False), "weatherAlerts": (True, False), "rainOutlook": (True, False),
    "sunPosition": (False, True), "forecastSummary": (False, True),
}

USAGE_WARN_FRACTION = 0.8      # warn once a month when the projection passes 80% of the allowance

# WeatherKit condition code -> SF Symbols name (day, night)
_ICON_GROUPS = [
    (("Clear", "MostlyClear"), ("sun.max", "moon.stars")),
    (("PartlyCloudy",), ("cloud.sun", "cloud.moon")),
    (("MostlyCloudy", "Cloudy"), ("cloud", "cloud")),
    (("Foggy", "Fog"), ("cloud.fog", "cloud.fog")),
    (("Haze",), ("sun.haze", "moon.haze")),
    (("Smoky", "Smoke"), ("smoke", "smoke")),
    (("Dust", "BlowingDust"), ("sun.dust", "moon.dust")),
    (("Breezy", "Windy"), ("wind", "wind")),
    (("Drizzle",), ("cloud.drizzle", "cloud.drizzle")),
    (("Rain", "MixedRainfall"), ("cloud.rain", "cloud.rain")),
    (("HeavyRain",), ("cloud.heavyrain", "cloud.heavyrain")),
    (("SunShowers", "Showers", "ScatteredShowers"), ("cloud.sun.rain", "cloud.moon.rain")),
    (("FreezingDrizzle", "FreezingRain", "Sleet", "MixedRainAndSleet", "MixedSnowAndSleet",
      "MixedRainAndSnow", "WintryMix"), ("cloud.sleet", "cloud.sleet")),
    (("Flurries", "SunFlurries", "Snow", "HeavySnow", "SnowShowers", "ScatteredSnowShowers"),
     ("cloud.snow", "cloud.snow")),
    (("Blizzard", "BlowingSnow"), ("wind.snow", "wind.snow")),
    (("Hail",), ("cloud.hail", "cloud.hail")),
    (("Thunderstorms", "StrongStorms", "SevereThunderstorm"), ("cloud.bolt.rain", "cloud.bolt.rain")),
    (("IsolatedThunderstorms", "ScatteredThunderstorms"), ("cloud.sun.bolt", "cloud.moon.bolt")),
    (("Hot",), ("thermometer.sun", "thermometer.sun")),
    (("Frigid",), ("thermometer.snowflake", "thermometer.snowflake")),
    (("Hurricane",), ("hurricane", "hurricane")),
    (("TropicalStorm",), ("tropicalstorm", "tropicalstorm")),
    (("Tornado",), ("tornado", "tornado")),
]
ICONS = {code: pair for codes, pair in _ICON_GROUPS for code in codes}

# The classic icon names used by Dark Sky / Visual Crossing ("icons2") and the image sets made for them
_CLASSIC_ICON_GROUPS = [
    (("Clear", "MostlyClear", "Hot", "Frigid"), ("clear-day", "clear-night")),
    (("PartlyCloudy",), ("partly-cloudy-day", "partly-cloudy-night")),
    (("MostlyCloudy", "Cloudy"), ("cloudy", "cloudy")),
    (("Foggy", "Fog", "Haze", "Smoky", "Smoke", "Dust", "BlowingDust"), ("fog", "fog")),
    (("Breezy", "Windy", "Tornado"), ("wind", "wind")),
    (("Drizzle", "Rain", "HeavyRain", "MixedRainfall", "FreezingDrizzle", "FreezingRain", "Hail"), ("rain", "rain")),
    (("SunShowers", "Showers", "ScatteredShowers"), ("showers-day", "showers-night")),
    (("Flurries", "SunFlurries", "SnowShowers", "ScatteredSnowShowers"), ("snow-showers-day", "snow-showers-night")),
    (("Snow", "HeavySnow", "Blizzard", "BlowingSnow", "Sleet", "MixedRainAndSleet", "MixedSnowAndSleet",
      "MixedRainAndSnow", "WintryMix"), ("snow", "snow")),
    (("Thunderstorms", "StrongStorms", "SevereThunderstorm", "Hurricane", "TropicalStorm"), ("thunder-rain", "thunder-rain")),
    (("IsolatedThunderstorms", "ScatteredThunderstorms"), ("thunder-showers-day", "thunder-showers-night")),
]
CLASSIC_ICONS = {code: pair for codes, pair in _CLASSIC_ICON_GROUPS for code in codes}


def classic_icon(code, daylight=True):
    day, night = CLASSIC_ICONS.get(code or "", ("cloudy", "cloudy"))
    return day if daylight else night

DEFAULT_TEMPLATES = {
    "currentConditions": "Currently {condition|lower} and {temperature} degrees"
                         "[, feeling like {feelsLikeIfDifferent}][, with {windDescription}].",
    "dailyForecast": "{dayName}: {condition|lower}, high {temperatureMax}, low {temperatureMin}"
                     "[, with a {rainChanceIfLikely} percent chance of rain][, and {windDescription}].",
    "rainOutlook": "[{dryPhrase}][Rain likely {rainStartPhrase}][, peaking at {peakChanceIfRain} percent]"
                   "[ and easing off by {rainStopSpoken}][, then again from {rainReturnsSpoken}].",
}

# Beaufort scale upper bounds in km/h, with spoken names
BEAUFORT = [(1, "calm"), (6, "light air"), (12, "light breeze"), (20, "gentle breeze"),
            (29, "moderate breeze"), (39, "fresh breeze"), (50, "strong breeze"), (62, "near gale"),
            (75, "gale"), (89, "strong gale"), (103, "storm"), (118, "violent storm")]
NOTABLE_WIND_KMH = 20          # moderate breeze (Beaufort 4) and above gets mentioned

DIRECTION_NAMES = ["north", "north-north-east", "north-east", "east-north-east", "east", "east-south-east",
                   "south-east", "south-south-east", "south", "south-south-west", "south-west",
                   "west-south-west", "west", "west-north-west", "north-west", "north-north-west"]

# Forecast Threshold trigger metrics: hourly field, how to aggregate when "above", label
THRESHOLD_METRICS = {
    "temperature": ("temperature", "temperature"),
    "apparentTemperature": ("temperatureApparent", "feels-like temperature"),
    "windSpeed": ("windSpeed", "wind speed"),
    "windGust": ("windGust", "wind gust"),
    "uvIndex": ("uvIndex", "UV index"),
    "precipitationChance": ("precipitationChance", "chance of rain"),
    "precipitationAmount": ("precipitationAmount", "total rainfall"),
}
PERIOD_NAMES = {"tonight": "tonight", "today": "rest of today", "tomorrow": "tomorrow", "nextHours": "next {n} hours"}

KEY_FIELD_FOR_SOURCE = {"file": "keyName", "path": "keyPath", "paste": "keyText"}

API_REASONS = {
    "NOT_ENABLED": ("WeatherKit is not enabled for these credentials. Check the key has WeatherKit "
                    "ticked, and if your Service ID is an App ID, that WeatherKit is ticked under "
                    "BOTH Capabilities and App Services."),
    "MISSING_AUTH": "Apple did not accept the authorisation token (MISSING_AUTH). Check Team ID, Key ID and Service ID.",
}


class WeatherKitError(Exception):
    def __init__(self, message, status=None, reason=None):
        super().__init__(message)
        self.status = status
        self.reason = reason


################################################################################
# Pure helpers (no Indigo dependency, so they can be tested outside Indigo)
################################################################################

def normalise_pem(raw):
    """Rebuild a PEM from whatever was pasted or read. Indigo text fields collapse
    newlines, so strip everything back to the base64 body and re-wrap it."""
    body = re.sub(r"-----(BEGIN|END)[^-]*-----", "", raw or "")
    body = re.sub(r"\s+", "", body)
    if not body:
        raise WeatherKitError("The private key is empty")
    lines = [body[i:i + 64] for i in range(0, len(body), 64)]
    return "-----BEGIN PRIVATE KEY-----\n" + "\n".join(lines) + "\n-----END PRIVATE KEY-----\n"


def validate_private_key(pem):
    key = load_pem_private_key(pem.encode("utf-8"), password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey):
        raise ValueError("this isn't an elliptic-curve key (WeatherKit keys are ES256)")
    return key


def build_token(team_id, key_id, service_id, pem, now=None):
    """Sign a WeatherKit developer token. Returns (token, expiry_epoch)."""
    now = int(now if now is not None else time.time())
    headers = {"kid": key_id, "id": f"{team_id}.{service_id}"}
    payload = {"iss": team_id, "iat": now, "exp": now + TOKEN_LIFETIME, "sub": service_id}
    token = jwt.encode(payload, pem, algorithm="ES256", headers=headers)
    return token, now + TOKEN_LIFETIME


def parse_time(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def local_str(dt, fmt="%Y-%m-%d %H:%M"):
    return dt.astimezone().strftime(fmt) if dt else ""


def hhmm(value):
    """ISO time -> local 'HH:MM', or '' when absent (e.g. no moonrise that day)."""
    return local_str(parse_time(value), "%H:%M")


def split_camel(text):
    """'MostlyCloudy' -> 'Mostly Cloudy', 'waxingGibbous' -> 'Waxing Gibbous'."""
    if not text:
        return ""
    spaced = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", str(text))
    return " ".join(w[:1].upper() + w[1:] for w in spaced.split(" "))


def cardinal(degrees):
    if degrees is None:
        return ""
    return CARDINALS[int((float(degrees) % 360) / 22.5 + 0.5) % 16]


def pct(fraction):
    return None if fraction is None else int(round(float(fraction) * 100))


def pick_day(days, now, offset):
    """Return the day `offset` days after the one currently in progress."""
    base = None
    for i, day in enumerate(days or []):
        start = parse_time(day.get("forecastStart"))
        end = parse_time(day.get("forecastEnd")) or (start + timedelta(days=1) if start else None)
        if end and end > now:
            base = i
            break
    if base is None or base + offset >= len(days):
        return None
    return days[base + offset]


def pick_hour(hours, now, offset):
    """Return the hour `offset` hours after the one currently in progress."""
    base = None
    for i, hour in enumerate(hours or []):
        start = parse_time(hour.get("forecastStart"))
        if start and start + timedelta(hours=1) > now:
            base = i
            break
    if base is None or base + offset >= len(hours):
        return None
    return hours[base + offset]


def analyse_next_hour(forecast, now, chance_threshold, intensity_threshold):
    """Reduce WeatherKit's minute-by-minute data to rain now / until rain / until stop.
    Thresholds: chance as a 0-1 fraction, intensity in mm/h. Returns None if no data."""
    minutes = []
    for m in (forecast or {}).get("minutes") or []:
        start = parse_time(m.get("startTime"))
        if start is None:
            continue
        offset = (start - now).total_seconds() / 60.0
        if offset < -1:          # minutes already gone, except the one in progress
            continue
        chance = float(m.get("precipitationChance") or 0)
        intensity = float(m.get("precipitationIntensity") or 0)
        wet = chance >= chance_threshold and intensity >= intensity_threshold
        minutes.append((max(0.0, offset), wet, chance, intensity))
    if not minutes:
        return None

    rain_now = minutes[0][1]
    until_rain = 0 if rain_now else next((max(1, int(round(o))) for o, w, _, _ in minutes if w), -1)
    until_stop = next((max(1, int(round(o))) for o, w, _, _ in minutes if not w), -1) if rain_now else -1

    if rain_now and until_stop >= 0:
        summary = f"Rain stopping in {until_stop} min"
    elif rain_now:
        summary = "Rain for the next hour"
    elif until_rain >= 0:
        summary = f"Rain starting in {until_rain} min"
    else:
        summary = "No rain expected in the next hour"

    return {
        "rain_now": rain_now,
        "until_rain": until_rain,
        "until_stop": until_stop,
        "peak_chance": max(c for _, _, c, _ in minutes),
        "peak_intensity": max(i for _, _, _, i in minutes),
        "summary": summary,
    }


def icon_name(code, daylight=True):
    day, night = ICONS.get(code or "", ("cloud", "cloud"))
    return day if daylight else night


def day_length(sunrise, sunset):
    """Returns (minutes, 'Xh Ym') or (None, '') when either time is missing (polar day/night)."""
    if not sunrise or not sunset:
        return None, ""
    minutes = int(round((sunset - sunrise).total_seconds() / 60))
    return minutes, f"{minutes // 60}h {minutes % 60:02d}m"


def redact_coords(url):
    """Round lat/long in a WeatherKit URL to 1 decimal place for logging."""
    return re.sub(r"/(-?\d+\.\d+)/(-?\d+\.\d+)(?=[?/]|$)",
                  lambda m: f"/{float(m.group(1)):.1f}/{float(m.group(2)):.1f}", url)


def direction_name(degrees):
    if degrees is None:
        return ""
    return DIRECTION_NAMES[int((float(degrees) % 360) / 22.5 + 0.5) % 16]


def wind_description(kmh, degrees=None):
    """'a fresh breeze from the south-west', or '' when below a moderate breeze."""
    if kmh is None or float(kmh) < NOTABLE_WIND_KMH:
        return ""
    name = next((label for limit, label in BEAUFORT if float(kmh) < limit), None)
    text = f"a {name}" if name else "hurricane-force winds"
    direction = direction_name(degrees)
    return f"{text} from the {direction}" if direction else text


def _spoken(value):
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, (int, float)):
        return str(int(math.floor(float(value) + 0.5)))   # half up: 14.5 -> 15, not 14
    return "" if value is None else str(value)


_PLACEHOLDER = re.compile(r"\{(\w+)(?:\|(\w+))?\}")
_SECTION = re.compile(r"\[([^\[\]]*)\]")


def render_template(template, values):
    """Fill {placeholders} (with optional |lower, |upper or |title). A [section] is dropped
    if any known placeholder in it is empty. Unknown placeholders are left in place so typos show."""
    def fill(text, report_empty=None):
        def one(match):
            key, case = match.group(1), (match.group(2) or "").lower()
            if key not in values:
                return match.group(0)
            out = _spoken(values[key])
            if not out and report_empty is not None:
                report_empty.append(key)
            if case in ("lower", "upper", "title"):
                out = getattr(out, case)()
            return out
        return _PLACEHOLDER.sub(one, text)

    def section(match):
        empty = []
        filled = fill(match.group(1), empty)
        return "" if empty else filled

    text = _SECTION.sub(section, template or "")
    return re.sub(r"\s{2,}", " ", fill(text)).strip()


def spoken_time(dt):
    """Local hour for speech: 'midnight', 'midday', '2 pm', '7 am' (or '7:30 am' off the hour)."""
    if dt is None:
        return ""
    local = dt.astimezone()
    if local.minute == 0 and local.hour == 0:
        return "midnight"
    if local.minute == 0 and local.hour == 12:
        return "midday"
    hour = local.hour % 12 or 12
    suffix = "am" if local.hour < 12 else "pm"
    return f"{hour} {suffix}" if local.minute == 0 else f"{hour}:{local.minute:02d} {suffix}"


def analyse_rain_outlook(hours, now, window, chance_threshold):
    """Look across the next `window` hours (starting with the hour in progress).
    chance_threshold is a 0-1 fraction. Returns None if there is no hourly data."""
    base = None
    for i, hour in enumerate(hours or []):
        start = parse_time(hour.get("forecastStart"))
        if start and start + timedelta(hours=1) > now:
            base = i
            break
    if base is None:
        return None
    span = [h for h in hours[base:base + window] if parse_time(h.get("forecastStart"))]
    if not span:
        return None

    chances = [float(h.get("precipitationChance") or 0) for h in span]
    wet = [c >= chance_threshold for c in chances]
    first_wet = wet.index(True) if True in wet else -1
    first_dry_after = -1
    if first_wet >= 0 and False in wet[first_wet:]:
        first_dry_after = wet.index(False, first_wet)
    peak_index = max(range(len(span)), key=lambda i: chances[i])
    spell_end = first_dry_after if first_dry_after >= 0 else len(span)
    spell_peak = max(chances[first_wet:spell_end]) if first_wet >= 0 else 0.0
    returns = -1
    if first_dry_after >= 0 and True in wet[first_dry_after:]:
        returns = wet.index(True, first_dry_after)

    start_at = lambda i: parse_time(span[i].get("forecastStart")) if i >= 0 else None
    return {
        "rain": first_wet >= 0,
        "hours_until": first_wet,
        "start": start_at(first_wet),
        "stop": start_at(first_dry_after),
        "returns": start_at(returns),
        "spell_peak": spell_peak,
        "peak_chance": chances[peak_index],
        "peak_time": start_at(peak_index),
        "total_mm": sum(float(h.get("precipitationAmount") or 0) for h in span),
        "hours": len(span),
    }


def period_hours(hours, now, period, count=6):
    """Hours in a period, plus a key identifying that period (for fire-once-per-period).
    Times are judged in the Mac's local time zone."""
    local_now = now.astimezone()
    today = local_now.date()
    dated = [(parse_time(h.get("forecastStart")), h) for h in hours or []]
    dated = [(t.astimezone(), h) for t, h in dated if t]
    current = [(t, h) for t, h in dated if t + timedelta(hours=1) > local_now]   # hour in progress onwards

    if period == "today":
        return [h for t, h in current if t.date() == today], f"today:{today}"
    if period == "tomorrow":
        tomorrow = today + timedelta(days=1)
        return [h for t, h in dated if t.date() == tomorrow], f"tomorrow:{tomorrow}"
    if period == "tonight":
        nine_today = local_now.replace(hour=9, minute=0, second=0, microsecond=0)
        if local_now < nine_today:                       # small hours: tonight = now until 9 am
            end, night_of = nine_today, today - timedelta(days=1)
        else:                                            # from 6 pm (or now) until 9 am tomorrow
            end, night_of = nine_today + timedelta(days=1), today
        start = max(local_now.replace(hour=18, minute=0, second=0, microsecond=0)
                    if night_of == today else local_now, local_now)
        return [h for t, h in current if t + timedelta(hours=1) > start and t < end], f"tonight:{night_of}"
    return [h for _, h in current[:count]], "next"


def evaluate_threshold(hours, metric, comparison, value, units):
    """Returns (condition_met, observed_value) or (None, None) when there's no data.
    'below' compares the lowest value, 'above' the highest; rainfall compares the total."""
    field = THRESHOLD_METRICS[metric][0]
    raw = [h.get(field) for h in hours if h.get(field) is not None]
    if not raw:
        return None, None
    if metric == "precipitationAmount":
        observed = units.precip(sum(float(v) for v in raw))
    else:
        converted = [{"temperature": units.temperature, "apparentTemperature": units.temperature,
                      "windSpeed": units.speed, "windGust": units.speed}.get(metric, lambda v: v)(v) for v in raw]
        if metric == "precipitationChance":
            converted = [pct(v) for v in raw]
        observed = min(converted) if comparison == "below" else max(converted)
    met = observed < value if comparison == "below" else observed > value
    return met, observed


def refraction(elevation):
    """Atmospheric refraction correction in degrees (NOAA approximation)."""
    if elevation > 85:
        return 0.0
    te = math.tan(math.radians(elevation))
    if elevation > 5:
        arcsec = 58.1 / te - 0.07 / te ** 3 + 0.000086 / te ** 5
    elif elevation > -0.575:
        arcsec = 1735 + elevation * (-518.2 + elevation * (103.4 + elevation * (-12.79 + elevation * 0.711)))
    else:
        arcsec = -20.772 / te
    return arcsec / 3600.0


def solar_position(when, lat, lon):
    """NOAA solar position. Returns (azimuth from north, elevation incl. refraction,
    the sun's apparent ecliptic longitude, used for the astronomical season)."""
    rad, deg = math.radians, math.degrees
    stamp = when.timestamp()
    t = (stamp / 86400.0 + 2440587.5 - 2451545.0) / 36525.0
    l0 = (280.46646 + t * (36000.76983 + t * 0.0003032)) % 360
    m = 357.52911 + t * (35999.05029 - 0.0001537 * t)
    e = 0.016708634 - t * (0.000042037 + 0.0000001267 * t)
    c = (math.sin(rad(m)) * (1.914602 - t * (0.004817 + 0.000014 * t))
         + math.sin(rad(2 * m)) * (0.019993 - 0.000101 * t) + math.sin(rad(3 * m)) * 0.000289)
    omega = 125.04 - 1934.136 * t
    app_long = l0 + c - 0.00569 - 0.00478 * math.sin(rad(omega))
    obliq = 23 + (26 + (21.448 - t * (46.815 + t * (0.00059 - t * 0.001813))) / 60) / 60
    obliq += 0.00256 * math.cos(rad(omega))
    decl = math.asin(math.sin(rad(obliq)) * math.sin(rad(app_long)))
    y = math.tan(rad(obliq / 2)) ** 2
    eqtime = 4 * deg(y * math.sin(2 * rad(l0)) - 2 * e * math.sin(rad(m))
                     + 4 * e * y * math.sin(rad(m)) * math.cos(2 * rad(l0))
                     - 0.5 * y * y * math.sin(4 * rad(l0)) - 1.25 * e * e * math.sin(2 * rad(m)))
    true_solar = ((stamp % 86400) / 60.0 + eqtime + 4 * lon) % 1440
    ha = rad(true_solar / 4 - 180)
    phi = rad(lat)
    cos_zenith = math.sin(phi) * math.sin(decl) + math.cos(phi) * math.cos(decl) * math.cos(ha)
    elevation = 90 - deg(math.acos(max(-1.0, min(1.0, cos_zenith))))
    azimuth = (deg(math.atan2(math.sin(ha), math.cos(ha) * math.sin(phi) - math.tan(decl) * math.cos(phi))) + 180) % 360
    return azimuth, elevation + refraction(elevation), app_long % 360


def astronomical_season(sun_longitude, lat):
    names = ["Spring", "Summer", "Autumn", "Winter"]
    index = int(sun_longitude // 90) % 4
    return names[(index + 2) % 4 if lat < 0 else index]


def meteorological_season(local_date, lat):
    names = ["Spring", "Summer", "Autumn", "Winter"]
    index = {12: 3, 1: 3, 2: 3, 3: 0, 4: 0, 5: 0, 6: 1, 7: 1, 8: 1, 9: 2, 10: 2, 11: 2}[local_date.month]
    return names[(index + 2) % 4 if lat < 0 else index]


def clear_sky_radiation(elevation):
    """Haurwitz clear-sky global horizontal irradiance, W/m²."""
    if elevation <= 0:
        return 0.0
    s = math.sin(math.radians(elevation))
    return 1098.0 * s * math.exp(-0.057 / s)


def cloud_factor(cloud_fraction):
    """Kasten-Czeplak: share of clear-sky sunshine that gets through a given cloud cover."""
    if cloud_fraction is None:
        return 1.0
    return 1.0 - 0.75 * max(0.0, min(1.0, float(cloud_fraction))) ** 3.4


def parse_facing(text):
    """'225', '225.5' or a compass point like 'SW'. Blank means no facing. Raises ValueError."""
    text = str(text or "").strip().upper()
    if not text:
        return None
    if text in CARDINALS:
        return CARDINALS.index(text) * 22.5
    value = float(text)
    if not 0 <= value <= 360:
        raise ValueError
    return value % 360


def surface_exposure(sun_azimuth, elevation, facing):
    """Sun's bearing relative to a facing (-180..180, negative = to the left) and a 0-100 index of
    how directly it shines on that surface (after Cynical Weather's orientation device)."""
    relative = (sun_azimuth - facing + 180) % 360 - 180
    if elevation <= 0 or abs(relative) >= 90:
        return relative, 0
    return relative, int(round(min(100 - abs(relative) * 100 / 90, elevation * 100 / 15)))


def uv_category(index):
    if index is None:
        return ""
    index = float(index)
    for limit, name in ((3, "Low"), (6, "Moderate"), (8, "High"), (11, "Very High")):
        if index < limit:
            return name
    return "Extreme"


def hourly_stats(hours, local_date, units):
    """Feels-like high/low and averages for one local day, from the hourly forecast."""
    chosen = [h for h in hours or []
              if parse_time(h.get("forecastStart")) and parse_time(h.get("forecastStart")).astimezone().date() == local_date]
    def values(field):
        return [float(h[field]) for h in chosen if h.get(field) is not None]
    feels, temps = values("temperatureApparent"), values("temperature")
    hum, cloud, vis = values("humidity"), values("cloudCover"), values("visibility")
    avg = lambda xs: sum(xs) / len(xs) if xs else None
    return {
        "feelsMax": units.temperature(max(feels)) if feels else None,
        "feelsMin": units.temperature(min(feels)) if feels else None,
        "tempAvg": units.temperature(avg(temps)) if temps else None,
        "humidityAvg": pct(avg(hum)) if hum else None,
        "cloudAvg": pct(avg(cloud)) if cloud else None,
        "visibilityAvg": units.distance(avg(vis)) if vis else None,
        "hours": len(chosen),
    }


def severity_of(alert):
    return str(alert.get("severity") or "unknown").lower()


def select_alerts(alerts, now, min_severity):
    """Active alerts at or above min_severity, most severe first."""
    floor = SEVERITY_RANK.get(min_severity, 1)
    chosen = []
    for alert in alerts or []:
        if SEVERITY_RANK.get(severity_of(alert), 1) < floor:
            continue
        expires = parse_time(alert.get("expireTime"))
        if expires and expires < now:
            continue
        chosen.append(alert)
    chosen.sort(key=lambda a: (-SEVERITY_RANK.get(severity_of(a), 1), a.get("effectiveTime") or ""))
    return chosen


def sql_ignore_list(type_id, state_ids, log_history):
    """Comma-separated sqlLoggerIgnoreStates value, with .ui companions, sorted so it's stable."""
    keep = set(SQL_ALWAYS_LOG)
    if log_history:
        keep |= SQL_METRIC_STATES.get(type_id, set())
    base = sorted({sid for sid in state_ids if not sid.endswith(".ui")} - keep)
    return ", ".join(name for sid in base for name in (sid, f"{sid}.ui"))


def system_timezone():
    try:
        real = os.path.realpath("/etc/localtime")
        if "zoneinfo/" in real:
            return real.split("zoneinfo/", 1)[1]
    except OSError:
        pass
    return "UTC"


def billing_period(local_now, reset_day):
    """Start and end of the WeatherKit billing period containing local_now. Apple resets the
    quota on a fixed day of the month (your membership date), clamped to short months."""
    reset_day = max(1, min(31, int(reset_day or 1)))

    def start_in(year, month):
        last = calendar.monthrange(year, month)[1]
        return local_now.replace(year=year, month=month, day=min(reset_day, last),
                                 hour=0, minute=0, second=0, microsecond=0)

    def next_month(year, month):
        return (year + 1, 1) if month == 12 else (year, month + 1)

    start = start_in(local_now.year, local_now.month)
    if start > local_now:
        year, month = (local_now.year - 1, 12) if local_now.month == 1 else (local_now.year, local_now.month - 1)
        start = start_in(year, month)
    return start, start_in(*next_month(start.year, start.month))


class UsageCounter:
    """Counts WeatherKit requests per local day and month, persisted to a small JSON file.
    Thread-safe; the file is replaced atomically on every change."""

    def __init__(self, path, reset_day=1):
        self.path = path
        self.reset_day = reset_day
        self.lock = threading.Lock()
        self.data = {}
        try:
            with open(path, "r", encoding="utf-8") as handle:
                self.data = json.load(handle)
        except (OSError, ValueError):
            self.data = {}

    def _rollover(self, local_now):
        start, _ = billing_period(local_now, self.reset_day)
        period, day = start.strftime("%Y-%m-%d"), local_now.strftime("%Y-%m-%d")
        if "period" not in self.data and "month_calls" in self.data:
            self.data["period"] = period          # counts from older builds carry over
        if self.data.get("period") != period:
            self.data.update(period=period, month_calls=0, month_failed=0)
            for key in ("synced_at", "synced_value", "over_quota_period"):
                self.data.pop(key, None)
        if self.data.get("day") != day:
            self.data.update(day=day, day_calls=0)

    def _save(self):
        temp = self.path + ".tmp"
        try:
            with open(temp, "w", encoding="utf-8") as handle:
                json.dump(self.data, handle)
            os.replace(temp, self.path)
        except OSError:
            pass                                   # counting is best-effort; never break a poll

    def record(self, ok, now=None):
        local_now = (now or datetime.now(timezone.utc)).astimezone()
        with self.lock:
            self._rollover(local_now)
            self.data["month_calls"] += 1
            self.data["day_calls"] += 1
            if not ok:
                self.data["month_failed"] += 1
            self.data["last_call"] = local_now.isoformat(timespec="seconds")
            self._save()

    def snapshot(self, now=None):
        local_now = (now or datetime.now(timezone.utc)).astimezone()
        with self.lock:
            self._rollover(local_now)
            data = dict(self.data)
        start, end = billing_period(local_now, self.reset_day)
        elapsed = (local_now - start).total_seconds()
        calls = data.get("month_calls", 0)
        # Too early in the period (first hour) to project sensibly
        projected = int(round(calls * (end - start).total_seconds() / elapsed)) if elapsed >= 3600 else calls
        last_day = end - timedelta(days=1)
        data.update(projected=max(projected, calls), period_start=start, period_end=end,
                    month_name=f"{start.day} {start:%b} – {last_day.day} {last_day:%b %Y}",
                    over_quota=data.get("over_quota_period") == data.get("period"))
        return data

    def calibrate(self, calls, now=None):
        """Replace this period's count with Apple's figure and carry on counting from it."""
        local_now = (now or datetime.now(timezone.utc)).astimezone()
        with self.lock:
            self._rollover(local_now)
            self.data.update(month_calls=int(calls), synced_value=int(calls),
                             synced_at=local_now.isoformat(timespec="seconds"))
            self._save()

    def mark_over_quota(self, now=None):
        local_now = (now or datetime.now(timezone.utc)).astimezone()
        with self.lock:
            self._rollover(local_now)
            self.data["over_quota_period"] = self.data["period"]
            self._save()

    def is_over_quota(self, now=None):
        local_now = (now or datetime.now(timezone.utc)).astimezone()
        with self.lock:
            self._rollover(local_now)
            return self.data.get("over_quota_period") == self.data.get("period")

    def warned(self, month):
        with self.lock:
            return self.data.get("warned_month") == month

    def mark_warned(self, month):
        with self.lock:
            self.data["warned_month"] = month
            self._save()


class Units:
    """WeatherKit returns metric: °C, km/h, hPa, mm, metres, fractions for percentages."""

    def __init__(self, prefs):
        self.temp = prefs.get("tempUnit", "C")
        self.wind = prefs.get("windUnit", "mph")
        self.pressure_unit = prefs.get("pressureUnit", "hPa")
        self.precip_unit = prefs.get("precipUnit", "mm")
        self.distance_unit = prefs.get("distanceUnit", "mi")
        try:
            self.decimals = int(prefs.get("decimals", 1))
        except (TypeError, ValueError):
            self.decimals = 1

    def _round(self, value, places=None):
        return None if value is None else round(float(value), self.decimals if places is None else places)

    def _ui(self, value, label, places=None):
        if value is None:
            return ""
        places = self.decimals if places is None else places
        return f"{value:.{places}f} {label}"

    # Temperature
    @property
    def temp_label(self):
        return "°F" if self.temp == "F" else "°C"

    def temperature(self, c):
        if c is None:
            return None
        return self._round(float(c) * 9 / 5 + 32 if self.temp == "F" else c)

    def temp_ui(self, value):
        return self._ui(value, self.temp_label)

    # Wind
    @property
    def speed_label(self):
        return {"mph": "mph", "kph": "km/h", "ms": "m/s", "kn": "kn"}.get(self.wind, "mph")

    def speed(self, kmh):
        if kmh is None:
            return None
        factor = {"mph": 0.621371, "kph": 1.0, "ms": 1 / 3.6, "kn": 0.539957}.get(self.wind, 0.621371)
        return self._round(float(kmh) * factor)

    def speed_ui(self, value):
        return self._ui(value, self.speed_label)

    # Pressure
    def pressure(self, hpa):
        if hpa is None:
            return None
        if self.pressure_unit == "inHg":
            return self._round(float(hpa) * 0.02953, 2)
        if self.pressure_unit == "mmHg":
            return self._round(float(hpa) * 0.750062)
        return self._round(hpa)

    def pressure_ui(self, value):
        places = 2 if self.pressure_unit == "inHg" else None
        return self._ui(value, self.pressure_unit, places)

    # Precipitation
    def precip(self, mm):
        if mm is None:
            return None
        if self.precip_unit == "in":
            return self._round(float(mm) / 25.4, 2)
        return self._round(mm)

    def precip_ui(self, value, per_hour=False):
        places = 2 if self.precip_unit == "in" else None
        label = self.precip_unit + ("/h" if per_hour else "")
        return self._ui(value, label, places)

    # Distance
    def distance(self, metres):
        if metres is None:
            return None
        if self.distance_unit == "km":
            return self._round(float(metres) / 1000)
        return self._round(float(metres) / 1609.344)

    def distance_ui(self, value):
        return self._ui(value, self.distance_unit)

    def wind_string(self, kmh, degrees):
        """'SW at 12 mph', or 'Calm' below 2 km/h."""
        if kmh is None:
            return ""
        if float(kmh) < 2:
            return "Calm"
        speed = int(math.floor(self.speed(kmh) + 0.5))
        direction = cardinal(degrees)
        return f"{direction} at {speed} {self.speed_label}" if direction else f"{speed} {self.speed_label}"


################################################################################
class Plugin(indigo.PluginBase):  # noqa: F821  (indigo is injected by the host)
################################################################################

    def __init__(self, pluginId, pluginDisplayName, pluginVersion, pluginPrefs, **kwargs):
        super().__init__(pluginId, pluginDisplayName, pluginVersion, pluginPrefs, **kwargs)
        self.debug = bool(pluginPrefs.get("showDebugInfo", False))
        self._apply_log_level()

        self._token = None
        self._token_expiry = 0
        self._token_lock = threading.Lock()

        self._refresh_event = threading.Event()
        self._req_lock = threading.Lock()
        self._req_full = False
        self._req_ids = set()
        self._next_sun = 0
        self._cloud_cover = {}     # sun device id -> latest cloud cover fraction
        self._next_poll = 0
        self._backoff = 0
        self._last_error = None


        self._triggers = {}       # trigger.id -> trigger
        self._latches = {}        # (trigger.id, dev.id) -> last condition seen
        self._rain_now = {}       # dev.id -> bool, for Rain Stopped
        self._alert_ids = {}      # dev.id -> set of alert ids seen last poll
        self._threshold_state = {}  # trigger.id -> (period key, condition) from the last poll
        self._usage = None          # UsageCounter, created in startup()

    ########################################
    # Lifecycle
    ########################################

    def startup(self):
        self._migrate_prefs()
        usage_file = os.path.join(indigo.server.getInstallFolderPath(), "Preferences", "Plugins",  # noqa: F821
                                  f"{self.pluginId}.usage.json")
        self._usage = UsageCounter(usage_file)
        if IMPORT_ERROR:
            self.logger.error(f"Required Python packages are missing ({IMPORT_ERROR}). "
                              "Reinstall the plugin so Indigo installs requirements.txt.")
        elif not self._credentials_complete():
            self.logger.warning("WeatherKit credentials not set yet: Plugins > Apple Weather > Configure...")
        self._refresh_event.set()

    def shutdown(self):
        pass

    def _migrate_prefs(self):
        """Builds before 2026.12.01.001 stored either a bare name or a full path in keyPath."""
        prefs = self.pluginPrefs
        if prefs.get("keySource", "file") == "file" and not prefs.get("keyName", "").strip():
            old = prefs.get("keyPath", "").strip()
            if old and os.path.isabs(os.path.expanduser(old)):
                prefs["keySource"] = "path"
            elif old:
                prefs["keyName"] = old
                prefs["keyPath"] = ""

    def runConcurrentThread(self):
        try:
            while True:
                now = time.time()
                if now >= self._next_sun:
                    self._next_sun = now + 60
                    self._update_sun_devices()
                due = now >= self._next_poll
                if due or self._refresh_event.is_set():
                    self._refresh_event.clear()
                    with self._req_lock:
                        full, ids = self._req_full, set(self._req_ids)
                        self._req_full = False
                        self._req_ids.clear()
                    attempted = self._poll_all() if due else set()
                    if full:
                        ids |= {d.id for d in self._weather_devices()}
                    ids -= attempted          # don't ask Apple twice for the same location
                    if ids:
                        self._poll_all(only=ids, scheduled=False)
                self.sleep(1)
        except self.StopThread:
            pass

    def _request_refresh(self, ids=None):
        """ids=None refreshes every device (manual-only ones included); otherwise just
        the locations holding those devices. Picked up by the concurrent thread."""
        with self._req_lock:
            if ids is None:
                self._req_full = True
            else:
                self._req_ids.update(ids)
        self._refresh_event.set()

    def deviceStartComm(self, dev):
        self._enforce_sensor_kind(dev)
        dev.stateListOrDisplayStateIdChanged()
        self._apply_sql_logger_props(dev)
        if dev.deviceTypeId == "sunPosition":
            self._update_sun_device(dev)
        if dev.deviceTypeId in DATASET_FOR_TYPE:
            self._request_refresh({dev.id})

    def _enforce_sensor_kind(self, dev):
        """A device copied from another type (or changed type) keeps the old type's hidden
        Supports* settings. Put them right so it gets the native state its type needs."""
        wanted = SENSOR_KIND.get(dev.deviceTypeId)
        if not wanted:
            return
        props = dev.pluginProps
        on_state, sensor_value = wanted
        if bool(props.get("SupportsOnState", not on_state)) == on_state and \
                bool(props.get("SupportsSensorValue", not sensor_value)) == sensor_value:
            return
        props["SupportsOnState"] = on_state
        props["SupportsSensorValue"] = sensor_value
        dev.replacePluginPropsOnServer(props)
        self.logger.info(f"{dev.name}: corrected its settings to match its device type")

    def _apply_sql_logger_props(self, dev):
        """Keep noisy states out of the SQL Logger history; only write when the value changes."""
        try:
            try:
                dev = indigo.devices[dev.id]  # noqa: F821  (pick up states added by this build)
            except Exception:
                pass
            wanted = sql_ignore_list(dev.deviceTypeId, list(dev.states.keys()),
                                     bool(dev.pluginProps.get("logHistory", False)))
            props = dev.sharedProps
            if props.get("sqlLoggerIgnoreStates", "") != wanted:
                props["sqlLoggerIgnoreStates"] = wanted
                dev.replaceSharedPropsOnServer(props)
                self.logger.debug(f"{dev.name}: updated SQL Logger exclusions")
        except Exception:
            self.logger.exception(f"{dev.name}: couldn't set SQL Logger exclusions")

    def deviceStopComm(self, dev):
        self._rain_now.pop(dev.id, None)
        self._alert_ids.pop(dev.id, None)
        for key in [k for k in self._latches if k[1] == dev.id]:
            del self._latches[key]

    def triggerStartProcessing(self, trigger):
        self._triggers[trigger.id] = trigger

    def triggerStopProcessing(self, trigger):
        self._triggers.pop(trigger.id, None)
        self._threshold_state.pop(trigger.id, None)
        for key in [k for k in self._latches if k[0] == trigger.id]:
            del self._latches[key]

    ########################################
    # Config UI
    ########################################

    def validatePrefsConfigUi(self, valuesDict):
        errors = indigo.Dict()  # noqa: F821
        team = valuesDict.get("teamId", "").strip().upper()
        key_id = valuesDict.get("keyId", "").strip().upper()
        service = valuesDict.get("serviceId", "").strip()

        if not re.fullmatch(r"[A-Z0-9]{10}", team):
            errors["teamId"] = "The Team ID is 10 letters/numbers. It's under Membership details in your developer account."
        if not re.fullmatch(r"[A-Z0-9]{10}", key_id):
            errors["keyId"] = "The Key ID is 10 letters/numbers, shown on the key's page (and in the .p8 file name)."
        if not service or " " in service:
            errors["serviceId"] = "Enter the identifier you registered, e.g. com.yourname.indigoweather"

        key_field = KEY_FIELD_FOR_SOURCE.get(valuesDict.get("keySource", "file"), "keyName")
        if IMPORT_ERROR:
            errors[key_field] = f"Required packages are missing ({IMPORT_ERROR})."
        else:
            try:
                pem = self._read_private_key(valuesDict)
                validate_private_key(pem)
                if key_field == "keyText":
                    valuesDict["keyText"] = pem
            except Exception as exc:
                errors[key_field] = f"Couldn't read the private key: {exc}"

        if not re.fullmatch(r"[A-Za-z]{2}", valuesDict.get("countryCode", "").strip()):
            errors["countryCode"] = "Enter a two-letter country code, e.g. GB."
        if not valuesDict.get("language", "").strip():
            errors["language"] = "Enter a language code, e.g. en-GB."

        if errors:
            return False, valuesDict, errors

        valuesDict["teamId"] = team
        valuesDict["keyId"] = key_id
        valuesDict["serviceId"] = service
        valuesDict["countryCode"] = valuesDict["countryCode"].strip().upper()
        valuesDict["language"] = valuesDict["language"].strip()
        valuesDict["timezone"] = valuesDict.get("timezone", "").strip()
        return True, valuesDict

    def closedPrefsConfigUi(self, valuesDict, userCancelled):
        if userCancelled:
            return
        self.debug = bool(valuesDict.get("showDebugInfo", False))
        self._apply_log_level()
        with self._token_lock:
            self._token = None
        self._last_error = None
        self._backoff = 0
        self._request_refresh()

    def _geocode(self, query):
        """Look a place name up once via OpenStreetMap Nominatim. Returns (lat, lon, display name)."""
        url = "https://nominatim.openstreetmap.org/search?" + urllib.parse.urlencode(
            {"q": query, "format": "jsonv2", "limit": 1})
        request = urllib.request.Request(url, headers={
            "User-Agent": f"Indigo-AppleWeather/{self.pluginVersion} (https://github.com/durosity/Indigo-AppleWeather)",
            "Accept-Language": "en"})
        try:
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
                results = json.loads(response.read().decode("utf-8"))
        except (urllib.error.URLError, TimeoutError, ValueError) as exc:
            raise WeatherKitError(f"the lookup service didn't respond ({exc})")
        if not results:
            raise WeatherKitError("no matching place found")
        top = results[0]
        return float(top["lat"]), float(top["lon"]), top.get("display_name", query)

    def validateDeviceConfigUi(self, valuesDict, typeId, devId):
        errors = indigo.Dict()  # noqa: F821
        if typeId == "sunPosition":
            try:
                parse_facing(valuesDict.get("facing", ""))
            except ValueError:
                errors["facing"] = "Enter a bearing from 0 to 360, a compass point like SW, or leave it blank."
        if typeId != "apiUsage" and not valuesDict.get("useIndigoLocation", True):
            place = valuesDict.get("placeName", "").strip()
            if place and place != valuesDict.get("geocodedPlace", ""):
                try:
                    lat, lon, name = self._geocode(place)
                    valuesDict["latitude"], valuesDict["longitude"] = f"{lat:.4f}", f"{lon:.4f}"
                    valuesDict["geocodedPlace"], valuesDict["resolvedPlace"] = place, name
                    self.logger.info(f"Found '{place}': {name} ({lat:.4f}, {lon:.4f})")
                except WeatherKitError as exc:
                    errors["placeName"] = f"Couldn't look that up: {exc}"
        if typeId == "apiUsage":
            try:
                if int(valuesDict.get("allowance", "")) < 1:
                    raise ValueError
            except ValueError:
                errors["allowance"] = "Enter your monthly call allowance as a whole number."
            try:
                if not 1 <= int(valuesDict.get("resetDay", "1")) <= 31:
                    raise ValueError
            except ValueError:
                errors["resetDay"] = "Enter the day of the month your quota resets (1 to 31)."
            if errors:
                return False, valuesDict, errors
            valuesDict["address"] = "WeatherKit account"
            return True, valuesDict

        if not valuesDict.get("useIndigoLocation", True):
            for field, limit in (("latitude", 90), ("longitude", 180)):
                try:
                    value = float(valuesDict.get(field, ""))
                    if not -limit <= value <= limit:
                        raise ValueError
                except ValueError:
                    errors[field] = f"Enter a decimal {field} between -{limit} and {limit}."

        if typeId in DEFAULT_TEMPLATES and not valuesDict.get("summaryTemplate", "").strip():
            valuesDict["summaryTemplate"] = DEFAULT_TEMPLATES[typeId]
        if typeId == "dailyForecast":
            try:
                if not 0 <= float(valuesDict.get("rainChanceThreshold", "20")) <= 100:
                    raise ValueError
            except ValueError:
                errors["rainChanceThreshold"] = "Enter a percentage from 0 to 100."

        if typeId == "rainOutlook":
            for field, low, high, cast in (("windowHours", 1, 48, int), ("chanceThreshold", 1, 100, float)):
                try:
                    if not low <= cast(valuesDict.get(field, "")) <= high:
                        raise ValueError
                except ValueError:
                    errors[field] = f"Enter a number from {low} to {high}."

        if typeId == "nextHour":
            checks = (("rainWindow", 1, 60, int), ("chanceThreshold", 1, 100, float),
                      ("intensityThreshold", 0, 100, float))
            for field, low, high, cast in checks:
                try:
                    value = cast(valuesDict.get(field, ""))
                    if not low <= value <= high:
                        raise ValueError
                except ValueError:
                    errors[field] = f"Enter a number from {low} to {high}."

        if errors:
            return False, valuesDict, errors

        if valuesDict.get("useIndigoLocation", True):
            valuesDict["address"] = "Indigo location"
        elif valuesDict.get("placeName", "").strip() and valuesDict.get("resolvedPlace"):
            valuesDict["address"] = ", ".join(valuesDict["resolvedPlace"].split(", ")[:2])
        else:
            valuesDict["address"] = f"{float(valuesDict['latitude']):.4f}, {float(valuesDict['longitude']):.4f}"
        return True, valuesDict

    def validateActionConfigUi(self, valuesDict, typeId, actionId):
        errors = indigo.Dict()  # noqa: F821
        if typeId == "setUsageFromApple":
            try:
                if int(str(valuesDict.get("callsUsed", "")).replace(",", "").strip()) < 0:
                    raise ValueError
            except ValueError:
                errors["callsUsed"] = "Enter the 'Used' number from Apple's WeatherKit Usage page."
        if errors:
            return False, valuesDict, errors
        return True, valuesDict

    def validateEventConfigUi(self, valuesDict, typeId, eventId):
        errors = indigo.Dict()  # noqa: F821
        if typeId == "rainStarting":
            try:
                minutes = int(valuesDict.get("minutes", ""))
                if not 1 <= minutes <= 60:
                    raise ValueError
            except ValueError:
                errors["minutes"] = "Enter a whole number of minutes from 1 to 60."
        if typeId == "forecastThreshold":
            if not valuesDict.get("deviceId"):
                errors["deviceId"] = "Choose an Apple Weather device for the location."
            try:
                float(valuesDict.get("value", ""))
            except ValueError:
                errors["value"] = "Enter a number, in the units set in the plugin config."
            if valuesDict.get("period") == "nextHours":
                try:
                    if not 1 <= int(valuesDict.get("hours", "")) <= 48:
                        raise ValueError
                except ValueError:
                    errors["hours"] = "Enter a whole number of hours from 1 to 48."
        if errors:
            return False, valuesDict, errors
        return True, valuesDict

    def locationDeviceList(self, filter="", valuesDict=None, typeId="", targetId=0):
        return [(str(d.id), d.name) for d in indigo.devices.iter("self")  # noqa: F821
                if d.deviceTypeId in DATASET_FOR_TYPE]

    def nextHourDeviceList(self, filter="", valuesDict=None, typeId="", targetId=0):
        return self._device_menu("nextHour")

    def alertDeviceList(self, filter="", valuesDict=None, typeId="", targetId=0):
        return self._device_menu("weatherAlerts")

    def _device_menu(self, type_id):
        items = [("any", "Any device")]
        items += [(str(d.id), d.name) for d in indigo.devices.iter(f"self.{type_id}")]  # noqa: F821
        return items

    ########################################
    # Menu items and actions
    ########################################

    def menuTestCredentials(self, valuesDict=None, typeId=None):
        if not self._credentials_complete():
            self.logger.error("Credentials are incomplete. Configure the plugin first.")
            return
        lat, lon = indigo.server.getLatitudeAndLongitude()  # noqa: F821
        country = self.pluginPrefs.get("countryCode", "GB")
        with self._token_lock:
            self._token = None   # always test with a freshly signed token
        url = f"{API_BASE}/availability/{lat:.4f}/{lon:.4f}?{urllib.parse.urlencode({'country': country})}"
        try:
            datasets = self._request(url)
        except WeatherKitError as exc:
            self.logger.error(f"Credential test failed: {exc}")
            return
        self._update_usage_devices()
        self.logger.info(f"WeatherKit credentials OK. Data available at Indigo's location: {', '.join(datasets) or 'none'}")
        if "forecastNextHour" not in datasets:
            self.logger.info("Next-hour precipitation isn't offered for this location, so Next Hour devices will show as unavailable.")
        if "weatherAlerts" not in datasets:
            self.logger.info("Weather alerts aren't offered for this location/country code.")

    def menuSaveRawResponse(self, valuesDict=None, typeId=None):
        """Save one full response so field names can be checked against real data."""
        if not self._credentials_complete():
            self.logger.error("Credentials are incomplete. Configure the plugin first.")
            return
        lat, lon = indigo.server.getLatitudeAndLongitude()  # noqa: F821
        try:
            data = self._fetch_weather(round(float(lat), 4), round(float(lon), 4), ALL_DATASETS)
        except WeatherKitError as exc:
            self.logger.error(f"Couldn't fetch weather data: {exc}")
            return
        for block in data.values():   # don't put an exact home location in a file that may be shared
            meta = block.get("metadata") if isinstance(block, dict) else None
            if isinstance(meta, dict):
                for key in ("latitude", "longitude"):
                    if key in meta:
                        meta[key] = round(float(meta[key]), 1)
        folder = os.path.join(indigo.server.getInstallFolderPath(), "Logs")  # noqa: F821
        path = os.path.join(folder, f"AppleWeather-raw-{datetime.now():%Y%m%d-%H%M%S}.json")
        try:
            os.makedirs(folder, exist_ok=True)
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=2)
        except OSError as exc:
            self.logger.error(f"Couldn't save the response: {exc}")
            return
        self._update_usage_devices()
        self.logger.info(f"Saved raw WeatherKit response to {path} (location rounded to 1 decimal place)")

    def _set_usage_from_apple(self, raw):
        try:
            calls = int(str(raw).replace(",", "").strip())
            if calls < 0:
                raise ValueError
        except (TypeError, ValueError):
            self.logger.error(f"Set Usage From Apple: '{raw}' isn't a whole number of calls.")
            return False
        if not self._usage:
            return False
        self._usage.reset_day = self._reset_day()
        self._usage.calibrate(calls)
        self.logger.info(f"WeatherKit usage set to {calls:,} calls from Apple's figure; counting on from there.")
        self._update_usage_devices()
        return True

    def menuSetUsageFromApple(self, valuesDict=None, typeId=None):
        self._set_usage_from_apple((valuesDict or {}).get("callsUsed", ""))
        return True

    def actionSetUsageFromApple(self, action):
        self._set_usage_from_apple(action.props.get("callsUsed", ""))

    def menuRefreshAll(self, valuesDict=None, typeId=None):
        self.logger.info("Refreshing all Apple Weather devices")
        self._request_refresh()

    def actionRefreshAll(self, action):
        self._request_refresh()

    def actionUpdateDevice(self, action):
        dev = indigo.devices[action.deviceId]  # noqa: F821
        if dev.deviceTypeId == "sunPosition":
            self._update_sun_device(dev)
        if dev.deviceTypeId in DATASET_FOR_TYPE:
            self._request_refresh({dev.id})

    def menuToggleDebug(self, valuesDict=None, typeId=None):
        self.debug = not self.debug
        self.pluginPrefs["showDebugInfo"] = self.debug
        self._apply_log_level()
        self.logger.info(f"Debug logging {'on' if self.debug else 'off'}")

    def actionControlUniversal(self, action, dev):
        if action.deviceAction == indigo.kUniversalAction.RequestStatus:  # noqa: F821
            if dev.deviceTypeId == "sunPosition":
                self._update_sun_device(dev)
            self._request_refresh({dev.id})

    ########################################
    # Credentials and HTTP
    ########################################

    def _apply_log_level(self):
        self.indigo_log_handler.setLevel(logging.DEBUG if self.debug else logging.INFO)

    def _credentials_complete(self):
        prefs = self.pluginPrefs
        key_ok = prefs.get(KEY_FIELD_FOR_SOURCE.get(prefs.get("keySource", "file"), "keyName"), "").strip()
        return all(prefs.get(k, "").strip() for k in ("teamId", "keyId", "serviceId")) and bool(key_ok)

    def _read_private_key(self, prefs=None):
        prefs = prefs if prefs is not None else self.pluginPrefs
        source = prefs.get("keySource", "file")
        if source in ("file", "path"):
            path = self._resolve_key_path(prefs.get(KEY_FIELD_FOR_SOURCE[source], ""))
            if not path:
                raise WeatherKitError("no key file set")
            if not os.path.isfile(path):
                raise WeatherKitError(f"file not found: {path}")
            with open(path, "r", encoding="utf-8") as handle:
                raw = handle.read()
        else:
            raw = prefs.get("keyText", "")
        return normalise_pem(raw)

    def _resolve_key_path(self, raw):
        """A bare file name means Indigo's Preferences/Plugins folder, so the key
        moves with the Indigo install folder when upgrading or migrating."""
        path = os.path.expanduser((raw or "").strip())
        if path and not os.path.isabs(path):
            path = os.path.join(indigo.server.getInstallFolderPath(), "Preferences", "Plugins", path)  # noqa: F821
        return path

    def _get_token(self):
        with self._token_lock:
            now = time.time()
            if self._token and now < self._token_expiry - TOKEN_REFRESH_MARGIN:
                return self._token
            if IMPORT_ERROR:
                raise WeatherKitError(f"Required packages are missing ({IMPORT_ERROR})")
            try:
                pem = self._read_private_key()
                self._token, self._token_expiry = build_token(
                    self.pluginPrefs.get("teamId", "").strip(),
                    self.pluginPrefs.get("keyId", "").strip(),
                    self.pluginPrefs.get("serviceId", "").strip(),
                    pem, now)
            except WeatherKitError:
                raise
            except Exception as exc:
                raise WeatherKitError(f"Couldn't sign the WeatherKit token: {exc}")
            self.logger.debug("Signed a new WeatherKit token")
            return self._token

    def _request(self, url, auth=True):
        headers = {"Accept": "application/json",
                   "User-Agent": f"Indigo-AppleWeather/{self.pluginVersion}"}
        if auth:
            headers["Authorization"] = f"Bearer {self._get_token()}"
        self.logger.debug(f"GET {redact_coords(url)}")
        request = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
                body = response.read().decode("utf-8")
            self._count_call(True)
        except urllib.error.HTTPError as exc:
            self._count_call(False)              # Apple answered, so it may count against the allowance
            raise self._http_error(exc)
        except urllib.error.URLError as exc:
            raise WeatherKitError(f"Couldn't reach WeatherKit: {exc.reason}")
        except TimeoutError:
            raise WeatherKitError("WeatherKit request timed out")
        try:
            return json.loads(body) if body else {}
        except json.JSONDecodeError:
            raise WeatherKitError("WeatherKit returned a response that wasn't valid JSON")

    def _reset_day(self):
        for dev in indigo.devices.iter("self.apiUsage"):  # noqa: F821
            try:
                return max(1, min(31, int(dev.pluginProps.get("resetDay", 1))))
            except (TypeError, ValueError):
                pass
        return 1

    def _next_reset_text(self):
        if not self._usage:
            return "your quota resets"
        end = self._usage.snapshot()["period_end"]
        return f"{end.day} {end:%B}"

    def _over_quota_message(self):
        return (f"Your monthly WeatherKit allowance is used up (OVER_QUOTA). Weather updates are paused "
                f"until it resets on {self._next_reset_text()}.")

    def _count_call(self, ok):
        if self._usage:
            self._usage.record(ok)

    def _update_usage_devices(self):
        devices = [d for d in indigo.devices.iter("self.apiUsage") if d.enabled and d.configured]  # noqa: F821
        if not devices or not self._usage:
            return
        self._usage.reset_day = self._reset_day()
        snap = self._usage.snapshot()
        now = datetime.now(timezone.utc)
        smallest_allowance = None
        for dev in devices:
            try:
                allowance = max(1, int(dev.pluginProps.get("allowance", 500000)))
            except (TypeError, ValueError):
                allowance = 500000
            smallest_allowance = min(allowance, smallest_allowance or allowance)
            calls, projected = snap.get("month_calls", 0), snap["projected"]
            last = parse_time(snap.get("last_call"))
            self._push(dev, [
                {"key": "sensorValue", "value": calls, "uiValue": f"{calls:,} calls", "decimalPlaces": 0},
                {"key": "callsToday", "value": snap.get("day_calls", 0)},
                {"key": "callsThisMonth", "value": calls},
                {"key": "failedThisMonth", "value": snap.get("month_failed", 0)},
                {"key": "projectedThisMonth", "value": projected},
                {"key": "allowance", "value": allowance},
                {"key": "percentUsed", "value": round(calls * 100.0 / allowance, 1)},
                {"key": "projectedPercent", "value": round(projected * 100.0 / allowance, 1)},
                {"key": "month", "value": snap["month_name"]},
                {"key": "resetDate", "value": local_str(snap["period_end"], "%Y-%m-%d")},
                {"key": "syncedFromApple", "value": local_str(parse_time(snap.get("synced_at")), "%Y-%m-%d %H:%M")},
                {"key": "syncedValue", "value": snap.get("synced_value", -1)},
                {"key": "quotaExceeded", "value": snap["over_quota"]},
                {"key": "lastCallTime", "value": local_str(last, "%Y-%m-%d %H:%M:%S")},
            ], now)
            if snap["over_quota"]:
                self._mark_error(dev, "Allowance used up")

        month = snap.get("month", "")
        if smallest_allowance and snap["projected"] > USAGE_WARN_FRACTION * smallest_allowance \
                and not self._usage.warned(month):
            self.logger.warning(f"WeatherKit usage is on course for about {snap['projected']:,} calls in "
                                f"{snap['month_name']}, over {int(USAGE_WARN_FRACTION * 100)}% of your "
                                f"{smallest_allowance:,} allowance. Consider a longer update interval.")
            self._usage.mark_warned(month)

    def _http_error(self, exc):
        body = exc.read().decode("utf-8", "replace") if exc.fp else ""
        reason = ""
        try:
            parsed = json.loads(body)
            reason = parsed.get("reason") or parsed.get("message") or ""
        except (json.JSONDecodeError, AttributeError):
            reason = body[:200].strip()
        self.logger.debug(f"HTTP {exc.code}: {body[:500]}")

        if exc.code in (401, 403):
            with self._token_lock:
                self._token = None   # re-sign on the next attempt
        if reason == "OVER_QUOTA":
            if self._usage:
                self._usage.mark_over_quota()
            message = self._over_quota_message()
        elif reason in API_REASONS:
            message = API_REASONS[reason]
        elif exc.code == 401:
            message = "Authentication failed. Check Team ID, Key ID, Service ID and the private key."
        elif exc.code == 403:
            message = "Access denied by WeatherKit. Check the key has WeatherKit enabled and your membership is active."
        elif exc.code == 429:
            message = "WeatherKit rate limit reached. Backing off."
        else:
            message = f"WeatherKit returned HTTP {exc.code}" + (f" ({reason})" if reason else "")
        return WeatherKitError(message, exc.code, reason)

    ########################################
    # Polling
    ########################################

    def _timezone(self):
        return self.pluginPrefs.get("timezone", "").strip() or system_timezone()

    def _poll_interval(self):
        try:
            return max(5, int(self.pluginPrefs.get("pollInterval", 5))) * 60
        except (TypeError, ValueError):
            return 300

    def _device_location(self, dev):
        props = dev.pluginProps
        if props.get("useIndigoLocation", True):
            lat, lon = indigo.server.getLatitudeAndLongitude()  # noqa: F821
        else:
            lat, lon = float(props["latitude"]), float(props["longitude"])
        return round(float(lat), 4), round(float(lon), 4)

    def _log_error_once(self, message):
        """Log a failure once, then stay quiet until it changes or clears."""
        if message != self._last_error:
            self.logger.error(message)
            self._last_error = message
        else:
            self.logger.debug(f"Still failing: {message}")

    def _weather_devices(self):
        return [d for d in indigo.devices.iter("self")  # noqa: F821
                if d.enabled and d.configured and d.deviceTypeId in DATASET_FOR_TYPE]

    @staticmethod
    def _datasets_for(dev):
        if dev.deviceTypeId == "sunPosition" and not dev.pluginProps.get("useCloudCover", True):
            return set()
        return set(DATASET_FOR_TYPE.get(dev.deviceTypeId, ()))

    def _poll_all(self, only=None, scheduled=True):
        """Scheduled polls cover every device except manual-only ones and set the next poll time.
        With `only`, just the locations holding those device ids are fetched (manual-only included).
        Returns the ids of every device whose location was attempted."""
        interval = self._poll_interval()
        devices = self._weather_devices()
        if scheduled:
            devices = [d for d in devices if not d.pluginProps.get("manualOnly", False)]
        attempted = set()
        if not devices:
            self._update_usage_devices()
            if scheduled:
                self._next_poll = time.time() + interval
            return attempted
        if IMPORT_ERROR or not self._credentials_complete():
            for dev in devices:
                self._mark_error(dev, "Not configured")
            if scheduled:
                self._next_poll = time.time() + interval
            return {d.id for d in devices}

        if self._usage:
            self._usage.reset_day = self._reset_day()
            if self._usage.is_over_quota():
                self._log_error_once(self._over_quota_message())
                for dev in devices:
                    self._mark_error(dev, "Allowance used up")
                self._update_usage_devices()
                if scheduled:
                    self._next_poll = time.time() + interval
                return {d.id for d in devices}

        # One request per location, covering every dataset its devices need
        groups = {}
        for dev in devices:
            try:
                groups.setdefault(self._device_location(dev), []).append(dev)
            except (KeyError, TypeError, ValueError):
                self._mark_error(dev, "Invalid location")
                attempted.add(dev.id)
        if only is not None:
            groups = {loc: devs for loc, devs in groups.items() if any(d.id in only for d in devs)}

        units = Units(self.pluginPrefs)
        failed = False
        for (lat, lon), devs in groups.items():
            attempted.update(d.id for d in devs)
            datasets = set().union(*(self._datasets_for(d) for d in devs))
            group_ids = {str(d.id) for d in devs}
            thresholds = [t for t in self._triggers.values()
                          if t.pluginTypeId == "forecastThreshold" and t.pluginProps.get("deviceId") in group_ids]
            if thresholds:
                datasets.add("forecastHourly")
            if not datasets:
                continue                  # e.g. a sun device that doesn't use cloud cover
            try:
                data = self._fetch_weather(lat, lon, sorted(datasets))
            except WeatherKitError as exc:
                failed = True
                self._log_error_once(str(exc))
                for dev in devs:
                    self._mark_error(dev, "Allowance used up" if exc.reason == "OVER_QUOTA" else str(exc)[:80])
                continue

            for dev in devs:
                try:
                    self._update_device(dev, data, units)
                except Exception:
                    self.logger.exception(f"Error updating {dev.name}")
            for trig in thresholds:
                try:
                    self._check_threshold(trig, data, units, datetime.now(timezone.utc))
                except Exception:
                    self.logger.exception(f"Error checking trigger {trig.name}")

        self._update_usage_devices()
        if not scheduled:
            return attempted
        if failed:
            self._backoff = min(MAX_BACKOFF, self._backoff * 2 if self._backoff else MIN_BACKOFF)
            self._next_poll = time.time() + self._backoff
            self.logger.debug(f"Retrying in {self._backoff} seconds")
        else:
            if self._last_error:
                self.logger.info("WeatherKit connection restored")
            self._last_error = None
            self._backoff = 0
            self._next_poll = time.time() + interval
        return attempted

    def _fetch_weather(self, lat, lon, datasets):
        language = urllib.parse.quote(self.pluginPrefs.get("language", "en-GB").strip() or "en-GB")
        params = {
            "dataSets": ",".join(datasets),
            "timezone": self._timezone(),
            "countryCode": self.pluginPrefs.get("countryCode", "GB"),
        }
        url = f"{API_BASE}/weather/{language}/{lat:.4f}/{lon:.4f}?{urllib.parse.urlencode(params)}"
        data = self._request(url)
        self.logger.debug(f"Received datasets: {', '.join(k for k in data if k in ALL_DATASETS)}")
        return data

    ########################################
    # Device updates
    ########################################

    def _update_device(self, dev, data, units):
        handler = {
            "currentConditions": self._update_current,
            "dailyForecast": self._update_daily,
            "hourlyForecast": self._update_hourly,
            "nextHour": self._update_next_hour,
            "weatherAlerts": self._update_alerts,
            "rainOutlook": self._update_rain_outlook,
            "forecastSummary": self._update_week,
            "sunPosition": self._update_sun_from_weather,
        }.get(dev.deviceTypeId)
        if handler:
            handler(dev, data, units, datetime.now(timezone.utc))

    def _push(self, dev, states, now):
        states = [s for s in states if s.get("value") is not None]
        # Never send a native state the device can't hold (e.g. a device copied from another type)
        if not getattr(dev, "supportsSensorValue", True):
            states = [s for s in states if s["key"] != "sensorValue"]
        if not getattr(dev, "supportsOnState", True):
            states = [s for s in states if s["key"] != "onOffState"]
        states.append({"key": "status", "value": "OK"})
        states.append({"key": "lastUpdate", "value": local_str(now, "%Y-%m-%d %H:%M:%S")})
        dev.updateStatesOnServer(states)
        if dev.errorState:
            dev.setErrorStateOnServer(None)

    def _summary(self, dev, states, extras):
        template = dev.pluginProps.get("summaryTemplate", "").strip() or DEFAULT_TEMPLATES[dev.deviceTypeId]
        values = {st["key"]: st["value"] for st in states if st["key"] not in ("sensorValue", "onOffState")}
        values.update(extras)
        return render_template(template, values)

    def _mark_error(self, dev, text):
        dev.updateStateOnServer("status", text)
        dev.setErrorStateOnServer("error")

    def _update_current(self, dev, data, units, now):
        cw = data.get("currentWeather")
        if not cw:
            self._mark_error(dev, "No current conditions returned")
            return
        temp = units.temperature(cw.get("temperature"))
        wind = units.speed(cw.get("windSpeed"))
        gust = units.speed(cw.get("windGust"))
        pressure = units.pressure(cw.get("pressure"))
        visibility = units.distance(cw.get("visibility"))
        intensity = units.precip(cw.get("precipitationIntensity"))
        states = [
            {"key": "sensorValue", "value": temp, "uiValue": units.temp_ui(temp), "decimalPlaces": units.decimals},
            {"key": "temperature", "value": temp, "uiValue": units.temp_ui(temp)},
            {"key": "apparentTemperature", "value": units.temperature(cw.get("temperatureApparent"))},
            {"key": "dewPoint", "value": units.temperature(cw.get("temperatureDewPoint"))},
            {"key": "humidity", "value": pct(cw.get("humidity"))},
            {"key": "pressure", "value": pressure, "uiValue": units.pressure_ui(pressure)},
            {"key": "pressureTrend", "value": split_camel(cw.get("pressureTrend"))},
            {"key": "windSpeed", "value": wind, "uiValue": units.speed_ui(wind)},
            {"key": "windGust", "value": gust, "uiValue": units.speed_ui(gust)},
            {"key": "windDirection", "value": cw.get("windDirection")},
            {"key": "windDirectionCardinal", "value": cardinal(cw.get("windDirection"))},
            {"key": "uvIndex", "value": cw.get("uvIndex")},
            {"key": "visibility", "value": visibility, "uiValue": units.distance_ui(visibility)},
            {"key": "cloudCover", "value": pct(cw.get("cloudCover"))},
            {"key": "precipitationIntensity", "value": intensity, "uiValue": units.precip_ui(intensity, per_hour=True)},
            {"key": "isDaylight", "value": bool(cw.get("daylight"))},
            {"key": "iconName", "value": icon_name(cw.get("conditionCode"), bool(cw.get("daylight", True)))},
            {"key": "condition", "value": split_camel(cw.get("conditionCode"))},
            {"key": "conditionCode", "value": cw.get("conditionCode", "")},
            {"key": "asOf", "value": local_str(parse_time(cw.get("asOf")))},
            {"key": "attributionUrl", "value": (cw.get("metadata") or {}).get("attributionURL", "")},
            {"key": "uvCategory", "value": uv_category(cw.get("uvIndex"))},
            {"key": "cloudCoverLow", "value": pct(cw.get("cloudCoverLowAltPct"))},
            {"key": "cloudCoverMid", "value": pct(cw.get("cloudCoverMidAltPct"))},
            {"key": "cloudCoverHigh", "value": pct(cw.get("cloudCoverHighAltPct"))},
            {"key": "windString", "value": units.wind_string(cw.get("windSpeed"), cw.get("windDirection"))},
            {"key": "temperatureString", "value": units.temp_ui(temp)},
            {"key": "temperatureRounded", "value": int(math.floor(temp + 0.5)) if temp is not None else None},
            {"key": "rainChanceToday", "value": pct((pick_day((data.get("forecastDaily") or {}).get("days"), now, 0) or {}).get("precipitationChance"))},
            {"key": "iconNameClassic", "value": classic_icon(cw.get("conditionCode"), bool(cw.get("daylight", True)))},
        ]
        apparent = units.temperature(cw.get("temperatureApparent"))
        extras = {
            "windDescription": wind_description(cw.get("windSpeed"), cw.get("windDirection")),
            "windDirectionName": direction_name(cw.get("windDirection")),
            "feelsLikeIfDifferent": apparent if temp is not None and apparent is not None
                                    and abs(round(apparent) - round(temp)) >= 2 else "",
        }
        states.append({"key": "spokenSummary", "value": self._summary(dev, states, extras)})
        self._push(dev, states, now)
        dev.updateStateImageOnServer(indigo.kStateImageSel.TemperatureSensor)  # noqa: F821

    def _update_daily(self, dev, data, units, now):
        offset = int(dev.pluginProps.get("dayOffset", 0))
        day = pick_day((data.get("forecastDaily") or {}).get("days"), now, offset)
        if not day:
            self._mark_error(dev, "Forecast day not available")
            return
        start = parse_time(day.get("forecastStart"))
        midday = start + timedelta(hours=12) if start else None   # safe date across time zones/DST
        day_name = {0: "Today", 1: "Tomorrow"}.get(offset, local_str(midday, "%A"))
        high = units.temperature(day.get("temperatureMax"))
        low = units.temperature(day.get("temperatureMin"))
        rain = units.precip(day.get("precipitationAmount"))
        snow = units.precip(day.get("snowfallAmount"))
        wind = units.speed(day.get("windSpeedMax"))
        gust = units.speed(day.get("windGustSpeedMax"))
        length_minutes, length_text = day_length(parse_time(day.get("sunrise")), parse_time(day.get("sunset")))
        stats = hourly_stats((data.get("forecastHourly") or {}).get("hours"), midday.astimezone().date() if midday else None, units)
        ui = f"{high:.{units.decimals}f} / {low:.{units.decimals}f} {units.temp_label}" if high is not None and low is not None else ""
        states = [
            {"key": "sensorValue", "value": high, "uiValue": ui, "decimalPlaces": units.decimals},
            {"key": "temperatureMax", "value": high, "uiValue": units.temp_ui(high)},
            {"key": "temperatureMin", "value": low, "uiValue": units.temp_ui(low)},
            {"key": "forecastDate", "value": local_str(midday, "%Y-%m-%d")},
            {"key": "dayName", "value": day_name},
            {"key": "condition", "value": split_camel(day.get("conditionCode"))},
            {"key": "conditionCode", "value": day.get("conditionCode", "")},
            {"key": "daytimeCondition", "value": split_camel((day.get("daytimeForecast") or {}).get("conditionCode"))},
            {"key": "overnightCondition", "value": split_camel((day.get("overnightForecast") or {}).get("conditionCode"))},
            {"key": "precipitationChance", "value": pct(day.get("precipitationChance"))},
            {"key": "precipitationAmount", "value": rain, "uiValue": units.precip_ui(rain)},
            {"key": "precipitationType", "value": split_camel(day.get("precipitationType"))},
            {"key": "snowfallAmount", "value": snow, "uiValue": units.precip_ui(snow)},
            {"key": "uvIndexMax", "value": day.get("maxUvIndex")},
            {"key": "windSpeedMax", "value": wind, "uiValue": units.speed_ui(wind)},
            {"key": "windGustMax", "value": gust, "uiValue": units.speed_ui(gust)},
            {"key": "sunrise", "value": local_str(parse_time(day.get("sunrise")), "%H:%M")},
            {"key": "sunset", "value": local_str(parse_time(day.get("sunset")), "%H:%M")},
            {"key": "moonPhase", "value": split_camel(day.get("moonPhase"))},
            {"key": "iconName", "value": icon_name(day.get("conditionCode"), True)},
            {"key": "civilDawn", "value": hhmm(day.get("sunriseCivil"))},
            {"key": "civilDusk", "value": hhmm(day.get("sunsetCivil"))},
            {"key": "nauticalDawn", "value": hhmm(day.get("sunriseNautical"))},
            {"key": "nauticalDusk", "value": hhmm(day.get("sunsetNautical"))},
            {"key": "astronomicalDawn", "value": hhmm(day.get("sunriseAstronomical"))},
            {"key": "astronomicalDusk", "value": hhmm(day.get("sunsetAstronomical"))},
            {"key": "solarNoon", "value": hhmm(day.get("solarNoon"))},
            {"key": "moonrise", "value": hhmm(day.get("moonrise"))},
            {"key": "moonset", "value": hhmm(day.get("moonset"))},
            {"key": "dayLengthMinutes", "value": length_minutes},
            {"key": "dayLength", "value": length_text},
            {"key": "feelsLikeMax", "value": stats["feelsMax"]},
            {"key": "feelsLikeMin", "value": stats["feelsMin"]},
            {"key": "dayShort", "value": local_str(midday, "%a")},
            {"key": "highLowString", "value": f"H: {_spoken(high)}º / L: {_spoken(low)}º" if high is not None and low is not None else ""},
            {"key": "iconNameClassic", "value": classic_icon(day.get("conditionCode"), True)},
        ]
        daytime = day.get("daytimeForecast") or {}
        chance = pct(day.get("precipitationChance"))
        try:
            threshold = float(dev.pluginProps.get("rainChanceThreshold", 20))
        except (TypeError, ValueError):
            threshold = 20
        extras = {
            "windDescription": wind_description(day.get("windSpeedMax"), daytime.get("windDirection")),
            "windDirectionName": direction_name(daytime.get("windDirection")),
            "rainChanceIfLikely": chance if chance is not None and chance >= threshold else "",
        }
        states.append({"key": "spokenSummary", "value": self._summary(dev, states, extras)})
        self._push(dev, states, now)
        dev.updateStateImageOnServer(indigo.kStateImageSel.TemperatureSensor)  # noqa: F821

    def _update_hourly(self, dev, data, units, now):
        offset = int(dev.pluginProps.get("hourOffset", 1))
        hour = pick_hour((data.get("forecastHourly") or {}).get("hours"), now, offset)
        if not hour:
            self._mark_error(dev, "Forecast hour not available")
            return
        temp = units.temperature(hour.get("temperature"))
        wind = units.speed(hour.get("windSpeed"))
        gust = units.speed(hour.get("windGust"))
        pressure = units.pressure(hour.get("pressure"))
        rain = units.precip(hour.get("precipitationAmount"))
        intensity = units.precip(hour.get("precipitationIntensity"))
        visibility = units.distance(hour.get("visibility"))
        states = [
            {"key": "sensorValue", "value": temp, "uiValue": units.temp_ui(temp), "decimalPlaces": units.decimals},
            {"key": "temperature", "value": temp, "uiValue": units.temp_ui(temp)},
            {"key": "apparentTemperature", "value": units.temperature(hour.get("temperatureApparent"))},
            {"key": "dewPoint", "value": units.temperature(hour.get("temperatureDewPoint"))},
            {"key": "forecastTime", "value": local_str(parse_time(hour.get("forecastStart")))},
            {"key": "condition", "value": split_camel(hour.get("conditionCode"))},
            {"key": "conditionCode", "value": hour.get("conditionCode", "")},
            {"key": "humidity", "value": pct(hour.get("humidity"))},
            {"key": "precipitationChance", "value": pct(hour.get("precipitationChance"))},
            {"key": "precipitationAmount", "value": rain, "uiValue": units.precip_ui(rain)},
            {"key": "precipitationIntensity", "value": intensity, "uiValue": units.precip_ui(intensity, per_hour=True)},
            {"key": "precipitationType", "value": split_camel(hour.get("precipitationType"))},
            {"key": "windSpeed", "value": wind, "uiValue": units.speed_ui(wind)},
            {"key": "windGust", "value": gust, "uiValue": units.speed_ui(gust)},
            {"key": "windDirection", "value": hour.get("windDirection")},
            {"key": "windDirectionCardinal", "value": cardinal(hour.get("windDirection"))},
            {"key": "uvIndex", "value": hour.get("uvIndex")},
            {"key": "cloudCover", "value": pct(hour.get("cloudCover"))},
            {"key": "pressure", "value": pressure, "uiValue": units.pressure_ui(pressure)},
            {"key": "visibility", "value": visibility, "uiValue": units.distance_ui(visibility)},
            {"key": "isDaylight", "value": bool(hour.get("daylight"))},
            {"key": "iconName", "value": icon_name(hour.get("conditionCode"), bool(hour.get("daylight", True)))},
            {"key": "uvCategory", "value": uv_category(hour.get("uvIndex"))},
            {"key": "windString", "value": units.wind_string(hour.get("windSpeed"), hour.get("windDirection"))},
            {"key": "forecastHour", "value": str(parse_time(hour.get("forecastStart")).astimezone().hour) if parse_time(hour.get("forecastStart")) else ""},
            {"key": "iconNameClassic", "value": classic_icon(hour.get("conditionCode"), bool(hour.get("daylight", True)))},
        ]
        self._push(dev, states, now)
        dev.updateStateImageOnServer(indigo.kStateImageSel.TemperatureSensor)  # noqa: F821

    def _update_next_hour(self, dev, data, units, now):
        props = dev.pluginProps
        result = analyse_next_hour(
            data.get("forecastNextHour"), now,
            float(props.get("chanceThreshold", 50)) / 100.0,
            float(props.get("intensityThreshold", 0.1)))

        if result is None:
            self._push(dev, [
                {"key": "onOffState", "value": False, "uiValue": "n/a"},
                {"key": "available", "value": False},
                {"key": "rainNow", "value": False},
                {"key": "minutesUntilRain", "value": -1},
                {"key": "minutesUntilStop", "value": -1},
                {"key": "summary", "value": "Not available for this location"},
            ], now)
            dev.updateStateImageOnServer(indigo.kStateImageSel.SensorOff)  # noqa: F821
            self._rain_now.pop(dev.id, None)
            return

        window = int(props.get("rainWindow", 15))
        rain_soon = result["rain_now"] or 0 <= result["until_rain"] <= window
        intensity = units.precip(result["peak_intensity"])
        self._push(dev, [
            {"key": "onOffState", "value": rain_soon, "uiValue": "rain" if rain_soon else "dry"},
            {"key": "available", "value": True},
            {"key": "rainNow", "value": result["rain_now"]},
            {"key": "minutesUntilRain", "value": result["until_rain"]},
            {"key": "minutesUntilStop", "value": result["until_stop"]},
            {"key": "peakChance", "value": pct(result["peak_chance"])},
            {"key": "peakIntensity", "value": intensity, "uiValue": units.precip_ui(intensity, per_hour=True)},
            {"key": "summary", "value": result["summary"]},
        ], now)
        dev.updateStateImageOnServer(
            indigo.kStateImageSel.SensorOn if rain_soon else indigo.kStateImageSel.SensorOff)  # noqa: F821

        # Triggers: fire on transitions only, never on the first reading after startup
        for trig in self._matching_triggers("rainStarting", dev):
            try:
                minutes = int(trig.pluginProps.get("minutes", 10))
            except (TypeError, ValueError):
                minutes = 10
            due = result["rain_now"] or 0 <= result["until_rain"] <= minutes
            if self._latch(trig, dev, due) == (False, True):
                self.logger.info(f"{dev.name}: {result['summary']}")
                indigo.trigger.execute(trig)  # noqa: F821

        previous = self._rain_now.get(dev.id)
        self._rain_now[dev.id] = result["rain_now"]
        if previous is True and not result["rain_now"]:
            for trig in self._matching_triggers("rainStopped", dev):
                indigo.trigger.execute(trig)  # noqa: F821

    def _update_sun_from_weather(self, dev, data, units, now):
        cw = data.get("currentWeather") or {}
        if cw.get("cloudCover") is not None:
            self._cloud_cover[dev.id] = float(cw["cloudCover"])
        self._update_sun_device(dev)

    def _update_sun_devices(self):
        for dev in indigo.devices.iter("self.sunPosition"):  # noqa: F821
            if dev.enabled and dev.configured:
                self._update_sun_device(dev)

    def _update_sun_device(self, dev):
        """Pure maths, run every minute: no WeatherKit calls (cloud cover comes from the normal poll)."""
        try:
            lat, lon = self._device_location(dev)
        except (KeyError, TypeError, ValueError):
            self._mark_error(dev, "Invalid location")
            return
        props = dev.pluginProps
        now = datetime.now(timezone.utc)
        azimuth, elevation, sun_longitude = solar_position(now, lat, lon)
        try:
            facing = parse_facing(props.get("facing", ""))
        except ValueError:
            facing = None
        cloud = self._cloud_cover.get(dev.id) if props.get("useCloudCover", True) else None
        factor = cloud_factor(cloud)
        clear = clear_sky_radiation(elevation)
        states = [
            {"key": "azimuth", "value": round(azimuth, 1), "uiValue": f"{azimuth:.1f}°"},
            {"key": "azimuthCardinal", "value": cardinal(azimuth)},
            {"key": "elevation", "value": round(elevation, 1), "uiValue": f"{elevation:.1f}°"},
            {"key": "isUp", "value": elevation > -0.833},
            {"key": "clearSkyRadiation", "value": int(round(clear))},
            {"key": "estimatedRadiation", "value": int(round(clear * factor))},
            {"key": "cloudCover", "value": pct(cloud) if cloud is not None else -1},
            {"key": "season", "value": astronomical_season(sun_longitude, lat)},
            {"key": "meteorologicalSeason", "value": meteorological_season(now.astimezone().date(), lat)},
        ]
        if facing is not None:
            relative, exposure = surface_exposure(azimuth, elevation, facing)
            on_surface = int(round(exposure * factor))
            states += [
                {"key": "facing", "value": facing},
                {"key": "relativeAzimuth", "value": round(relative, 1), "uiValue": f"{relative:.1f}°"},
                {"key": "sunOnSurfaceClear", "value": exposure},
                {"key": "sunOnSurface", "value": on_surface},
                {"key": "sensorValue", "value": on_surface, "uiValue": f"{on_surface}%", "decimalPlaces": 0},
            ]
        else:
            states += [
                {"key": "facing", "value": -1},
                {"key": "sensorValue", "value": round(elevation, 1), "uiValue": f"{elevation:.1f}°", "decimalPlaces": 1},
            ]
        self._push(dev, states, now)

    def _update_week(self, dev, data, units, now):
        days = (data.get("forecastDaily") or {}).get("days") or []
        hours = (data.get("forecastHourly") or {}).get("hours")
        states = []
        first_ui = None
        for offset in range(7):
            prefix = f"day{offset + 1}_"
            day = pick_day(days, now, offset)
            if not day:
                states.append({"key": prefix + "dayName", "value": ""})
                continue
            start = parse_time(day.get("forecastStart"))
            midday = start + timedelta(hours=12) if start else None
            local_date = midday.astimezone().date() if midday else None
            stats = hourly_stats(hours, local_date, units)
            high, low = units.temperature(day.get("temperatureMax")), units.temperature(day.get("temperatureMin"))
            rain = units.precip(day.get("precipitationAmount"))
            if offset == 0 and high is not None and low is not None:
                first_ui = f"{high:.{units.decimals}f} / {low:.{units.decimals}f} {units.temp_label}"
                states.append({"key": "sensorValue", "value": high, "uiValue": first_ui, "decimalPlaces": units.decimals})
            states += [
                {"key": prefix + "date", "value": local_str(midday, "%Y-%m-%d")},
                {"key": prefix + "dayName", "value": {0: "Today", 1: "Tomorrow"}.get(offset, local_str(midday, "%A"))},
                {"key": prefix + "condition", "value": split_camel(day.get("conditionCode"))},
                {"key": prefix + "iconName", "value": icon_name(day.get("conditionCode"), True)},
                {"key": prefix + "high", "value": high, "uiValue": units.temp_ui(high)},
                {"key": prefix + "low", "value": low, "uiValue": units.temp_ui(low)},
                {"key": prefix + "feelsLikeHigh", "value": stats["feelsMax"]},
                {"key": prefix + "feelsLikeLow", "value": stats["feelsMin"]},
                {"key": prefix + "tempAvg", "value": stats["tempAvg"]},
                {"key": prefix + "rainChance", "value": pct(day.get("precipitationChance"))},
                {"key": prefix + "rainAmount", "value": rain, "uiValue": units.precip_ui(rain)},
                {"key": prefix + "windMax", "value": units.speed(day.get("windSpeedMax"))},
                {"key": prefix + "gustMax", "value": units.speed(day.get("windGustSpeedMax"))},
                {"key": prefix + "uvMax", "value": day.get("maxUvIndex")},
                {"key": prefix + "humidityAvg", "value": stats["humidityAvg"]},
                {"key": prefix + "cloudCoverAvg", "value": stats["cloudAvg"]},
                {"key": prefix + "sunrise", "value": hhmm(day.get("sunrise"))},
                {"key": prefix + "sunset", "value": hhmm(day.get("sunset"))},
            ]
        if not any(st["key"] == "day1_date" for st in states):
            self._mark_error(dev, "Forecast not available")
            return
        self._push(dev, states, now)

    def _update_rain_outlook(self, dev, data, units, now):
        props = dev.pluginProps
        try:
            window = int(props.get("windowHours", 6))
            threshold = float(props.get("chanceThreshold", 40)) / 100.0
        except (TypeError, ValueError):
            window, threshold = 6, 0.4
        result = analyse_rain_outlook((data.get("forecastHourly") or {}).get("hours"), now, window, threshold)
        if result is None:
            self._mark_error(dev, "Hourly forecast not available")
            return

        hours = result["hours"]
        total = units.precip(result["total_mm"])
        if not result["rain"]:
            summary = f"Dry for the next {hours} hours"
        elif result["hours_until"] == 0 and result["stop"]:
            summary = f"Rain likely now until {local_str(result['stop'], '%H:%M')}"
            if result["returns"]:
                summary += f", again from {local_str(result['returns'], '%H:%M')}"
        elif result["hours_until"] == 0:
            summary = f"Rain likely for the next {hours} hours"
        else:
            summary = f"Rain likely from {local_str(result['start'], '%H:%M')}"
            if result["stop"]:
                summary += f" until {local_str(result['stop'], '%H:%M')}"
            if result["returns"]:
                summary += f", again from {local_str(result['returns'], '%H:%M')}"

        states = [
            {"key": "onOffState", "value": result["rain"], "uiValue": "rain" if result["rain"] else "dry"},
            {"key": "windowHours", "value": hours},
            {"key": "hoursUntilRain", "value": result["hours_until"]},
            {"key": "rainStartTime", "value": local_str(result["start"], "%H:%M")},
            {"key": "rainStopTime", "value": local_str(result["stop"], "%H:%M")},
            {"key": "rainReturnsTime", "value": local_str(result["returns"], "%H:%M")},
            {"key": "dryUntil", "value": local_str(result["start"], "%H:%M") if result["hours_until"] > 0 else ""},
            {"key": "peakChance", "value": pct(result["peak_chance"])},
            {"key": "peakChanceTime", "value": local_str(result["peak_time"], "%H:%M")},
            {"key": "totalPrecipitation", "value": total, "uiValue": units.precip_ui(total)},
            {"key": "summary", "value": summary},
        ]
        extras = {
            "dryPhrase": "" if result["rain"] else f"Dry for the next {hours} hours",
            "rainStartPhrase": ("now" if result["hours_until"] == 0 else f"from {spoken_time(result['start'])}")
                               if result["rain"] else "",
            "rainStartSpoken": spoken_time(result["start"]),
            "rainStopSpoken": spoken_time(result["stop"]) if result["rain"] else "",
            "rainReturnsSpoken": spoken_time(result["returns"]),
            "peakChanceIfRain": pct(result["spell_peak"]) if result["rain"] else "",
        }
        states.append({"key": "spokenSummary", "value": self._summary(dev, states, extras)})
        self._push(dev, states, now)
        dev.updateStateImageOnServer(
            indigo.kStateImageSel.SensorOn if result["rain"] else indigo.kStateImageSel.SensorOff)  # noqa: F821

    def _update_alerts(self, dev, data, units, now):
        block = data.get("weatherAlerts") or {}
        alerts = select_alerts(block.get("alerts"), now, dev.pluginProps.get("minSeverity", "minor"))
        ids = {a.get("id") for a in alerts if a.get("id")}
        count = len(alerts)
        top = alerts[0] if alerts else {}

        self._push(dev, [
            {"key": "onOffState", "value": count > 0, "uiValue": f"{count} alert{'s' if count != 1 else ''}" if count else "none"},
            {"key": "alertCount", "value": count},
            {"key": "highestSeverity", "value": severity_of(top).title() if top else ""},
            {"key": "headline", "value": top.get("description", "")},
            {"key": "areaName", "value": top.get("areaName", "")},
            {"key": "alertSummary", "value": " | ".join(a.get("description", "") for a in alerts)},
            {"key": "alertIds", "value": ",".join(sorted(ids))},
            {"key": "detailsUrl", "value": top.get("detailsUrl") or block.get("detailsUrl", "")},
            {"key": "effectiveTime", "value": local_str(parse_time(top.get("effectiveTime")))},
            {"key": "expireTime", "value": local_str(parse_time(top.get("expireTime")))},
        ], now)
        dev.updateStateImageOnServer(
            indigo.kStateImageSel.SensorTripped if count else indigo.kStateImageSel.SensorOff)  # noqa: F821

        previous = self._alert_ids.get(dev.id)
        self._alert_ids[dev.id] = ids
        if previous is None:
            return   # first reading since startup: record, don't fire

        new_alerts = [a for a in alerts if a.get("id") not in previous]
        for alert in new_alerts:
            self.logger.info(f"{dev.name}: new {severity_of(alert)} alert: {alert.get('description', 'Weather alert')}")
        if new_alerts:
            for trig in self._matching_triggers("alertIssued", dev):
                floor = SEVERITY_RANK.get(trig.pluginProps.get("minSeverity", "minor"), 1)
                if any(SEVERITY_RANK.get(severity_of(a), 1) >= floor for a in new_alerts):
                    indigo.trigger.execute(trig)  # noqa: F821
        if previous and not ids:
            self.logger.info(f"{dev.name}: all weather alerts cleared")
            for trig in self._matching_triggers("alertsCleared", dev):
                indigo.trigger.execute(trig)  # noqa: F821

    ########################################
    # Trigger helpers
    ########################################

    def _check_threshold(self, trig, data, units, now):
        props = trig.pluginProps
        metric = props.get("metric", "temperature")
        comparison = props.get("comparison", "below")
        period = props.get("period", "tonight")
        try:
            value = float(props.get("value", 0))
            count = int(props.get("hours", 6))
        except (TypeError, ValueError):
            return
        hours, key = period_hours((data.get("forecastHourly") or {}).get("hours"), now, period, count)
        met, observed = evaluate_threshold(hours, metric, comparison, value, units)
        if met is None:
            self.logger.debug(f"{trig.name}: no forecast hours for {period}")
            return

        previous = self._threshold_state.get(trig.id)
        self._threshold_state[trig.id] = (key, met)
        self.logger.debug(f"{trig.name}: {metric} {comparison} {value} over {key} -> {observed} ({met})")
        if previous is None or not met:
            return                       # first reading since startup, or condition not met
        if previous[0] == key and previous[1]:
            return                       # already fired for this period
        label = THRESHOLD_METRICS[metric][1]
        period_text = PERIOD_NAMES.get(period, period).format(n=count)
        unit = {"temperature": units.temp_label, "apparentTemperature": units.temp_label,
                "windSpeed": " " + units.speed_label, "windGust": " " + units.speed_label,
                "precipitationChance": "%", "precipitationAmount": " " + units.precip_unit}.get(metric, "")
        self.logger.info(f"{trig.name}: {label} {period_text} {observed}{unit} ({comparison} {props.get('value')}{unit})")
        indigo.trigger.execute(trig)  # noqa: F821

    def _matching_triggers(self, type_id, dev):
        for trig in list(self._triggers.values()):
            if trig.pluginTypeId != type_id:
                continue
            if trig.pluginProps.get("deviceId", "any") in ("any", str(dev.id)):
                yield trig

    def _latch(self, trig, dev, condition):
        """Record a trigger's condition for a device; return (previous, current)."""
        key = (trig.id, dev.id)
        previous = self._latches.get(key)
        self._latches[key] = condition
        return previous, condition
