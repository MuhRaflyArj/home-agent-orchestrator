import React from "react";
import { Composition } from "remotion";

import { computeTotalFrames, type Storyboard } from "./schema";
import { StoryboardVideo } from "./StoryboardVideo";

const defaultStoryboard: Storyboard = {
  title: "Storyboard Preview",
  fps: 30,
  width: 1280,
  height: 720,
  ttsProfile: "tts",
  ttsVoice: "alloy",
  imageProfile: "image",
  imageSize: "1024x1024",
  hwAccel: true,
  scenes: [
    {
      title: "home-agent-orchestrator",
      subtitle: "Remotion storyboard preview",
      durationSec: 4,
      backgroundColor: "#0f172a",
    },
  ],
};

export const RemotionRoot: React.FC = () => (
  <Composition
    id="StoryboardVideo"
    component={StoryboardVideo}
    durationInFrames={computeTotalFrames(defaultStoryboard.scenes, defaultStoryboard.fps)}
    fps={defaultStoryboard.fps}
    width={defaultStoryboard.width}
    height={defaultStoryboard.height}
    defaultProps={defaultStoryboard}
    calculateMetadata={({ props }) => ({
      durationInFrames: computeTotalFrames(props.scenes, props.fps),
      fps: props.fps,
      width: props.width,
      height: props.height,
    })}
  />
);
