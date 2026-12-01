# Apple Weather for Indigo

An [Indigo](https://www.indigodomo.com) plugin that brings Apple's own weather data (WeatherKit) into your home automation: current conditions, daily and hourly forecasts, minute-by-minute rain for the next hour, and official weather alerts.

**You need your own paid Apple Developer Program membership.** The plugin talks to Apple's WeatherKit REST API using credentials from *your* developer account. Nothing is shared or bundled. The membership includes a generous monthly WeatherKit allowance (500,000 calls at the time of writing; check Apple's current terms). This plugin makes one call per location per update, so polling every 5 minutes uses roughly 9,000 calls a month.

## Devices

All devices are Indigo sensors, so they work with HomeKit bridges.

| Device | Main value | Notes |
|---|---|---|
| **Current Conditions** | Temperature | Feels-like, humidity, dew point, pressure and trend, wind, gusts, UV, visibility, cloud cover, condition, daylight |
| **Daily Forecast** | Day's high (shows high / low) | Choose today, tomorrow or up to 9 days ahead. Rain chance and amount, snow, sunrise/sunset, civil/nautical/astronomical dawn and dusk, solar noon, day length, moonrise/moonset and phase |
| **Hourly Forecast** | Temperature | Choose this hour or up to 23 hours ahead |
| **Next Hour Precipitation** | On when raining or rain is due soon | Minutes until rain, minutes until it stops, peak chance/intensity, a plain-English summary. Thresholds are configurable |
| **Rain Outlook** | On when rain is likely within the window | Looks across the next N hours (default 6) of the hourly forecast. On if any hour reaches your chance threshold (default 40 %). Hours until rain, start/stop times, when rain returns, peak chance and when, total expected rainfall, "dry until" and summaries |
| **WeatherKit API Usage** | Calls this month | Calls today and this month, failed calls, projected total for the month at the current rate, and percentage of your allowance (default 500,000, editable). No location settings |
| **Weather Alerts** | On when alerts are active | Count, highest severity, headline, area, expiry, details link. Filter by minimum severity |

