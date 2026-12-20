# Export QC

Export QC is a local video-export quality checker for macOS. It uses a small Python standard-library server and the FFmpeg / FFprobe already installed on the Mac. The server binds only to `127.0.0.1`; it does not call the internet or a remote API.

## Start it

1. In Finder, double-click `run.command` (or run `./run.command` from this folder in Terminal).
2. Leave the Terminal window open while using the checker.
3. Your browser opens the local app. Select an export and choose **Run technical scan**.

Scans decode every video frame. Processing time depends on the file length, codec, and resolution. The selected file is streamed to the local app, written to a temporary file for FFmpeg, and deleted after the scan. Findings remain in browser memory until you close or reload the page; use **Export report** to save a JSON copy. The app never keeps the video as a project asset.

## Current checks

| Check | Current behavior |
|---|---|
| Black frames / gaps | Flags frames only when every pixel decodes to black at the source resolution. The check uses 16-bit RGB precision to preserve dim details during color conversion. |
| White frames | Flags near-white frames and short white runs. |
| Flash frames | Flags isolated black/white runs and a strong one-frame luma spike with an immediate return. |
| Frozen frames | Flags a hold of at least 1.5 seconds when motion stops and resumes within the same apparent shot. Both ends must share background structure, and fine noise in smooth areas must repeat during the hold. |
| Duplicate frames | Flags a short run of near-identical frames only when it is bracketed by motion. Static shots and long still holds are not treated as duplicate cadence errors. |
| Dropped frames | Reports unusual presentation-timestamp gaps as *possible* missing frames; VFR can be normal. |
| Corrupted frames | Reports FFmpeg decode errors or damaged-frame warnings. |
| Glitch frames | Pilot check for frames that are overwhelmingly green; other corruption patterns can be missed. |
| Interlacing | Uses FFmpeg's `idet` detector and the stream's field-order metadata. A detected interlaced source is only an error if progressive output was expected. |
| Flicker, tearing, pixelation, banding, noise | Listed for visual review; this version does not claim to diagnose them automatically. Tearing is often a playback/display issue rather than something encoded in the file. |

Every result is a review candidate. Black/white frames, freezes, duplicates, interlacing, or timing variation may be intentional or valid for the delivery spec. The freeze check can miss holds at the start or end of a shot, or holds where the shot has little visible movement or background detail.

## Dependencies and licenses

- Python 3.10 or later; no Python packages are installed.
- FFmpeg and FFprobe must be on `PATH`. This project does not install or download them.
- The FFmpeg already present on this Mac reports **GPL version 3 or later** in `ffmpeg -L`, with GPL-enabled build options. This app calls that existing binary and does not bundle or copy it. If you distribute a package that includes FFmpeg, review and comply with that binary's GPL obligations; this repository's own source is MIT-licensed.
- No models, subscriptions, cloud services, or paid APIs are used.

## Important limits

The checker uses a reduced 96×54 image for broad frame comparisons. The black check runs at source resolution, and the freeze check samples fine detail from two unscaled areas. A freeze may go unflagged if those areas are too clean or if compression removes the original grain. The app does not validate a delivery contract (codec profile, audio loudness, color tags, safe areas, captions, or exact frame rate). Timing gaps are especially ambiguous for variable-frame-rate media.

## Regression checks

Run `python3 -m unittest discover -s tests -v` to generate and scan short synthetic clips. The suite covers clean motion, a car coming to a stop, a static cutaway, a freeze within a shot, repeated and changing noise, fully black and near-black frames, a white flash, and a short repeated-frame insert. The generated clips are removed afterward.
