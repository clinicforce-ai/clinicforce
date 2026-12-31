import type { PrebookingEstimate, PrebookingPlan } from '../../services/api/prebooking-eligibility'
import { NerveStudyRuler } from '../commercial-estimate/NerveStudyRuler'
import { ServiceQuantityStepper } from '../commercial-estimate/ServiceQuantityStepper'
import { clinicalName, nerveCodeForStudyCount } from '../commercial-estimate/service-code'
import { useState } from 'react'
import './prebooking-planning.css'
import { isProvisionalPlan } from './prebookingSelection'

type Props = {
  plan: PrebookingPlan
  selected: Record<string, number>
  busy: boolean
  planning: boolean
  studyCountOverride: number | null
  onToggle: (code: string, group?: PrebookingPlan['groups'][number]) => void
  onUnits: (code: string, units: number) => void
  onStudyCount: (count: number) => void
  onAnswer: (answer: string) => void
  onConfirm: () => void
}

export default function StaffPrebookingPlan({
  plan,
  selected,
  busy,
  planning,
  studyCountOverride,
  onToggle,
  onUnits,
  onStudyCount,
  onAnswer,
  onConfirm,
}: Props) {
  const [answer, setAnswer] = useState('')
  const officeGroup = plan.groups.find((group) =>
    group.codes.some((code) => /^992/.test(code.code)),
  )
  const baseline = officeGroup?.codes.find((code) => code.code in selected)
  const nerveCode = plan.groups
    .flatMap((group) => group.codes)
    .find((candidate) => /^959(0[7-9]|1[0-3])$/.test(candidate.code) && candidate.code in selected)
  const diagnosticScenario = plan.planning.kind === 'emg_ncs' && Boolean(nerveCode)
  const statedCount = studyCountOverride ?? plan.planning.ncs_study_count
  const studyCount = nerveCode
    ? statedCount != null && nerveCodeForStudyCount(Math.min(statedCount, 13)) === nerveCode.code
      ? Math.min(13, statedCount)
      : Math.min(13, (Number(nerveCode.code) - 95907) * 2 + 1)
    : 0
  const extras = plan.groups
    .filter((group) => group !== officeGroup)
    .filter((group) => group.codes.length || group.description)

  return (
    <section className="prebooking-plan" aria-labelledby="prebooking-plan-title">
      <h2 id="prebooking-plan-title">Services in this estimate</h2>
      <p className="staff-small">{plan.message}</p>
      {plan.planning.question && !diagnosticScenario && (
        <div className="staff-field">
          <label htmlFor="prebooking-plan-answer">{plan.planning.question}</label>
          <input
            id="prebooking-plan-answer"
            value={answer}
            maxLength={300}
            disabled={busy}
            placeholder="Add what the caller or scheduling note says"
            onChange={(event) => setAnswer(event.target.value)}
          />
          <button
            type="button"
            disabled={busy || !answer.trim()}
            onClick={() => {
              onAnswer(answer)
              setAnswer('')
            }}
          >
            Use answer and recheck
          </button>
        </div>
      )}
      {plan.planning.assumptions
        ?.filter(
          (assumption) => studyCountOverride == null || !assumption.startsWith('The NCS level'),
        )
        .map((assumption) => (
          <p className="staff-small staff-muted" key={assumption}>
            {assumption}
          </p>
        ))}
      {baseline && (
        <div className="prebooking-baseline">
          <strong>Office visit · {baseline.code}</strong>
          <span>{baseline.reason}</span>
          {officeGroup && officeGroup.codes.length > 1 && (
            <label className="staff-field">
              <span>Office visit CPT for this estimate</span>
              <select
                value={baseline.code}
                disabled={planning}
                onChange={(event) => onToggle(event.target.value, officeGroup)}
              >
                {officeGroup.codes.map((candidate) => (
                  <option key={candidate.code} value={candidate.code}>
                    {candidate.code}
                  </option>
                ))}
              </select>
            </label>
          )}
        </div>
      )}
      {extras.length > 0 && (
        <div className="prebooking-extras">
          <h3>Planned and optional procedures</h3>
          <p className="staff-small staff-muted">
            Include only services the clinic expects to provide.
          </p>
          {extras.map((group, index) => (
            <div key={`${group.label}:${index}`} className="prebooking-service-group">
              <h4>{group.label}</h4>
              {group.description && (
                <p className="staff-small staff-muted">
                  {diagnosticScenario &&
                  group.codes.some((candidate) => candidate.code === nerveCode?.code) &&
                  studyCountOverride != null
                    ? `${studyCountOverride} nerve-conduction studies selected for this estimate.`
                    : group.description}
                </p>
              )}
              {plan.planning.kind === 'emg_ncs' &&
                group.codes.some((candidate) => /^959(0[7-9]|1[0-3])$/.test(candidate.code)) && (
                  <NerveStudyRuler
                    selectedNerve={
                      nerveCode ? { code: nerveCode.code, source: 'pre-booking plan' } : undefined
                    }
                    studyCount={studyCount}
                    busy={planning}
                    onCountChange={onStudyCount}
                    helpText="Adjust the count if known. The estimate updates automatically. Change the visit reason if nerve testing is no longer planned."
                  />
                )}
              {group.codes
                .filter(
                  (candidate) =>
                    plan.planning.kind !== 'emg_ncs' ||
                    !/^959(0[7-9]|1[0-3])$/.test(candidate.code),
                )
                .map((candidate) => (
                  <div key={candidate.code} className="prebooking-extra-row">
                    <label className="prebooking-service-choice">
                      <input
                        type="checkbox"
                        checked={candidate.code in selected}
                        disabled={planning}
                        onChange={() => onToggle(candidate.code, group)}
                      />
                      <span>
                        <strong>
                          {/^9588[5-7]$/.test(candidate.code)
                            ? clinicalName({ code: candidate.code, source: 'pre-booking plan' })
                            : candidate.label || 'Possible service'}
                        </strong>{' '}
                        · CPT {candidate.code} · {candidate.reason}
                      </span>
                    </label>
                    {candidate.code in selected && (
                      <div className="prebooking-extra-units">
                        <ServiceQuantityStepper
                          code={candidate.code}
                          units={selected[candidate.code]}
                          busy={planning}
                          maximum={candidate.code.startsWith('J') ? 10000 : 4}
                          label={
                            /^9588[5-7]$/.test(candidate.code)
                              ? 'Limbs'
                              : candidate.code.startsWith('J')
                                ? 'Medication units'
                                : 'Quantity'
                          }
                          onDelta={(delta) =>
                            onUnits(
                              candidate.code,
                              Math.min(
                                candidate.code.startsWith('J') ? 10000 : 4,
                                Math.max(1, selected[candidate.code] + delta),
                              ),
                            )
                          }
                        />
                      </div>
                    )}
                  </div>
                ))}
            </div>
          ))}
        </div>
      )}
      {isProvisionalPlan(plan) && !diagnosticScenario && Object.keys(selected).length > 0 && (
        <button type="button" disabled={planning} onClick={onConfirm}>
          Confirm selected procedures and quantities
        </button>
      )}
    </section>
  )
}

export function PrebookingSubmit({
  busy,
  queued,
  result,
}: {
  busy: 'planning' | 'checking' | null
  queued: boolean
  result: PrebookingEstimate | null
}) {
  const pending = Boolean(result?.recovery_pending)
  const mismatch = result?.recovery_reason === 'birth_date_mismatch'
  const checking = Boolean(busy) || pending
  return (
    <>
      {checking && queued && (
        <p role="status" className="staff-small">
          Your changes are queued. ClinicForce will update the estimate after the current check.
        </p>
      )}
      <button className="staff-primary prebooking-submit" disabled={checking || mismatch}>
        {busy === 'planning'
          ? 'Finding visit services…'
          : busy === 'checking'
            ? 'Checking with insurer…'
            : pending
              ? 'Estimate in progress…'
              : queued
                ? 'Updating estimate…'
                : mismatch
                  ? 'Confirm date of birth below'
                  : result
                    ? 'Update estimate'
                    : 'Check insurance and estimate visit'}
      </button>
    </>
  )
}
