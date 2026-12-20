# TubeFin

TubeFin is a native GTK 4/libadwaita desktop client for YouTube and Jellyfin. It
uses `yt-dlp` for YouTube search and stream resolution, Jellyfin's HTTP API for
your personal library, and a Cine-inspired embedded libmpv player.

It currently supports:

- YouTube search without a Google API key
- Jellyfin username/password sign-in and persistent sessions
- Jellyfin home, library, folder, and responsive series details with expandable seasons
- Conditional Seerr movie and show search/request support with Quick Connect
- Search within Jellyfin
- Thumbnail caching and native libmpv video/audio playback
- Video details, channels, authenticated comments, chapter seeking, captions, dubbed audio, and quality selection
- A mixed YouTube/Jellyfin queue with reordering, looping, prebuffering, auto-advance, and replay
- Multi-audio YouTube and metadata-preserving Jellyfin downloads, an offline library, and local playlists
- Dedicated embedded YouTube sign-in with KeePassXC autofill; optional Google API access
- Adaptive video/audio streams at every available resolution, with a screen-matched default
- HDR10 and HLG video with SDR application chrome in the Nix build
- Reorderable, runtime-collapsible homepage sections with pull-to-refresh
- Watch-together rooms through SyncTube for YouTube and SyncPlay for Jellyfin
- Adaptive libadwaita navigation, a mini player, dark mode, and keyboard shortcuts
- Fully reproducible Nix packaging and development environment

## Run

With flakes enabled:

```sh
nix run
```

The first run may download GTK, mpv, and the required codecs. For development:

```sh
nix develop
python -m tubefin
```

Build the distributable package with:

```sh
nix build
./result/bin/tubefin
```

## Packages

The release page provides an AppImage, a Flatpak bundle, and an Arch Linux
package in addition to the Nix flake. Build them from a clean checkout with:

```sh
packaging/appimage/build.sh
packaging/flatpak/build.sh
nix shell nixpkgs#zstd --command packaging/arch/build.sh
```

The artifacts are written to `dist/`. The Flatpak build requires Flathub and
`flatpak-builder`; its script installs the matching GNOME runtime dependencies
from Flathub. Arch users can also build the native package with
`makepkg -si` from `packaging/arch`.

For each version bump, push the matching `vX.Y.Z` tag. The tag starts the release
workflow and publishes the AppImage, Flatpak bundle, and Arch package; a version
change by itself does not create a GitHub release.

## Jellyfin

Open **Jellyfin** and select **Connect to Jellyfin**. Enter a full server address,
such as `https://media.example.com` or `http://192.168.1.20:8096`, plus your
Jellyfin credentials.

The resulting access token is stored at
`$XDG_CONFIG_HOME/tubefin/config.json` (normally
`~/.config/tubefin/config.json`) with mode `0600`. Prefer HTTPS when the server is
outside your trusted local network.

## YouTube

TubeFin invokes the packaged `yt-dlp` executable. The Nix build pins resolver
2026.11.23; bump the `ytDlp` version and source hash in `flake.nix` to update it.
`nix flake update` updates the underlying runtime packages.

Use TubeFin in accordance with YouTube's terms and the laws in your jurisdiction.

### YouTube account

Open **Settings → YouTube → Login** and sign in on Google's page inside TubeFin.
Choose **Continue** after YouTube finishes signing you in. TubeFin owns this session;
it does not read Firefox or any other browser profile. **Sign Out** removes the
dedicated browser session and resolver cookies. Session data lives in the private
TubeFin configuration directory; exported cookies have mode `0600`.

Choose **Fill from KeePassXC** to use a matching Google login. KeePassXC (or Keyslot)
must be running with Browser Integration enabled. Approve TubeFin in its connection
dialog the first time. Autofill runs only on `https://accounts.google.com`, never
submits the form, and does not save the password in TubeFin. Choose a login once; it carries through Google's separate email and password steps
automatically. TubeFin stores only the public KeePassXC association identifier.

### Optional Google API access

Optional API features require a Google OAuth **Desktop app** client ID with the YouTube
Data API enabled. Open **YouTube account**, paste the client ID, and choose either
standard access with commenting or the explicit playlist-management scope. Authorization uses PKCE
and a temporary loopback callback. Refresh tokens are stored through Secret Service
(`libsecret`), never in `config.json`; signing out revokes the grant and removes the
keyring entry.

YouTube's public Data API does not expose a complete watch-history feed. TubeFin shows
account activity where the API provides it and keeps its own device-local playback
history for Continue Watching and signed-out channel suggestions. Signed-in online
playback offers a Resume toast for local or YouTube account-saved progress. If both
positions exist, the toast offers the furthest one. Playback starts at the beginning
unless you choose Resume. Videos are automatically
marked fully watched only at their end.

### Browsing channels

Select the description below a channel’s name to read the full text and copy
the channel URL. The same preview appears when you pick a creator in
Subscriptions. TubeFin loads more videos as you approach the bottom, including
when the first page fits on screen. Use **Load more** at the bottom to advance
manually, or **Try again** if a request fails.

