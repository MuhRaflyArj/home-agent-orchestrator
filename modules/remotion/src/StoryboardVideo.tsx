import React from "react";
import {
  AbsoluteFill,
  Audio,
  Img,
  Sequence,
  interpolate,
  staticFile,
  useCurrentFrame,
} from "remotion";

import { computeSceneFrames, type Scene, type Storyboard } from "./schema";

const SceneSlide: React.FC<{ scene: Scene; durationInFrames: number }> = ({
  scene,
  durationInFrames,
}) => {
  const frame = useCurrentFrame();
  const fadeOutStart = Math.max(1, durationInFrames - 12);
  const opacity = interpolate(frame, [0, 12, fadeOutStart, durationInFrames], [0, 1, 1, 0], {
    extrapolateLeft: "clamp",
    extrapolateRight: "clamp",
  });

  return (
    <AbsoluteFill style={{ backgroundColor: scene.backgroundColor }}>
      {scene.imageFile ? (
        <Img
          src={staticFile(scene.imageFile)}
          style={{ width: "100%", height: "100%", objectFit: "cover" }}
        />
      ) : null}
      <AbsoluteFill
        style={{
          background: scene.imageFile ? "rgba(15, 23, 42, 0.48)" : "transparent",
          justifyContent: "center",
          alignItems: "center",
          padding: 64,
          textAlign: "center",
          fontFamily: "ui-sans-serif, system-ui, -apple-system, sans-serif",
          color: "#f8fafc",
          opacity,
        }}
      >
        <div style={{ fontSize: 56, fontWeight: 700, lineHeight: 1.15 }}>{scene.title}</div>
        {scene.subtitle ? (
          <div style={{ fontSize: 28, marginTop: 20, opacity: 0.9, maxWidth: 920 }}>
            {scene.subtitle}
          </div>
        ) : null}
      </AbsoluteFill>
      {scene.audioFile ? <Audio src={staticFile(scene.audioFile)} /> : null}
    </AbsoluteFill>
  );
};

export const StoryboardVideo: React.FC<Storyboard> = ({ scenes, fps }) => {
  const frameCounts = computeSceneFrames(scenes, fps);
  let startFrame = 0;

  return (
    <AbsoluteFill style={{ backgroundColor: "#0f172a" }}>
      {scenes.map((scene, index) => {
        const durationInFrames = frameCounts[index] ?? 1;
        const from = startFrame;
        startFrame += durationInFrames;
        return (
          <Sequence
            key={scene.id ?? `scene-${index}`}
            from={from}
            durationInFrames={durationInFrames}
          >
            <SceneSlide scene={scene} durationInFrames={durationInFrames} />
          </Sequence>
        );
      })}
    </AbsoluteFill>
  );
};
