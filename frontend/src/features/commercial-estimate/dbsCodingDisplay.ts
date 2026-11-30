import type { PrevisitEstimate } from '../../services/api/commercial-estimator'
import type { VisitPricedLine } from '../../services/api/commercial-visit-types'

export function dbsCodingIssue(result?: PrevisitEstimate | null): string | null {
  return (
    result?.price_range?.service_issues?.find((issue) =>
      issue.includes('CPT 95971 is for simple spinal cord'),
    ) || null
  )
}

export function validVisitLines(result: PrevisitEstimate, lines: VisitPricedLine[]) {
  return dbsCodingIssue(result) ? lines.filter((line) => line.code !== '95971') : lines
}