### Home recommendations and reload

Use the eye button beside a section heading to hide the whole section. You can
undo the change immediately or choose **Customize Home…** from the main menu to
show, hide, or reorder sections. TubeFin remembers these choices. When only one
section has content to show, it expands and its heading disappears.

Video tiles on Home, channels, and search pages show the publication date in the lower left of the thumbnail
when available. Hover over the date to see whether it is an estimate.

Open **☰ → Tune Recommendations…** to adjust the signed-in Recommended section.
Try “Show me Linux and robotics under 30 minutes from the last week, no politics,
hide watched”. Press Enter, review the live preview and select **Apply**.
The local parser recognizes simple English phrases. It updates the fields it
recognizes, leaving other settings in place. Reset tuning for a fresh start.
The prompt stays on the device. TubeFin ranks videos supplied by YouTube, so
a topic with no candidates may have no matches.

In **Interests**, expand **Show more of** or **Show less of**. Pick a suggestion
from Home or type a title phrase and press Enter. Click a chip to remove it.
Favorite channels match exact names or available handles. Choose **Only show
preferred topics or channels** to require at least one match. Duration and
age limits in **Filters** exclude videos with missing metadata. The preview shows
up to eight matches from Home. In narrow windows, tap **Preview** to open it. Reloading can bring different candidates.

The eight sliders in **Ranking** adjust the influence of YouTube’s order, topic preferences,
favorite channels, recent uploads, learned interests, discovery, channel
variety and skipped videos. A weight of zero disables that ranking signal.
Filters still apply. The same editor is available from **Customize Home…**.

By default TubeFin hides every video in local or synced YouTube history,
including partial plays. Choose **Finished in TubeFin** for the 90% threshold,
end of playback or manually marked videos, or **Off** to allow repeats.
Continue Watching and search remain available. History sync can only supply
the entries YouTube returns. TubeFin remembers observed IDs beyond the 500
entries kept for resume.

TubeFin ranks batches of 72 videos by default. In **Settings → YouTube
recommendations**, change the batch size to 36 or
108 to trade loading time for more candidates. You can independently mix
channels, lower videos scrolled past on two separate feeds, and learn from
finished and dismissed videos. Discovery uses shared title words to bring up
unfamiliar channels. To keep YouTube’s order, set all other weights to zero. Enter comma-separated phrases to hide matching titles.

Use the card menu to hide a channel locally or choose **Not interested**.
Dismissals persist even if YouTube rejects feedback. Sending that feedback
to YouTube is optional and enabled by default. Settings lets you restore
channels, clear local dismissals or reset learned preferences. These settings
and signals are shared across YouTube accounts in this TubeFin profile.
Clearing app data removes them. Resetting local preferences cannot undo
feedback already sent to YouTube.

Signed-in Home loads more videos as you approach the last rows. When a YouTube
feed ends, TubeFin requests fresh recommendations and skips videos already
shown or dismissed. If YouTube keeps sending repeats or requests keep failing,
scroll down again at the bottom or select **Try Again** to continue in place.
TubeFin keeps live cards for the current screen and one screen above and below,
and retains earlier recommendations so you can scroll back.

To refresh Home, stop at the top and scroll upward again, press Ctrl+R, or
use the refresh button. The current feed and position stay in place until the
replacement is ready. Choose **Cancel** to keep browsing the current feed.

### YouTube playback recovery

If a stream fails in mpv, TubeFin requests a fresh stream once and resumes at
the last playback position. If YouTube rejects the streams or startup takes
more than about 12 seconds, TubeFin switches to YouTube’s web player in the
same video area. The **Fallback** badge beside Back identifies this mode.
The window stays at its current size, including fullscreen. In the background
or during synchronized playback, choose **Play in YouTube** manually. You can
also right-click a native YouTube video and choose **Play in YouTube**.

The fallback uses your TubeFin sign-in and YouTube’s controls. It filters
ad network requests and player ad placements, and clicks Skip when available.
Ads served as part of the stream may still appear. The filter only runs in
the fallback player. Native synchronized playback and SponsorBlock require
mpv. Selecting another video automatically tries native playback again.
Press **Ctrl+Alt+Shift+D** for recent load diagnostics.

### Resolution and HDR

Automatic quality uses the physical pixel height of the monitor containing the
TubeFin window when playback starts, including fractional scaling. It selects the
highest available resolution that fits that screen. Signed-in playback combines
account metadata with public adaptive streams, so account-client restrictions do
not hide working 4K/HDR choices for public videos. Every available resolution
remains selectable manually, including 4K and 8K. Separate video and original-audio
streams are played together; HDR variants are labelled in the quality menu.

In a window, the playback controls sit below the picture and span the full
player width. Scroll past the video and the controls stay at the top of the
page. In fullscreen, they overlay the video and hide when the pointer leaves
or stops moving.

