import type { PrebookingPlan } from '../../services/api/prebooking-eligibility'

export function answeredReason(
  reason: string,
  answer: string | undefined,
  plan: PrebookingPlan | null,
) {
  if (!answer?.trim()) return reason.trim()
  if (!reason.trim()) return answer.trim()
  return `${reason.trim()}\nFront desk answered "${plan?.planning.question || 'What is planned?'}": ${answer.trim()}`
}

export function correctedStudyReason(reason: string, count: number | null) {
  if (count === null) return reason
  const previous = reason
    .replace(/(?:^|\n)Front desk confirmed \d+ NCS studies are planned\./g, '')
    .trim()
  return `${previous}\nFront desk confirmed ${count} NCS studies are planned.`
}
