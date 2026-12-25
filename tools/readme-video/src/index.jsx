import React from "react";
import { Composition, registerRoot } from "remotion";
import { Showcase, FPS, DURATION } from "./Showcase.jsx";

registerRoot(() => (
  <Composition
    id="Showcase"
    component={Showcase}
    width={1920}
    height={1080}
    fps={FPS}
    durationInFrames={DURATION}
  />
));