Right-click the video to loop it, save it to a playlist, copy its link, or
minimize the player. YouTube videos also offer **Copy Link at Current Time**.
Minimizing keeps playback running in the bottom bar.

Drag the grip beside a queue item to reorder it. Drag the divider along the
edge of the queue, comments, or live chat to resize the panel.

At the end of playback, choose **Replay Video** to start over or **Replay Queue**
to play the queue again from its first item. The play button, Space in the player,
and the mini-player offer the same action. Repeat modes still restart automatically.

Home adjusts its column count when you tile or resize the window. In narrow
windows, the sidebar button opens navigation. At the smallest widths, use
the magnifying glass or **Ctrl+F** to
search in the same header row. **Esc** returns to the toolbar, and **Watch
Together** is available in the main menu.

Playback settings offer Default and Nearest Neighbor video scaling. Default
restores mpv's original filters. Nearest Neighbor preserves hard pixel edges
even with fractional desktop scaling. For example, a fullscreen 1920×1080
video on a 3840×2160 display maps each source pixel to a 2×2 block at 150%
desktop scaling. The selection persists between launches.

The Nix package includes an application-local GTK patch that keeps windows,
menus and controls sRGB/8-bit while explicitly PQ/HLG-tagged video uses an independent
PQ float16 surface. HLG is converted to PQ by mpv. HDR requires a compatible Wayland
compositor and an HDR-enabled display. Unsupported output paths use GTK's SDR
fallback. A 10-bit SDR video does not enable HDR. Other distribution builds require
the same GTK backport for this media-only HDR path.

If GTK cannot create an OpenGL context, TubeFin automatically uses libmpv's
software renderer. This path displays SDR video and limits the rendered frame
to roughly two megapixels to bound CPU and memory use on large displays.

## Offline media and playlists

Downloads and their metadata live under `$XDG_DATA_HOME/tubefin/downloads` (normally
`~/.local/share/tubefin/downloads`). The Downloads page reports storage usage and supports
search, playback, retry, cancellation, moved-file recovery, and deletion. Local
playlists can mix YouTube, Jellyfin, and downloaded items. Pasting a YouTube playlist
URL browses it and places its videos into the unified queue.

Completed downloads retain their original source link. When the same YouTube video
appears elsewhere in TubeFin, playback prefers the local file and offers online streams
as alternate quality choices. The download dialog can mux multiple available dubbed
audio tracks into one MKV file.

## Watch together

Choose **Watch together** in the player to create or join a SyncTube room for YouTube,
or a Jellyfin SyncPlay room for media on your server. SyncTube temporarily hides
Jellyfin content, while a Jellyfin room temporarily hides YouTube recommendations, so
each room only exposes media its backend can synchronize.

## Keyboard shortcuts

- <kbd>Alt</kbd>+<kbd>←</kbd> or <kbd>Alt</kbd>+<kbd>→</kbd> — go back or forward, just like the mouse side buttons
- <kbd>Ctrl</kbd>+<kbd>F</kbd> or <kbd>Ctrl</kbd>+<kbd>L</kbd> — focus search
- <kbd>F</kbd> — toggle fullscreen
- <kbd>Space</kbd> — play or pause
- <kbd>Shift</kbd>+<kbd>F10</kbd> or <kbd>Menu</kbd> — open the video menu
- <kbd>H</kbd>/<kbd>L</kbd> or arrow keys — seek backward or forward
- <kbd>Ctrl</kbd> plus seek keys — previous or next video
- <kbd>Esc</kbd> — leave the full player while playback continues
- <kbd>Ctrl</kbd>+<kbd>Q</kbd> — quit

## Architecture

The dedicated login uses WebKitGTK 6 with its own persistent network session.
Media and library requests use the Python standard library and websocket-client on
worker threads; GTK updates return to the main loop. Video is rendered by libmpv
into a GTK GLArea using the approach developed by Cine. The GTK HDR backport derives
from Galeria's media-only HDR work; its source-license attribution is retained in
`gtk-media-hdr.patch` and `gtk-media-hdr-4.24.patch`.

## Known limitations

- Jellyfin transcoding negotiation is limited; direct playback is preferred.
- Music libraries and audio-only Jellyfin playback are intentionally unsupported.
- Direct playback depends on codecs supported by the packaged mpv/FFmpeg build.
- Jellyfin credentials use its access token in a permission-restricted config file; Google
  refresh tokens use the system keyring.
- YouTube extraction, comments, and downloads depend on the packaged `yt-dlp` remaining
  compatible with YouTube.

TubeFin is not affiliated with YouTube, Google, or Jellyfin.


Open YouTube video and playlist links from the desktop with:

```sh
xdg-open 'tubefin:https://www.youtube.com/watch?v=YpPxGsELTgU'
tubefin 'https://youtu.be/YpPxGsELTgU'
```

Links are forwarded to the existing TubeFin window. TubeFin also appears as an
Open With choice for HTTP(S) links; your default web browser stays unchanged.
The ZenOS program module registers the `tubefin:` scheme.
