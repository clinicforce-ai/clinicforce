export function oopConflictReason(reviewReasons: string[] | undefined, annual: boolean): string {
  return (
    reviewReasons?.find((reason) =>
      reason.startsWith(
        annual
          ? 'The payer returned a conflicting annual individual out-of-pocket maximum'
          : 'The payer returned conflicting remaining individual out-of-pocket balances',
      ),
    ) ||
    `The payer returned conflicting ${annual ? 'annual individual out-of-pocket maximum' : 'remaining individual out-of-pocket balance'} rows. Ask the payer which value applies to this plan, benefit scope, network tier, coverage level and visit date.`
  )
}
