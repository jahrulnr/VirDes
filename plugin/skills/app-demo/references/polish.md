# Add polish to a finished video

Only when the user wants more than the recorded video, such as a title, captions, or an
intro. The plain video is a good result; do not suggest polish on your own.

This work runs on the user's own computer, not in the desktop. When your tools reach only
the desktop, say so and hand over the plain video.

## 1. Get the video out

Work on a copy in a new folder on the user's computer, and keep the result there too.
Never change the original. Download it from its
`downloadPath`, or copy it to `~/workspace/host-project` when the user mounted a project.
The user can also save it under **Recordings and screenshots** on the desktop page.

## 2. Look before you recommend

- What does the video need? A title and captions, a designed intro, or many videos from data?
- `ffmpeg -version` and `node --version`: prefer what is already installed. Some builds of
  ffmpeg cannot draw text: look for `drawtext` in `ffmpeg -filters`.
- Only for Remotion: is this for a person, or for a company, and of how many people?
- Only for 3D: does the computer have a GPU (`nvidia-smi`, `lspci`, or the system settings)?

## 3. Recommend one

Name one tool and the reason in one sentence, and at most one alternative. Do not list
the others.

| The user wants | Use | Know before you suggest it |
| --- | --- | --- |
| A title, captions, a fade, a trim, another format | [ffmpeg](https://ffmpeg.org/ffmpeg-filters.html) | Plain look |
| A designed, animated intro, outro, or captions | [HyperFrames](https://hyperframes.heygen.com/packages/cli) | Free (Apache-2.0). Needs Node.js 22.19 or newer and ffmpeg. Sends usage data unless turned off, see below |
| Many videos from one template and data, or a team that writes React | [Remotion](https://www.remotion.dev/docs) | Needs Node.js. Free for a person, a non-profit, and a company of up to 3 people. **A larger company must buy a [licence](https://www.remotion.dev/docs/license/pricing)**: say this first, and offer HyperFrames as the alternative |
| A short 3D shot, such as a tilted screen | [Three.js](https://threejs.org) inside HyperFrames or Remotion | Only when the user asks for 3D and has a GPU. Without one, suggest a flat animated intro |

Checked on 25 December 2026 with ffmpeg 7.1, HyperFrames 0.10.70, and Remotion 4.0.551.
Licences and options change, so open the link when some time has passed.

Ask before you install anything, and say what and how large: HyperFrames is about 120 MB
and Remotion about 300 MB, plus a browser of their own when none fits. Install into the
new folder, not for the whole computer. If the user says no, use ffmpeg, or deliver the
plain video.

Render on the user's computer. Do not use the cloud, share, or publish commands of these
tools unless the user asks for that.

## 4. Make it

**ffmpeg.** A title of 3 seconds that fades into the video, and one caption. Pass a font
file of this computer. The colour settings matter: without them the title has other colours
in a browser.

```bash
# s= is the size of your take: 720x1280 for a portrait one
ffmpeg -f lavfi -i "color=c=0x14213d:s=1280x720:r=30:d=3,format=gbrp" -i demo.mp4 -filter_complex "
[0]drawtext=fontfile=$FONT:text='Plan your day in one list':fontsize=72:fontcolor=white:x=(w-tw)/2:y=(h-th)/2,scale=out_color_matrix=bt709:out_range=tv,format=yuv420p,setparams=range=tv:color_primaries=bt709:color_trc=bt709:colorspace=bt709,settb=AVTB[title];
[1]settb=AVTB,drawtext=fontfile=$FONT:text='Add a task':fontsize=40:fontcolor=white:box=1:boxcolor=black@0.7:boxborderw=18:x=(w-tw)/2:y=h-130:enable='between(t,3,7)'[demo];
[title][demo]xfade=transition=fade:duration=0.5:offset=2.5" \
  -c:v libx264 -crf 18 -pix_fmt yuv420p -movflags +faststart polished.mp4
```

**HyperFrames.** Set these first. Without them, `init` adds skills to every coding agent
of the user, and usage data goes to the maker.

```bash
export HYPERFRAMES_SKIP_SKILLS=1 HYPERFRAMES_NO_TELEMETRY=1 HYPERFRAMES_NO_UPDATE_CHECK=1
npm install --prefix . hyperframes
npx hyperframes init intro --non-interactive --example blank
```

Read `intro/AGENTS.md`, put the video in as a `<video>` clip, then run
`npx hyperframes check` and `npx hyperframes render`.

**Remotion.** Install `remotion`, `@remotion/cli`, and `@remotion/media` in the same
version. Pass the data with `--props`, and render with `--color-space=bt709` to keep the
colours of the recording.

## 5. Check

- Look at a frame every two seconds. A caption must stand over the thing it names, and
  not cover it. Captions that are one step too early are the most common mistake.
- Do not speed up or crop the demo itself, and do not add a feature, number, or result
  that the app does not show.
- Give the user the path of both files, the original and the polished one, and say what
  you added.
