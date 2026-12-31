import { z } from "zod";

export const SafeAssetName = z
  .string()
  .min(1)
  .refine(
    (value) => !value.includes("/") && !value.includes("\\") && !value.includes(".."),
    "Asset filename must be flat",
  );

export const SceneSchema = z.object({
  id: z.string().min(1).optional(),
  title: z.string().min(1),
  subtitle: z.string().optional(),
  narration: z.string().min(1).optional(),
  imagePrompt: z.string().min(1).optional(),
  comfyuiWorkflow: z.record(z.unknown()).optional(),
  durationSec: z.number().positive().default(4),
  backgroundColor: z.string().min(1).default("#0f172a"),
  audioFile: SafeAssetName.optional(),
  imageFile: SafeAssetName.optional(),
});

export const StoryboardSchema = z.object({
  title: z.string().min(1),
  fps: z.number().int().min(1).max(120).default(30),
  width: z.number().int().min(64).max(3840).default(1280),
  height: z.number().int().min(64).max(2160).default(720),
  ttsProfile: z.string().min(1).default("tts"),
  ttsVoice: z.string().min(1).default("alloy"),
  imageProfile: z.string().min(1).default("image"),
  imageSize: z.string().min(1).default("1024x1024"),
  hwAccel: z.boolean().default(true),
  scenes: z.array(SceneSchema).min(1),
});

export type Scene = z.infer<typeof SceneSchema>;
export type Storyboard = z.infer<typeof StoryboardSchema>;

export function computeSceneFrames(scenes: Scene[], fps: number): number[] {
  return scenes.map((scene) => Math.max(1, Math.round(scene.durationSec * fps)));
}

export function computeTotalFrames(scenes: Scene[], fps: number): number {
  return computeSceneFrames(scenes, fps).reduce((sum, frames) => sum + frames, 0);
}