Current Conditions, Daily Forecast and Hourly Forecast devices also have an `iconName` state holding an [SF Symbols](https://developer.apple.com/sf-symbols/) name for the condition (e.g. `cloud.drizzle`, or `moon.stars` on a clear night), handy for HTML control pages.

Create as many as you like (e.g. Today, Tomorrow, +3 hours). Devices sharing a location share one API call. Each device uses Indigo's location by default, or you can enter coordinates.

## Spoken summaries

Current Conditions, Daily Forecast and Rain Outlook devices build a sentence in their `spokenSummary` state, ready for announcements or notifications. Out of the box they read like:

> Currently cloudy and 12 degrees, feeling like 8.
>
> Today: drizzle, high 15, low 10, with a 76 percent chance of rain, and a moderate breeze from the south-south-west.
>
> Rain likely from 5 pm, peaking at 42 percent and easing off by 6 pm, then again from 9 pm.

You can change the wording in each device's settings. The template uses:

- **Any state of the device in curly brackets**, e.g. `{temperature}`, `{temperatureMax}`, `{sunset}`, `{civilDusk}`. Numbers are rounded to whole numbers.
- **Extra placeholders:** `{dayName}` (Today, Tomorrow, Wednesday…), `{windDirectionName}` (e.g. south-west), `{windDescription}` (e.g. "a fresh breeze from the west", empty when the wind is lighter than a moderate breeze), `{rainChanceIfLikely}` (Daily, empty below the device's rain threshold, default 20 %) `{feelsLikeIfDifferent}` (Current, empty unless it feels at least 2 degrees different), and for Rain Outlook `{dryPhrase}`, `{rainStartPhrase}` ("now" or "from 2 pm"), `{rainStartSpoken}`, `{rainStopSpoken}`, `{rainReturnsSpoken}` and `{peakChanceIfRain}` (the peak of the first spell of rain).
- **Case options:** add `|lower`, `|upper` or `|title`, e.g. `{condition|lower}`.
- **Optional sections in square brackets:** `[, with a {rainChanceIfLikely} percent chance of rain]` disappears entirely when there's nothing to say.

Clearing the template restores the default. A misspelt placeholder is left in the text as-is, so it's easy to spot.

## Triggers

- **Rain Expected Soon**: it starts raining, or rain becomes due within N minutes
- **Rain Stopped**
- **Weather Alert Issued**: with its own minimum severity
- **All Weather Alerts Cleared**
- **Forecast Threshold**: for example "temperature below 1 °C tonight", "gusts above 40 mph in the next 3 hours" or "total rainfall above 5 mm tomorrow". Pick an Apple Weather device for the location, then the measure (temperature, feels-like, wind speed, gusts, UV, chance of rain, total rainfall), the period (tonight 6 pm–9 am, rest of today, tomorrow, or the next N hours) and the value in your configured units. "Below" checks the lowest forecast value in the period and "above" the highest; total rainfall adds the period up. It fires once per period, so a frost warning for tonight fires once, typically at 9 am when tonight's forecast comes into view, and logs the forecast value.

Triggers fire on changes only, so restarting Indigo while it's raining won't set them off.

## Actions and menu items

- **Refresh All Weather Devices** action
- **Plugins › Apple Weather › Test WeatherKit Credentials**: checks your setup and lists what data Apple offers at your location
- **Plugins › Apple Weather › Save Raw WeatherKit Response**: saves one full API response as JSON in Indigo's `Logs` folder, with the location rounded to one decimal place. Useful for bug reports.
- **Plugins › Apple Weather › Refresh All Devices Now**

## Setting up your Apple Developer credentials

You need four things: **Team ID**, **Key ID**, **Service ID** and the **.p8 private key**. Do this in [Certificates, Identifiers & Profiles](https://developer.apple.com/account/resources).

1. **Create a key.** Go to *Keys* › **+**, name it (e.g. "Indigo WeatherKit"), tick **WeatherKit**, then *Continue* › *Register*. Note the **Key ID** and **download the .p8 file**. Apple only lets you download it once.
2. **Create a Service ID.** Go to *Identifiers* › **+** › *Services IDs*. Give it a description and an identifier such as `com.yourname.indigoweather`. That identifier is your **Service ID**.
3. **Find your Team ID.** It's the 10-character code under *Membership details* on your account page.
4. **Put the .p8 file in Indigo's plugin preferences folder** so it moves with your Indigo install when you upgrade or migrate. In Finder press **Shift-Cmd-G**, go to `/Library/Application Support/Perceptive Automation/`, open your current **Indigo 20xx.x** folder, then **Preferences › Plugins**, and copy the key file in.
5. In Indigo, open **Plugins › Apple Weather › Configure…** and enter the Team ID, Key ID and Service ID. Leave **Private key** on *Key file in Indigo's plugin prefs folder* and type just the file name, e.g. `AuthKey_XXXXXXXXXX.p8`. If you'd rather keep the key elsewhere, choose *Key file elsewhere* and give the full path, but avoid Documents, Desktop and Downloads, because macOS privacy protection can stop Indigo reading files there. You can also paste the key contents instead.
6. Run **Test WeatherKit Credentials**.

### Troubleshooting

- **`NOT_ENABLED`**: WeatherKit isn't enabled for those credentials. Check the key has WeatherKit ticked. If you used an *App ID* identifier rather than a Services ID, WeatherKit must be ticked under **both Capabilities and App Services** on that App ID. Ticking only one is a common trap.
- **Authentication failed / `MISSING_AUTH`**: re-check the Team ID, Key ID and Service ID, and that the key file is the one matching the Key ID.
- **Next Hour shows "Not available"**: Apple doesn't offer minute-by-minute rain everywhere. Use the credential test to see what's available at your location.
- **No alerts ever**: make sure the country code in the plugin config matches your location (e.g. `GB`).

## API usage

The plugin counts every request that reaches Apple, including failed ones, and keeps the counts in `com.durosity.indigoplugin.appleweather.usage.json` beside the plugin's preferences, so they survive restarts and migrations. Add a **WeatherKit API Usage** device to see them. If the month's projected total passes 80 % of your allowance, the plugin logs a warning once that month.

These are the plugin's own counts. If your developer account uses WeatherKit elsewhere (another app, another Indigo install), Apple's total will be higher. Apple's own figure is in your developer account under Certificates, IDs & Profiles › Services › WeatherKit (https://developer.apple.com/account/resources/services/weatherkit). The membership includes 500,000 calls a month, unused calls don't roll over, and the Account Holder can subscribe to larger plans in the Apple Developer app.

## SQL Logger history

To keep Indigo's history database small, each device tells the SQL Logger to skip its text, timestamp and status states. Weather values (temperature, wind, rain and so on) are only recorded if you tick **Log weather history** in that device's settings. Rain and alert on/off changes are always recorded.

## Plugin settings

Language (default `en-GB`), country code (default `GB`), time zone (blank = the Mac's), update interval, units (°C/°F, mph/km/h/m/s/knots, hPa/inHg/mmHg, mm/in, miles/km), decimal places and debug logging.

## Attribution

Apple requires anyone displaying WeatherKit data to show the Apple Weather trademark and a link to its data sources. If you show this data on control pages, dashboards or anywhere else, include "Apple Weather" and a link to the legal attribution page. The Current Conditions device exposes Apple's attribution link, as returned with each response, in its `attributionUrl` state. See Apple's [WeatherKit attribution requirements](https://developer.apple.com/weatherkit/get-started/).

## Requirements

- Indigo 2023.2 or later
- An active Apple Developer Program membership
- `PyJWT` and `cryptography` are installed automatically by Indigo from `requirements.txt`

## Licence

MIT. See [LICENSE](LICENSE). Not affiliated with or endorsed by Apple. Apple Weather and WeatherKit are trademarks of Apple Inc.
