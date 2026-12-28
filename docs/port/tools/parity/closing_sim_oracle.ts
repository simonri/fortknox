/**
 * Oracle for the simulated company (closing.script.02): the plan a seed gives and the answer key worked out from it.
 * Recorded by docs/port/tools/parity/record_closing_script02.py.
 */

import { computeAnswerKey } from "@/tests/sim/answer-key";
import { generateCompany, type SimScaleName } from "@/tests/sim/generate";

export function simCompany(seed: number, scale: SimScaleName) {
  const plan = generateCompany(seed, scale);
  return { plan, key: computeAnswerKey(plan) };
}
