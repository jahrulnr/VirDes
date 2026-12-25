import React from "react";
import {
  AbsoluteFill, Easing, OffthreadVideo, Sequence, continueRender, delayRender,
  interpolate, staticFile, useCurrentFrame,
} from "remotion";
import "@fontsource-variable/inter";
import "@fontsource/jetbrains-mono/600.css";
import beats from "../public/beats.json";

export const FPS = 30;

// The same moment in both clips: the first frame in which the arrow from API to Cache is
// complete. Look for it again after every new capture, near `arrow3` in beats.json.
const SYNC_PERSON = 50.8;
const SYNC_AGENT = 20.1;
// The part of the agent's recording that plays full size: the Database box and both arrows.
const REPLAY_FROM = 7.6;

const SANS = "'Inter Variable', sans-serif";
const MONO = "'JetBrains Mono', monospace";
const INK = "#f4f3ee";
const SIGNAL = "#b9ddc9";

const fonts = delayRender("fonts");
Promise.all([
  document.fonts.load(`700 48px ${SANS}`),
  document.fonts.load(`600 24px ${MONO}`),
]).then(() => continueRender(fonts));

const f = (seconds) => Math.round(seconds * FPS);
const EASE = {
  easing: Easing.bezier(0.65, 0, 0.35, 1),
  extrapolateLeft: "clamp",
  extrapolateRight: "clamp",
};
const ramp = (t, from, seconds, a = 0, b = 1) => interpolate(t, [from, from + seconds], [a, b], EASE);

// The person's clip, as [from, to] in seconds. Cuts only; nothing plays faster or slower.
const CUTS = [
  { id: "watch", from: beats.box1 - 2.4, to: beats.box1 + 0.5 },
  { id: "arrows", from: beats.arrow1 - 1.1, to: beats.arrow2 + 0.4 },
  { id: "ask", from: beats.ask - 0.1, to: beats.ask + 2.4 },
  { id: "take", from: beats.takeControl - 1.3, to: beats.takeControl + 0.7 },
  { id: "draw", from: beats.cacheBox - 2.6, to: beats.cacheBox + 0.2 },
  { id: "yellow", from: beats.cacheYellow - 0.5, to: beats.cacheYellow + 0.6 },
  { id: "note", from: beats.noteTyped - 1.3, to: beats.noteTyped + 0.1 },
  { id: "release", from: beats.release - 0.5, to: beats.release + 0.5 },
];
const TITLE = 2.2;
const at = {};
let cursor = TITLE;
for (const cut of CUTS) {
  at[cut.id] = cursor;
  cut.at = cursor;
  cursor += cut.to - cut.from;
}
const BOTH = cursor;
const REPLAY = BOTH + 2.8;
const END = REPLAY + 7;
export const DURATION = f(END + 2.6);

const CAPTIONS = [
  { from: TITLE, to: at.ask, label: "Your view", text: "Your agent works. You watch it live." },
  { from: at.ask, to: at.draw, label: "Your view", text: "It asks when it needs you." },
  { from: at.draw, to: at.note, label: "Your view", text: "Take control of the same desktop." },
  { from: at.note, to: BOTH, label: "Your view", text: "Leave a note and hand it back." },
  { from: BOTH, to: REPLAY, text: "Same moment, two views." },
  { from: REPLAY, to: END, label: "The agent\u2019s recording", text: "You keep a clean video. No editing." },
];

const Clip = ({ src, start, from, seconds }) => (
  <Sequence from={f(start)} durationInFrames={f(start + seconds) - f(start)} layout="none">
    <OffthreadVideo
      muted
      src={staticFile(src)}
      trimBefore={f(from)}
      style={{ position: "absolute", inset: 0, width: "100%", height: "100%" }}
    />
  </Sequence>
);

// `zoom` scales the picture around a point given as a fraction of the picture.
const Card = ({ x, y, w, h, opacity = 1, zoom = 1, focus = [0.5, 0.5], children }) => {
  const shift = (size, point) => Math.min(0, Math.max(size - size * zoom, size / 2 - size * zoom * point));
  return (
    <div
      style={{
        position: "absolute", left: x, top: y, width: w, height: h, opacity,
        borderRadius: 18, overflow: "hidden", background: "#090a09",
        boxShadow: "0 30px 80px rgba(0,0,0,0.5)",
      }}
    >
      <div
        style={{
          position: "absolute", width: w, height: h, transformOrigin: "0 0",
          transform: `translate(${shift(w, focus[0])}px, ${shift(h, focus[1])}px) scale(${zoom})`,
        }}
      >
        {children}
      </div>
      <div style={{ position: "absolute", inset: 0, borderRadius: 18, border: "1px solid rgba(255,255,255,0.14)" }} />
    </div>
  );
};

const Label = ({ children, style }) => (
  <div
    style={{
      fontFamily: MONO, fontWeight: 600, fontSize: 24, letterSpacing: "0.12em",
      textTransform: "uppercase", color: SIGNAL, whiteSpace: "nowrap", ...style,
    }}
  >
    {children}
  </div>
);

// The cube of web/styles.css.
const Cube = ({ size }) => (
  <div style={{ width: size, height: size }}>
    <div
      style={{
        position: "relative", width: 30, height: 30, transformOrigin: "0 0",
        transform: `scale(${size / 30})`,
      }}
    >
      <div style={{ position: "absolute", inset: 0, transform: "rotate(30deg) skew(-4deg, -4deg)" }}>
        {[[8, 0, "#eef0e9"], [1, 12, "#949991"], [15, 12, "#657169"]].map(([left, top, background]) => (
          <div key={background} style={{ position: "absolute", left, top, width: 14, height: 14, background }} />
        ))}
      </div>
    </div>
  </div>
);

