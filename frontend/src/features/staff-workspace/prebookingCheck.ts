import {
  checkPrebookingEstimate,
  type PrebookingDetails,
  type PrebookingEstimateDetails,
} from '../../services/api/prebooking-eligibility'

export type PrebookingInquiryIdentity = {
  form: PrebookingDetails
  payerName: string
  relationship: 'self' | 'dependent'
  subscriberFirst: string
  subscriberLast: string
  subscriberBirth: string | null
}

export type PrebookingScenario = {
  reason: string
  visitType: PrebookingEstimateDetails['visit_type']
  serviceDate: string
  paymentPreference: 'insurance' | 'self_pay'
  contextId: string | null
  selected: Record<string, number>
  planningSource: string
}

export function checkEstimate(identity: PrebookingInquiryIdentity, scenario: PrebookingScenario) {
  const { form, relationship, subscriberFirst, subscriberLast, subscriberBirth } = identity
  return checkPrebookingEstimate({
    ...form,
    insurer_text: identity.payerName,
    reason: scenario.reason,
    visit_type: scenario.visitType,
    service_date: scenario.serviceDate,
    payment_preference: scenario.paymentPreference,
    network_context_id: scenario.contextId,
    relationship,
    subscriber_given_name: relationship === 'dependent' ? subscriberFirst : '',
    subscriber_family_name: relationship === 'dependent' ? subscriberLast : '',
    subscriber_birth_date: relationship === 'dependent' ? subscriberBirth : null,
    selected_services: Object.entries(scenario.selected).map(([code, units]) => ({ code, units })),
    planning_source: scenario.planningSource,
  })
}
