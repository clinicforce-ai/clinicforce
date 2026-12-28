import { useCallback, useEffect, useRef, useState } from 'react'
import { getPatientAppointments } from '../../services/api/staff-patients'
import {
  commercialPrevisit,
  commercialSavedPrevisit,
  commercialVisitReview,
} from '../../services/api/commercial-estimator'
import {
  getStaffInsuranceCheck,
  type InsuranceCheckSnapshot,
} from '../../services/api/staff-history'
import CommercialEstimator from '../commercial-estimate/CommercialEstimator'
import InsuranceCards from '../insurance-card/InsuranceCards'
import { visitDate, visitTime } from '../commercial-estimate/format'
import {
  blockedMedicareCheckCanResume,
  legacyMatchedBenefitsCanResume,
  priorDateBenefitsCanResume,
  priorDateBenefitsRecheckAvailable,
  savedEmgPlanCanResume,
} from './savedVisitRecheck'

type FeaturedEstimate = {
  snapshot: InsuranceCheckSnapshot
  intakeId: string
  accountNumber?: string | null
  reprojected?: boolean
}

export default function LatestSavedEstimate({
  patientId,
  cardIntakeId,
  onRecheck,
  onCardDeleted,
}: {
  patientId: string
  cardIntakeId?: string | null
  onRecheck: (intakeId: string, appointmentId: string) => void
  onCardDeleted: () => Promise<void>
}) {
  const [featured, setFeatured] = useState<FeaturedEstimate | null>(null)
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState(false)
  const [checking, setChecking] = useState(false)
  const [checkError, setCheckError] = useState('')
  const [attempt, setAttempt] = useState(0)
  const resumedChecks = useRef(new Set<string>())
  const refresh = useCallback(() => {
    setLoading(true)
    setError(false)
    setAttempt((value) => value + 1)
  }, [])

  const checkInsuranceVisit = useCallback(async () => {
    const appointmentId = featured?.snapshot.result.appointment_id
    if (!appointmentId || checking) return
    const { intakeId } = featured
    setChecking(true)
    setCheckError('')
    try {
      let checked = await commercialPrevisit(
        appointmentId,
        !savedEmgPlanCanResume(featured.snapshot.result) &&
          !priorDateBenefitsCanResume(featured.snapshot.result),
        intakeId,
      )
      if (checked.payment_mode === 'cash') {
        checked = await commercialVisitReview(checked, { payment_mode: 'insurance' }, intakeId)
      }
      refresh()
    } catch (caught) {
      setCheckError(
        caught instanceof Error
          ? caught.message
          : 'The insurance check could not be completed. Refresh the saved estimate before trying again.',
      )
    } finally {
      setChecking(false)
    }
  }, [featured, checking, refresh])

  useEffect(() => {
    const result = featured?.snapshot.result
    if (
      !featured ||
      !result ||
      !(
        blockedMedicareCheckCanResume(result) ||
        legacyMatchedBenefitsCanResume(result) ||
        priorDateBenefitsCanResume(result) ||
        savedEmgPlanCanResume(result)
      )
    )
      return
    const key = `${featured.intakeId}:${result.check_id}`
    if (resumedChecks.current.has(key)) return
    resumedChecks.current.add(key)
    void checkInsuranceVisit()
  }, [featured, checkInsuranceVisit])

  useEffect(() => {
    let active = true
    getPatientAppointments(patientId)
      .then((history) => {
        const latest = history.appointments
          .flatMap((visit) => visit.checks)
          .filter((check) => check.source_mode === 'commercial_previsit' && check.intake_id)
          .sort((a, b) => b.created_at.localeCompare(a.created_at))[0]
        return latest
          ? getStaffInsuranceCheck(latest.intake_id!, latest.id).then(async (result) => {
              const snapshot = result.snapshots[0]
              if (!snapshot) return null
              const featured: FeaturedEstimate = {
                snapshot,
                intakeId: latest.intake_id!,
                accountNumber: history.ecw_account_number,
              }
              if (latest.pending) return featured
              const projection = await commercialSavedPrevisit(latest.id, latest.intake_id!)
              return {
                ...featured,
                snapshot: { ...snapshot, result: projection },
                reprojected: true,
              }
            })
          : null
      })
      .then((result) => {
        if (active) setFeatured(result)
      })
      .catch(() => {
        if (active) setError(true)
      })
      .finally(() => {
        if (active) setLoading(false)
      })
    return () => {
      active = false
    }
  }, [patientId, attempt])

  return (
    <section
      className="staff-panel latest-saved-estimate"
      aria-label="Latest saved collection estimate"
    >
      <div className="staff-section-heading">
        <h2 id="latest-saved-estimate-title">Latest saved visit estimate</h2>
        <button type="button" disabled={loading || checking} onClick={refresh}>
          Reload saved estimate
        </button>
      </div>
      {loading ? (
        <p role="status">Loading latest saved estimate…</p>
      ) : error || !featured ? (
        <>
          {error ? (
            <p role="alert">
              The latest saved estimate could not be loaded. Select Reload saved estimate to retry.
            </p>
          ) : (
            <p>No saved estimate is available for this patient.</p>
          )}
          {cardIntakeId && (
            <InsuranceCards
              key={cardIntakeId}
              intakeId={cardIntakeId}
              background
              inline
              onCardDeleted={onCardDeleted}
            />
          )}
        </>
      ) : (
        <>
          <p className="staff-small staff-muted">
            Recorded for {visitDate(featured.snapshot.result.service_date)}
            {featured.snapshot.saved_at &&
              ` · Saved ${visitDate(featured.snapshot.saved_at)} at ${visitTime(featured.snapshot.saved_at)}`}
            {featured.reprojected && ' · Collection guidance refreshed from saved payer evidence'}.
            Recheck the current visit before collecting today; final responsibility follows the
            processed claim.
          </p>
          {priorDateBenefitsCanResume(featured.snapshot.result) ? (
            <p role="status" className="staff-small">
              {checking
                ? 'Checking benefits for today’s visit…'
                : checkError ||
                  'The payer returned earlier benefits. ClinicForce is rechecking today’s visit.'}
            </p>
          ) : blockedMedicareCheckCanResume(featured.snapshot.result) ? (
            <p role="status" className="staff-small">
              {checking
                ? 'ClinicForce is rechecking Medicare eligibility automatically…'
                : checkError ||
                  'ClinicForce could not complete the automatic Medicare check. Coverage remains unverified.'}
            </p>
          ) : legacyMatchedBenefitsCanResume(featured.snapshot.result) ? (
            <p role="status" className="staff-small">
              {checking
                ? 'ClinicForce is updating the patient match and office benefit automatically…'
                : 'The saved payer response needs a new patient-bound office benefit check.'}
              {!checking && (
                <button type="button" onClick={() => void checkInsuranceVisit()}>
                  Recheck insurance
                </button>
              )}
            </p>
          ) : featured.snapshot.result.appointment_id &&
            ((featured.snapshot.result.payment_mode === 'cash' &&
              featured.snapshot.result.benefits?.active === true) ||
              featured.snapshot.result.identity?.status === 'review') ? (
            <button type="button" disabled={checking} onClick={() => void checkInsuranceVisit()}>
              {checking ? 'Checking insurance…' : 'Use insurance and check this visit'}
            </button>
          ) : featured.snapshot.result.appointment_id &&
            (featured.snapshot.result.benefits?.active !== true ||
              priorDateBenefitsRecheckAvailable(featured.snapshot.result)) ? (
            <button
              type="button"
              onClick={() => onRecheck(featured.intakeId, featured.snapshot.result.appointment_id)}
            >
              {featured.snapshot.result.benefits?.active === true
                ? 'Recheck payer for today’s visit'
                : 'Check current coverage for this visit'}
            </button>
          ) : null}
          {checkError && <p role="alert">{checkError}</p>}
          <CommercialEstimator
            saved={featured.snapshot}
            intakeId={featured.intakeId}
            cardIntakeId={cardIntakeId || featured.intakeId}
            currentAccountNumber={featured.accountNumber}
            featured
            onCardDeleted={onCardDeleted}
          />
        </>
      )}
    </section>
  )
}