const Centre = ({ opacity, children }) => (
  <AbsoluteFill style={{ opacity, alignItems: "center", justifyContent: "center", textAlign: "center" }}>
    {children}
  </AbsoluteFill>
);

const Name = ({ size }) => (
  <div style={{ display: "flex", alignItems: "center", gap: size * 0.24 }}>
    <Cube size={size * 0.86} />
    <div style={{ fontSize: size, fontWeight: 700, letterSpacing: "-0.04em", lineHeight: 1.1 }}>VirDes</div>
  </div>
);

const mix = (a, b, p) => ({
  x: a.x + (b.x - a.x) * p, y: a.y + (b.y - a.y) * p,
  w: a.w + (b.w - a.w) * p, h: a.h + (b.h - a.h) * p,
});
const PERSON_MAIN = { x: 208, y: 48, w: 1504, h: 846 };
const PERSON_HALF = { x: 72, y: 237, w: 864, h: 486 };
const AGENT_MAIN = { x: 283, y: 48, w: 1354, h: 846 };
const AGENT_HALF = { x: 984, y: 210, w: 864, h: 540 };

export const Showcase = () => {
  const t = useCurrentFrame() / FPS;
  const split = ramp(t, BOTH, 0.5);
  const grow = ramp(t, REPLAY, 0.5);

  const person = mix(PERSON_MAIN, PERSON_HALF, split);
  const agent = mix(AGENT_HALF, AGENT_MAIN, grow);

  let zoom = 1;
  let focus = [560 / 1440, 450 / 810];
  if (t < at.draw) {
    zoom = 1 + 0.7 * (ramp(t, at.ask, 0.7) - ramp(t, at.draw - 0.5, 0.5));
  } else if (t >= at.note) {
    zoom = 1 + 1.2 * (ramp(t, at.note, 0.5) - split);
    focus = [1280 / 1440, 225 / 810];
  }

  return (
    <AbsoluteFill style={{ background: "#111311", color: INK, fontFamily: SANS }}>
      <AbsoluteFill style={{ background: "radial-gradient(1100px 700px at 50% 42%, #1f2722, #111311)" }} />

      {t < TITLE + 0.35 && (
        <Centre opacity={1 - ramp(t, TITLE - 0.35, 0.35)}>
          <Name size={150} />
          <div style={{ fontSize: 46, fontWeight: 500, letterSpacing: "-0.02em", marginTop: 34, color: "#c9ccc4" }}>
            A Linux desktop for your AI agent. Step in anytime.
          </div>
        </Centre>
      )}

      {t >= TITLE - 0.2 && t < REPLAY + 0.5 && (
        <Card
          {...person}
          x={person.x - 1010 * grow}
          y={person.y + 40 * (1 - ramp(t, TITLE - 0.2, 0.5))}
          opacity={ramp(t, TITLE - 0.2, 0.35)}
          zoom={zoom}
          focus={focus}
        >
          {/* Starts a little early, so that the card is never empty while it fades in. */}
          <Clip src="person.mp4" start={TITLE - 0.2} from={CUTS[0].from - 0.2} seconds={0.2} />
          {CUTS.map((cut) => (
            <Clip key={cut.id} src="person.mp4" start={cut.at} from={cut.from} seconds={cut.to - cut.from} />
          ))}
          <Clip src="person.mp4" start={BOTH} from={SYNC_PERSON - 1.6} seconds={3.3} />
        </Card>
      )}

      {t >= BOTH && t < END + 0.35 && (
        <Card {...agent} x={agent.x + 960 * (1 - split)} opacity={1 - ramp(t, END, 0.35)}>
          <Clip src="agent.mp4" start={BOTH} from={SYNC_AGENT - 1.6} seconds={3.1} />
          <div style={{ position: "absolute", inset: 0, opacity: ramp(t, REPLAY, 0.3) }}>
            <Clip src="agent.mp4" start={REPLAY} from={REPLAY_FROM} seconds={7.35} />
          </div>
        </Card>
      )}

      {t >= BOTH && t < REPLAY + 0.3 && (
        <div style={{ opacity: ramp(t, BOTH + 0.3, 0.25) - ramp(t, REPLAY, 0.2) }}>
          <Label style={{ position: "absolute", left: PERSON_HALF.x, top: 160 }}>Your view</Label>
          <Label style={{ position: "absolute", left: AGENT_HALF.x, top: 160 }}>{"The agent\u2019s recording"}</Label>
        </div>
      )}

      {CAPTIONS.map(({ from, to, label, text }) => (
        t >= from && t < to + 0.2 && (
          <div
            key={text}
            style={{
              position: "absolute", left: 0, right: 0, top: 922, textAlign: "center",
              opacity: ramp(t, from, 0.2) - ramp(t, to - 0.2, 0.2),
            }}
          >
            <Label style={{ height: 34 }}>{label}</Label>
            <div style={{ fontSize: 50, fontWeight: 600, letterSpacing: "-0.02em", lineHeight: 1.25 }}>{text}</div>
          </div>
        )
      ))}

      {t >= END && (
        <Centre opacity={ramp(t, END + 0.2, 0.35)}>
          <Name size={120} />
          <div style={{ fontSize: 46, fontWeight: 500, letterSpacing: "-0.02em", margin: "30px 0 46px", color: "#c9ccc4" }}>
            One Docker container. Any agent that speaks MCP.
          </div>
          <div style={{ fontFamily: MONO, fontWeight: 600, fontSize: 34, color: SIGNAL }}>github.com/jahrulnr/VirDes</div>
        </Centre>
      )}
    </AbsoluteFill>
  );
};
