import type { PrebookingPlan } from '../../services/api/prebooking-eligibility'
import { NerveStudyRuler } from '../commercial-estimate/NerveStudyRuler'
import { useState } from 'react'

type Props = {
  plan: PrebookingPlan
  selected: Record<string, number>
  busy: boolean
  onToggle: (code: string, group?: PrebookingPlan['groups'][number]) => void
  onUnits: (code: string, units: number) => void
  onStudyCount: (count: number) => void
  onAnswer: (answer: string) => void
}

export default function StaffPrebookingPlan({
  plan,
  selected,
  busy,
  onToggle,
  onUnits,
  onStudyCount,
  onAnswer,
}: Props) {
  const [answer, setAnswer] = useState('')
  const officeGroup = plan.groups.find((group) =>
    group.codes.some((code) => /^992/.test(code.code)),
  )
  const baseline = officeGroup?.codes.find((code) => code.code in selected)
  const nerveCode = plan.groups
    .flatMap((group) => group.codes)
    .find((candidate) => /^959(0[7-9]|1[0-3])$/.test(candidate.code) && candidate.code in selected)
  const studyCount = nerveCode ? Math.min(13, (Number(nerveCode.code) - 95907) * 2 + 1) : 0
  const extras = plan.groups
    .filter((group) => group !== officeGroup)
    .filter((group) => group.codes.length || group.description)

  return (
    <section className="prebooking-plan" aria-labelledby="prebooking-plan-title">
      <h2 id="prebooking-plan-title">Services in this estimate</h2>
      <p className="staff-small">{plan.message}</p>
      {plan.planning.question && (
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
      {plan.planning.assumptions?.map((assumption) => (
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
                disabled={busy}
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
          <h3>Possible additions from the visit reason</h3>
          <p className="staff-small staff-muted">
            Include only services the clinic expects to provide.
          </p>
          {extras.map((group, index) => (
            <div key={`${group.label}:${index}`} className="prebooking-service-group">
              <h4>{group.label}</h4>
              {group.description && <p className="staff-small staff-muted">{group.description}</p>}
              {plan.planning.kind === 'emg_ncs' &&
                group.codes.some((candidate) => /^959(0[7-9]|1[0-3])$/.test(candidate.code)) && (
                  <NerveStudyRuler
                    selectedNerve={
                      nerveCode ? { code: nerveCode.code, source: 'pre-booking plan' } : undefined
                    }
                    studyCount={studyCount}
                    busy={busy}
                    onCountChange={onStudyCount}
                    helpText="Adjust the count if known, then select Update estimate to check Stedi again. The left end removes nerve testing."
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
                        disabled={busy}
                        onChange={() => onToggle(candidate.code, group)}
                      />
                      <span>
                        <strong>{candidate.label || 'Possible service'}</strong> · CPT{' '}
                        {candidate.code} · {candidate.reason}
                      </span>
                    </label>
                    {candidate.code in selected && (
                      <label className="prebooking-extra-units">
                        Units
                        <input
                          type="number"
                          min="1"
                          max="4"
                          value={selected[candidate.code]}
                          disabled={busy}
                          onChange={(event) => onUnits(candidate.code, Number(event.target.value))}
                        />
                      </label>
                    )}
                  </div>
                ))}
            </div>
          ))}
        </div>
      )}
    </section>
  )
}
