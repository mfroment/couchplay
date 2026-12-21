# couchplay

Use your phone as a remote to play videos from your computer on your TV.

The TV plays the files itself over DLNA. There's no screen mirroring or AirPlay, so playback is as
smooth as a USB stick. Your phone just browses, searches and controls playback.

Made for an LG OLED C1 (webOS 6). It should work with most DLNA TVs.

## Requirements

- Python 3.8 or newer, or [uv](https://docs.astral.sh/uv/). There's nothing else to install.
- The computer and the TV on the same network.
- Video files the TV can play natively. MKV or MP4 with H.264/HEVC is usually fine; some files
  won't play (see [Limitations](#limitations)).

## Start it

```sh
uv run couchplay.py "C:\path\to\videos"
```

or `python couchplay.py "C:\path\to\videos"`. It prints the address to open:

```
Serving C:\path\to\videos
Open http://192.168.1.109:8800 on your phone
```

Open that address in Safari on your phone. Then **Share → Add to Home Screen** to make it an app.

Leave the script running while you watch. While it runs, the computer won't go to sleep, but
the screen can still turn off and lock.

### Options

| Option | What it does |
|---|---|
| `--port 8800` | Port for the phone page (default 8800). |
| `--tv <ip or name>` | Use this TV, e.g. `--tv 192.168.1.120` or `--tv OLED`. Overrides the TV picked in the page. |
| `--allow-sleep` | Let the computer sleep as usual. |
| `--debug` | Log every request to the TV, to diagnose problems. |

## TV setup (LG)

- Nothing to pair: DLNA works out of the box. The first time, the TV asks whether to allow this
  computer to connect: choose **Allow** (it remembers). If you chose Deny by mistake, the TV
  ignores the script; allow the computer again in the TV's device connection settings.
- To wake the TV from standby from your phone, turn on
  **Settings → General → Devices → External Devices → TV On With Mobile → Turn on via Wi-Fi**.
  The script learns the TV's address the first time it sees the TV on.

## Using the remote

**Browsing**
- Tap folders to open them; the breadcrumbs at the top take you back.
- **⇅ Name / Recent** sorts by name, or by last played (played items first, newest first, then
  the rest by name). "▶ 2d ago" shows when you last played something;
  "⚠ can't play · 2d ago" (orange) marks a file the TV refused, until it plays fine.
- **Search** matches file and folder names anywhere in the folder, all words, ignoring case.
  Tap the empty search box to see your last 5 searches; ✕ clears the search.
- Tap a video to play it on the TV. If the TV is in standby, it's woken up first (takes up to
  about 45 s).

**Playback bar**

| Button | Action |
|---|---|
| Slider | Jump anywhere. It turns orange until the TV confirms the new position. |
| ⏪1m ⏪10s 10s⏩ 1m⏩ | Jump back/forward. Works while paused too. |
| ▶️ / ⏸ | Play / pause. If the TV dropped the video (it switched apps or went to sleep), ▶️ starts it again where you were. |
| ⏻ | Wake the TV. |
| ⏹ | Stop. |
| 🔁 / ⏸ / 🔁 | At the end of a video: **stop** (dim 🔁), **pause on the last frame** (blue ⏸), or **repeat** (blue 🔁). Tap to cycle. |
| 🔉 🔊 | Volume down/up. |

With two TVs, a picker appears next to the title.

## Where things are saved

All in `~/.config/couchplay/` (on Windows: `C:\Users\<you>\.config\couchplay\`):

- `settings.json`: known TVs, which one is selected, and per-folder settings (sort order, end
  of video behavior).
- `cache/<folder>-<id>.json`, one per video folder: play history, recent searches, and the
  current video and position, so ▶️ can resume after a restart.

Delete a file to reset it.

## Limitations

- **No conversion**: only formats the TV supports natively will play.
- **Subtitles** over DLNA are unreliable on LG.
- **No password**: anyone on your network can open the page.
- **The TV's player overlay** (progress bar and buttons) shows for a few seconds when a video
  starts. DLNA can't hide it. The title is hidden.
- **Pause at end** stops on a frame from the last second or so, not the exact last frame.
- **Jumping while paused** takes about half a second (a few seconds right at the end). The TV
  only allows jumps while playing, so the script briefly plays, jumps and pauses again.
- **MP4 jumps** can land a few seconds off target, depending on the file.
- **Search** is refreshed every 10 minutes, so very new files can be missing from it until
  then. Browsing folders is always up to date.

## Troubleshooting

- **"TV not found"**: Is the TV on and on the same network? Tap ⏻ to wake it. With several
  network adapters (VPN, virtual machines), try `--tv <TV ip>`.
- **"The TV couldn't play this file"**: The TV couldn't decode the file's video or audio. It
  either stayed stuck loading it (what an LG does; the message then takes about 25 seconds, and
  the script stops the TV) or dropped it. When the script sees a likely cause in the file
  (10-bit H.264 video, or Vorbis audio above 96 kHz, both of which fail on an LG C1), it says so.
  Convert the file with ffmpeg and play the copy:
  - 10-bit H.264: `ffmpeg -i in.mp4 -map 0 -c copy -c:v libx265 -crf 20 -pix_fmt yuv420p10le -tag:v hvc1 out.mp4`
  - Vorbis at a high sample rate: `ffmpeg -i in.mkv -map 0 -c copy -c:a aac -b:a 192k -ar 48000 out.mkv`
- **The phone can't open the page**: Allow Python through the Windows firewall for private
  networks (Windows asks the first time).
- **Something misbehaves**: Restart with `--debug` and look at the lines around the problem in
  the console.
