import assert from "node:assert/strict";
import { describe, it } from "node:test";

import {
  computeSceneFrames,
  computeTotalFrames,
  StoryboardSchema,
} from "../src/schema";

describe("StoryboardSchema", () => {
  it("applies defaults for valid storyboards", () => {
    const parsed = StoryboardSchema.parse({
      title: "Demo",
      scenes: [{ title: "Opening" }],
    });
    assert.equal(parsed.fps, 30);
    assert.equal(parsed.width, 1280);
    assert.equal(parsed.height, 720);
    assert.equal(parsed.ttsProfile, "tts");
    assert.equal(parsed.imageProfile, "image");
    assert.equal(parsed.hwAccel, true);
    assert.equal(parsed.scenes[0]?.durationSec, 4);
    assert.deepEqual(computeSceneFrames(parsed.scenes, parsed.fps), [120]);
    assert.equal(computeTotalFrames(parsed.scenes, parsed.fps), 120);
  });

  it("rejects empty scenes, non-positive durations, and path traversal filenames", () => {
    assert.throws(() => StoryboardSchema.parse({ title: "Empty", scenes: [] }));
    assert.throws(() =>
      StoryboardSchema.parse({
        title: "Bad duration",
        scenes: [{ title: "S1", durationSec: 0 }],
      }),
    );
    assert.throws(() =>
      StoryboardSchema.parse({
        title: "Traversal",
        scenes: [{ title: "S1", imageFile: "../secret.png" }],
      }),
    );
    assert.throws(() =>
      StoryboardSchema.parse({
        title: "Nested audio",
        scenes: [{ title: "S1", audioFile: "sub/a.wav" }],
      }),
    );
  });
});
