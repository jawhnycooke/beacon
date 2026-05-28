export {
  buildChatContext,
  formatContextForPrompt,
  type ChatContext,
} from "./context-builder.js";
export { buildChatPrompt } from "./beacon-chat.js";
export {
  buildDiffContext,
  formatDiffAnalysis,
  type DiffContext,
} from "./diff-analyzer.js";
export {
  buildExplainContext,
  formatExplainPrompt,
  type ExplainContext,
} from "./explain-builder.js";
export { buildOnboardingGuide } from "./onboard-builder.js";
